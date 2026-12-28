"""Persist single-file publication attempts and classify their observed outcomes.

The journal retains verification evidence and digests without storing source or replacement bytes.
"""

import json
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Literal, get_args
from uuid import uuid4

from services.json_storage import decode_storage_json
from services.project_access import PROJECT_WRITE_ARTIFACT_ID, ProjectReadError
from services.project_change_set import read_project_target_revision, read_project_vacant_revision
from services.project_checkpoint import CheckpointEntry
from services.project_checkpoint_store import checkpoint_keys_for_release, reserve_checkpoint
from services.project_proposal import PreparedProjectCreate, PreparedProjectDelete, PreparedProjectProposal, PreparedProjectRename, ProjectProposalError, require_change_target
from services.project_target import (
    ProjectRecoveryEntry, ProjectTargetConflict, ProjectTargetReader, ProjectTargetRevision, ProjectVacantRevision,
    same_persistent_project_entry,
)
from services.project_tools import RESULT_CONTRACT_VERSION
from services.project_write_windows import ProjectWriteMetadataUnverified, SUPPORTED_FILE_ATTRIBUTES, WindowsProjectRename, WindowsProjectWrite
from services.workspace_service import WorkspaceService


JOURNAL_TABLE = "work_project_writes"
_UNRESOLVED = "(status='pending' OR (status='needs_recovery' AND acknowledged_at IS NULL))"
_EVIDENCE_TARGET_KEY = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.target_key') END"
_EVIDENCE_DESTINATION_KEY = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.destination_key') END"
_EVIDENCE_UNDO_SOURCE = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.undo_of') END"
_EVIDENCE_REWIND = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.rewind_id') END"
_EVIDENCE_WORKSPACE_ROOT = "CASE WHEN json_valid(evidence) THEN json_extract(evidence, '$.base.workspace[0]') END"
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
_JOURNAL_SCHEMA_PREFIX = (
    "CREATE TABLE IF NOT EXISTS work_project_writes ("
    "id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, run_id TEXT NOT NULL, segment_id TEXT NOT NULL, "
    "response_id TEXT NOT NULL, call_id TEXT NOT NULL, execution_revision INTEGER NOT NULL, "
    "target_key TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN "
    "('pending', 'applied', 'unchanged', 'conflicted', 'needs_recovery')), "
    "created_at TEXT NOT NULL, checked_at TEXT, reason TEXT, evidence TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, "
    f"acknowledged_at TEXT, {_ACKNOWLEDGED_TARGET_COLUMN}, {_DISCARD_COLUMN}, {_CLEANUP_COLUMN}, {_DESTINATION_COLUMN}, "
)
PRE_UNDO_JOURNAL_SCHEMA = _JOURNAL_SCHEMA_PREFIX + "UNIQUE(run_id, response_id, call_id, execution_revision));"
_UNDO_COLUMN = "undo_of TEXT CHECK(undo_of IS NULL OR (length(undo_of)>0 AND undo_of!=id))"
_CUSTODY_COLUMN = (
    "acknowledged_custody TEXT CHECK(acknowledged_custody IS NULL OR "
    "(acknowledged_at IS NOT NULL AND acknowledged_custody IN ('missing', 'present')))"
)
_ACCEPTANCE_COLUMN = (
    "acknowledged_observation_ref TEXT CHECK(acknowledged_observation_ref IS NULL OR "
    "(acknowledged_at IS NOT NULL AND length(acknowledged_observation_ref)=64 "
    "AND acknowledged_observation_ref NOT GLOB '*[^0-9a-f]*'))"
)
JOURNAL_SCHEMA = _JOURNAL_SCHEMA_PREFIX + f"{_UNDO_COLUMN}, {_CUSTODY_COLUMN}, {_ACCEPTANCE_COLUMN});"
_BINDING_FIELDS = ("id", "conversation_id", "run_id", "segment_id", "response_id", "call_id",
                   "execution_revision", "target_key")
