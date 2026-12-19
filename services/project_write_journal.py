"""Persist single-file publication attempts and classify their observed outcomes.

The journal retains verification evidence and digests without storing source or replacement bytes.
"""

import json
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Literal, get_args
from uuid import uuid4

from services.json_storage import decode_storage_json
from services.project_access import PROJECT_WRITE_ARTIFACT_ID, ProjectReadError
from services.project_change_set import read_project_target_revision, read_project_vacant_revision
from services.project_proposal import PreparedProjectCreate, PreparedProjectDelete, PreparedProjectProposal, PreparedProjectRename, ProjectProposalError, require_change_target
from services.project_target import ProjectTargetConflict, ProjectTargetReader, ProjectTargetRevision, ProjectVacantRevision
from services.project_tools import RESULT_CONTRACT_VERSION
from services.project_write_windows import ProjectWriteMetadataUnverified, SUPPORTED_FILE_ATTRIBUTES, WindowsProjectRename, WindowsProjectWrite
from services.workspace_service import WorkspaceService


JOURNAL_TABLE = "work_project_writes"
_UNRESOLVED = "(status='pending' OR (status='needs_recovery' AND acknowledged_at IS NULL))"
_EVIDENCE_TARGET_KEY = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.target_key') END"
_EVIDENCE_DESTINATION_KEY = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.destination_key') END"
_ACKNOWLEDGED_TARGET_COLUMN = (
    "acknowledged_target_ref TEXT CHECK("
    "(acknowledged_at IS NULL AND acknowledged_target_ref IS NULL) OR "
    "(status='needs_recovery' AND acknowledged_at IS NOT NULL AND acknowledged_target_ref IS NOT NULL "
    "AND length(acknowledged_target_ref)=64 AND acknowledged_target_ref NOT GLOB '*[^0-9a-f]*'))"
)
_LEGACY_CLEANUP_COLUMN = "artifacts_cleaned_at TEXT CHECK(artifacts_cleaned_at IS NULL OR status IN ('applied', 'unchanged'))"
_RETAINED_DELETION = "(status='applied' OR (status='needs_recovery' AND acknowledged_at IS NOT NULL))"
_DELETION_EVIDENCE = "CASE WHEN json_valid(evidence) THEN COALESCE(json_extract(evidence, '$.kind'), '')='delete' ELSE 0 END"
_DISCARD_COLUMN = (
    f"discard_requested_at TEXT CHECK(discard_requested_at IS NULL OR ({_RETAINED_DELETION} AND ({_DELETION_EVIDENCE})))"
)
_CLEANUP_COLUMN = (
    "artifacts_cleaned_at TEXT CHECK(artifacts_cleaned_at IS NULL OR "
    "(status IN ('applied', 'unchanged') AND "
    f"(status='unchanged' OR NOT ({_DELETION_EVIDENCE}) OR discard_requested_at IS NOT NULL)) OR "
    f"(discard_requested_at IS NOT NULL AND {_RETAINED_DELETION} AND ({_DELETION_EVIDENCE})))"
)
_DESTINATION_COLUMN = "destination_key TEXT CHECK(destination_key IS NULL OR (length(destination_key)>0 AND destination_key!=target_key))"
JOURNAL_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS work_project_writes ("
    "id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, run_id TEXT NOT NULL, segment_id TEXT NOT NULL, "
    "response_id TEXT NOT NULL, call_id TEXT NOT NULL, execution_revision INTEGER NOT NULL, "
    "target_key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN "
    "('pending', 'applied', 'unchanged', 'conflicted', 'needs_recovery')), "
    "created_at TEXT NOT NULL, checked_at TEXT, reason TEXT, evidence TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, "
    f"acknowledged_at TEXT, {_ACKNOWLEDGED_TARGET_COLUMN}, {_DISCARD_COLUMN}, {_CLEANUP_COLUMN}, {_DESTINATION_COLUMN}, "
    "UNIQUE(run_id, response_id, call_id, execution_revision));"
)
_BINDING_FIELDS = ("id", "conversation_id", "run_id", "segment_id", "response_id", "call_id",
                   "execution_revision", "target_key")
