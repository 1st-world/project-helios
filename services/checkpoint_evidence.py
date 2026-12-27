"""Verify execution lineage and historical write approvals without modifying work state."""

import sqlite3

from services.json_storage import decode_storage_json
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal
from services.work_run_store import WorkRunStore


def committed_segments(db: sqlite3.Connection, run: dict) -> set[str]:
    """Identify committed segments in order, excluding abandoned or pending handoffs."""
    committed = set()
    previous = None
    current = None
    for index, (identity, position, raw) in enumerate(db.execute(
        "SELECT id, position, data FROM work_execution_segments WHERE run_id=? ORDER BY position",
        (run["id"],),
    )):
        segment = decode_storage_json(raw)
        state = segment.get("state", "committed")
        if (not identity or identity != segment["id"] or index != position
                or type(segment["position"]) is not int or position != segment["position"]
                or segment.get("source_segment_id") != previous
                or state not in {"committed", "pending", "aborted"}
                or (index == 0 and (segment["kind"] != "initial" or state != "committed"))
                or (index and segment["kind"] not in {"handoff", "refresh"})
                or current is not None):
            raise ValueError("Inconsistent segment lineage.")
        if state == "committed":
            committed.add(identity)
            previous = identity
        elif state == "pending":
            current = identity
    if not committed or (current or previous) != run.get("execution_segment_id"):
        raise ValueError("Unknown execution segment.")
    return committed


def verify_receipt_owner(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, run: dict, committed: set[str],
) -> None:
    """Follow local inverses to the approved model write in its original execution segment."""
    if attempt.conversation_id != run["conversation_id"] or attempt.segment_id not in committed:
        raise ValueError("Unverified write owner.")
    source = attempt
    while source.undo_of:
        source = journal.get(source.undo_of)
    model = journal.connection.execute(
        "SELECT 1 FROM model_steps WHERE run_id=? AND segment_id=? AND response_id=?",
        (source.run_id, source.segment_id, source.response_id),
    ).fetchone()
    if not model or WorkRunStore.read_write_attempt(
        journal, run, source.segment_id, source.response_id, source.call_id,
    ) != source:
        raise ValueError("Unverified write owner.")