_BINDING_SIZE = len(_BINDING_FIELDS)
_STATE_COLUMNS = ", ".join((*_BINDING_FIELDS, "status", "created_at", "checked_at", "reason"))
LEGACY_JOURNAL_COLUMNS = f"{_STATE_COLUMNS}, evidence, evidence_sha256"
_ACKNOWLEDGED_COLUMNS = f"{_STATE_COLUMNS}, acknowledged_at, acknowledged_target_ref"
PRE_CLEANUP_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, evidence, evidence_sha256"
PRE_DISCARD_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, evidence, evidence_sha256"
PRE_RENAME_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, evidence, evidence_sha256"
PRE_UNDO_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, destination_key, evidence, evidence_sha256"
PRE_ACCEPTANCE_JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, destination_key, undo_of, evidence, evidence_sha256"
JOURNAL_COLUMNS = f"{_ACKNOWLEDGED_COLUMNS}, artifacts_cleaned_at, discard_requested_at, destination_key, undo_of, acknowledged_custody, acknowledged_observation_ref, evidence, evidence_sha256"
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
_INVERSE_KINDS = {"restore": "delete", "edit": "edit", "create": "delete", "delete": "restore", "rename": "rename"}
_BLOCKING_INVERSE = "(status IN ('pending', 'applied') OR (status='needs_recovery' AND (acknowledged_at IS NULL OR acknowledged_custody IS NOT 'present')))"
_RECOVERY_SCOPE_CONFLICTS = {"workspace_changed", "path_changed", "access_changed"}
_PUBLIC_WRITE_REASONS = _RECOVERY_SCOPE_CONFLICTS | {
    "workspace_unavailable", "write_interrupted", "target_unverified", "target_differs", "base_verified",
    "original_parked", "parked_original_unverified", "publication_target_occupied", "replacement_verified",
    "replacement_identity_unverified", ProjectWriteMetadataUnverified.code,
    "vacancy_verified", "creation_stage_unverified", "deletion_verified", "original_metadata_unverified",
    "rename_verified", "rename_original_unverified", "rename_source_occupied", "restoration_verified",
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


def _target_key(base: ProjectTargetRevision | ProjectVacantRevision | ProjectRecoveryEntry) -> str:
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


def _acceptance_ref(attempt_id: str, custody: str | None, observation_ref: str) -> str:
    """Bind the accepted observation and custody disposition to the exact journal row."""
    return sha256(json.dumps([attempt_id, custody, observation_ref], separators=(",", ":")).encode("utf-8")).hexdigest()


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
    kind: Literal["edit", "create", "delete", "rename", "restore"] = "edit"
    destination: ProjectVacantRevision | None = field(default=None, repr=False)
    undo_of: str | None = field(default=None, repr=False)
    acknowledged_custody: str | None = None
    acknowledged_observation_ref: str | None = field(default=None, repr=False)
    rewind_id: str | None = field(default=None, repr=False)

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
            **({"acknowledged_custody": self.acknowledged_custody} if self.acknowledged_custody is not None else {}),
            **({"operation": self.kind} if self.kind != "edit" else {}),
            **({"destination": self.destination.path} if self.destination is not None else {}),
            **({"undo_of": self.undo_of, "operation": self.kind} if self.undo_of is not None else {}),
        }

    def public_undo_result(self) -> dict:
        """Expose the linked local outcome and its stable recovery and review identifiers."""
        if self.undo_of is None:
            raise ProjectProposalError("project_undo_unavailable")
        return {"id": self.id, "revision": self.review_sha256, **self.public_result()}

    def model_result(self) -> dict:
        """Report the file effect and its historical coverage without sending review or journal evidence."""
        if self.undo_of is not None:
            raise ProjectProposalError("project_undo_unavailable")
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
    def from_row(cls, row: tuple, *, legacy_acceptance: bool = False) -> "ProjectWriteAttempt":
        """Reconstruct one durable attempt or fail closed on damaged evidence."""
        try:
            if legacy_acceptance:
                row = (*row[:-2], None, None, *row[-2:])
            binding = dict(zip(_BINDING_FIELDS, row[:_BINDING_SIZE], strict=True))
            status, created, checked, reason, acknowledged, acknowledged_ref, cleaned, discard, destination_key, undo_of, custody, observation_ref, raw, checksum = row[_BINDING_SIZE:]
            evidence = _decode_evidence(raw, checksum)
            revision = binding["execution_revision"]
            kind = evidence.get("kind", "edit")
            fields = set(evidence)
            if undo_of is not None:
                if (not isinstance(undo_of, str) or not undo_of or "\0" in undo_of or undo_of == binding["id"]
                        or evidence["undo_of"] != undo_of):
                    raise ValueError
                fields.remove("undo_of")
                if "rewind_id" in fields:
                    if not _digest(evidence["rewind_id"]):
                        raise ValueError
                    fields.remove("rewind_id")
            elif "undo_of" in fields or kind == "restore":
                raise ValueError
            edit_fields = (_PARKED_EVIDENCE_FIELDS | {"security_sha256"},)
            if undo_of is None:
                edit_fields += (_EVIDENCE_FIELDS, _PARKED_EVIDENCE_FIELDS)
            retained_deletion = kind == "delete" and (status == "applied" or (status == "needs_recovery" and acknowledged is not None))
            has_artifact = "artifact_id" in evidence
            if (not ((kind == "edit" and fields in edit_fields)
                     or (kind in {"create", "restore"} and fields == _CREATE_EVIDENCE_FIELDS)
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
                                                    or not _digest(acknowledged_ref)))
                    or (custody is not None and (not has_artifact or acknowledged is None or observation_ref is None
                        or custody not in {"present", "missing"}))
                    or (observation_ref is not None and (acknowledged is None or not _digest(observation_ref)
                        or (has_artifact and custody is None)
                        or (not has_artifact and custody is not None)
                        or acknowledged_ref != _acceptance_ref(binding["id"], custody, observation_ref)))
                    or (kind in {"rename", "restore"} and acknowledged is not None and observation_ref is None)
                    or (kind != "rename" and destination_key is not None)
                    or (discard is not None and (not retained_deletion or not _timestamp(discard)))
                    or (cleaned is not None and (kind == "restore" or not has_artifact or not _timestamp(cleaned)
                        or (retained_deletion and discard is None)
                        or (not retained_deletion and status not in {"applied", "unchanged"})))):
                raise ValueError
            base = (read_project_vacant_revision(evidence["base"]) if kind in {"create", "restore"}
                    else read_project_target_revision(evidence["base"], current=kind in {"delete", "rename"} or undo_of is not None))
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
            if kind in {"create", "restore"}:
                require_change_target(base.path, b"")
                if not _valid_native_artifact_evidence(evidence["artifact_id"], identity, evidence["security_sha256"]):
                    raise ValueError
            elif kind == "edit" and (not _same_mode_and_attributes(identity, base) or base.content_sha256 == result
                  or ("artifact_id" in evidence and not _valid_parked_evidence(evidence["artifact_id"], base, identity))
                  or ("security_sha256" in evidence and not _valid_native_artifact_evidence(evidence["artifact_id"], identity, evidence["security_sha256"]))):
                raise ValueError
            if kind == "edit" and undo_of is not None:
                require_change_target(base.path, b"")
            return cls(*row[:-5], evidence["approval_revision"], evidence["review_revision"], evidence["review_sha256"],
                       base, result, identity, evidence.get("artifact_id"), evidence.get("security_sha256"), kind, destination, undo_of,
                       custody, observation_ref, evidence.get("rewind_id"))
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
            raise ProjectProposalError("project_write_journal_unavailable") from None