_BINDING_SIZE = len(_BINDING_FIELDS)
_STATE_COLUMNS = ", ".join((*_BINDING_FIELDS, "status", "created_at", "checked_at", "reason"))
LEGACY_JOURNAL_COLUMNS = f"{_STATE_COLUMNS}, evidence, evidence_sha256"
_ACKNOWLEDGED_COLUMNS = f"{_STATE_COLUMNS}, acknowledged_at, acknowledged_target_ref"
PRE_CLEANUP_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, evidence, evidence_sha256"
PRE_DISCARD_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, evidence, evidence_sha256"
PRE_RENAME_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, evidence, evidence_sha256"
JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, destination_key, evidence, evidence_sha256"
WriteOutcome = Literal["applied", "unchanged", "conflicted", "needs_recovery"]
_WRITE_OUTCOMES = get_args(WriteOutcome)
_LEGACY_EVIDENCE_FIELDS = {
    "base", "result_sha256", "replacement_identity",
    "approval_revision", "review_revision", "review_sha256",
}
_EVIDENCE_FIELDS = _LEGACY_EVIDENCE_FIELDS | set(_BINDING_FIELDS)
_PARKED_EVIDENCE_FIELDS = _EVIDENCE_FIELDS | {"artifact_id"}
_CREATE_EVIDENCE_FIELDS = _PARKED_EVIDENCE_FIELDS | {"kind", "security_sha256"}
_DELETE_EVIDENCE_FIELDS = _CREATE_EVIDENCE_FIELDS - {"result_sha256", "replacement_identity"}
_RENAME_EVIDENCE_FIELDS = (_DELETE_EVIDENCE_FIELDS - {"artifact_id"}) | {"destination", "destination_key"}
_RECOVERY_SCOPE_CONFLICTS = {"workspace_changed", "path_changed", "access_changed"}
_PUBLIC_WRITE_REASONS = _RECOVERY_SCOPE_CONFLICTS | {
    "workspace_unavailable", "write_interrupted", "target_unverified", "target_differs", "base_verified",
    "original_parked", "parked_original_unverified", "publication_target_occupied", "replacement_verified",
    "replacement_identity_unverified", ProjectWriteMetadataUnverified.code,
    "vacancy_verified", "creation_stage_unverified", "deletion_verified", "original_metadata_unverified",
    "rename_verified", "rename_original_unverified", "rename_source_occupied",
}


def _directory_entry_key(parent: tuple | list, name: str) -> str:
    """Serialize a directory entry using a conservative case-folded name."""
    if (not isinstance(parent, (tuple, list)) or len(parent) != 2
            or not all(type(part) is int for part in parent)
            or not isinstance(name, str) or name in {"", ".", ".."}
            or any(character in name for character in ("/", "\\", "\0", ":"))):
        raise ValueError("Invalid write journal target key.")
    name.encode("utf-8")
    return json.dumps(
        [parent, name.casefold()], ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    )


def _target_key(base: ProjectTargetRevision | ProjectVacantRevision) -> str:
    """Keep the lock key separate from the exact approved file spelling."""
    if not isinstance(base.path, str) or not isinstance(base.parents, tuple) or not base.parents:
        raise ValueError("Invalid write journal target path or parent.")
    parts = base.path.split("/")
    if any(part in {"", ".", ".."} for part in parts) or any(char in base.path for char in ("\\", ":", "\0")):
        raise ValueError("Invalid write journal target path.")
    return _directory_entry_key(base.parents[-1], parts[-1])


def _utc() -> str:
    """Timestamp a local journal transition."""
    return datetime.now(timezone.utc).isoformat()


def _timestamp(value: object) -> bool:
    """Require a timezone-aware timestamp for a journal transition."""
    return isinstance(value, str) and datetime.fromisoformat(value).utcoffset() is not None


def _digest(value: object) -> bool:
    """Recognize a lowercase SHA-256 digest."""
    return isinstance(value, str) and len(value) == 64 and set(value) <= set("0123456789abcdef")


