"""Keep private first-entry captures in the write journal's SQLite transaction.

A receipt supplies the immutable revision and the only authoritative publication
outcome. Neither pending nor uncertain writes are usable as confirmed changes.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from typing import TYPE_CHECKING

from models.message import Message
from services.json_storage import decode_storage_json
from services.local_work import check_local_cancelled
from services.project_checkpoint import (
    MAX_SECURITY_DESCRIPTOR_BYTES, CheckpointEntry, checkpoint_additions, require_checkpoint_capture,
)
from services.project_proposal import PreparedProjectOperation, ProjectProposalError
from services.project_target import MAX_TARGET_BYTES

if TYPE_CHECKING:
    from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal


CHECKPOINT_TABLE = "work_checkpoint_entries"
CHECKPOINT_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS work_checkpoint_entries (
    run_id TEXT NOT NULL, path_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES work_project_writes(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, base_version INTEGER NOT NULL CHECK(base_version >= 0),
    content BLOB, security BLOB, modified_ns TEXT, checksum TEXT NOT NULL, reclaimed_at TEXT,
    PRIMARY KEY (run_id, path_key),
    CHECK ((content IS NULL AND security IS NULL AND modified_ns IS NULL) OR
           (typeof(content) = 'blob' AND length(content) <= {MAX_TARGET_BYTES}
            AND typeof(security) = 'blob' AND length(security) BETWEEN 1 AND {MAX_SECURITY_DESCRIPTOR_BYTES}
            AND modified_ns IS NOT NULL))
)
"""
_CAPTURE_COLUMNS = "run_id, path_key, attempt_id, turn_id, base_version, content, security, modified_ns, checksum"
_COLUMNS = _CAPTURE_COLUMNS + ", reclaimed_at"


def initialize_checkpoints(db: sqlite3.Connection, *, upgrade: bool = False) -> None:
    """Create storage after any legacy journal rebuild, within the schema transaction."""
    db.execute(CHECKPOINT_SCHEMA)
    if upgrade:
        db.execute("ALTER TABLE work_checkpoint_entries ADD COLUMN reclaimed_at TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS work_checkpoint_attempt ON work_checkpoint_entries(attempt_id)")
    db.execute(f"SELECT {_COLUMNS} FROM work_checkpoint_entries LIMIT 0")


def _checksum(attempt: ProjectWriteAttempt, turn: str, version: int, entry: CheckpointEntry) -> str:
    """Bind the owner and metadata to the sealed revision and original security digest."""
    binding = [
        "checkpoint-v1", attempt.conversation_id, turn, version, attempt.run_id, attempt.id,
        attempt.segment_id, attempt.response_id, attempt.call_id, attempt.execution_revision,
        entry.base.reference, entry.modified_ns, attempt.security_sha256,
    ]
    return sha256(json.dumps(binding, separators=(",", ":")).encode()).hexdigest()


def _owner(run: dict) -> tuple[str, int]:
    """Require an explicit server-issued turn identity for new captures."""
    turn = Message.validate_turn_id(run["snapshot"]["source_message"]["turn_id"])
    version = run["base_version"]
    if type(version) is not int or version < 0:
        raise ValueError("Invalid checkpoint owner.")
    return turn, version


def release_checksum(run: dict, release: dict) -> str:
    """Bind the branch decision to the same run, source turn and starting revision."""
    fields = [
        "branch-release-v1", run["conversation_id"], run["id"], _owner(run),
        release["state"], release["version"], release["length"], release["prefix"], release["adopted"],
    ]
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


_RELEASE_FIELDS = frozenset({"state", "version", "length", "prefix", "adopted", "checksum"})
_TERMINAL_RELEASE_STATES = frozenset({"completed", "failed", "cancelled", "interrupted", "stopped"})


def validate_checkpoint_release(run: dict) -> None:
    """Reject incomplete or transplanted release records before any cleanup decision."""
    if "checkpoint_release" not in run:
        return
    release = run["checkpoint_release"]
    if (not isinstance(release, dict) or set(release) != _RELEASE_FIELDS
            or type(run.get("file_checkpoint_version")) is not int or run["file_checkpoint_version"] != 1
            or type(run.get("base_version")) is not int
            or run.get("status") not in _TERMINAL_RELEASE_STATES
            or release.get("state") not in ("pending", "released", "deleted")
            or type(release.get("adopted")) is not bool
            or (release["adopted"] and run.get("status") != "completed")
            or type(release.get("version")) is not int or release["version"] <= run["base_version"]
            or type(release.get("length")) is not int or release["length"] < 1
            or not isinstance(release.get("prefix"), str) or len(release["prefix"]) != 64
            or any(character not in "0123456789abcdef" for character in release["prefix"])
            or release.get("checksum") != release_checksum(run, release)):
        raise ValueError("Invalid file checkpoint release.")


