"""Plan read-only Workspace restoration from verified conversation writes and first-state checkpoints."""

import json
from codecs import BOM_UTF8
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from services.local_work import check_local_cancelled, run_local
from services.project_access import ProjectReadError
from services.project_checkpoint import CheckpointEntry
from services.project_checkpoint_store import _stored_owner, read_checkpoint_entry
from services.project_proposal import (
    MAX_DIFF_BYTES, ProjectProposalError, _review_diff, require_change_target,
)
from services.project_target import (
    ProjectTargetReader, ProjectTargetRevision, ProjectVacantRevision, same_persistent_project_entry,
)
from services.project_write import _checked_workspace_snapshot
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal
from services.project_write_windows import WindowsProjectWrite
from services.workspace_service import WorkspaceService


@dataclass(frozen=True)
class _PathHistory:
    """Pair the original checkpoint with the last publication at one directory entry."""

    original: CheckpointEntry
    last: ProjectWriteAttempt
    destination: bool

    @property
    def entry(self) -> ProjectTargetRevision | ProjectVacantRevision:
        """Return the last approved spelling and parent chain."""
        return self.last.destination if self.destination else self.last.base

    @property
    def vacant(self) -> bool:
        """Identify a removal or the source side of a move."""
        return not self.destination and self.last.kind in {"delete", "rename"}

    def verify(self, current: ProjectTargetRevision | ProjectVacantRevision, security: str | None) -> None:
        """Require continuity of names, identities, bytes and authority across every publication."""
        expected = self.entry
        if self.vacant and current.path.casefold() == expected.path.casefold():
            expected = replace(expected, path=current.path)
        if (not same_persistent_project_entry(current, expected)
                or self.vacant != isinstance(current, ProjectVacantRevision)):
            raise ProjectProposalError("entry_changed")
        if self.vacant:
            return
        if self.destination:
            matches = (current.file_identity == self.last.base.file_identity
                       and current.content_sha256 == self.last.base.content_sha256)
        else:
            matches = (self.last.matches_replacement_identity(current.file_identity)
                       and current.content_sha256 == self.last.result_sha256)
        if not matches or not security or security != self.last.security_sha256:
            raise ProjectProposalError("entry_changed")


def _histories(journal: ProjectWriteJournal, scope: dict) -> dict[str, _PathHistory]:
    """Keep owner, checkpoint and intervening-write checks in one read snapshot."""
    db = journal.connection
    db.execute("SAVEPOINT rewind_files")
    try:
        return _replay(journal, scope)
    finally:
        db.execute("RELEASE rewind_files")


def _first_entry(journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, path: str) -> CheckpointEntry:
    """Reject a later checkpoint substituted for the first applied write in a run."""
    owner = _stored_owner(journal.connection, attempt.run_id)
    if not owner or attempt.undo_of:
        raise ProjectProposalError("unverified_history")
    entry = read_checkpoint_entry(journal, owner, path)
    if entry is None or not journal.connection.execute(
        "SELECT 1 FROM work_checkpoint_entries WHERE run_id=? AND path_key=? AND attempt_id=?",
        (attempt.run_id, path.casefold(), attempt.id),
    ).fetchone():
        raise ProjectProposalError("checkpoint_unavailable")
    return entry


def _replay(journal: ProjectWriteJournal, scope: dict) -> dict[str, _PathHistory]:
    """Replay applied receipts in reservation order, including inverses and both sides of moves."""
    db = journal.connection
    selected = {}
    for run in scope["runs"]:
        if not any(write["effect"] in {"applied", "reverted"} for write in run["writes"]):
            continue
        for position, receipt in db.execute(
            "SELECT rowid, id FROM work_project_writes WHERE run_id=? AND status='applied'", (run["id"],),
        ):
            selected[position] = receipt

    paths = {}
    seen = {}
    for position in sorted(selected):
        attempt = journal.get(selected[position])
        keys = journal.require_entries_available(attempt.base, attempt.destination)
        for key, base in zip(keys, (attempt.base, attempt.destination), strict=True):
            if base is None:
                continue
            prior = paths.get(key)
            if prior:
                prior.verify(base, attempt.security_sha256)
            else:
                # A later write outside the suffix matters even if the name is vacant again.
                for row, in db.execute(
                    "SELECT rowid FROM work_project_writes WHERE rowid>? AND (target_key=? OR destination_key=?) "
                    "AND status IN ('applied', 'needs_recovery', 'pending')", (position, key, key),
                ):
                    if row not in selected:
                        raise ProjectProposalError("other_write")
            binding = (attempt.run_id, base.path.casefold())
            if binding in seen:
                if seen[binding] != key or not prior:
                    raise ProjectProposalError("entry_changed")
                original = prior.original
            else:
                entry = _first_entry(journal, attempt, base.path)
                seen[binding] = key
                original = prior.original if prior else entry
            paths[key] = _PathHistory(original, attempt, base is attempt.destination)
    return paths


