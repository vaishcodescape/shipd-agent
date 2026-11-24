# A stand-in for shipd.ai's challenge editor, for the browser backend's tests.
#
# The page mirrors what the real editor showed on 2026-11-22: labelled inputs,
# Radix-style selects (button role=combobox → role=option), CodeMirror editors
# (.cm-editor > .cm-content with cmView.view), cards whose Run buttons open
# confirmation dialogs (aria-haspopup=dialog on a wrapper), a Build Image
# button that acts at once, the Run Rollouts mix dialog, Submit, the
# dashboard's Start Creating link and an email-code sign-in page.
#
# Data flows the way the real page's does: the page subscribes to Convex
# queries over a WebSocket (a real local socket here, so Chromium reports
# its frames), and its buttons send Mutation/Action messages that this
# server answers and turns into new query values.

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import struct
import threading
import time
from urllib.parse import urlparse

QUEST = "olympus"
CHECK_KEYS = ("verifyTests", "verifySolution", "verifyFlakiness", "descriptionQuality",
              "solutionQuality", "rewardHacking", "verifyFairness")
STEPS = (CHECK_KEYS[:4], CHECK_KEYS[4:6], CHECK_KEYS[6:])
RUN_COST = {"Nova": 8, "Orion": 16, "Vega": 10}
OTP = "123456"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeShipd:
    """Shipd's state for one account, answering the page's Convex messages."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.problems: dict[str, dict] = {}
        self.github_connected = False
        self.refuse: dict[str, str] = {}  # function → refusal message
        self.calls: list[tuple[str, dict]] = []
        # Seconds a quality step stays running before it completes.
        self.check_seconds = 0.0
        # Per-codename verdicts of successive runs (missing: fail).
        self.run_verdicts: dict[str, list[bool]] = {"Orion": [True, False, False, False]}
        self.require_login = False
        self._conns: list[_Conn] = []
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(16)
        self.port = self._server.getsockname()[1]
        # Pages and the socket share this loopback origin: Chromium's
        # local-network checks block any other page from opening a socket to
        # 127.0.0.1, including one fulfilled by Playwright routing.
        self.origin = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        try:
            self._server.close()
        except OSError:
            pass
        for conn in list(self._conns):
            conn.close()

    # --- state ---------------------------------------------------------------

    def new_problem(self, title: str = "Untitled problem draft") -> str:
        problem_id = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(32))
        with self.lock:
            self.problems[problem_id] = {
                "_id": problem_id, "title": title, "status": "draft", "_creationTime": time.time() * 1000,
                "latestVersion": {"_id": "v" + problem_id[:8], "version": 1, "isLocked": False},
                "stages": {}, "scopeGate": {"inFlight": False}, "dynamic": {},
                "trial": {"state": "not_run", "tokenCost": 30}, "image": {"hasImage": False}, "build": None,
                "runs": [], "verification": None,
            }
        return problem_id

    def _readiness(self, p: dict) -> dict:
        stages = list(p["stages"].values())
        pre = "passed" if stages and all(s["status"] == "passed" for s in stages) else "pending"
        gate = "passed" if p["scopeGate"].get("latestVerdict") == "pass" else "pending"
        dyn = p["dynamic"]
        quality = "passed" if all(dyn.get(k, {}).get("status") == "completed" for k in CHECK_KEYS) else "pending"
        criteria = [
            {"id": "prechecks", "label": "Prechecks", "status": pre},
            {"id": "scopeGate", "label": "Scope Gate", "status": gate},
            {"id": "dynamicChecks", "label": "Quality checks", "status": quality},
        ]
        can = all(c["status"] == "passed" for c in criteria) and p["trial"]["state"] == "passed"
        return {"canSubmit": can, "criteria": criteria}

    def query(self, fn: str, args: dict):
        with self.lock:
            if fn == "problems:listByUser":
                return [{k: p[k] for k in ("_id", "title", "status", "_creationTime")} for p in self.problems.values()]
            p = self.problems.get(args.get("problemId") or args.get("itemId") or "")
            if p is None and args.get("versionId"):
                p = next((q for q in self.problems.values() if q["latestVersion"]["_id"] == args["versionId"]), None)
            if p is None:
                return None
            return {
                "problems:getWithLatestVersion": lambda: {k: v for k, v in p.items() if k in (
                    "_id", "title", "status", "_creationTime", "latestVersion")},
                "stages:getValidationResults": lambda: p["stages"],
                "scopeGate:getScopeGate": lambda: {**p["scopeGate"], "githubConnected": self.github_connected},
                "runDynamicChecks:getDynamicChecks": lambda: p["dynamic"],
                "fpReview:getFpCheckForVersion": lambda: p["trial"],
                "submissionReadiness:getSubmissionReadiness": lambda: self._readiness(p),
                "dockerImage:getImageStatus": lambda: p["image"],
                "dockerImage:getLatestBuildJobForVersion": lambda: p["build"],
                "runAgentRuns:getAgentRuns": lambda: p["runs"],
                "deliveryVerify:getSubmitVerification": lambda: p["verification"],
            }.get(fn, lambda: None)()

    def call(self, fn: str, args: dict) -> tuple[bool, object]:
        with self.lock:
            self.calls.append((fn, args))
            if fn in self.refuse:
                return False, f"Uncaught ConvexError: {self.refuse[fn]}"
            p = self.problems.get(args.get("problemId", ""))
            if p is None and args.get("versionId"):
                p = next((q for q in self.problems.values() if q["latestVersion"]["_id"] == args["versionId"]), None)
            if p is None:
                return False, "Uncaught Error: no such challenge"
            if fn == "problems:updateDraft":
                for key, value in args.items():
                    if key == "problemId":
                        continue
                    if key == "title":
                        p["title"] = value
                    else:
                        p["latestVersion"][key] = value
                return True, {"problemId": p["_id"], "versionId": p["latestVersion"]["_id"]}
            if fn == "contributorTokens:runAllChecksWithToken":
                p["stages"] = {key: {"id": key, "name": name, "status": "passed"} for key, name in (
                    ("github", "GitHub Repository"), ("plagiarism", "Plagiarism Review"))}
                return True, p["stages"]
            if fn == "scopeGate:triggerScopeGate":
                if not self.github_connected:
                    return False, "Uncaught ConvexError: Connect GitHub first."
                p["scopeGate"] = {"latestVerdict": "pass", "fresh": True, "inFlight": False}
                return True, {"jobId": "scope1"}
            if fn == "dockerImage:buildVersionImage":
                p["build"] = {"status": "completed", "completedAt": 0}
                p["image"] = {"hasImage": True, "stale": False, "harborStatus": "verified"}
                return True, {"jobId": "build1"}
            if fn == "runDynamicChecks:triggerAllDynamicChecks":
                keys = list(args.get("checkKeys") or [])
                status = "running" if self.check_seconds else "completed"
                for key in keys:
                    p["dynamic"][key] = {"status": status, "output": {"verdict": "pass"}}
                if self.check_seconds:
                    threading.Timer(self.check_seconds, self._finish_checks, (p, keys)).start()
                return True, {"waiting": [], "running": []}
            if fn == "runAgentRuns:triggerRuns":
                for row in args.get("mix") or []:
                    for _ in range(int(row["count"])):
                        verdicts = self.run_verdicts.get(row["solver"]) or []
                        passed = verdicts.pop(0) if verdicts else False
                        p["runs"].append({"id": f"run{len(p['runs'])}", "taskAgentCodename": row["solver"],
                                          "status": "completed", "verdict": "pass" if passed else "fail",
                                          "sequenceLength": 300_000})
                return True, {"started": sum(int(r["count"]) for r in args.get("mix") or [])}
            if fn == "fpReview:requestFpCheck":
                p["trial"] = {"state": "passed", "tokenCost": 30}
                return True, {}
            if fn == "problems:submitDraft":
                p["status"] = "pending_review"
                p["verification"] = {"status": "submitted"}
                return True, {"problemId": p["_id"]}
            return False, f"Uncaught Error: unknown function {fn}"

    def _finish_checks(self, p: dict, keys: list[str]) -> None:
        with self.lock:
            for key in keys:
                p["dynamic"][key] = {"status": "completed", "output": {"verdict": "pass"}}
        self.broadcast()

    def broadcast(self) -> None:
        for conn in list(self._conns):
            conn.push_updates()

    def connect_github(self) -> None:
        with self.lock:
            self.github_connected = True
        self.broadcast()

    # --- WebSocket server --------------------------------------------------------

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self._server.accept()
            except OSError:
                return
            conn = _Conn(sock, self)
            self._conns.append(conn)
            threading.Thread(target=conn.serve, daemon=True).start()

    # --- pages -----------------------------------------------------------------------

    def page(self, url: str, cookie: str) -> tuple[int, str]:
        """(status, html) for a GET of ``url`` on the fake site."""
        path = urlparse(url).path.rstrip("/")
        base = f"/quests/{QUEST}"
        if path == f"{base}/sign-in":
            return 200, SIGN_IN_HTML
        if self.require_login and "fake_session=1" not in (cookie or ""):
            target = f"{base}/sign-in?redirect={path or '/'}"
            return 200, f"<script>location.replace({json.dumps(target)})</script>"
        if path == f"{base}/challenges/new":
            return 200, f"<script>location.replace('{base}/challenges/{self.new_problem()}')</script>"
        if path.startswith(f"{base}/challenges/"):
            return 200, EDITOR_HTML.replace("__PORT__", str(self.port))
        if path == base:
            return 200, DASHBOARD_HTML.replace("__PORT__", str(self.port))
        return 404, "not found"


class _Conn:
    def __init__(self, sock: socket.socket, site: FakeShipd) -> None:
        self.sock = sock
        self.site = site
        self.queries: dict[int, tuple[str, dict]] = {}
        self.send_lock = threading.Lock()
        self.open = True

    def close(self) -> None:
        self.open = False
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def serve(self) -> None:
        try:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = self.sock.recv(4096)
                if not chunk:
                    return
                request += chunk
            lines = request.decode(errors="replace").split("\r\n")
            headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:]) if k}
            if headers.get("upgrade", "").lower() != "websocket":
                # A page request: served from this origin, like the socket.
                status, body = self.site.page(lines[0].split(" ")[1], headers.get("cookie", ""))
                data = body.encode("utf-8")
                self.sock.sendall(
                    (f"HTTP/1.1 {status} {'OK' if status == 200 else 'Not Found'}\r\n"
                     f"Content-Type: text/html; charset=utf-8\r\nContent-Length: {len(data)}\r\n"
                     "Connection: close\r\n\r\n").encode() + data
                )
                return
            key = headers["sec-websocket-key"]
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            self.sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                               f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            while self.open:
                b1, b2 = self._recv(2)
                opcode, length = b1 & 0x0F, b2 & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._recv(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._recv(8))[0]
                mask = self._recv(4) if b2 & 0x80 else b"\0\0\0\0"
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._recv(length)))
                if opcode == 8:
                    return
                if opcode == 1:
                    self.handle(json.loads(payload.decode()))
        except (ConnectionError, OSError, KeyError, IndexError):
            return
        finally:
            self.open = False
            if self in self.site._conns:
                self.site._conns.remove(self)

    def send(self, message: dict) -> None:
        data = json.dumps(message).encode()
        header = bytes([0x81])
        if len(data) < 126:
            header += bytes([len(data)])
        elif len(data) < 65536:
            header += bytes([126]) + struct.pack(">H", len(data))
        else:
            header += bytes([127]) + struct.pack(">Q", len(data))
        with self.send_lock:
            try:
                self.sock.sendall(header + data)
            except OSError:
                self.open = False

    def push_updates(self, ids: list[int] | None = None) -> None:
        ids = list(self.queries) if ids is None else ids
        if not ids:
            return
        self.send({"type": "Transition", "modifications": [
            {"type": "QueryUpdated", "queryId": qid, "value": self.site.query(*self.queries[qid]), "logLines": []}
            for qid in ids if qid in self.queries
        ]})

    def handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "ModifyQuerySet":
            added = []
            for change in message.get("modifications", []):
                if change["type"] == "Add":
                    self.queries[change["queryId"]] = (change["udfPath"], (change.get("args") or [{}])[0])
                    added.append(change["queryId"])
                elif change["type"] == "Remove":
                    self.queries.pop(change["queryId"], None)
            self.push_updates(added)
        elif kind in ("Mutation", "Action"):
            ok, result = self.site.call(message["udfPath"], (message.get("args") or [{}])[0])
            self.send({"type": f"{kind}Response", "requestId": message["requestId"], "success": ok,
                       "result": result, "logLines": []})
            self.site.broadcast()


_COMMON_JS = r"""
const PORT = __PORT__;
const ws = new WebSocket(`ws://127.0.0.1:${PORT}/convex/api/sync`);
let qid = 0, rid = 0;
const queries = {};
const values = {};
const send = (m) => ws.send(JSON.stringify(m));
function subscribe(list) {
  const mods = list.map(([path, args]) => { const id = ++qid; queries[id] = path; return {type: 'Add', queryId: id, udfPath: path, args: [args]}; });
  send({type: 'ModifyQuerySet', baseVersion: qid - list.length, newVersion: qid, modifications: mods});
}
function call(kind, path, args) { send({type: kind, requestId: ++rid, udfPath: path, args: [args]}); }
ws.onopen = () => { send({type: 'Connect', sessionId: 'fake', connectionCount: 0}); start(); };
ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.type === 'Transition') {
    for (const mod of m.modifications) if (mod.type === 'QueryUpdated') values[queries[mod.queryId]] = mod.value;
    updated();
  } else if (!m.success) {
    const toast = document.createElement('div'); toast.setAttribute('role', 'alert'); toast.textContent = m.result;
    document.body.append(toast);
  }
};
"""

DASHBOARD_HTML = """<!doctype html><html><head><title>Project Olympus — Dashboard</title></head><body>
<h1>Welcome back</h1><a href="/quests/olympus/challenges/new">Start Creating</a><div id="list"></div>
<script>
""" + _COMMON_JS + r"""
function start() { subscribe([['problems:listByUser', {}]]); }
function updated() {
  const list = document.getElementById('list');
  list.innerHTML = '';
  for (const p of values['problems:listByUser'] || []) {
    const a = document.createElement('a'); a.href = '/quests/olympus/challenges/' + p._id; a.textContent = p.title + ' Draft';
    list.append(a);
  }
}
</script></body></html>"""

SIGN_IN_HTML = r"""<!doctype html><html><head><title>Sign in</title></head><body>
<div id="step1"><input id="email" type="email"><button id="continue">Continue</button></div>
<div id="step2" style="display:none"><input autocomplete="one-time-code" aria-label="Enter verification code"><button id="verify">Verify</button></div>
<script>
document.getElementById('continue').onclick = () => {
  document.getElementById('step1').style.display = 'none'; document.getElementById('step2').style.display = 'block';
};
document.getElementById('verify').onclick = () => {
  if (document.querySelector('[autocomplete=one-time-code]').value !== '123456') return;
  document.cookie = 'fake_session=1; path=/';
  const target = new URLSearchParams(location.search).get('redirect') || '/';
  location.href = '/quests/olympus' + (target === '/' ? '' : target);
};
</script></body></html>"""

EDITOR_HTML = """<!doctype html><html><head><title>Challenge — Olympus</title></head><body>
<header><span aria-haspopup="dialog"><button id="submit">Submit</button></span></header>
<main id="form"></main><aside id="panel"></aside>
<script>
""" + _COMMON_JS + r"""
const PID = location.pathname.split('/').pop();
let formBuilt = false, versionSubscribed = false;
const timers = {};
function save(field, value, delay) {
  clearTimeout(timers[field]);
  timers[field] = setTimeout(() => call('Mutation', 'problems:updateDraft', {problemId: PID, [field]: value}), delay || 0);
}
function start() { subscribe([['problems:getWithLatestVersion', {problemId: PID}]]); }
function field(label, control) {
  const wrap = document.createElement('div');
  const l = document.createElement('label'); l.innerHTML = label + ' <span>*</span> <button type="button">Learn more</button>';
  wrap.append(l, control); document.getElementById('form').append(wrap); return control;
}
function input(label, key, value, saveOn) {
  const el = document.createElement('input'); el.value = value || '';
  if (saveOn === 'input') el.addEventListener('input', () => save(key, el.value, 300));
  else {
    el.addEventListener('change', () => save(key, el.value));
    el.addEventListener('keydown', (e) => { if (e.key === 'Enter') save(key, el.value); });
  }
  return field(label, el);
}
function selectBox(label, key, value, options) {
  const btn = document.createElement('button'); btn.setAttribute('role', 'combobox');
  btn.textContent = value || 'Select ' + label.toLowerCase();
  btn.onclick = () => {
    const box = document.createElement('div'); box.setAttribute('role', 'listbox');
    for (const o of options) {
      const it = document.createElement('div'); it.setAttribute('role', 'option'); it.textContent = o;
      it.onclick = () => { btn.textContent = o; box.remove(); save(key, o); };
      box.append(it);
    }
    document.body.append(box);
  };
  return field(label, btn);
}
function editor(label, key, value) {
  const ed = document.createElement('div'); ed.className = 'cm-editor';
  const content = document.createElement('div'); content.className = 'cm-content'; content.contentEditable = 'true';
  ed.append(content);
  let doc = value || '';
  content.textContent = doc;
  const view = {
    get state() { return {doc: {get length() { return doc.length; }, toString() { return doc; }}}; },
    dispatch(tr) { const c = tr.changes; doc = doc.slice(0, c.from) + c.insert + doc.slice(c.to); content.textContent = doc; save(key, doc, 200); },
  };
  content.cmView = {view};
  return field(label, ed);
}
function buildForm(p) {
  const v = p.latestVersion;
  input('GitHub Repository URL', 'githubRepoUrl', v.githubRepoUrl);
  input('GitHub Issue URL', 'githubIssueUrl', v.githubIssueUrl);
  input('Commit Hash', 'githubCommitHash', v.githubCommitHash);
  input('Title', 'title', p.title, 'input');
  const ta = document.createElement('textarea'); ta.value = v.description || '';
  ta.addEventListener('input', () => save('description', ta.value, 300));
  field('Task Prompt', ta);
  selectBox('Language', 'language', v.language, ['Python', 'TypeScript', 'JavaScript', 'Go', 'Rust', 'C++', 'Java']);
  selectBox('Category', 'category', v.category, ['Feature Request', 'Bugfix', 'Refactor']);
  editor('Dockerfile', 'dockerfile', v.dockerfile);
  editor('Test Patch', 'testPatch', v.testPatch);
  editor('Solution Patch', 'solutionPatch', v.solutionPatch);
}
function dialog(text, confirmLabel, onConfirm, extra) {
  const d = document.createElement('div'); d.setAttribute('role', 'dialog');
  d.innerHTML = '<p>' + text + '</p>';
  if (extra) extra(d);
  const cancel = document.createElement('button'); cancel.textContent = 'Cancel'; cancel.onclick = () => d.remove();
  const ok = document.createElement('button'); ok.textContent = confirmLabel; ok.onclick = () => { d.remove(); onConfirm(d); };
  d.append(cancel, ok); document.body.append(d);
}
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') document.querySelectorAll('[role=dialog]').forEach((d) => d.remove()); });
function trigger(label, enabled, onClick, popup) {
  const b = document.createElement('button'); b.textContent = label; b.disabled = !enabled; b.onclick = onClick;
  if (popup === false) return b;
  const span = document.createElement('span'); span.setAttribute('aria-haspopup', 'dialog'); span.append(b); return span;
}
function card(heading, ...children) {
  const c = document.createElement('div'); c.className = 'card';
  const h = document.createElement('h3'); h.textContent = heading; c.append(h, ...children);
  document.getElementById('panel').append(c);
}
function updated() {
  const p = values['problems:getWithLatestVersion'];
  if (!p) return;
  if (!formBuilt) { formBuilt = true; buildForm(p); }
  const vid = p.latestVersion._id;
  if (!versionSubscribed) {
    versionSubscribed = true;
    subscribe([
      ['stages:getValidationResults', {itemId: PID, versionId: vid}], ['scopeGate:getScopeGate', {versionId: vid}],
      ['runDynamicChecks:getDynamicChecks', {versionId: vid}], ['fpReview:getFpCheckForVersion', {versionId: vid}],
      ['submissionReadiness:getSubmissionReadiness', {problemId: PID}], ['dockerImage:getImageStatus', {versionId: vid}],
      ['dockerImage:getLatestBuildJobForVersion', {versionId: vid}], ['runAgentRuns:getAgentRuns', {versionId: vid}],
      ['deliveryVerify:getSubmitVerification', {problemId: PID}],
    ]);
    return;
  }
  const v = p.latestVersion;
  const filled = ['dockerfile', 'testPatch', 'solutionPatch', 'description', 'language', 'category', 'githubRepoUrl', 'githubCommitHash']
    .every((k) => v[k]) && p.title && p.title !== 'Untitled problem draft';
  const stages = Object.values(values['stages:getValidationResults'] || {});
  const pre = stages.length > 0 && stages.every((s) => s.status === 'passed');
  const gate = values['scopeGate:getScopeGate'] || {};
  const image = values['dockerImage:getImageStatus'] || {};
  const dyn = values['runDynamicChecks:getDynamicChecks'] || {};
  const stepDone = (i) => [['verifyTests', 'verifySolution', 'verifyFlakiness', 'descriptionQuality'], ['solutionQuality', 'rewardHacking'], ['verifyFairness']][i]
    .every((k) => (dyn[k] || {}).status === 'completed');
  const panel = document.getElementById('panel'); panel.innerHTML = '';
  const rows = ['GitHub Repository 0/1', 'Plagiarism Review 0/1'].map((t) => { const b = document.createElement('button'); b.textContent = t; return b; });
  card(pre ? 'Checks passed' : 'Checks not yet run',
       trigger('Run Checks 0.50', filled, () => dialog('Run the prechecks for 0.5 tokens?', 'Run Checks',
         () => call('Action', 'contributorTokens:runAllChecksWithToken', {problemId: PID, versionId: vid}))), ...rows);
  card('Scope Gate', gate.githubConnected
    ? trigger('Run Scope Gate 4', pre, () => dialog('Run the Scope Gate for 4 tokens?', 'Run Scope Gate',
        () => call('Action', 'scopeGate:triggerScopeGate', {versionId: vid})))
    : trigger('Connect GitHub', pre, () => {}, false));
  card('Image', trigger('Build Image 0.5', pre, () => call('Action', 'dockerImage:buildVersionImage', {versionId: vid}), false));
  const keys = [['verifyTests', 'verifySolution', 'verifyFlakiness', 'descriptionQuality'], ['solutionQuality', 'rewardHacking'], ['verifyFairness']];
  const costs = ['5.5', '14', '12'];
  card('Quality Checks', ...keys.map((k, i) => trigger('Run Checks ' + costs[i], !!image.hasImage && (i === 0 || stepDone(i - 1)),
    () => dialog('Run step ' + (i + 1) + '?', 'Run Checks', () => call('Action', 'runDynamicChecks:triggerAllDynamicChecks', {versionId: vid, checkKeys: k})))));
  card('Rollouts', trigger('Run Rollouts', stepDone(2), () => dialog('Choose the runs', 'Start runs', (d) => {
      const mix = ['Nova', 'Orion', 'Vega'].map((s) => ({solver: s, count: Number(d.querySelector('[data-solver=' + s + ']').value), evaluator: 'Orion'})).filter((r) => r.count > 0);
      call('Action', 'runAgentRuns:triggerRuns', {versionId: vid, mix});
    }, (d) => {
      const total = document.createElement('p');
      const update = () => { total.textContent = 'Total: ' + ['Nova', 'Orion', 'Vega'].reduce((s, n) => s + Number(d.querySelector('[data-solver=' + n + ']').value) * ({Nova: 8, Orion: 16, Vega: 10})[n], 0) + ' tokens'; };
      for (const s of ['Nova', 'Orion', 'Vega']) {
        const row = document.createElement('div'); const name = document.createElement('span'); name.textContent = s;
        const n = document.createElement('input'); n.type = 'number'; n.value = '4'; n.dataset.solver = s; n.addEventListener('input', update);
        row.append(name, n); d.append(row);
      }
      d.append(total); update();
    })));
  card('Trial QA', trigger('Run Trial QA 30', (values['runAgentRuns:getAgentRuns'] || []).length > 0,
    () => dialog('Run Trial QA?', 'Run Trial QA', () => call('Action', 'fpReview:requestFpCheck', {versionId: vid}))));
  const readiness = values['submissionReadiness:getSubmissionReadiness'] || {};
  const submit = document.getElementById('submit');
  submit.disabled = !readiness.canSubmit;
  submit.onclick = () => dialog('Submit for review?', 'Submit', () => call('Mutation', 'problems:submitDraft', {problemId: PID}),
    (d) => { for (const q of ['Olympus', 'Mars']) { const l = document.createElement('label'); l.textContent = q; d.append(l); } });
}
</script></body></html>"""