def _reclaimed_checksum(row: tuple, reference: str, reclaimed_at: str) -> str:
    """Bind an intentional removal to the original path, receipt, turn and time."""
    fields = ["checkpoint-reclaimed-v1", *row[:5], reference, reclaimed_at]
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _decode(
    journal: ProjectWriteJournal, row: tuple, run: dict | None,
) -> tuple[ProjectWriteAttempt, CheckpointEntry | None]:
    """Verify private bytes against the journal even after the original run has gone."""
    run_id, key, identity, turn, version, data, security, modified, checksum, reclaimed = row
    attempt = journal.get(identity)
    if (attempt.run_id != run_id or attempt.undo_of is not None or type(version) is not int or version < 0
            or Message.validate_turn_id(turn) != turn or (run is not None and (
                type(run.get("file_checkpoint_version")) is not int or run["file_checkpoint_version"] != 1
                or run["id"] != run_id or run["conversation_id"] != attempt.conversation_id
                or _owner(run) != (turn, version)))):
        raise ValueError("Invalid checkpoint binding.")
    base, = (base for base in (attempt.base, attempt.destination) if base and base.path.casefold() == key)
    if reclaimed is not None:
        if (attempt.status != "applied" or any(value is not None for value in (data, security, modified))
                or not isinstance(reclaimed, str) or datetime.fromisoformat(reclaimed).tzinfo is None
                or (run is not None and run.get("checkpoint_release", {}).get("state") not in ("released", "deleted"))
                or checksum != _reclaimed_checksum(row, base.reference, reclaimed)):
            raise ValueError("Invalid checkpoint reclamation.")
        return attempt, None
    timestamp = None if modified is None else int(modified)
    entry = CheckpointEntry(base, data, security, timestamp)
    if ((timestamp is not None and str(timestamp) != modified)
            or (security is not None and sha256(security).hexdigest() != attempt.security_sha256)
            or checksum != _checksum(attempt, turn, version, entry)):
        raise ValueError("Invalid checkpoint evidence.")
    return attempt, entry


def read_checkpoint_entry(journal: ProjectWriteJournal, run: dict, path: str) -> CheckpointEntry | None:
    """Return only the first verified applied state, refusing ambiguous prior publication."""
    entry = _confirmed_entry(journal, run, path)
    if entry is not None and entry.base.path != path:
        raise ProjectProposalError("proposal_scope_changed")
    return entry


def _confirmed_entry(journal: ProjectWriteJournal, run: dict, path: str) -> CheckpointEntry | None:
    """Look up a folded entry key without changing the original spelling."""
    row = journal.connection.execute(
        f"SELECT {_COLUMNS} FROM work_checkpoint_entries WHERE run_id=? AND path_key=?",
        (run["id"], path.casefold()),
    ).fetchone()
    if row is None:
        return None
    try:
        attempt, entry = _decode(journal, row, run)
        if attempt.status != "applied" or entry is None:
            raise ValueError("Unconfirmed checkpoint.")
        return entry
    except (KeyError, ValueError, TypeError, OverflowError):
        raise ProjectProposalError("project_write_journal_unavailable") from None


def reserve_checkpoint(
    journal: ProjectWriteJournal, run: dict, attempt: ProjectWriteAttempt,
    operation: PreparedProjectOperation, entries: tuple[CheckpointEntry, ...],
) -> None:
    """Reserve first states with the pending model receipt before any file is published."""
    db = journal.connection
    if not db.in_transaction or attempt.status != "pending" or attempt.undo_of is not None:
        raise ProjectProposalError("project_write_journal_unavailable")
    require_checkpoint_capture(operation, entries, attempt.security_sha256)
    turn, version = _owner(run)
    recorded = {}
    for path, target in zip(attempt.affected_paths, (attempt.target_key, attempt.destination_key)):
        prior = db.execute(
            "SELECT id FROM work_project_writes WHERE run_id=? AND undo_of IS NULL "
            "AND status IN ('applied', 'needs_recovery') AND (target_key=? OR destination_key=?) "
            "ORDER BY rowid DESC LIMIT 1", (run["id"], target, target),
        ).fetchone()
        if prior is None:
            if read_checkpoint_entry(journal, run, path) is not None:
                raise ProjectProposalError("project_write_journal_unavailable")
            continue
        last = journal.get(prior[0])
        if last.status != "applied":
            raise ProjectProposalError("project_write_journal_unavailable")
        original = _confirmed_entry(journal, run, path)
        if original is None:
            raise ProjectProposalError("project_write_journal_unavailable")
        previous = last.destination if last.destination_key == target else last.base
        # An approved removal can be followed by recreation with different NTFS casing.
        if previous.path != path and not (
            last.target_key == target and last.kind in {"delete", "rename"}
            and previous.path.casefold() == path.casefold()
        ):
            raise ProjectProposalError("proposal_scope_changed")
        recorded[path.casefold()] = replace(original.base, path=path)
    for entry in checkpoint_additions(entries, recorded):
        # NTFS timestamps can exceed SQLite's signed 64-bit nanosecond range.
        modified = None if entry.modified_ns is None else str(entry.modified_ns)
        result = db.execute(
            f"INSERT INTO work_checkpoint_entries ({_CAPTURE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run["id"], entry.base.path.casefold(), attempt.id, turn, version, entry.data,
             entry.security, modified, _checksum(attempt, turn, version, entry)),
        )
        if result.rowcount != 1:
            raise ProjectProposalError("project_write_journal_unavailable")