def _observe(
    history: _PathHistory, workspace: WorkspaceService, protected: list[Path],
) -> tuple[str, bytes | None, str | None]:
    """Verify the live name, bytes and security against the last publication."""
    expected = history.entry
    if not expected.matches_saved_scope(workspace.root, workspace.read_options):
        raise ProjectProposalError("workspace_changed")
    reader = ProjectTargetReader(workspace, expected.path, protected)
    reader.check_recovery_parent(expected)
    if history.vacant:
        current = reader.capture_absence()
        history.verify(current, None)
        return current.reference, None, None

    target = reader.read()
    with WindowsProjectWrite(reader, target.revision, uuid4().hex) as writer:
        security = writer.prepare_delete()
        history.verify(target.revision, security)
        writer.check_scope()
    return target.revision.reference, target.data, security


def _inspect(history: _PathHistory, workspace: WorkspaceService, protected: list[Path]) -> tuple[dict, str]:
    """Compare one verified entry with its first checkpoint."""
    expected = history.entry
    original = history.original
    reference, data, security = _observe(history, workspace, protected)

    restored = original.data
    if restored is not None:
        require_change_target(original.base.path, restored)
    if restored is None:
        operation = "none" if data is None else "delete"
    elif data is None:
        operation = "create"
    elif (restored == data and expected.path == original.base.path
          and security == sha256(original.security).hexdigest()):
        operation = "none"
    else:
        operation = "edit"
    item = {"path": expected.path, "restore_path": original.base.path, "operation": operation}
    if operation != "none":
        item.update(_review_diff((data or b"").removeprefix(BOM_UTF8), (restored or b"").removeprefix(BOM_UTF8)))
        item.update(current_bom=(data or b"").startswith(BOM_UTF8), restore_bom=(restored or b"").startswith(BOM_UTF8))
    return item, reference


def _preview(paths: dict, workspace: WorkspaceService, protected: list[Path]) -> tuple[list, list]:
    """Bound the complete preview and withhold partial plans on any failure."""
    items = []
    references = []
    size = 0
    for history in paths.values():
        check_local_cancelled()
        item, reference = _inspect(history, workspace, protected)
        size += len(json.dumps(item, ensure_ascii=False).encode())
        if size > MAX_DIFF_BYTES:
            raise ProjectProposalError("proposal_diff_limit")
        references.append((history.last.id, history.original.base.reference, history.original.modified_ns, reference))
        if item["operation"] != "none":
            items.append(item)

    # Diff generation and later entries can outlive an earlier file handle.
    for history, (_, _, _, reference) in zip(paths.values(), references, strict=True):
        check_local_cancelled()
        if _observe(history, workspace, protected)[0] != reference:
            raise ProjectProposalError("entry_changed")
    return items, references


async def review_file_plan(
    journal: ProjectWriteJournal, scope: dict, workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
) -> dict:
    """Check the entire plan again after off-thread reads without reserving or modifying entries."""
    if scope["reasons"]:
        return {"state": "blocked", "reasons": scope["reasons"], "changes": []}
    if not scope["paths"]:
        return {"state": "none", "reasons": [], "changes": []}
    try:
        paths = _histories(journal, scope)
        if not paths:
            raise ProjectProposalError("unverified_history")
        with _checked_workspace_snapshot(workspace_for) as workspace:
            changes, refs = await run_local(_preview, paths, workspace, protected)
        if paths != _histories(journal, scope):
            raise ProjectProposalError("history_changed")
    except ProjectReadError as error:
        return {"state": "blocked", "reasons": [error.reason or error.code], "changes": []}
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as error:
        reason = error.code if isinstance(error, ProjectProposalError) else "entry_unavailable"
        return {"state": "blocked", "reasons": [reason], "changes": []}
    digest = sha256(json.dumps([scope["revision"], refs, changes], sort_keys=True).encode()).hexdigest()
    return {"state": "ready" if changes else "none", "changes": changes, "reasons": [], "revision": digest}
