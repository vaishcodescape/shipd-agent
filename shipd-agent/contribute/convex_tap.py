# Read what the Shipd challenge page itself loads, from its Convex sync socket.
#
# The page and the Shipd CLI call the same backend functions
# (problems:getWithLatestVersion, submissionReadiness:getSubmissionReadiness,
# runDynamicChecks:getDynamicChecks, …). Listening to the frames the page
# already exchanges gives the browser backend the exact payloads the CLI
# prints with --json, without sending a single request of our own: queries
# come from the page's subscriptions, and button clicks show up as the page's
# own Mutation/Action calls with Shipd's answer.
#
# Protocol (convex/browser sync): the client sends ModifyQuerySet
# {modifications: [{type: Add, queryId, udfPath, args: [obj]} | {type: Remove}]},
# Mutation/Action {requestId, udfPath, args}; the server answers with
# Transition {modifications: [QueryUpdated {queryId, value} | QueryFailed |
# QueryRemoved]} (large ones split into TransitionChunk parts) and
# MutationResponse/ActionResponse {requestId, success, result}.

from __future__ import annotations

import base64
import json
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

# Calls the page makes that are not a paid step being started.
BACKGROUND_CALLS = ("cliSessions:", "presence:", "notifications:", "analytics:", "users:", "events:")


def function_name(udf_path: str) -> str:
    """`dir/module:fn` or `module.js:fn` → `module:fn` (what the CLI's anyApi names)."""
    module, _, fn = str(udf_path).rpartition(":")
    module = module.rsplit("/", 1)[-1].removesuffix(".js")
    return f"{module}:{fn}" if module else fn