def _stored_owner(db: sqlite3.Connection, run_id: str) -> dict | None:
    """Distinguish an absent owner from corrupt metadata before checking or releasing originals."""
    owner = db.execute("SELECT conversation_id, status, data FROM work_runs WHERE id=?", (run_id,)).fetchone()
    if owner is None:
        return None
    run = decode_storage_json(owner[2])
    if (not isinstance(run, dict) or run.get("id") != run_id
            or run.get("conversation_id") != owner[0] or run.get("status") != owner[1]):
        raise ValueError("Invalid checkpoint owner.")
    validate_checkpoint_release(run)
    return run


def checkpoint_keys_for_release(journal: ProjectWriteJournal, root: ProjectWriteAttempt) -> set[str]:
    """Verify every original a receipt deletion would cascade, even after owner removal."""
    rows = journal.connection.execute(
        f"SELECT {_COLUMNS} FROM work_checkpoint_entries WHERE attempt_id=?", (root.id,),
    )
    keys = set()
    try:
        for row in rows:
            if not keys:
                run = _stored_owner(journal.connection, root.run_id)
            attempt, _ = _decode(journal, row, run)
            if attempt != root or root.status not in {"applied", "needs_recovery"}:
                raise ValueError("Invalid checkpoint owner.")
            # Surviving siblings still need the marker to distinguish cleanup from data loss.
            keys.add(row[1])
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        raise ProjectProposalError("project_write_journal_unavailable") from None
    return keys


def reclaim_checkpoint_entries(journal: ProjectWriteJournal, run: dict) -> int:
    """Reclaim detached first states only when every dependent publication is settled."""
    db = journal.connection
    if (not db.in_transaction or run.get("checkpoint_release", {}).get("state") not in ("released", "deleted")
            or _stored_owner(db, run["id"]) != run):
        raise ValueError("Unconfirmed checkpoint release.")
    required = set()
    held = set()
    for identity, in db.execute(
        "SELECT id FROM work_project_writes WHERE run_id=? AND undo_of IS NULL", (run["id"],),
    ):
        attempt = journal.get(identity)
        if attempt.conversation_id != run["conversation_id"]:
            raise ValueError("Invalid checkpoint receipt owner.")
        paths = {path.casefold() for path in attempt.affected_paths}
        if attempt.status in {"pending", "needs_recovery", "applied"}:
            required.update(paths)
        if attempt.status in {"pending", "needs_recovery"} or not journal.checkpoint_settled(attempt):
            held.update(paths)
    now = datetime.now(timezone.utc).isoformat()
    updates = []
    for row in db.execute(f"SELECT {_COLUMNS} FROM work_checkpoint_entries WHERE run_id=?", (run["id"],)):
        attempt, entry = _decode(journal, row, run)
        key = row[1]
        if key not in required or attempt.status not in {"pending", "applied", "needs_recovery"}:
            raise ValueError("Unexpected checkpoint entry.")
        required.remove(key)
        if entry is not None and key not in held:
            updates.append((now, _reclaimed_checksum(row, entry.base.reference, now), run["id"], key))
    if required:
        raise ValueError("Missing checkpoint original.")
    if updates:
        result = db.executemany(
            "UPDATE work_checkpoint_entries SET content=NULL, security=NULL, modified_ns=NULL, "
            "reclaimed_at=?, checksum=? WHERE run_id=? AND path_key=? AND reclaimed_at IS NULL", updates,
        )
        if result.rowcount != len(updates):
            raise ValueError("Incomplete checkpoint reclamation.")
    return len(updates)


def check_checkpoint_storage(journal: ProjectWriteJournal, *, deep: bool, legacy: bool = False) -> None:
    """Verify captures without exposing their contents or requiring a surviving conversation."""
    db = journal.connection
    columns = _CAPTURE_COLUMNS + ", NULL" if legacy else _COLUMNS
    query = f"SELECT {columns} FROM work_checkpoint_entries"
    seen = set()
    for row in db.execute(query if deep else query + " LIMIT 0"):
        check_local_cancelled()
        run = _stored_owner(db, row[0])
        attempt, _ = _decode(journal, row, run)
        seen.add((row[0], row[1]))
        if attempt.status not in {"pending", "needs_recovery", "applied"}:
            raise ValueError("Unexpected checkpoint state.")
    if deep:
        for run_id, identity in db.execute(
            "SELECT w.run_id, w.id FROM work_project_writes w JOIN work_runs r ON w.run_id=r.id "
            "WHERE w.undo_of IS NULL AND w.status IN ('pending','applied','needs_recovery') "
            "AND CASE WHEN json_valid(r.data) THEN json_extract(r.data, '$.file_checkpoint_version') END = 1"
        ):
            check_local_cancelled()
            if any((run_id, path.casefold()) not in seen for path in journal.get(identity).affected_paths):
                raise ValueError("Missing checkpoint original.")
