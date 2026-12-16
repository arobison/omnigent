"""Unit tests for the copilot-native ``permissionRequest`` hook."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from omnigent.harnesses.copilot_native import hook


def test_permission_request_body_maps_copilot_fields() -> None:
    body = hook.permission_request_body(
        {"toolName": "bash", "toolInput": {"command": "ls"}, "cwd": "/repo", "sessionId": "s"}
    )
    assert body is not None
    elicitation_id = body.pop("_omnigent_elicitation_id")
    assert isinstance(elicitation_id, str)
    assert elicitation_id.startswith("elicit_copilot_") and len(elicitation_id) == 47
    assert body == {
        "hook_event_name": "PermissionRequest",
        "tool_name": "bash",
        "tool_input": {"command": "ls"},
        "cwd": "/repo",
    }
    wrapped = hook.permission_request_body({"toolName": "url", "toolInput": "https://example.com"})
    assert wrapped is not None and wrapped["tool_input"] == {"input": "https://example.com"}
    assert hook.permission_request_body({"toolInput": {}}) is None


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ({"hookSpecificOutput": {"decision": {"behavior": "allow"}}}, {"behavior": "allow"}),
        (
            {"hookSpecificOutput": {"decision": {"behavior": "deny", "message": "Not now"}}},
            {"behavior": "deny", "message": "Not now"},
        ),
        ({"hookSpecificOutput": {"decision": {"behavior": "deny"}}}, {"behavior": "deny"}),
        (None, {}),
        ({"unexpected": True}, {}),
    ],
)
def test_copilot_decision(verdict: dict | None, expected: dict) -> None:
    assert hook.copilot_decision(verdict) == expected


def _run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], payload: dict
) -> dict:
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hook.main() == 0
    return json.loads(capsys.readouterr().out)


def test_main_returns_the_web_verdict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_post(body: dict, **kwargs: Any) -> dict:
        calls.append({"body": body, **kwargs})
        return {"hookSpecificOutput": {"decision": {"behavior": "allow"}}}

    monkeypatch.setattr(hook, "post_hook_elicitation", fake_post)
    monkeypatch.setenv(hook._SERVER_URL_ENV, "https://example.test")
    monkeypatch.setenv(hook._SESSION_ID_ENV, "conv_test")
    assert _run(monkeypatch, capsys, {"toolName": "bash", "toolInput": {"command": "ls"}}) == {
        "behavior": "allow"
    }
    assert calls[0]["endpoint"] == "permission-request"
    assert calls[0]["session_id"] == "conv_test"
    assert calls[0]["body"]["tool_name"] == "bash"


def test_main_falls_back_to_the_terminal_without_a_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_post(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an ungoverned hook must not post")

    monkeypatch.setattr(hook, "post_hook_elicitation", fail_post)
    monkeypatch.delenv(hook._SERVER_URL_ENV, raising=False)
    monkeypatch.delenv(hook._SESSION_ID_ENV, raising=False)
    assert _run(monkeypatch, capsys, {"toolName": "bash"}) == {}
