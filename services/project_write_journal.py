"""Persist single-file publication attempts and classify their observed outcomes.

The journal retains verification evidence and digests without storing source or replacement bytes.
"""

import json
import os
import sqlite3
import stat
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Literal, get_args
from uuid import uuid4

from services.json_storage import decode_storage_json
from services.project_access import ProjectReadError
from services.project_change_set import read_project_target_revision
from services.project_proposal import PreparedProjectProposal, ProjectProposalError
from services.project_target import ProjectTargetReader, ProjectTargetRevision
from services.workspace_service import WorkspaceService


JOURNAL_TABLE = "work_project_writes"
JOURNAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS work_project_writes ("
    "id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, run_id TEXT NOT NULL, segment_id TEXT NOT NULL, "
    "response_id TEXT NOT NULL, call_id TEXT NOT NULL, execution_revision INTEGER NOT NULL, "
    "target_key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN "
    "('pending', 'applied', 'unchanged', 'conflicted', 'needs_recovery')), "
    "created_at TEXT NOT NULL, checked_at TEXT, reason TEXT, evidence TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, "
    "UNIQUE(run_id, response_id, call_id, execution_revision));"
    "CREATE UNIQUE INDEX IF NOT EXISTS work_project_writes_pending_target "
    "ON work_project_writes(target_key) WHERE status='pending';"
)
_COLUMNS = ("id, conversation_id, run_id, segment_id, response_id, call_id, execution_revision, "
            "status, created_at, checked_at, reason, evidence, evidence_sha256")
WriteOutcome = Literal["applied", "unchanged", "conflicted", "needs_recovery"]
_WRITE_OUTCOMES = get_args(WriteOutcome)


def _utc() -> str:
    """Timestamp a local journal transition."""
    return datetime.now(timezone.utc).isoformat()


def _valid_replacement_identity(identity: tuple, base: ProjectTargetRevision) -> bool:
    """Require a distinct ordinary single-link staging file on the target device."""
    if not isinstance(identity, tuple) or len(identity) != 6:
        return False
    device, inode, birth, mode, links, attrs = identity
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return (
        all(type(value) is int for value in (device, inode, mode, links, attrs))
        and (birth is None or type(birth) is int)
        and device == base.file_identity[0] and inode > 0 and inode != base.file_identity[1]
        and 0 <= mode <= 0xFFFF and stat.S_ISREG(mode) and links == 1 and attrs >= 0 and not attrs & reparse
    )


def _same_mode_and_attributes(identity: tuple, base: ProjectTargetRevision) -> bool:
    """Compare the metadata captured in both the original and staging identities."""
    return (identity[3], identity[5]) == (base.file_identity[3], base.file_identity[5])


@dataclass(frozen=True)
class ProjectWriteAttempt:
    """Keep the exact reviewed bases and staging evidence private to the writer."""

    id: str
    conversation_id: str
    run_id: str
    segment_id: str
    response_id: str
    call_id: str
    execution_revision: int
    status: Literal["pending"] | WriteOutcome
    created_at: str
    checked_at: str | None
    reason: str | None
    approval_revision: int
    review_revision: int
    review_sha256: str = field(repr=False)
    base: ProjectTargetRevision = field(repr=False)
    result_sha256: str = field(repr=False)
    replacement_identity: tuple = field(repr=False)

    @classmethod
    def from_row(cls, row: tuple) -> "ProjectWriteAttempt":
        """Reconstruct one durable attempt or fail closed on damaged evidence."""
        try:
            raw, checksum = row[-2:]
            if sha256(raw.encode("utf-8")).hexdigest() != checksum:
                raise ValueError
            evidence = decode_storage_json(raw)
            base = read_project_target_revision(evidence["base"])
            identity = tuple(evidence["replacement_identity"])
            digests = (evidence["review_sha256"], evidence["result_sha256"])
            if (not _valid_replacement_identity(identity, base)
                    or not all(isinstance(value, str) and len(value) == 64
                               and set(value) <= set("0123456789abcdef") for value in digests)
                    or base.content_sha256 == digests[1]
                    or not all(type(evidence[key]) is int and evidence[key] > 0
                               for key in ("approval_revision", "review_revision"))):
                raise ValueError
            return cls(*row[:-2], evidence["approval_revision"], evidence["review_revision"],
                       digests[0], base, digests[1], identity)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
            raise ProjectProposalError("project_write_journal_unavailable") from None


