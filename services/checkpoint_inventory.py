"""Inventory legacy work and file checkpoint ownership without authorizing any changes.

Run with python -m services.checkpoint_inventory. Output contains aggregate counts only.
No Workspace paths are opened and journal custody is not proof of physical file presence.
"""

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from config import PROJECT_ROOT
from services.checkpoint_evidence import committed_segments, verify_receipt_owner
from services.project_proposal import ProjectProposalError
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal
from services.storage_diagnostics import StorageScan, require_work_tables
from services.storage_references import CONVERSATIONS, WORK_RUNS, StorageReferences, source_reference
from services.work_run_store import (
    ACTIVE_STATES, DORMANT_STATES, OLDER_WORK_RUN_SCHEMAS, WORK_RUN_SCHEMA_VERSION, WorkContextUnavailableError,
    WorkRunStore, work_metadata_query,
)


def _branch(run: dict, references: StorageReferences) -> str:
    """Require both an exact source and its adjacent adopted reply for current ownership."""
    owner = run["conversation_id"]
    transcript = references.conversations.get(owner)
    if transcript is None:
        files = references.conversation_files
        return "owner_missing" if files is not None and f"{owner}.json" not in files else "owner_unreadable"
    positions = transcript.answer_positions.get(run["id"], [])
    try:
        branch = source_reference(run, run.get("snapshot", {}))
    except ValueError:
        if len(positions) == 1 and run["status"] == "completed" and "source_message" not in run.get("snapshot", {}):
            return "answer_only"
        return "unknown_source"
    if branch.version > transcript.version:
        return "ambiguous"
    if not positions:
        return "source_only" if branch.source in transcript.users else "source_detached"
    if positions != [branch.source.index + 1] or run["status"] != "completed":
        return "ambiguous"
    if branch.source in transcript.users:
        return "adopted"
    # A failed regeneration can add a turn ID while leaving the original answer intact.
    if branch.source.turn_id is None and any(
        replace(user, turn_id=None) == branch.source
        for user in transcript.users if user.index == branch.source.index
    ):
        return "adopted"
    return "ambiguous"


def inventory(db: sqlite3.Connection, references: StorageReferences) -> dict:
    """Classify a read snapshot, never migrating older layouts or expiring dormant runs."""
    versions = db.execute("SELECT value FROM work_metadata WHERE key='schema_version' LIMIT 2").fetchall()
    if len(versions) != 1:
        raise ValueError("Missing or ambiguous work schema.")
    version = versions[0][0]
    if version not in OLDER_WORK_RUN_SCHEMAS | {WORK_RUN_SCHEMA_VERSION}:
        raise ValueError("Unknown work database format.")
    tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    require_work_tables(version, tables)
    counts = {key: Counter() for key in ("runs", "receipt_owners", "outcomes", "originals")}
    report = {"schema": version, "conversations": len(references.conversations), **counts}
    current_journal = version in {"0.12", "0.13", "0.14", WORK_RUN_SCHEMA_VERSION}
    if not current_journal and "work_project_writes" in tables:
        count, = db.execute("SELECT count(*) FROM work_project_writes").fetchone()
        counts["receipt_owners"]["legacy_unverified"] = count
    reply_counts = Counter(
        run_id for transcript in references.conversations.values()
        for run_id, positions in transcript.answer_positions.items() for _ in positions
    )
    receipts = defaultdict(list)
    if current_journal:
        for run_id, receipt in db.execute("SELECT run_id, id FROM work_project_writes"):
            receipts[run_id].append(receipt)
    protected = set()
    journal = ProjectWriteJournal(db, protected.__contains__)
    errors = (KeyError, TypeError, ValueError, AttributeError, RecursionError,
              ProjectProposalError, WorkContextUnavailableError)

    def audit_receipts(ids: list[str], run: dict | None, committed: set[str], branch: str) -> None:
        """Count every receipt once, even when its model run has disappeared."""
        for receipt in ids:
            try:
                attempt = journal.get(receipt)
            except errors:
                counts["receipt_owners"]["invalid_receipt"] += 1
                continue
            try:
                if run is not None:
                    verify_receipt_owner(journal, attempt, run, committed)
                link = branch
            except errors:
                link = "binding_mismatch"
            counts["receipt_owners"][link] += 1
            _count_effect(journal, attempt, counts)

    for identity, owner, status, raw, checkpoint, _ in db.execute(work_metadata_query(tables)):
        try:
            run = WorkRunStore.decode_run(identity, owner, status, raw, has_checkpoint=bool(checkpoint))
            branch = _branch(run, references)
            transcript = references.conversations.get(owner)
            own_answers = transcript.answer_positions.get(identity, []) if transcript else []
            if reply_counts[identity] != len(own_answers) or len(own_answers) > 1:
                branch = "ambiguous"
            committed = committed_segments(db, run) if "work_execution_segments" in tables else set()
            if status in ACTIVE_STATES or status in DORMANT_STATES:
                protected.add(identity)
        except errors:
            branch, run, committed = "unverified_run", None, set()
            protected.add(identity)
        counts["runs"][branch] += 1
        audit_receipts(receipts.pop(identity, []), run, committed, branch)
    for ids in receipts.values():
        audit_receipts(ids, None, set(), "run_missing")
    return report


def _count_effect(journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, counts: dict) -> None:
    """Keep unresolved outcomes and retained deletion evidence independent of ownership."""
    status = attempt.status
    if status == "needs_recovery" and attempt.acknowledged_at:
        status = "acknowledged"
    origin = "inverse" if attempt.undo_of else "model"
    counts["outcomes"][f"{origin}_{status}"] += 1
    if attempt.kind == "delete" and status in {"applied", "acknowledged"}:
        try:
            state = journal.retained_original_state(attempt)
        except ProjectProposalError:
            state = "unverified"
        counts["originals"][state] += 1


def inspect_checkpoints(root: Path) -> dict:
    """Use read locks and refuse a report if the transcript collection changed."""
    scan = StorageScan(root.resolve(), deep=True, live=True)
    scan.conversations(None)
    path = scan.root / WORK_RUNS
    if (scan.references.conversation_files is None
            or any(finding.status == "unavailable" for finding in scan.findings)):
        raise OSError("A stable read-only snapshot is unavailable.")
    with scan.stable(path) as info:
        if info is None or scan.has_sidecars(path):
            raise OSError("A stable read-only snapshot is unavailable.")
        try:
            with scan.database_reader(path) as db:
                result = inventory(db, scan.references)
                for entry, before in scan.reference_stamps.items():
                    if scan.stamp(entry, directory=entry == scan.root / CONVERSATIONS) != before:
                        raise OSError("Conversation changed during inventory.")
        finally:
            if scan.has_sidecars(path):
                raise OSError("Work database changed during inventory.")
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(inspect_checkpoints(PROJECT_ROOT), sort_keys=True))
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        raise SystemExit("Checkpoint inventory unavailable. Check storage and retry when idle.") from None
