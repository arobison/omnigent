"""A native usage report's usage and context-label writes.

A report carrying both cumulative usage and context fields (claude-native's statusLine post) writes
the session's usage and its context labels as two independent transactions. With
``native_usage_report_overlap`` on they run at the same time; with it off, the default, one after
the other. These tests pin what the caller sees in both modes: both writes land; a malformed report
is refused before either write; a failing write surfaces its own error. Failures are injected at
the database boundary, so the real store methods run.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

import omnigent.server.feature_flags as feature_flags
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import (
    Feature,
    native_usage_report_overlap_enabled,
    resolve_feature_flags,
)
from omnigent.server.routes._sessions.orchestration import _persist_external_session_usage
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

# Agent ids are stored as 16-byte uuids, so tests use a valid 32-char hex id.
_AGENT_ID = "0123456789abcdef0123456789abcdef"
_CONTEXT_LABEL = "omnigent.last_context_tokens"
_USAGE_TABLE = "omnigent_conversation_metadata"
_LABEL_TABLE = "conversation_labels"


def _report(**data: Any) -> SessionEventInput:
    return SessionEventInput(type="external_session_usage", data=data)


def _statusline(cost: float, tokens: int) -> SessionEventInput:
    return _report(
        context_tokens=tokens,
        input_tokens=12,
        output_tokens=340,
        cumulative_cost_usd=cost,
        model="claude-opus-4-8",
    )


@pytest.fixture(params=[True, False], ids=["overlap-on", "overlap-off"])
def overlap(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Serve the flag on or off, as a deployment with ``OMNIGENT_FEATURES`` would."""
    environ = (
        {"OMNIGENT_FEATURES": Feature.NATIVE_USAGE_REPORT_OVERLAP.value} if request.param else {}
    )
    flags = resolve_feature_flags(environ)
    monkeypatch.setattr(feature_flags, "_serving_feature_flags", lambda: flags)
    return request.param


class _MeetingStore(SqlAlchemyConversationStore):
    """The real store. Each usage and label write waits at a barrier of two.

    Both writes pass the barrier only when both are in flight at once, so ``met`` records whether
    the overlap happened. A write that waits alone times out and runs anyway.
    """

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self._barrier = threading.Barrier(2, timeout=0.5)
        self._lock = threading.Lock()
        self.met: set[str] = set()

    def _meet(self, name: str) -> None:
        try:
            self._barrier.wait()
        except threading.BrokenBarrierError:
            return
        with self._lock:
            self.met.add(name)

    def set_session_usage(self, *args: Any, **kwargs: Any) -> None:
        self._meet("usage")
        return super().set_session_usage(*args, **kwargs)

    def set_labels(self, *args: Any, **kwargs: Any) -> None:
        self._meet("labels")
        return super().set_labels(*args, **kwargs)


@pytest.fixture
def faults() -> Iterator[list[tuple[Any, Any]]]:
    """Each refusing listener a test adds, removed at teardown: an engine can outlive one test."""
    registered: list[tuple[Any, Any]] = []
    yield registered
    for engine, listener in registered:
        sa.event.remove(engine, "before_cursor_execute", listener)


