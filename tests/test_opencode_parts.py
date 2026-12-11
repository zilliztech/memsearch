"""Cross-version conversation reads and recovery from the inline-only reader."""

import contextlib
import dataclasses
import json

import pytest

from tests.opencode_v2_fixtures import Fixture, capture, parser, reader


@pytest.fixture
def fixture(tmp_path):
    value = Fixture(tmp_path / "project")
    yield value
    value.conn.close()


@pytest.fixture
def store(fixture):
    with contextlib.closing(capture.CaptureStore(str(fixture.root))) as value:
        yield value


def legacy_turn(fixture):
    turn = reader.build_turns(fixture.conn, "session")[0]
    messages = [
        {**json.loads(row["data"]), "id": row["id"], "type": row["type"]}
        for row in fixture.conn.execute("SELECT * FROM session_message ORDER BY seq")
        if row["type"] in {"user", "assistant"}
    ]
    return dataclasses.replace(turn, messages=messages)


def test_split_parts_reach_summary_and_readonly_transcript(fixture, store):
    fixture.user(text="Choose a retry interval and batch size.")
    fixture.assistant(text="Use 97 minutes and batches of 14.", tools=["completed"])
    fixture.idle()
    fixture.split_parts()
    before = fixture.path.read_bytes()

    def summarize(turn):
        assert "[Assistant]: Use 97 minutes and batches of 14." in turn.render()
        assert "RAW_TOOL_SECRET" not in turn.render()
        return "- Use 97 minutes and batches of 14."

    assert fixture.batch(store, summarize)[1] == 1
    transcript = parser.parse_session("session", fixture.scope, str(fixture.path), turn_id="msg2", context=0)
    assert "[Assistant]: Use 97 minutes and batches of 14." in transcript
    assert "RAW_TOOL_SECRET" not in transcript
    assert "97 minutes" in fixture.journals()
    assert fixture.path.read_bytes() == before
    assert fixture.batch(store)[1] == 0


@pytest.mark.parametrize(
    "status,expected",
    [("running", "pending"), ("pending", "pending"), ("completed", "complete"), ("error", "complete")],
)
def test_split_tool_states_control_capture(fixture, status, expected):
    fixture.user()
    fixture.assistant(tools=[status])
    fixture.idle()
    fixture.split_parts()
    assert reader.build_turns(fixture.conn, "session")[0].status == expected


def test_mixed_storage_keeps_inline_rows_and_orders_parts_before_inline(fixture):
    fixture.turn()
    fixture.turn(20)
    fixture.split_parts("msg29")
    row = fixture.conn.execute("SELECT data FROM session_message WHERE id='msg29'").fetchone()
    data = json.loads(row[0])
    data["content"] = [{"type": "text", "text": "Later inline continuation."}]
    fixture.conn.execute("UPDATE session_message SET data=? WHERE id='msg29'", (json.dumps(data),))
    fixture.conn.execute(
        "INSERT INTO session_part VALUES(?,?,?,?,?)",
        ("msg29", "session", -1, "text", json.dumps({"type": "text", "text": "First part."})),
    )
    fixture.conn.commit()
    turns = reader.build_turns(fixture.conn, "session")
    assert "synthetic answer" in turns[0].render()
    assert "First part.\nsynthetic answer\nLater inline continuation." in turns[1].render()


def test_split_imported_history_without_idle_is_complete(fixture):
    fixture.user()
    fixture.assistant()
    fixture.split_parts()
    data = json.loads(fixture.conn.execute("SELECT data FROM session_message WHERE id='msg9'").fetchone()[0])
    data["time"] = {"created": 1, "completed": 4}
    fixture.conn.execute("UPDATE session_message SET data=? WHERE id='msg9'", (json.dumps(data),))
    fixture.conn.commit()
    assert reader.build_turns(fixture.conn, "session")[0].status == "complete"


def test_old_pending_without_entry_retries_with_full_content(fixture, store):
    fixture.turn()
    fixture.split_parts()
    source = capture.source_key(str(fixture.path), fixture.scope)
    store.prepare(source, legacy_turn(fixture))

    def summarize(turn):
        assert "synthetic answer" in turn.render()
        return "- Recovered assistant decision."

    assert fixture.batch(store, summarize)[1] == 1
    assert fixture.journals().count("<!-- session:") == 1
    assert store.db.execute("SELECT count(*) FROM v2_pending").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["user", "boundary", "staged"])
def test_old_pending_recovery_preserves_change_and_journal_guards(fixture, store, change):
    fixture.turn()
    fixture.split_parts()
    source = capture.source_key(str(fixture.path), fixture.scope)
    turn = legacy_turn(fixture)
    store.prepare(source, turn)
    if change == "staged":
        store.stage_entry(source, turn, "- Already staged.", str(fixture.path))
    elif change == "boundary":
        fixture.conn.execute("UPDATE session_message SET seq=10 WHERE id='msg9'")
        # The idle boundary, included in end_seq, changed too.
        fixture.conn.execute("UPDATE session_message SET seq=16 WHERE type='idle'")
    else:
        fixture.conn.execute(
            "UPDATE session_message SET data=? WHERE type='user'", (json.dumps({"text": "Changed user request."}),)
        )
    fixture.conn.commit()
    with pytest.raises(RuntimeError, match="Pending turn changed"):
        fixture.batch(store, lambda _: pytest.fail("changed turn must not be summarized"))
    assert fixture.journals() == ""


def test_new_pending_detects_changes_to_split_content(fixture, store):
    fixture.turn()
    fixture.split_parts()
    source = capture.source_key(str(fixture.path), fixture.scope)
    store.prepare(source, reader.build_turns(fixture.conn, "session")[0])
    fixture.conn.execute("UPDATE session_part SET data=?", (json.dumps({"type": "text", "text": "Changed"}),))
    fixture.conn.commit()
    with pytest.raises(RuntimeError, match="Pending turn changed"):
        fixture.batch(store)


def test_parts_query_excludes_foreign_and_pre_move_payload(fixture, store, tmp_path):
    fixture.turn()
    fixture.split_parts()
    fixture.row(20, "location-switched", {})
    fixture.turn(30)
    fixture.split_parts("msg39")
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    fixture.session("foreign", directory=foreign)
    fixture.turn(100, session="foreign")
    fixture.split_parts("msg109", session="foreign")
    fixture.conn.execute("UPDATE session_part SET data='invalid JSON' WHERE message_id IN ('msg9', 'msg109')")
    fixture.conn.commit()
    assert fixture.batch(store)[1] == 1
    assert "turn:msg32" in fixture.journals()


@pytest.mark.parametrize("payload", ["not JSON", "[]", "null"])
def test_invalid_current_part_keeps_capture_pending(fixture, store, payload):
    fixture.turn()
    fixture.split_parts()
    fixture.conn.execute("UPDATE session_part SET data=?", (payload,))
    fixture.conn.commit()
    with pytest.raises(reader.TranscriptError, match="part"):
        fixture.batch(store)
    assert fixture.journals() == ""