@dataclass(frozen=True)
class ProjectRecoveryAcceptance:
    """Bind the affected entries and any private artifacts to a reviewed observation."""

    entries: tuple[ProjectRecoveryEntry, ...] = field(repr=False)
    custody: str | None = None
    private_stamp: tuple | None = field(default=None, repr=False)

    @property
    def reference(self) -> str:
        """Seal the current scoped observations without persisting any file contents."""
        return sha256(json.dumps(asdict(self), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def require_undo_source_eligibility(attempt: ProjectWriteAttempt, *, rewind: bool = False) -> None:
    """Require a settled model write or a deletion with intact retained custody."""
    if rewind and attempt.kind == "restore" and attempt.status == "applied":
        return
    if attempt.kind == "delete":
        if (_retained_deletion(attempt) and attempt.artifact_id is not None
                and attempt.discard_requested_at is None and attempt.artifacts_cleaned_at is None
                and attempt.acknowledged_custody != "missing"):
            return
    elif (attempt.undo_of is None and attempt.status == "applied" and attempt.kind in {"edit", "create", "rename"}
          and (attempt.artifact_id is None or attempt.artifacts_cleaned_at is not None)):
        return
    raise ProjectProposalError("project_undo_unavailable")


def _retained_deletion(attempt: ProjectWriteAttempt) -> bool:
    """Recognize both confirmed deletions and conflicts whose restriction was released."""
    return attempt.kind == "delete" and (attempt.status == "applied" or
            (attempt.status == "needs_recovery" and attempt.acknowledged_at is not None))


def _validate_undo_pair(source: ProjectWriteAttempt, inverse: ProjectWriteAttempt) -> None:
    """Verify a sealed inverse against its original immutable receipt, including both rename entries."""
    restored = source.kind == "restore" and inverse.rewind_id is not None
    if ((source.undo_of is not None and source.kind != "delete" and not restored) or inverse.undo_of != source.id
            or not (source.status == "applied" or _retained_deletion(source))
            or inverse.kind != _INVERSE_KINDS.get(source.kind)
            or (inverse.artifact_id is not None and inverse.artifact_id == source.artifact_id and inverse.kind != "restore")
            or (inverse.conversation_id, inverse.run_id, inverse.segment_id, inverse.response_id,
                inverse.call_id, inverse.execution_revision, inverse.approval_revision, inverse.review_revision)
            != (source.conversation_id, source.run_id, source.segment_id, source.response_id,
                source.call_id, source.execution_revision, source.approval_revision, source.review_revision)):
        raise ProjectProposalError("project_write_journal_unavailable")
    if source.kind == "rename":
        valid = (same_persistent_project_entry(inverse.base, source.destination)
                 and same_persistent_project_entry(inverse.destination, source.base)
                 and (inverse.rewind_id or inverse.base.file_identity == source.base.file_identity)
                 and inverse.base.content_sha256 == source.base.content_sha256
                 and inverse.security_sha256 == source.security_sha256)
    elif source.kind == "delete":
        valid = (same_persistent_project_entry(inverse.base, source.base)
                 and inverse.replacement_identity == source.base.file_identity
                 and inverse.result_sha256 == source.base.content_sha256
                 and inverse.artifact_id == source.artifact_id and inverse.security_sha256 == source.security_sha256)
    else:
        valid = (same_persistent_project_entry(inverse.base, source.base)
                 and inverse.base.content_sha256 == source.result_sha256
                 and (inverse.rewind_id or source.matches_replacement_identity(inverse.base.file_identity))
                 and (source.kind != "edit" or inverse.result_sha256 == source.base.content_sha256)
                 and (source.security_sha256 is None or inverse.security_sha256 == source.security_sha256))
    if not valid:
        raise ProjectProposalError("project_write_journal_unavailable")


class ProjectWriteJournal:
    """Use the owning work database for atomic claims and durable recovery evidence."""

    def __init__(self, connection: sqlite3.Connection, may_publish: Callable[[str], bool], *, legacy_acceptance: bool = False) -> None:
        """Share the run store transaction for approval and write reservation."""
        self.connection = connection
        self._may_publish = may_publish
        self._legacy_acceptance = legacy_acceptance
        self._active_undos: set[str] = set()
        self._rewind_paths: dict[str, str] = {}
        self._rewind: ContextVar[str | None] = ContextVar("rewind", default=None)

    @contextmanager
    def claim_rewind(self, identity: str, paths: set[str]) -> Iterator[None]:
        """Exclude other publishers between individual durable inverse reservations."""
        if paths.intersection(self._rewind_paths):
            raise ProjectProposalError("project_write_target_busy")
        self._rewind_paths.update(dict.fromkeys(paths, identity))
        token = self._rewind.set(identity)
        try:
            yield
        finally:
            self._rewind.reset(token)
            for key in paths:
                del self._rewind_paths[key]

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
                ProjectWriteAttempt.from_row((*binding.values(), *row[_BINDING_SIZE:-2], None, None, None, *upgraded),
                                             legacy_acceptance=True)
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
        connection.execute(PRE_UNDO_JOURNAL_SCHEMA)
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
    def migrate_undo_links(connection: sqlite3.Connection) -> None:
        """Preserve original receipts while separating local inverses from model dispatch uniqueness."""
        connection.execute("ALTER TABLE work_project_writes RENAME TO work_project_writes_before_undo")
        connection.execute(JOURNAL_SCHEMA)
        connection.execute(
            f"INSERT INTO work_project_writes ({PRE_UNDO_JOURNAL_COLUMNS}) "
            f"SELECT {PRE_UNDO_JOURNAL_COLUMNS} FROM work_project_writes_before_undo ORDER BY rowid",
        )
        connection.execute("DROP TABLE work_project_writes_before_undo")

    @staticmethod
    def add_recovery_acceptance(connection: sqlite3.Connection) -> None:
        """Expand acknowledgement custody without rewriting sealed write evidence."""
        columns = {column[1] for column in connection.execute("PRAGMA table_info(work_project_writes)")}
        if "acknowledged_custody" not in columns:
            connection.execute(f"ALTER TABLE work_project_writes ADD COLUMN {_CUSTODY_COLUMN}")
        if "acknowledged_observation_ref" not in columns:
            connection.execute(f"ALTER TABLE work_project_writes ADD COLUMN {_ACCEPTANCE_COLUMN}")
        connection.execute("DROP INDEX IF EXISTS work_project_writes_blocking_undo")

    @staticmethod
    def ensure_indexes(connection: sqlite3.Connection) -> None:
        """Protect new claims and retain any number of legacy recovery records per target."""
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS work_project_writes_model_dispatch "
            "ON work_project_writes(run_id, response_id, call_id, execution_revision) WHERE undo_of IS NULL",
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS work_project_writes_blocking_undo "
            f"ON work_project_writes(undo_of) WHERE undo_of IS NOT NULL AND {_BLOCKING_INVERSE}",
        )
        connection.execute("CREATE INDEX IF NOT EXISTS work_project_writes_undo_source ON work_project_writes(undo_of)")
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS work_project_writes_rewind ON work_project_writes(({_EVIDENCE_REWIND})) "
            f"WHERE {_EVIDENCE_REWIND} IS NOT NULL",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_evidence_undo_source "
            f"ON work_project_writes(({_EVIDENCE_UNDO_SOURCE}))",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_workspace_root "
            f"ON work_project_writes(({_EVIDENCE_WORKSPACE_ROOT}))",
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS work_project_writes_retained_root "
            f"ON work_project_writes(({_EVIDENCE_WORKSPACE_ROOT})) WHERE artifacts_cleaned_at IS NULL "
            f"AND {_RETAINED_DELETION} AND ({_DELETION_EVIDENCE})",
        )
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
        attempt = self._read_record(attempt_id)
        child = attempt
        visited = set()
        while child.undo_of:
            if child.id in visited:
                raise ProjectProposalError("project_write_journal_unavailable")
            visited.add(child.id)
            if child.rewind_id and not self.connection.execute(
                "SELECT 1 FROM work_rewinds, json_each(CASE WHEN json_valid(steps) THEN steps END) AS step "
                "WHERE work_rewinds.id=? AND conversation_id=? AND step.value=?",
                (child.rewind_id, child.conversation_id, child.id),
            ).fetchone():
                raise ProjectProposalError("project_write_journal_unavailable")
            source = self._read_record(child.undo_of)
            _validate_undo_pair(source, child)
            child = source
        if len(visited) > 2 and child.kind != "create":
            raise ProjectProposalError("project_write_journal_unavailable")
        return attempt

    def rewind_steps(self, identity: str, owner: str, state: str, raw: str) -> list[ProjectWriteAttempt]:
        """Match the entire ordered receipt against independently sealed inverse records."""
        try:
            ids = decode_storage_json(raw)
        except (TypeError, ValueError, RecursionError):
            raise ProjectProposalError("rewind_unavailable") from None
        if (state not in {"running", "saving", "completed", "interrupted", "retired"}
                or not isinstance(ids, list) or (not ids and state in {"saving", "completed", "retired"})):
            raise ProjectProposalError("rewind_unavailable")
        recorded = [key for key, in self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE {_EVIDENCE_REWIND}=? ORDER BY rowid", (identity,),
        )]
        if ids != recorded:
            raise ProjectProposalError("rewind_unavailable")
        steps = [self.get(key) for key in recorded]
        if any(step.rewind_id != identity or step.conversation_id != owner
               or (state in {"saving", "completed"} and step.status != "applied") for step in steps):
            raise ProjectProposalError("rewind_unavailable")
        return steps

    def _read_record(self, attempt_id: str) -> ProjectWriteAttempt:
        """Decode the row without following any inverse link."""
        columns = PRE_ACCEPTANCE_JOURNAL_COLUMNS if self._legacy_acceptance else JOURNAL_COLUMNS
        row = self.connection.execute(
            f"SELECT {columns} FROM work_project_writes WHERE id=?", (attempt_id,),
        ).fetchone()
        if row is None:
            raise ProjectProposalError("project_write_journal_unavailable")
        return ProjectWriteAttempt.from_row(row, legacy_acceptance=self._legacy_acceptance)

    def previous(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, execution_revision: int,
    ) -> ProjectWriteAttempt | None:
        """Find the existing attempt for this exact dispatch, including resolved ones."""
        row = self.connection.execute(
            f"SELECT {JOURNAL_COLUMNS} FROM work_project_writes WHERE run_id=? "
            "AND response_id=? AND call_id=? AND execution_revision=? AND undo_of IS NULL",
            (run_id, response_id, call_id, execution_revision),
        ).fetchone()
        if row is None:
            return None
        attempt = ProjectWriteAttempt.from_row(row)
        if attempt.conversation_id != conversation_id:
            raise ProjectProposalError("project_write_journal_unavailable")
        return attempt

    def _undo_blocks_source(self, source_id: str) -> bool:
        """Keep a source unavailable during an unresolved inverse or after it was applied."""
        return self.connection.execute(
            f"SELECT 1 FROM work_project_writes WHERE (undo_of=? OR {_EVIDENCE_UNDO_SOURCE}=?) "
            f"AND {_BLOCKING_INVERSE} LIMIT 1", (source_id, source_id),
        ).fetchone() is not None

    def find_undo(
        self, source_id: str, *, revision: str | None = None, attempt_id: str | None = None,
    ) -> ProjectWriteAttempt | None:
        """Find the latest linked inverse or the receipt for an exact review or attempt."""
        rows = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE (undo_of=? OR {_EVIDENCE_UNDO_SOURCE}=?) "
            "AND (? IS NULL OR id=?) ORDER BY rowid DESC",
            (source_id, source_id, attempt_id, attempt_id),
        )
        for (identity,) in rows:
            inverse = self.get(identity)
            if inverse.undo_of != source_id:
                raise ProjectProposalError("project_write_journal_unavailable")
            if revision is None or inverse.review_sha256 == revision:
                return inverse
        return None

    def public_undo_result(self, attempt: ProjectWriteAttempt) -> dict:
        """Project the original local inverse and any later restoration of its retained deletion."""
        result = attempt.public_undo_result()
        if attempt.kind == "delete":
            restoration = self.find_undo(attempt.id)
            if restoration is not None:
                result["restoration_result"] = restoration.public_undo_result()
        return result

    def require_undo_source(self, source: ProjectWriteAttempt) -> None:
        """Require an unchanged source receipt which is not already being reversed."""
        require_undo_source_eligibility(source, rewind=self._rewind.get() is not None)
        if self.get(source.id) != source or self.has_live_run(source) or self._undo_blocks_source(source.id):
            raise ProjectProposalError("project_undo_unavailable")

    def reserve_undo(
        self, source: ProjectWriteAttempt, *, base: ProjectTargetRevision | ProjectVacantRevision,
        review_sha256: str, security_sha256: str, artifact_id: str | None = None,
        result_sha256: str | None = None, replacement_identity: tuple | None = None,
        destination: ProjectVacantRevision | None = None, previous_undo_id: str | None = None,
    ) -> ProjectWriteAttempt:
        """Reserve an explicitly reviewed inverse independently of the original model dispatch."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.require_undo_source(source)
            previous = self.find_undo(source.id)
            if ((previous.id if previous is not None else None) != previous_undo_id
                    or self.find_undo(source.id, revision=review_sha256) is not None):
                raise ProjectProposalError("project_undo_review_changed")
            kind = _INVERSE_KINDS[source.kind]
            if (not isinstance(base, (ProjectTargetRevision, ProjectVacantRevision))
                    or (kind == "restore") != isinstance(base, ProjectVacantRevision)
                    or (kind == "rename") != isinstance(destination, ProjectVacantRevision)
                    or (kind != "rename" and destination is not None)):
                raise ProjectProposalError("proposal_scope_changed")
            target, destination_key = self.require_entries_available(base, destination)
            binding = {key: getattr(source, key) for key in _BINDING_FIELDS}
            binding.update(id=str(uuid4()), target_key=target)
            evidence = {
                "base": asdict(base),
                "approval_revision": source.approval_revision, "review_revision": source.review_revision,
                "review_sha256": review_sha256, "security_sha256": security_sha256,
                **({"kind": kind} if kind != "edit" else {}),
                **({"artifact_id": artifact_id} if artifact_id is not None else {}),
                **({"result_sha256": result_sha256, "replacement_identity": replacement_identity}
                   if kind in {"edit", "restore"} else {}),
                **({"destination": asdict(destination), "destination_key": destination_key}
                   if destination is not None else {}),
            }
            if kind in {"delete", "rename"} and (result_sha256 is not None or replacement_identity is not None):
                raise ProjectProposalError("project_write_stage_changed")
            if identity := self._rewind.get():
                if any(self._rewind_paths.get(key) != identity for key in (target, destination_key) if key):
                    raise ProjectProposalError("proposal_scope_changed")
                evidence["rewind_id"] = identity
                updated = self.connection.execute(
                    "UPDATE work_rewinds SET steps=json_insert(steps, '$[#]', ?) WHERE id=? AND state='running'",
                    (binding["id"], identity),
                )
                if not updated.rowcount:
                    raise ProjectProposalError("rewind_unavailable")
            return self._insert_attempt(binding, evidence, destination_key=destination_key, undo_of=source.id)

    @contextmanager
    def publishing_undo(self, attempt: ProjectWriteAttempt) -> Iterator[None]:
        """Protect a reserved local inverse from recovery while its publisher owns the handles."""
        if (attempt.undo_of is None or attempt.status != "pending"
                or attempt.id in self._active_undos or self.get(attempt.id) != attempt):
            raise ProjectProposalError("project_undo_unavailable")
        self._active_undos.add(attempt.id)
        try:
            yield
        finally:
            self._active_undos.discard(attempt.id)

    def _insert_attempt(
        self, binding: dict, evidence: dict, *, destination_key: str | None, undo_of: str | None = None,
    ) -> ProjectWriteAttempt:
        """Seal and validate the pending receipt within the caller's reservation transaction."""
        raw, checksum = _encode_evidence({
            **binding, **({"undo_of": undo_of} if undo_of is not None else {}), **evidence,
        })
        self.connection.execute(
            "INSERT INTO work_project_writes "
            "(id, conversation_id, run_id, segment_id, response_id, call_id, execution_revision, target_key, "
            "destination_key, undo_of, status, created_at, evidence, evidence_sha256) "
            "VALUES (:id, :conversation_id, :run_id, :segment_id, :response_id, :call_id, :execution_revision, "
            ":target_key, :destination_key, :undo_of, 'pending', :created_at, :evidence, :checksum)",
            {**binding, "destination_key": destination_key, "undo_of": undo_of,
             "created_at": _utc(), "evidence": raw, "checksum": checksum},
        )
        return self.get(binding["id"])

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
        if any(key in self._rewind_paths and self._rewind_paths[key] != self._rewind.get() for key in keys):
            raise ProjectProposalError("project_write_target_busy")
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
        security_sha256: str | None = None, checkpoint_entries: tuple[CheckpointEntry, ...] = (),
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
        elif (not _same_mode_and_attributes(staged_identity, base)
              or (security_sha256 is not None and not _valid_native_artifact_evidence(artifact_id, staged_identity, security_sha256))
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
        evidence = {
            "base": asdict(base),
            **({"result_sha256": staged_sha256, "replacement_identity": staged_identity} if not (deleting or renaming) else {}),
            "approval_revision": run["approval_revision"],
            "review_revision": review["revision"],
            "review_sha256": review["sha256"],
            **({"artifact_id": artifact_id} if artifact_id is not None else {}),
            **({"security_sha256": security_sha256} if security_sha256 is not None else {}),
            **({"kind": "create"} if creating else {}),
            **({"kind": "delete"} if deleting else {}),
            **({"kind": "rename", "destination_key": destination_key,
                "destination": asdict(proposal.destination)} if renaming else {}),
        }
        attempt = self._insert_attempt(binding, evidence, destination_key=destination_key)
        if run.get("file_checkpoint_version") == 1:
            try:
                reserve_checkpoint(self, run, attempt, proposal, checkpoint_entries)
            except sqlite3.Error:
                raise ProjectProposalError("project_checkpoint_unavailable") from None
        return attempt

    def unfinished(self) -> list[str]:
        """List recoverable attempts whose run can no longer be publishing a file."""
        return [identity for identity, run_id in self.connection.execute(
            f"SELECT id, run_id FROM work_project_writes WHERE {_UNRESOLVED} ORDER BY rowid",
        ) if identity not in self._active_undos and not self._may_publish(run_id)]

    def has_live_run(self, attempt: ProjectWriteAttempt) -> bool:
        """Check whether its model run or local inverse publisher still owns the attempt."""
        return attempt.id in self._active_undos or self._may_publish(attempt.run_id)

    def awaiting_artifact_cleanup(self) -> list[str]:
        """Find settled attempts still responsible for one or both private artifact names."""
        rows = self.connection.execute(
            "SELECT id, run_id FROM work_project_writes WHERE artifacts_cleaned_at IS NULL AND CASE WHEN json_valid(evidence) "
            "THEN json_type(evidence, '$.artifact_id') IS NOT NULL "
            "AND COALESCE(json_extract(evidence, '$.kind'), '') != 'restore' "
            "AND (status='unchanged' OR (status='applied' AND COALESCE(json_extract(evidence, '$.kind'), '') != 'delete') "
            f"OR (discard_requested_at IS NOT NULL AND {_RETAINED_DELETION} AND ({_DELETION_EVIDENCE}))) "
            "ELSE 0 END ORDER BY rowid",
        )
        return [identity for identity, run_id in rows if identity not in self._active_undos and not self._may_publish(run_id)]

    def retained_deletion_ids(
        self, root: str, *, offset: int, limit: int, include_resolved: bool = False,
    ) -> tuple[list[str], int | None]:
        """Page candidate deletion receipts for a selected root without interpreting their evidence."""
        custody = "" if include_resolved else "artifacts_cleaned_at IS NULL AND "
        rows = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE {custody}{_RETAINED_DELETION} "
            f"AND ({_DELETION_EVIDENCE}) AND {_EVIDENCE_WORKSPACE_ROOT}=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (root, limit + 1, offset),
        ).fetchall()
        return [identity for (identity,) in rows[:limit]], offset + limit if len(rows) > limit else None

    def retained_deletion(self, attempt_id: str, root: str) -> ProjectWriteAttempt | None:
        """Resolve an exact retained-delete receipt only within the selected root's recorded spelling."""
        row = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE id=? AND {_RETAINED_DELETION} "
            f"AND ({_DELETION_EVIDENCE}) AND {_EVIDENCE_WORKSPACE_ROOT}=?",
            (attempt_id, root),
        ).fetchone()
        return self.get(row[0]) if row is not None else None

    def workspace_recovery_ids(self, root: str, *, offset: int, limit: int, include_resolved: bool = False) -> tuple[list[str], int | None]:
        """Page unresolved recovery receipts within the selected root, independently of their owners."""
        unresolved = "" if include_resolved else f"{_UNRESOLVED} AND "
        rows = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE {unresolved}{_EVIDENCE_WORKSPACE_ROOT}=? "
            "ORDER BY rowid DESC LIMIT ? OFFSET ?", (root, limit + 1, offset),
        ).fetchall()
        return [identity for (identity,) in rows[:limit]], offset + limit if len(rows) > limit else None

    def workspace_attempt(self, attempt_id: str, root: str) -> ProjectWriteAttempt | None:
        """Resolve an exact scoped receipt, including a completed recovery decision."""
        row = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE id=? AND {_EVIDENCE_WORKSPACE_ROOT}=?", (attempt_id, root),
        ).fetchone()
        return self.get(attempt_id) if row is not None else None

    def retained_original_state(self, attempt: ProjectWriteAttempt) -> str:
        """Classify durable custody and block discard while an inverse might own the original."""
        if (self.get(attempt.id) != attempt or not _retained_deletion(attempt)
                or attempt.artifact_id is None):
            raise ProjectProposalError("project_write_recovery_changed")
        if attempt.artifacts_cleaned_at is not None:
            return "discarded"
        inverse = self.find_undo(attempt.id)
        if inverse is not None and inverse.status == "applied":
            return "restored"
        if attempt.acknowledged_custody == "missing" or (inverse is not None and inverse.acknowledged_custody == "missing"):
            return "original_missing"
        if self.has_live_run(attempt) or (inverse is not None and self.has_live_run(inverse)):
            return "busy"
        if self._undo_blocks_source(attempt.id):
            return "recovery_required"
        return "discard_pending" if attempt.discard_requested_at is not None else "retained"

    def request_retained_discard(self, attempt: ProjectWriteAttempt) -> ProjectWriteAttempt:
        """Persist explicit discard before deleting any verified retained original."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get(attempt.id)
            if (current != attempt
                    or self.retained_original_state(current) not in {"retained", "discard_pending", "discarded"}):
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
            if (current == attempt and eligible and current.kind != "restore"
                    and current.artifact_id is not None and current.artifacts_cleaned_at is None):
                self.connection.execute(
                    "UPDATE work_project_writes SET artifacts_cleaned_at=? WHERE id=?", (_utc(), current.id),
                )
                return self.get(current.id)
            return current

    def resolved_family(self, attempt: ProjectWriteAttempt, *, allow_retained: bool = True) -> tuple[str, ...]:
        """Find a completely settled, verified family with no outstanding artifact obligations."""
        identities = self._settled_family(attempt, allow_retained=allow_retained)
        if identities and self._checkpoint_retained_for_siblings(self.get(identities[0])):
            return ()
        return identities

    def checkpoint_settled(self, attempt: ProjectWriteAttempt) -> bool:
        """Check one forward write and its inverses without authorizing receipt deletion."""
        return attempt.undo_of is None and bool(self._settled_family(attempt, allow_retained=True))

    def _settled_family(self, attempt: ProjectWriteAttempt, *, allow_retained: bool) -> tuple[str, ...]:
        """Verify publication and custody before the caller evaluates shared checkpoint paths."""
        if self.get(attempt.id) != attempt:
            raise ProjectProposalError("project_write_recovery_changed")
        if attempt.target_key in self._rewind_paths or attempt.destination_key in self._rewind_paths:
            return ()
        root = attempt
        while root.undo_of is not None:
            root = self.get(root.undo_of)
        identities = []

        def collect(parent: ProjectWriteAttempt) -> bool:
            """Check all linked retries and restoration descendants before removing any record."""
            if parent.id in identities or self.has_live_run(parent):
                return False
            if parent.undo_of is not None and self.connection.execute(
                "SELECT 1 FROM work_checkpoint_entries WHERE attempt_id=?", (parent.id,),
            ).fetchone():
                raise ProjectProposalError("project_write_journal_unavailable")
            if not allow_retained and _retained_deletion(parent):
                return False
            accepted = parent.status == "needs_recovery" and parent.acknowledged_at is not None
            if parent.status not in {"applied", "unchanged", "conflicted"} and not accepted:
                return False
            identities.append(parent.id)
            children = [self.get(identity) for (identity,) in self.connection.execute(
                f"SELECT id FROM work_project_writes WHERE undo_of=? OR {_EVIDENCE_UNDO_SOURCE}=? ORDER BY rowid",
                (parent.id, parent.id),
            )]
            if any(child.undo_of != parent.id for child in children):
                raise ProjectProposalError("project_write_journal_unavailable")
            if (parent.discard_requested_at is not None
                    and any(child.status in {"pending", "applied", "needs_recovery"}
                            and child.acknowledged_custody != "present" for child in children)):
                return False
            if parent.artifact_id is not None and parent.kind != "restore" and parent.artifacts_cleaned_at is None:
                if _retained_deletion(parent):
                    consumed = parent.acknowledged_custody == "missing" or any(
                        child.kind == "restore" and (child.status == "applied" or child.acknowledged_custody == "missing")
                        for child in children
                    )
                else:
                    # Legacy creation acknowledgements already required a cleared stage.
                    consumed = accepted and (
                        parent.acknowledged_custody == "missing"
                        or (parent.kind == "create" and parent.acknowledged_observation_ref is None)
                    )
                if not consumed:
                    return False
            return all(collect(child) for child in children)

        if not collect(root) or attempt.id not in identities:
            return ()
        dispatch_ids = {identity for (identity,) in self.connection.execute(
            "SELECT id FROM work_project_writes WHERE run_id=? AND response_id=? AND call_id=? AND execution_revision=?",
            (root.run_id, root.response_id, root.call_id, root.execution_revision),
        )}
        if dispatch_ids != set(identities):
            raise ProjectProposalError("project_write_journal_unavailable")
        return tuple(identities)

    def _checkpoint_retained_for_siblings(self, root: ProjectWriteAttempt) -> bool:
        """Keep a first-state receipt while another forward write still uses either entry."""
        owned = checkpoint_keys_for_release(self, root)
        if not owned:
            return False
        for (other_id,) in self.connection.execute(
            "SELECT id FROM work_project_writes WHERE run_id=? AND undo_of IS NULL "
            "AND status IN ('pending', 'applied', 'needs_recovery') AND id<>?",
            (root.run_id, root.id),
        ):
            other = self.get(other_id)
            if any(path.casefold() in owned for path in other.affected_paths):
                return True
        return False

    def _remove_family(self, family: tuple[str, ...]) -> None:
        """Retire affected receipts atomically while preserving links to surviving families."""
        removed = set(family)
        rewinds = {self._read_record(key).rewind_id for key in family}
        updates = {}
        for identity in rewinds - {None}:
            row = self.connection.execute(
                "SELECT conversation_id, state, steps FROM work_rewinds WHERE id=?", (identity,),
            ).fetchone()
            if not row or row[1] not in {"completed", "interrupted", "retired"}:
                raise ProjectProposalError("project_write_recovery_changed")
            updates[identity] = [step.id for step in self.rewind_steps(identity, *row) if step.id not in removed]

        # Automatic cleanup may skip a damaged family and commit the rest of the transaction.
        for identity, remaining in updates.items():
            if remaining:
                self.connection.execute(
                    "UPDATE work_rewinds SET state='retired', steps=? WHERE id=?", (json.dumps(remaining), identity),
                )
            else:
                self.connection.execute("DELETE FROM work_rewinds WHERE id=?", (identity,))
        self.connection.executemany("DELETE FROM work_project_writes WHERE id=?", [(key,) for key in reversed(family)])

    def forget_resolved_family(
        self, attempt: ProjectWriteAttempt, expected_family: tuple[str, ...], *, allow_retained: bool = True,
    ) -> int:
        """Remove a reviewed family and release only its now-unused checkpoint owners."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            identities = self.resolved_family(attempt, allow_retained=allow_retained)
            if not identities or identities != expected_family:
                raise ProjectProposalError("project_write_recovery_changed")
            pending = [identities]
            removed = 0
            while pending:
                family = pending.pop()
                root = self.get(family[0])
                self._remove_family(family)
                removed += len(family)
                if root.status not in {"applied", "needs_recovery"}:
                    continue
                # A rename can release first states on two paths, including another rename's source.
                for path in root.affected_paths:
                    owner = self.connection.execute(
                        "SELECT attempt_id FROM work_checkpoint_entries WHERE run_id=? AND path_key=?",
                        (root.run_id, path.casefold()),
                    ).fetchone()
                    if owner:
                        source = self.get(owner[0])
                        if (source.run_id != root.run_id or source.conversation_id != root.conversation_id
                                or source.undo_of is not None or source.status != "applied"
                                or path.casefold() not in {item.casefold() for item in source.affected_paths}):
                            raise ProjectProposalError("project_write_journal_unavailable")
                        released = self.resolved_family(source, allow_retained=False)
                        if released and released not in pending:
                            pending.append(released)
            return removed

    def forget_resolved(self, owner_id: str, *, conversation: bool = False) -> None:
        """Remove settled history while keeping retained-original decisions independently replayable."""
        if not self.connection.in_transaction:
            raise ProjectProposalError("project_write_journal_unavailable")
        owner_column = "conversation_id" if conversation else "run_id"
        # Checkpoint-bearing runs need a verified deletion before any receipt can cascade.
        guard = (" AND NOT EXISTS (SELECT 1 FROM work_checkpoint_entries c "
                 "WHERE c.run_id=work_project_writes.run_id)") if conversation else ""
        rows = self.connection.execute(
            f"SELECT id FROM work_project_writes WHERE {owner_column}=? AND undo_of IS NULL{guard} ORDER BY rowid DESC",
            (owner_id,),
        ).fetchall()
        for (identity,) in rows:
            try:
                identities = self.resolved_family(self.get(identity), allow_retained=False)
                if identities:
                    self._remove_family(identities)
            except ProjectProposalError:
                continue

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
            if outcome in {"unchanged", "conflicted"}:
                self.connection.execute("DELETE FROM work_checkpoint_entries WHERE attempt_id=?", (attempt.id,))
            return self.get(attempt.id)

    def require_recovery_acknowledgement(
        self, attempt: ProjectWriteAttempt, target: ProjectTargetRevision,
    ) -> None:
        """Require the exact directory entry and the current recoverable attempt without reading the file."""
        if attempt.kind in {"rename", "restore"}:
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

    def require_recovery_acceptance(self, attempt: ProjectWriteAttempt, acceptance: ProjectRecoveryAcceptance) -> None:
        """Require the exact unsettled receipt and every reviewed directory entry before releasing restrictions."""
        current = self.get(attempt.id)
        if (current != attempt or current.status != "needs_recovery" or current.acknowledged_at is not None
                or self.has_live_run(current)):
            raise ProjectProposalError("project_write_recovery_changed")
        bases = (attempt.base, attempt.destination) if attempt.kind == "rename" else (attempt.base,)
        if attempt.artifact_id is None:
            valid_custody = acceptance.custody is None and acceptance.private_stamp is None
        else:
            valid_custody = (acceptance.custody in {"missing", "present"}
                             and (acceptance.private_stamp is None) == (acceptance.custody == "missing"))
        if not valid_custody or len(acceptance.entries) != len(bases):
            raise ProjectProposalError("project_write_recovery_changed")
        for entry, base in zip(acceptance.entries, bases, strict=True):
            if (_target_key(entry) != _target_key(base)
                    or (attempt.kind in {"edit", "create", "delete"} and entry.path != base.path)
                    or PurePosixPath(entry.path).parent != PurePosixPath(base.path).parent
                    or entry.workspace[0] != base.workspace[0] or entry.workspace[3:] != base.workspace[3:]
                    or entry.parents != base.parents or entry.policy != base.policy
                    or entry.workspace != acceptance.entries[0].workspace
                    or entry.kind not in {"vacant", "file", "directory"}
                    or (entry.stamp is None) != (entry.kind == "vacant")
                    or (entry.content_sha256 is not None and (entry.kind != "file" or not _digest(entry.content_sha256)))):
                raise ProjectProposalError("project_write_recovery_changed")

    def accept_recovery(self, attempt: ProjectWriteAttempt, acceptance: ProjectRecoveryAcceptance) -> ProjectWriteAttempt:
        """Persist acceptance and release all affected names without altering the verified write outcome."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.require_recovery_acceptance(attempt, acceptance)
            observation = acceptance.reference
            self.connection.execute(
                "UPDATE work_project_writes SET acknowledged_at=?, acknowledged_target_ref=?, "
                "acknowledged_custody=?, acknowledged_observation_ref=? WHERE id=?",
                (_utc(), _acceptance_ref(attempt.id, acceptance.custody, observation), acceptance.custody, observation, attempt.id),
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
        if attempt.kind == "restore":
            with WindowsProjectWrite(reader, base, attempt.artifact_id) as writer:
                return writer.inspect_restoration(attempt)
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
        if parked and attempt.security_sha256 is not None:
            try:
                with WindowsProjectWrite(reader, base, artifact_id) as writer:
                    writer.open_parked(security_sha256=attempt.security_sha256)
            except (OSError, ProjectReadError, ProjectProposalError) as exc:
                if isinstance(exc, ProjectTargetConflict) and exc.reason in _RECOVERY_SCOPE_CONFLICTS:
                    raise
                return "needs_recovery", "original_metadata_unverified"
        return "needs_recovery", "original_parked" if parked else "target_unverified"
    current = reader.read().revision
    if current.path != base.path or current.parents != base.parents:
        return "needs_recovery", "path_changed"
    if current.policy != base.policy:
        return "needs_recovery", "access_changed"
    if not parked:
        if (current.file_identity, current.content_sha256) == (base.file_identity, base.content_sha256):
            if attempt.security_sha256 is not None:
                try:
                    with WindowsProjectWrite(reader, base, artifact_id) as writer:
                        writer.open_edit_target()
                        if sha256(writer.original_security).hexdigest() != attempt.security_sha256:
                            return "needs_recovery", "original_metadata_unverified"
                        writer.check_scope()
                except (OSError, ProjectReadError, ProjectProposalError) as exc:
                    if isinstance(exc, ProjectTargetConflict) and exc.reason in _RECOVERY_SCOPE_CONFLICTS:
                        raise
                    return "needs_recovery", "original_metadata_unverified"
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