def _fail_at_database(
    store: SqlAlchemyConversationStore,
    table: str,
    verbs: tuple[str, ...],
    message: str,
    faults: list[tuple[Any, Any]],
) -> None:
    """Make the database refuse writes to *table*: the real store runs, the driver raises."""

    def refuse(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        head = statement.lstrip().upper()
        if table in statement and head.startswith(verbs):
            raise RuntimeError(message)

    seen: set[int] = set()
    for engine in (store._engine, store._conv_engine):
        if id(engine) not in seen:
            seen.add(id(engine))
            sa.event.listen(engine, "before_cursor_execute", refuse)
            faults.append((engine, refuse))


@pytest.mark.asyncio
async def test_statusline_report_writes_usage_and_context_labels(
    db_uri: str, overlap: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="both", agent_id=_AGENT_ID)

    await _persist_external_session_usage(conv.id, _statusline(1.25, 41_000), store)

    assert store.get_labels(conv.id, (_CONTEXT_LABEL,))[_CONTEXT_LABEL] == "41000"
    persisted = store.get_conversation(conv.id)
    assert persisted is not None
    assert persisted.session_usage["total_cost_usd"] == pytest.approx(1.25)


@pytest.mark.asyncio
async def test_writes_overlap_only_when_the_flag_is_on(db_uri: str, overlap: bool) -> None:
    store = _MeetingStore(db_uri)
    conv = store.create_conversation(title="overlap", agent_id=_AGENT_ID)

    await _persist_external_session_usage(conv.id, _statusline(1.25, 41_000), store)

    assert store.met == ({"usage", "labels"} if overlap else set())
    assert store.get_labels(conv.id, (_CONTEXT_LABEL,))[_CONTEXT_LABEL] == "41000"


def test_overlap_is_off_by_default() -> None:
    assert not resolve_feature_flags({}).enabled(Feature.NATIVE_USAGE_REPORT_OVERLAP)
    assert native_usage_report_overlap_enabled() is False


@pytest.mark.asyncio
async def test_malformed_report_writes_neither(db_uri: str, overlap: bool) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="malformed", agent_id=_AGENT_ID)

    with pytest.raises(OmnigentError) as raised:
        await _persist_external_session_usage(
            conv.id,
            _report(context_tokens=41_000, cumulative_cost_usd=1.0, cumulative_output_tokens=-3),
            store,
        )

    assert raised.value.code == ErrorCode.INVALID_INPUT
    assert _CONTEXT_LABEL not in store.get_labels(conv.id, (_CONTEXT_LABEL,))
    persisted = store.get_conversation(conv.id)
    assert persisted is not None
    assert not persisted.session_usage


@pytest.mark.asyncio
async def test_failed_usage_write_surfaces_its_error(
    db_uri: str, overlap: bool, faults: list[tuple[Any, Any]]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _fail_at_database(store, _USAGE_TABLE, ("UPDATE",), "usage write failed", faults)
    conv = store.create_conversation(title="usage-fails", agent_id=_AGENT_ID)

    with pytest.raises(RuntimeError, match="usage write failed"):
        await _persist_external_session_usage(conv.id, _statusline(1.25, 41_000), store)

    # Overlapped, the labels had already been written when usage failed. In turn, usage ran
    # first and the labels were never reached: the pre-flag behaviour.
    labels = store.get_labels(conv.id, (_CONTEXT_LABEL,))
    assert (labels.get(_CONTEXT_LABEL) == "41000") is overlap


@pytest.mark.asyncio
async def test_failed_label_write_surfaces_its_error_and_keeps_the_usage(
    db_uri: str, overlap: bool, faults: list[tuple[Any, Any]]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _fail_at_database(store, _LABEL_TABLE, ("INSERT", "UPDATE"), "label write failed", faults)
    conv = store.create_conversation(title="labels-fail", agent_id=_AGENT_ID)

    with pytest.raises(RuntimeError, match="label write failed"):
        await _persist_external_session_usage(conv.id, _statusline(1.25, 41_000), store)

    persisted = store.get_conversation(conv.id)
    assert persisted is not None
    assert persisted.session_usage["total_cost_usd"] == pytest.approx(1.25)


@pytest.mark.asyncio
async def test_when_both_writes_fail_the_usage_error_wins(
    db_uri: str, overlap: bool, faults: list[tuple[Any, Any]]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    _fail_at_database(store, _USAGE_TABLE, ("UPDATE",), "usage write failed", faults)
    _fail_at_database(store, _LABEL_TABLE, ("INSERT", "UPDATE"), "label write failed", faults)
    conv = store.create_conversation(title="both-fail", agent_id=_AGENT_ID)

    with pytest.raises(RuntimeError, match="usage write failed"):
        await _persist_external_session_usage(conv.id, _statusline(1.25, 41_000), store)