def decode_value(value: Any) -> Any:
    """Convex JSON → plain Python ($integer / $float / $bytes wrappers unpacked)."""
    if isinstance(value, list):
        return [decode_value(v) for v in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        (key, raw), = value.items()
        try:
            if key == "$integer":
                return struct.unpack("<q", base64.b64decode(raw))[0]
            if key == "$float":
                return struct.unpack("<d", base64.b64decode(raw))[0]
            if key == "$bytes":
                return base64.b64decode(raw)
        except (ValueError, TypeError, struct.error):
            return value
    return {k: decode_value(v) for k, v in value.items()}


@dataclass
class Subscription:
    query_id: int
    udf_path: str
    args: dict
    value: Any = None
    error: str = ""
    loaded: bool = False
    updated_seq: int = 0

    @property
    def name(self) -> str:
        return function_name(self.udf_path)


@dataclass
class Call:
    """A Mutation or Action the page sent, and Shipd's answer once it came."""

    request_id: Any
    kind: str  # "Mutation" | "Action"
    udf_path: str
    args: dict
    sent_seq: int
    sent_at: float
    answered: bool = False
    success: bool | None = None
    result: Any = None
    error: str = ""
    error_data: Any = None

    @property
    def name(self) -> str:
        return function_name(self.udf_path)


@dataclass
class ConvexTap:
    """Collects the page's Convex traffic. Feed it every frame both ways."""

    subscriptions: dict[int, Subscription] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    seq: int = 0
    sockets_open: int = 0
    _chunks: dict[str, dict[int, str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # --- frames ------------------------------------------------------------

    @staticmethod
    def _parse(payload: Any) -> dict | None:
        if isinstance(payload, (bytes, bytearray)):
            try:
                payload = payload.decode("utf-8")
            except UnicodeDecodeError:
                return None
        try:
            message = json.loads(payload)
        except (TypeError, ValueError):
            return None
        return message if isinstance(message, dict) else None

    def on_sent(self, payload: Any) -> None:
        message = self._parse(payload)
        if message is None:
            return
        kind = message.get("type")
        with self._lock:
            self.seq += 1
            if kind == "ModifyQuerySet":
                for change in message.get("modifications") or []:
                    if not isinstance(change, dict):
                        continue
                    if change.get("type") == "Add":
                        args = (change.get("args") or [{}])[0]
                        self.subscriptions[change.get("queryId")] = Subscription(
                            query_id=change.get("queryId"),
                            udf_path=str(change.get("udfPath") or ""),
                            args=decode_value(args) if isinstance(args, dict) else {},
                        )
                    elif change.get("type") == "Remove":
                        self.subscriptions.pop(change.get("queryId"), None)
            elif kind in ("Mutation", "Action"):
                args = (message.get("args") or [{}])[0]
                self.calls.append(Call(
                    request_id=message.get("requestId"),
                    kind=kind,
                    udf_path=str(message.get("udfPath") or ""),
                    args=decode_value(args) if isinstance(args, dict) else {},
                    sent_seq=self.seq,
                    sent_at=time.monotonic(),
                ))
                # Old answered calls are only needed for a few seconds.
                if len(self.calls) > 400:
                    self.calls = self.calls[-200:]

    def on_received(self, payload: Any) -> None:
        message = self._parse(payload)
        if message is None:
            return
        kind = message.get("type")
        if kind == "TransitionChunk":
            message = self._join_chunk(message)
            if message is None:
                return
            kind = message.get("type")
        with self._lock:
            self.seq += 1
            if kind == "Transition":
                for change in message.get("modifications") or []:
                    if not isinstance(change, dict):
                        continue
                    sub = self.subscriptions.get(change.get("queryId"))
                    if sub is None:
                        continue
                    if change.get("type") == "QueryUpdated":
                        sub.value = decode_value(change.get("value"))
                        sub.error = ""
                        sub.loaded = True
                        sub.updated_seq = self.seq
                    elif change.get("type") == "QueryFailed":
                        sub.error = str(change.get("errorMessage") or "query failed")
                        sub.loaded = True
                        sub.updated_seq = self.seq
            elif kind in ("MutationResponse", "ActionResponse"):
                for call in reversed(self.calls):
                    if call.request_id == message.get("requestId") and not call.answered:
                        call.answered = True
                        call.success = bool(message.get("success"))
                        if call.success:
                            call.result = decode_value(message.get("result"))
                        else:
                            call.error = str(message.get("result") or "refused")
                            call.error_data = decode_value(message.get("errorData"))
                        break

    def _join_chunk(self, message: dict) -> dict | None:
        transition_id = str(message.get("transitionId"))
        with self._lock:
            parts = self._chunks.setdefault(transition_id, {})
            parts[int(message.get("partNumber") or 0)] = str(message.get("chunk") or "")
            total = int(message.get("totalParts") or 0)
            if total <= 0 or len(parts) < total:
                return None
            del self._chunks[transition_id]
        return self._parse("".join(parts[i] for i in sorted(parts)))

    # --- reads -------------------------------------------------------------

    def find(self, name: str, **match: Any) -> Subscription | None:
        """The most recently updated loaded subscription to ``name`` whose args
        contain ``match`` (a None in ``match`` is ignored)."""
        wanted = {k: v for k, v in match.items() if v is not None}
        with self._lock:
            found = [
                sub for sub in self.subscriptions.values()
                if sub.loaded and (sub.name == name or sub.udf_path == name)
                and all(sub.args.get(k) == v for k, v in wanted.items())
            ]
        return max(found, key=lambda sub: sub.updated_seq) if found else None

    def value(self, name: str, **match: Any) -> Any:
        sub = self.find(name, **match)
        return None if sub is None else sub.value

    def has(self, name: str, **match: Any) -> bool:
        return self.find(name, **match) is not None

    def subscribed(self) -> list[str]:
        with self._lock:
            return sorted({sub.name for sub in self.subscriptions.values()})

    def calls_after(self, seq: int) -> list[Call]:
        with self._lock:
            return [call for call in self.calls if call.sent_seq > seq]

    def mark(self) -> int:
        with self._lock:
            return self.seq


def started_call(calls: list[Call], expected: tuple[str, ...]) -> Call | None:
    """The call a click started: one of ``expected`` first, else any foreground call."""
    for call in calls:
        if call.name in expected:
            return call
    for call in calls:
        if not call.name.startswith(BACKGROUND_CALLS) and call.name != "problems:updateDraft":
            return call
    return None


def refusal_text(call: Call) -> str:
    """Shipd's message for a refused call, as the CLI prints it."""
    if isinstance(call.error_data, str) and call.error_data.strip():
        return call.error_data.strip()
    first = (call.error or "refused").splitlines()[0]
    for prefix in ("Uncaught ConvexError: ", "Uncaught Error: ", "ConvexError: "):
        first = first.removeprefix(prefix)
    return first.strip() or "refused"


def matches_args(call: Call, required: Mapping[str, Any]) -> bool:
    return all(call.args.get(k) == v for k, v in required.items())
