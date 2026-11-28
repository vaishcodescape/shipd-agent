"""Create or revise an author-owned draft through Shipd's first-party CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

from contribute import authoring
from contribute.browser_checks import draft_url
from contribute.state import Contribution, read_json, workspace_lock, write_json

DRAFT_RECEIPT = ".mcp-draft.json"


def publish(c: Contribution, expected_digest: str, existing_draft_id: str | None) -> dict:
    if existing_draft_id:
        draft_url(existing_draft_id)
    bundle = authoring.export(c)
    if expected_digest != bundle["digest"]:
        raise ValueError("The current export digest differs from the version authorized for publishing.")
    binary = shutil.which("shipd")
    if not binary:
        raise ValueError("Install the official Shipd CLI and run shipd login.")
    with workspace_lock(c):
        receipt = c.root / DRAFT_RECEIPT
        try:
            saved = read_json(receipt)
        except FileNotFoundError:
            saved = {}
        saved_id = saved.get("draft_id")
        if saved_id and existing_draft_id and saved_id != existing_draft_id:
            raise ValueError(f"This workspace is already linked to draft {saved_id}.")
        if saved.get("status") == "saved":
            if saved["digest"] == expected_digest:
                return saved
            if not existing_draft_id:
                raise ValueError(f"Pass existing_draft_id={saved_id} to update the linked draft.")
        if saved.get("status") == "pending" and not existing_draft_id:
            raise ValueError(
                "A previous publish may have reached Shipd. Check your drafts and pass the matching "
                "existing_draft_id before retrying."
            )
        action = ["push", existing_draft_id] if existing_draft_id else ["create"]
        argv = [binary, "problems", *action, "--dir", bundle["content_dir"], "--quest", "olympus", "--json"]
        write_json(receipt, {"status": "pending", "digest": expected_digest, "draft_id": existing_draft_id})
        try:
            process = subprocess.run(
                argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90,
                env={**os.environ, "SHIPD_NO_UPDATE_CHECK": "1"},
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Shipd CLI timed out. Check the draft in Shipd before retrying.") from exc
        if process.returncode:
            # Usage/auth errors are safe to correct. Exit 1 can also mean a
            # transport failure after the save reached Shipd.
            error = (process.stderr or process.stdout).strip()[-1000:]
            if process.returncode == 2:
                if saved:
                    write_json(receipt, saved)
                else:
                    receipt.unlink(missing_ok=True)
            raise ValueError(f"Shipd CLI exited {process.returncode}. {error}")
        try:
            output = json.loads(process.stdout)
            draft_id = output["problemId"]
            version_id = output["versionId"]
            if not isinstance(version_id, str) or not version_id:
                raise ValueError("Missing version ID.")
            url = draft_url(draft_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Shipd returned an unreadable draft result. Check your drafts before retrying.") from exc
        if existing_draft_id and draft_id != existing_draft_id:
            raise ValueError("Shipd reported a different draft ID. Inspect the draft before retrying.")
        result = {
            "status": "saved", "digest": expected_digest, "draft_id": draft_id,
            "version_id": version_id, "draft_url": url, "shipd_readiness": "unverified",
        }
        write_json(receipt, result)
        return result