def _encode_evidence(evidence: dict) -> tuple[str, str]:
    """Serialize and seal the immutable evidence and its row binding together."""
    raw = json.dumps(evidence, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return raw, sha256(raw.encode("utf-8")).hexdigest()


def _decode_evidence(raw: str, checksum: str) -> dict:
    """Read a sealed evidence object before trusting its fields."""
    if not isinstance(raw, str) or sha256(raw.encode("utf-8")).hexdigest() != checksum:
        raise ValueError("Invalid write journal checksum.")
    evidence = decode_storage_json(raw)
    if not isinstance(evidence, dict):
        raise ValueError("Invalid write journal evidence.")
    return evidence


def _valid_replacement_identity(identity: tuple, base: ProjectTargetRevision | ProjectVacantRevision) -> bool:
    """Require a distinct ordinary single-link staging file on the target device."""
    if not isinstance(identity, tuple) or len(identity) != 6:
        return False
    device, inode, birth, mode, links, attrs = identity
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    target_device = base.file_identity[0] if isinstance(base, ProjectTargetRevision) else base.parents[-1][0]
    distinct = not isinstance(base, ProjectTargetRevision) or inode != base.file_identity[1]
    return (
        all(type(value) is int for value in (device, inode, mode, links, attrs))
        and (birth is None or type(birth) is int)
        and device == target_device and inode > 0 and distinct
        and 0 <= mode <= 0xFFFF and stat.S_ISREG(mode) and links == 1 and attrs >= 0 and not attrs & reparse
    )


def _same_mode_and_attributes(identity: tuple, base: ProjectTargetRevision) -> bool:
    """Compare the metadata captured in both the original and staging identities."""
    return (identity[3], identity[5]) == (base.file_identity[3], base.file_identity[5])


def _valid_parked_evidence(artifact_id: object, base: ProjectTargetRevision, identity: tuple) -> bool:
    """Require a private artifact name and both creation times for the NTFS publication method."""
    return (isinstance(artifact_id, str) and PROJECT_WRITE_ARTIFACT_ID.fullmatch(artifact_id) is not None
            and base.file_identity[2] is not None and identity[2] is not None)


def _valid_native_file_evidence(identity: tuple, security_sha256: object) -> bool:
    """Require a plain native file with a creation time and security digest."""
    return (isinstance(identity, tuple) and len(identity) == 6 and type(identity[2]) is int
            and type(identity[5]) is int and bool(identity[5]) and not identity[5] & ~SUPPORTED_FILE_ATTRIBUTES
            and _digest(security_sha256))


def _valid_native_artifact_evidence(artifact_id: object, identity: tuple, security_sha256: object) -> bool:
    """Also require the private name of an operation that retains an artifact."""
    return (isinstance(artifact_id, str) and PROJECT_WRITE_ARTIFACT_ID.fullmatch(artifact_id) is not None
            and _valid_native_file_evidence(identity, security_sha256))


def _validate_rename_scope(base: ProjectTargetRevision, destination: ProjectVacantRevision) -> str:
    """Bind two distinct, authorized directory entries on the same native volume."""
    require_change_target(base.path, b"")
    require_change_target(destination.path, b"")
    key = _target_key(destination)
    if (base.workspace != destination.workspace or base.policy != destination.policy
            or base.file_identity[0] != base.parents[-1][0] or base.file_identity[0] != destination.parents[-1][0]
            or type(base.file_identity[1]) is not int or base.file_identity[1] <= 0
            or _target_key(base) == key
            or base.path.casefold() == destination.path.casefold()):
        raise ProjectProposalError("proposal_scope_changed")
    return key


@dataclass(frozen=True)
class ProjectWriteAttempt:
    """Keep the exact reviewed bases, staging evidence, and retained-original receipts private."""

    id: str
    conversation_id: str
    run_id: str
    segment_id: str
    response_id: str
    call_id: str
    execution_revision: int
    target_key: str = field(repr=False)
    status: Literal["pending"] | WriteOutcome
    created_at: str
    checked_at: str | None
    reason: str | None
    acknowledged_at: str | None
    acknowledged_target_ref: str | None = field(repr=False)
    artifacts_cleaned_at: str | None
    discard_requested_at: str | None
    destination_key: str | None = field(repr=False)
    approval_revision: int
    review_revision: int
    review_sha256: str = field(repr=False)
    base: ProjectTargetRevision | ProjectVacantRevision = field(repr=False)
    result_sha256: str | None = field(repr=False)
    replacement_identity: tuple | None = field(repr=False)
    artifact_id: str | None = field(default=None, repr=False)
    security_sha256: str | None = field(default=None, repr=False)
    kind: Literal["edit", "create", "delete", "rename"] = "edit"
    destination: ProjectVacantRevision | None = field(default=None, repr=False)

    @property
    def affected_paths(self) -> tuple[str, ...]:
        """Identify every approved directory entry affected by the operation."""
        return (self.base.path, self.destination.path) if self.destination is not None else (self.base.path,)

    def public_result(self) -> dict:
        """Expose the recorded write outcome without disclosing journal evidence."""
        return {
            "status": self.status,
            "path": self.base.path,
            "approval_revision": self.approval_revision,
            "proposal_revision": self.review_revision,
            "checked_at": self.checked_at,
            "reason": self.reason if self.reason in _PUBLIC_WRITE_REASONS else None,
            "recovery_required": self.status == "needs_recovery" and self.acknowledged_at is None,
            **({"operation": self.kind} if self.kind != "edit" else {}),
            **({"destination": self.destination.path} if self.destination is not None else {}),
        }

    def model_result(self) -> dict:
        """Report the file effect and its historical coverage without sending review or journal evidence."""
        result = {"contract_version": RESULT_CONTRACT_VERSION, "status": self.status, "path": self.base.path}
        if self.kind != "edit":
            result["operation"] = self.kind
            if self.destination is not None:
                result["destination"] = self.destination.path
        if self.status != "applied":
            result["error"] = {"code": f"project_write_{self.status}"}
        elif self.kind == "edit":
            result["note"] = "Earlier file reads and text searches covering this path are historical. Read again if needed."
        else:
            result["note"] = "Earlier reads, searches and directory listings covering the changed entries are historical. Check again if needed."
            if any("/" not in path for path in self.affected_paths):
                result["note"] += " The earlier root overview may contain old entries."
        return result

    def matches_replacement_identity(self, identity: tuple) -> bool:
        """Match the staged file, allowing tunneling only for attempts with parked-original evidence."""
        staged = self.replacement_identity
        if staged is None:
            return False
        creation_times = (staged[2],)
        if self.artifact_id is not None and isinstance(self.base, ProjectTargetRevision):
            creation_times += (self.base.file_identity[2],)
        return (staged[2] is not None and identity[:2] == staged[:2]
                and identity[2] in creation_times and identity[3:] == staged[3:])

    @classmethod
    def from_row(cls, row: tuple) -> "ProjectWriteAttempt":
        """Reconstruct one durable attempt or fail closed on damaged evidence."""
        try:
            binding = dict(zip(_BINDING_FIELDS, row[:_BINDING_SIZE], strict=True))
            status, created, checked, reason, acknowledged, acknowledged_ref, cleaned, discard, destination_key, raw, checksum = row[_BINDING_SIZE:]
            evidence = _decode_evidence(raw, checksum)
            revision = binding["execution_revision"]
            kind = evidence.get("kind", "edit")
            fields = set(evidence)
            retained_deletion = kind == "delete" and (status == "applied" or (status == "needs_recovery" and acknowledged is not None))
            if (not ((kind == "edit" and fields in (_EVIDENCE_FIELDS, _PARKED_EVIDENCE_FIELDS))
                     or (kind == "create" and fields == _CREATE_EVIDENCE_FIELDS)
                     or (kind == "delete" and fields == _DELETE_EVIDENCE_FIELDS)
                     or (kind == "rename" and fields == _RENAME_EVIDENCE_FIELDS))
                    or any(type(evidence[key]) is not type(value) or evidence[key] != value
                           for key, value in binding.items())
                    or type(revision) is not int or revision < 1
                    or any(not isinstance(value, str) or not value or "\0" in value
                           for key, value in binding.items() if key != "execution_revision")
                    or status not in ("pending", *_WRITE_OUTCOMES) or not _timestamp(created)
                    or (status == "pending" and (checked is not None or reason is not None))
                    or (status != "pending" and (not _timestamp(checked) or not isinstance(reason, str)
                                                or not reason.strip()))
                    or (acknowledged is None and acknowledged_ref is not None)
                    or (acknowledged is not None and (status != "needs_recovery" or not _timestamp(acknowledged)
                                                    or not _digest(acknowledged_ref) or kind == "rename"))
                    or (kind != "rename" and destination_key is not None)
                    or (discard is not None and (not retained_deletion or not _timestamp(discard)))
                    or (cleaned is not None and ("artifact_id" not in evidence or not _timestamp(cleaned)
                        or (retained_deletion and discard is None)
                        or (not retained_deletion and status not in {"applied", "unchanged"})))):
                raise ValueError
            base = (read_project_vacant_revision(evidence["base"]) if kind == "create"
                    else read_project_target_revision(evidence["base"], current=kind in {"delete", "rename"}))
            if _target_key(base) != binding["target_key"]:
                raise ValueError
            if (not _digest(evidence["review_sha256"]) or not all(type(evidence[key]) is int and evidence[key] > 0
                               for key in ("approval_revision", "review_revision"))):
                raise ValueError
            result = evidence.get("result_sha256")
            identity = None
            destination = None
            if kind == "delete":
                require_change_target(base.path, b"")
                if not _valid_native_artifact_evidence(evidence["artifact_id"], base.file_identity, evidence["security_sha256"]):
                    raise ValueError
            elif kind == "rename":
                destination = read_project_vacant_revision(evidence["destination"])
                if (_validate_rename_scope(base, destination) != destination_key
                        or evidence["destination_key"] != destination_key
                        or not _valid_native_file_evidence(base.file_identity, evidence["security_sha256"])):
                    raise ValueError
            else:
                if not isinstance(evidence["replacement_identity"], list) or not _digest(result):
                    raise ValueError
                identity = tuple(evidence["replacement_identity"])
                if not _valid_replacement_identity(identity, base):
                    raise ValueError
            if kind == "create":
                require_change_target(base.path, b"")
                if not _valid_native_artifact_evidence(evidence["artifact_id"], identity, evidence["security_sha256"]):
                    raise ValueError
            elif kind == "edit" and (not _same_mode_and_attributes(identity, base) or base.content_sha256 == result
                  or ("artifact_id" in evidence and not _valid_parked_evidence(evidence["artifact_id"], base, identity))):
                raise ValueError
            return cls(*row[:-2], evidence["approval_revision"], evidence["review_revision"], evidence["review_sha256"],
                       base, result, identity, evidence.get("artifact_id"), evidence.get("security_sha256"), kind, destination)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
            raise ProjectProposalError("project_write_journal_unavailable") from None


class ProjectWriteJournal:
    """Use the owning work database for atomic claims and durable recovery evidence."""

    def __init__(self, connection: sqlite3.Connection, may_publish: Callable[[str], bool]) -> None:
        """Share the run store transaction for approval and write reservation."""
        self.connection = connection
        self._may_publish = may_publish

    @staticmethod
    def migrate_legacy_rows(connection: sqlite3.Connection) -> None:
        """Preserve compatible 0.5 attempts while resealing their normalized row bindings."""
        connection.execute("ALTER TABLE work_project_writes ADD COLUMN acknowledged_at TEXT")
        connection.execute(f"ALTER TABLE work_project_writes ADD COLUMN {_ACKNOWLEDGED_TARGET_COLUMN}")
        connection.execute("DROP INDEX IF EXISTS work_project_writes_pending_target")
        connection.execute("DROP INDEX IF EXISTS work_project_writes_unresolved_target")
        # Old pending entries no longer belong to a live publisher and may fold to the same key.
        connection.execute(
            "UPDATE work_project_writes SET status='needs_recovery', checked_at=?, reason='write_interrupted' "
            "WHERE status='pending'", (_utc(),),
        )
        for row in connection.execute(f"SELECT {PRE_DISCARD_JOURNAL_COLUMNS} FROM work_project_writes").fetchall():
            binding = dict(zip(_BINDING_FIELDS, row[:_BINDING_SIZE], strict=True))
            raw, checksum = row[-2:]
            target = None
            try:
                evidence = _decode_evidence(raw, checksum)
                if set(evidence) != _LEGACY_EVIDENCE_FIELDS:
                    raise ValueError
                target = _target_key(read_project_target_revision(evidence["base"]))
                binding["target_key"] = target
                upgraded = _encode_evidence({**evidence, **binding})
                ProjectWriteAttempt.from_row((*binding.values(), *row[_BINDING_SIZE:-2], None, None, *upgraded))
                raw, checksum = upgraded
            except (ValueError, TypeError, RecursionError):
                # Preserve damaged evidence and fall back to the old reservation if needed.
                if target is None:
                    try:
                        key = decode_storage_json(binding["target_key"])
                        if not isinstance(key, list) or len(key) != 2:
                            raise ValueError
                        binding["target_key"] = _directory_entry_key(*key)
                    except (TypeError, ValueError, RecursionError):
                        raise ValueError("Invalid legacy Workspace write journal target key.") from None
            connection.execute(
                "UPDATE work_project_writes SET target_key=?, evidence=?, evidence_sha256=? WHERE id=?",
                (binding["target_key"], raw, checksum, binding["id"]),
            )

    @staticmethod
    def add_artifact_cleanup_column(connection: sqlite3.Connection) -> None:
        """Keep prior outcomes unchanged while making retained artifacts discoverable."""
        connection.execute(f"ALTER TABLE work_project_writes ADD COLUMN {_LEGACY_CLEANUP_COLUMN}")

    @staticmethod
    def migrate_retained_deletion_cleanup(connection: sqlite3.Connection) -> None:
        """Extend cleanup to acknowledged deletion originals, preserving every sealed receipt."""
        connection.execute("ALTER TABLE work_project_writes RENAME TO work_project_writes_before_discard")
        connection.execute(JOURNAL_SCHEMA)
        connection.execute(
            f"INSERT INTO work_project_writes ({PRE_DISCARD_JOURNAL_COLUMNS}) "
            f"SELECT {PRE_DISCARD_JOURNAL_COLUMNS} FROM work_project_writes_before_discard ORDER BY rowid",
        )
        connection.execute("DROP TABLE work_project_writes_before_discard")

    @staticmethod
    def add_rename_destination_column(connection: sqlite3.Connection) -> None:
        """Extend existing receipts with an optional second directory-entry reservation."""
        connection.execute(f"ALTER TABLE work_project_writes ADD COLUMN {_DESTINATION_COLUMN}")

    @staticmethod
    def ensure_indexes(connection: sqlite3.Connection) -> None:
        """Protect new claims and retain any number of legacy recovery records per target."""
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS work_project_writes_pending_target "
            "ON work_project_writes(target_key) WHERE status='pending'",
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS work_project_writes_pending_destination "
            "ON work_project_writes(destination_key) WHERE status='pending' AND destination_key IS NOT NULL",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_unresolved_target "
            f"ON work_project_writes(target_key) WHERE {_UNRESOLVED}",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_unresolved_evidence_target "
            f"ON work_project_writes(({_EVIDENCE_TARGET_KEY})) WHERE {_UNRESOLVED}",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_unresolved_destination "
            f"ON work_project_writes(destination_key) WHERE {_UNRESOLVED}",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_unresolved_evidence_destination "
            f"ON work_project_writes(({_EVIDENCE_DESTINATION_KEY})) WHERE {_UNRESOLVED}",
        )

    def get(self, attempt_id: str) -> ProjectWriteAttempt:
        """Read a private attempt independently of the lifetime of its run."""
        row = self.connection.execute(
            f"SELECT {JOURNAL_COLUMNS} FROM work_project_writes WHERE id=?", (attempt_id,),
        ).fetchone()
        if row is None:
            raise ProjectProposalError("project_write_journal_unavailable")
        return ProjectWriteAttempt.from_row(row)

    def previous(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, execution_revision: int,
    ) -> ProjectWriteAttempt | None:
        """Find the existing attempt for this exact dispatch, including resolved ones."""
        row = self.connection.execute(
            f"SELECT {JOURNAL_COLUMNS} FROM work_project_writes WHERE run_id=? "
            "AND response_id=? AND call_id=? AND execution_revision=?",
            (run_id, response_id, call_id, execution_revision),
        ).fetchone()
        if row is None:
            return None
        attempt = ProjectWriteAttempt.from_row(row)
        if attempt.conversation_id != conversation_id:
            raise ProjectProposalError("project_write_journal_unavailable")
        return attempt

    def require_available(self, proposal: PreparedProjectProposal | PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename) -> tuple[str, str | None]:
        """Check both entry keys for unresolved reservations without acquiring a new write claim."""
        destination = proposal.destination if isinstance(proposal, PreparedProjectRename) else None
        return self.require_entries_available(proposal.base, destination)

    def require_entries_available(
        self, base: ProjectTargetRevision | ProjectVacantRevision, destination: ProjectVacantRevision | None = None,
    ) -> tuple[str, str | None]:
        """Check the same target reservations for model changes and locally reviewed inverse operations."""
        try:
            if destination is not None and not isinstance(base, ProjectTargetRevision):
                raise ProjectProposalError("proposal_scope_changed")
            target = _target_key(base)
            destination_key = _validate_rename_scope(base, destination) if destination is not None else None
        except ProjectProposalError:
            raise
        except ValueError:
            raise ProjectProposalError("project_write_journal_unavailable") from None
        # A mismatched row still reserves both entries named in its evidence.
        keys = (target, destination_key)
        blocking = self.connection.execute(
            f"SELECT status FROM work_project_writes WHERE {_UNRESOLVED} AND ("
            f"target_key IN (?,?) OR {_EVIDENCE_TARGET_KEY} IN (?,?) OR "
            f"destination_key IN (?,?) OR {_EVIDENCE_DESTINATION_KEY} IN (?,?)) "
            "ORDER BY status='pending' DESC LIMIT 1", keys * 4,
        ).fetchone()
        if blocking:
            code = "project_write_target_busy" if blocking[0] == "pending" else "project_write_recovery_required"
            raise ProjectProposalError(code)
        return keys

    def record(
        self, run: dict, response_id: str, call_id: str, proposal: PreparedProjectProposal | PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename, *,
        review: dict, staged_sha256: str | None, staged_identity: tuple | None, artifact_id: str | None = None,
        security_sha256: str | None = None,
    ) -> ProjectWriteAttempt:
        """Reserve one publication within the caller's approved and locked transaction."""
        if not self.connection.in_transaction:
            raise ProjectProposalError("project_write_journal_unavailable")
        if not isinstance(proposal, (PreparedProjectProposal, PreparedProjectCreate, PreparedProjectDelete, PreparedProjectRename)):
            raise ProjectProposalError("proposal_scope_changed")
        base = proposal.base
        creating = isinstance(proposal, PreparedProjectCreate)
        deleting = isinstance(proposal, PreparedProjectDelete)
        renaming = isinstance(proposal, PreparedProjectRename)
        if (creating and not isinstance(base, ProjectVacantRevision)) or (not creating and not isinstance(base, ProjectTargetRevision)):
            raise ProjectProposalError("proposal_scope_changed")
        if deleting:
            if staged_sha256 is not None or staged_identity is not None or not _valid_native_artifact_evidence(artifact_id, base.file_identity, security_sha256):
                raise ProjectProposalError("project_write_stage_changed")
        elif renaming:
            if (staged_sha256 is not None or staged_identity is not None or artifact_id is not None
                    or not isinstance(proposal.destination, ProjectVacantRevision)
                    or not _valid_native_file_evidence(base.file_identity, security_sha256)):
                raise ProjectProposalError("project_write_stage_changed")
        elif staged_sha256 != proposal.result_sha256 or not _valid_replacement_identity(staged_identity, base):
            raise ProjectProposalError("project_write_stage_changed")
        elif creating:
            if not _valid_native_artifact_evidence(artifact_id, staged_identity, security_sha256):
                raise ProjectProposalError("project_write_stage_changed")
        elif (security_sha256 is not None or not _same_mode_and_attributes(staged_identity, base)
              or (artifact_id is not None and not _valid_parked_evidence(artifact_id, base, staged_identity))):
            raise ProjectProposalError("project_write_stage_changed")
        target, destination_key = self.require_available(proposal)
        binding = {
            "id": str(uuid4()),
            "conversation_id": run["conversation_id"],
            "run_id": run["id"],
            "segment_id": run["execution_segment_id"],
            "response_id": response_id,
            "call_id": call_id,
            "execution_revision": run["execution_revision"],
            "target_key": target,
        }
        evidence, checksum = _encode_evidence({
            **binding,
            "base": asdict(base),
            **({"result_sha256": staged_sha256, "replacement_identity": staged_identity} if not (deleting or renaming) else {}),
            "approval_revision": run["approval_revision"],
            "review_revision": review["revision"],
            "review_sha256": review["sha256"],
            **({"artifact_id": artifact_id} if artifact_id is not None else {}),
            **({"kind": "create", "security_sha256": security_sha256} if creating else {}),
            **({"kind": "delete", "security_sha256": security_sha256} if deleting else {}),
            **({"kind": "rename", "security_sha256": security_sha256, "destination_key": destination_key,
                "destination": asdict(proposal.destination)} if renaming else {}),
        })
        self.connection.execute(
            "INSERT INTO work_project_writes "
            "(id, conversation_id, run_id, segment_id, response_id, call_id, execution_revision, "
            "target_key, destination_key, status, created_at, evidence, evidence_sha256) "
            "VALUES (:id, :conversation_id, :run_id, :segment_id, :response_id, :call_id, :execution_revision, "
            ":target_key, :destination_key, 'pending', :created_at, :evidence, :checksum)",
            {**binding, "destination_key": destination_key, "created_at": _utc(), "evidence": evidence, "checksum": checksum},
        )
        return self.get(binding["id"])

    def unfinished(self) -> list[str]:
        """List recoverable attempts whose run can no longer be publishing a file."""
        return [identity for identity, run_id in self.connection.execute(
            f"SELECT id, run_id FROM work_project_writes WHERE {_UNRESOLVED} ORDER BY rowid",
        ) if not self._may_publish(run_id)]

    def has_live_run(self, attempt: ProjectWriteAttempt) -> bool:
        """Check whether the run may still be publishing this attempt."""
        return self._may_publish(attempt.run_id)

    def awaiting_artifact_cleanup(self) -> list[str]:
        """Find settled attempts still responsible for one or both private artifact names."""
        rows = self.connection.execute(
            "SELECT id, run_id FROM work_project_writes WHERE artifacts_cleaned_at IS NULL AND CASE WHEN json_valid(evidence) "
            "THEN json_type(evidence, '$.artifact_id') IS NOT NULL "
            "AND (status='unchanged' OR (status='applied' AND COALESCE(json_extract(evidence, '$.kind'), '') != 'delete') "
            f"OR (discard_requested_at IS NOT NULL AND {_RETAINED_DELETION} AND ({_DELETION_EVIDENCE}))) "
            "ELSE 0 END ORDER BY rowid",
        )
        return [identity for identity, run_id in rows if not self._may_publish(run_id)]

    def request_retained_discard(self, attempt: ProjectWriteAttempt) -> ProjectWriteAttempt:
        """Persist explicit discard before deleting any verified retained original."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get(attempt.id)
            if (current != attempt or current.kind != "delete" or self.has_live_run(current)
                    or not (current.status == "applied" or
                            (current.status == "needs_recovery" and current.acknowledged_at is not None))):
                raise ProjectProposalError("project_write_recovery_changed")
            if current.discard_requested_at is None:
                self.connection.execute("UPDATE work_project_writes SET discard_requested_at=? WHERE id=?", (_utc(), current.id))
                return self.get(current.id)
            return current

    def mark_artifacts_cleaned(self, attempt: ProjectWriteAttempt) -> ProjectWriteAttempt:
        """Record cleanup after both names are clear while keeping the dispatch receipt."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get(attempt.id)
            eligible = (current.status == "unchanged" or (current.kind != "delete" and current.status == "applied")
                        or (current.kind == "delete" and current.discard_requested_at is not None))
            if current == attempt and eligible and current.artifact_id is not None and current.artifacts_cleaned_at is None:
                self.connection.execute(
                    "UPDATE work_project_writes SET artifacts_cleaned_at=? WHERE id=?", (_utc(), current.id),
                )
                return self.get(current.id)
            return current

    def forget_resolved(self, owner_id: str, *, conversation: bool = False) -> None:
        """Remove resolved records whose cleanup does not depend on retained artifact evidence."""
        owner_column = "conversation_id" if conversation else "run_id"
        rows = self.connection.execute(
            f"SELECT {JOURNAL_COLUMNS} FROM work_project_writes "
            f"WHERE {owner_column}=? AND (status IN ('applied', 'unchanged') OR "
            f"(status='needs_recovery' AND acknowledged_at IS NOT NULL AND artifacts_cleaned_at IS NOT NULL AND ({_DELETION_EVIDENCE})))",
            (owner_id,),
        ).fetchall()
        for row in rows:
            try:
                attempt = ProjectWriteAttempt.from_row(row)
            except ProjectProposalError:
                continue
            if attempt.artifact_id is None or attempt.artifacts_cleaned_at is not None:
                self.connection.execute(
                    "DELETE FROM work_project_writes WHERE id=? AND status=? AND artifacts_cleaned_at IS ? "
                    "AND evidence=? AND evidence_sha256=?",
                    (attempt.id, attempt.status, attempt.artifacts_cleaned_at, *row[-2:]),
                )

    def settle(
        self, attempt: ProjectWriteAttempt, outcome: WriteOutcome, reason: str, *, recovery: bool = False,
    ) -> ProjectWriteAttempt:
        """Commit observed evidence once and preserve an outcome recorded by a competing check."""
        if outcome not in _WRITE_OUTCOMES or not isinstance(reason, str) or not reason.strip():
            raise ProjectProposalError("project_write_outcome_invalid")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get(attempt.id)
            if (current != attempt or current.status not in {"pending", "needs_recovery"}
                    or current.acknowledged_at is not None or (recovery and self.has_live_run(current))):
                return current
            self.connection.execute(
                "UPDATE work_project_writes SET status=?, checked_at=?, reason=? WHERE id=?",
                (outcome, _utc(), reason, attempt.id),
            )
            return self.get(attempt.id)

    def require_recovery_acknowledgement(
        self, attempt: ProjectWriteAttempt, target: ProjectTargetRevision,
    ) -> None:
        """Require the exact directory entry and the current recoverable attempt without reading the file."""
        if attempt.kind == "rename":
            raise ProjectProposalError("project_write_recovery_required")
        try:
            same_entry = (_target_key(target) == attempt.target_key
                          and PurePosixPath(target.path).name == PurePosixPath(attempt.base.path).name)
        except ValueError:
            raise ProjectProposalError("project_write_recovery_changed") from None
        if not same_entry:
            raise ProjectProposalError("project_write_recovery_changed")
        if attempt.kind in {"create", "delete"} and (target.path != attempt.base.path or target.parents != attempt.base.parents
                or target.workspace[0] != attempt.base.workspace[0] or target.workspace[3:] != attempt.base.workspace[3:]
                or target.policy != attempt.base.policy):
            raise ProjectProposalError("project_write_recovery_changed")
        current = self.get(attempt.id)
        if (current != attempt or current.status != "needs_recovery" or current.acknowledged_at is not None
                or self.has_live_run(current)):
            raise ProjectProposalError("project_write_recovery_changed")
        if current.artifact_id is not None and current.kind not in {"create", "delete"}:
            raise ProjectProposalError("project_write_recovery_required")

    def acknowledge_recovery(
        self, attempt: ProjectWriteAttempt, *, verified_target: ProjectTargetRevision, creation_stage_cleared: bool = False,
        deletion_original_verified: bool = False,
    ) -> ProjectWriteAttempt:
        """Record a caller-verified target after rechecking the attempt inside the write transaction."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.require_recovery_acknowledgement(attempt, verified_target)
            if attempt.kind == "create" and creation_stage_cleared is not True:
                raise ProjectProposalError("project_write_recovery_required")
            if attempt.kind == "delete" and deletion_original_verified is not True:
                raise ProjectProposalError("project_write_recovery_required")
            self.connection.execute(
                "UPDATE work_project_writes SET acknowledged_at=?, acknowledged_target_ref=? WHERE id=?",
                (_utc(), verified_target.reference, attempt.id),
            )
            return self.get(attempt.id)


def inspect_project_write(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path],
) -> tuple[WriteOutcome, str]:
    """Observe the current authorized file without replaying or attributing an uncertain write."""
    base = attempt.base
    if not base.matches_saved_scope(workspace.root, workspace.read_options):
        return "needs_recovery", "workspace_changed"
    try:
        reader = ProjectTargetReader(workspace, base.path, protected)
        if reader.root_identity != base.workspace[5]:
            return "needs_recovery", "workspace_changed"
        if attempt.kind == "rename":
            destination = ProjectTargetReader(workspace, attempt.destination.path, protected)
            with WindowsProjectRename(reader, base, destination, attempt.destination) as writer:
                return writer.inspect(attempt)
        if attempt.kind == "create":
            with WindowsProjectWrite(reader, base, attempt.artifact_id) as writer:
                return writer.inspect_creation(attempt)
        if attempt.kind == "delete":
            with WindowsProjectWrite(reader, base, attempt.artifact_id) as writer:
                return writer.inspect_deletion(attempt)
        if attempt.artifact_id is not None:
            return _inspect_parked_write(attempt, reader, attempt.artifact_id)
        current = reader.read().revision
    except (ProjectReadError, OSError, RuntimeError, ProjectProposalError) as exc:
        if isinstance(exc, ProjectTargetConflict) and exc.reason in _RECOVERY_SCOPE_CONFLICTS:
            return "needs_recovery", exc.reason
        return "needs_recovery", "target_unverified"
    if current.path != base.path or current.parents != base.parents:
        return "needs_recovery", "path_changed"
    if current.policy != base.policy:
        return "needs_recovery", "access_changed"
    if (current.file_identity, current.content_sha256) == (base.file_identity, base.content_sha256):
        return "unchanged", "base_verified"
    if (current.content_sha256 == attempt.result_sha256
            and current.file_identity[:2] == attempt.replacement_identity[:2]):
        if (not attempt.matches_replacement_identity(current.file_identity)
                or not _same_mode_and_attributes(current.file_identity, base)):
            return "needs_recovery", "replacement_identity_unverified"
        return "applied", "replacement_verified"
    return "conflicted", "target_differs"


def _inspect_parked_write(
    attempt: ProjectWriteAttempt, reader: ProjectTargetReader, artifact_id: str,
) -> tuple[WriteOutcome, str]:
    """Classify a two-rename interruption while preserving custody of the original."""
    base = attempt.base
    try:
        parked, target_absent = reader.inspect_parked_original(base, artifact_id)
    except (OSError, ProjectReadError, RuntimeError) as exc:
        if isinstance(exc, ProjectTargetConflict) and exc.reason in _RECOVERY_SCOPE_CONFLICTS:
            raise
        return "needs_recovery", "parked_original_unverified"
    if target_absent:
        return "needs_recovery", "original_parked" if parked else "target_unverified"
    current = reader.read().revision
    if current.path != base.path or current.parents != base.parents:
        return "needs_recovery", "path_changed"
    if current.policy != base.policy:
        return "needs_recovery", "access_changed"
    if not parked:
        if (current.file_identity, current.content_sha256) == (base.file_identity, base.content_sha256):
            return "unchanged", "base_verified"
        return "needs_recovery", "parked_original_unverified"
    staged = attempt.replacement_identity
    actual = current.file_identity
    if actual[:2] != staged[:2] or current.content_sha256 != attempt.result_sha256:
        return "needs_recovery", "publication_target_occupied"
    if not attempt.matches_replacement_identity(actual):
        return "needs_recovery", "replacement_identity_unverified"
    try:
        with WindowsProjectWrite(reader, base, artifact_id) as writer:
            writer.verify_published_metadata(attempt)
    except (OSError, ProjectProposalError):
        return "needs_recovery", ProjectWriteMetadataUnverified.code
    return "applied", "replacement_verified"
