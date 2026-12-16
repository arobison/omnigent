"""Copilot CLI ``permissionRequest`` hook for the copilot-native harness.

Copilot runs this command before it would prompt for a tool, with the request
(``toolName``, ``toolInput``, ``cwd``) as JSON on stdin. The hook shows it as a
web approval card and prints Copilot's answer: ``{"behavior": "allow"}`` or
``{"behavior": "deny", "message": ...}``. Without a web answer (timeout or an
unreachable server) it prints ``{}``, which leaves Copilot's terminal prompt in
charge. Kept import-light because it runs for every gated tool call.
"""

from __future__ import annotations

import json
import os
import secrets
import sys

from omnigent.harnesses.copilot_native.bridge import APPROVAL_HOOK_TIMEOUT_S
from omnigent.native.native_policy_hook import post_hook_elicitation
from omnigent.util.json_types import JsonObject as _JsonObject

_SERVER_URL_ENV = "_OMNIGENT_SERVER_URL"
_SESSION_ID_ENV = "_OMNIGENT_SESSION_ID"
_CONNECT_TIMEOUT_S = 5.0


def _read_payload() -> _JsonObject | None:
    """Parse the hook's stdin JSON object, or ``None`` when it isn't one."""
    try:
        payload = json.loads(sys.stdin.read() or "null")
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def permission_request_body(payload: _JsonObject) -> _JsonObject | None:
    """Translate Copilot's request to the server's permission-request body.

    :param payload: Copilot's ``permissionRequest`` stdin, e.g.
        ``{"toolName": "bash", "toolInput": {"command": "ls"}, "cwd": "/repo"}``.
    :returns: The body for ``/hooks/permission-request``, or ``None`` when the
        request names no tool.
    """
    tool_name = payload.get("toolName")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    tool_input = payload.get("toolInput")
    if tool_input is not None and not isinstance(tool_input, dict):
        tool_input = {"input": tool_input}
    body: _JsonObject = {
        "hook_event_name": "PermissionRequest",
        "tool_name": tool_name,
        "tool_input": tool_input or {},
        "_omnigent_elicitation_id": f"elicit_copilot_{secrets.token_hex(16)}",
    }
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        body["cwd"] = cwd
    return body


def copilot_decision(verdict: _JsonObject | None) -> _JsonObject:
    """Translate the server's verdict to Copilot's ``permissionRequest`` output.

    :param verdict: The server's Claude-shaped answer, e.g.
        ``{"hookSpecificOutput": {"decision": {"behavior": "allow"}}}``.
    :returns: ``{"behavior": ...}`` for a web answer, else ``{}``.
    """
    specific = verdict.get("hookSpecificOutput") if verdict else None
    decision = specific.get("decision") if isinstance(specific, dict) else None
    behavior = decision.get("behavior") if isinstance(decision, dict) else None
    if behavior == "allow":
        return {"behavior": "allow"}
    if behavior == "deny":
        output: _JsonObject = {"behavior": "deny"}
        message = decision.get("message") if isinstance(decision, dict) else None
        if isinstance(message, str) and message:
            output["message"] = message
        return output
    return {}


def main() -> int:
    """Answer one ``permissionRequest`` from the web UI.

    :returns: ``0`` always. Copilot denies on a non-zero exit, so failures
        print ``{}`` and fall back to its terminal prompt instead.
    """
    payload = _read_payload()
    server_url = os.environ.get(_SERVER_URL_ENV, "").strip()
    session_id = os.environ.get(_SESSION_ID_ENV, "").strip()
    body = permission_request_body(payload) if payload is not None else None
    verdict = None
    if body is not None and server_url and session_id:
        verdict = post_hook_elicitation(
            body,
            server_url=server_url,
            session_id=session_id,
            endpoint="permission-request",
            label="copilot",
            read_timeout_s=float(APPROVAL_HOOK_TIMEOUT_S),
            connect_timeout_s=_CONNECT_TIMEOUT_S,
        )
    sys.stdout.write(json.dumps(copilot_decision(verdict)))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover - subprocess entrypoint
    raise SystemExit(main())