class ProjectWriteJournal:
    """Use the owning work database for atomic claims and durable recovery evidence."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Share the run store transaction for approval and write reservation."""
        self.connection = connection

    def get(self, attempt_id: str) -> ProjectWriteAttempt:
        """Read a private attempt independently of the lifetime of its run."""
        row = self.connection.execute(
            f"SELECT {_COLUMNS} FROM work_project_writes WHERE id=?", (attempt_id,),
        ).fetchone()
        if row is None:
            raise ProjectProposalError("project_write_journal_unavailable")
        return ProjectWriteAttempt.from_row(row)

    def previous(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, execution_revision: int,
    ) -> ProjectWriteAttempt | None:
        """Find the existing attempt for this exact dispatch, including resolved ones."""
        row = self.connection.execute(
            f"SELECT {_COLUMNS} FROM work_project_writes WHERE run_id=? AND conversation_id=? "
            "AND response_id=? AND call_id=? AND execution_revision=?",
            (run_id, conversation_id, response_id, call_id, execution_revision),
        ).fetchone()
        return ProjectWriteAttempt.from_row(row) if row else None

    def record(
        self, run: dict, response_id: str, call_id: str, proposal: PreparedProjectProposal, *,
        review: dict, staged_sha256: str, staged_identity: tuple,
    ) -> ProjectWriteAttempt:
        """Reserve one publication within the caller's approved and locked transaction."""
        base = proposal.base
        if (staged_sha256 != proposal.result_sha256
                or not _valid_replacement_identity(staged_identity, base)
                or not _same_mode_and_attributes(staged_identity, base)):
            raise ProjectProposalError("project_write_stage_changed")
        parent = base.parents[-1] if base.parents else None
        if not isinstance(parent, tuple) or len(parent) != 2 or not all(type(part) is int for part in parent):
            raise ProjectProposalError("project_write_journal_unavailable")
        target = json.dumps([parent, os.path.normcase(PurePosixPath(base.path).name)])
        if self.connection.execute(
            "SELECT 1 FROM work_project_writes WHERE target_key=? AND status='pending'", (target,),
        ).fetchone():
            raise ProjectProposalError("project_write_target_busy")
        evidence = json.dumps({
            "base": asdict(base),
            "result_sha256": staged_sha256,
            "replacement_identity": staged_identity,
            "approval_revision": run["approval_revision"],
            "review_revision": review["revision"],
            "review_sha256": review["sha256"],
        }, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        identity = str(uuid4())
        self.connection.execute(
            "INSERT INTO work_project_writes "
            "(id, conversation_id, run_id, segment_id, response_id, call_id, execution_revision, "
            "target_key, status, created_at, evidence, evidence_sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            (identity, run["conversation_id"], run["id"], run["execution_segment_id"], response_id,
             call_id, run["execution_revision"], target, _utc(), evidence, sha256(evidence.encode("utf-8")).hexdigest()),
        )
        return self.get(identity)

    def unfinished(self) -> list[str]:
        """List recoverable attempts whose run can no longer be publishing a file."""
        return [identity for (identity,) in self.connection.execute(
            "SELECT j.id FROM work_project_writes j LEFT JOIN work_runs r ON r.id=j.run_id "
            "WHERE j.status IN ('pending', 'needs_recovery') "
            "AND (r.status IS NULL OR r.status NOT IN ('preparing', 'model', 'tools', 'ready')) ORDER BY j.rowid",
        )]

    def settle(self, attempt: ProjectWriteAttempt, outcome: WriteOutcome, reason: str) -> ProjectWriteAttempt:
        """Commit observed evidence once and preserve an outcome recorded by a competing check."""
        if outcome not in _WRITE_OUTCOMES:
            raise ProjectProposalError("project_write_outcome_invalid")
        with self.connection:
            self.connection.execute(
                "UPDATE work_project_writes SET status=?, checked_at=?, reason=? "
                "WHERE id=? AND status=? AND checked_at IS ? AND status IN ('pending', 'needs_recovery')",
                (outcome, _utc(), reason, attempt.id, attempt.status, attempt.checked_at),
            )
        return self.get(attempt.id)


def inspect_project_write(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path],
) -> tuple[WriteOutcome, str]:
    """Observe the current authorized file without replaying or attributing an uncertain write."""
    base = attempt.base
    if (str(workspace.root), workspace.read_options.ignore_hidden, workspace.read_options.use_gitignore) != (
        base.workspace[0], *base.workspace[3:5],
    ):
        return "needs_recovery", "workspace_changed"
    try:
        reader = ProjectTargetReader(workspace, base.path, protected)
        if reader.root_identity != base.workspace[5]:
            return "needs_recovery", "workspace_changed"
        current = reader.read().revision
    except (ProjectReadError, OSError, RuntimeError):
        return "needs_recovery", "target_unverified"
    if current.path != base.path or current.parents != base.parents:
        return "needs_recovery", "path_changed"
    if current.policy != base.policy:
        return "needs_recovery", "access_changed"
    if (current.file_identity, current.content_sha256) == (base.file_identity, base.content_sha256):
        return "unchanged", "base_verified"
    if (current.content_sha256 == attempt.result_sha256
            and current.file_identity[:2] == attempt.replacement_identity[:2]):
        if (current.file_identity != attempt.replacement_identity or attempt.replacement_identity[2] is None
                or not _same_mode_and_attributes(current.file_identity, base)):
            return "needs_recovery", "replacement_identity_unverified"
        return "applied", "replacement_verified"
    return "conflicted", "target_differs"
