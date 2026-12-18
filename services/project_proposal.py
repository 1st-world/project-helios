"""Validate bounded edits against a captured Workspace file and build a lossless review diff.

The proposal contains private verification evidence and can be prepared without writing the target.
"""

import codecs
import json
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from services.attachment_service import AttachmentService
from services.local_work import check_local_cancelled
from services.project_access import WORKSPACE_IGNORE_FILE, ProjectReadError
from services.project_target import (
    MAX_TARGET_BYTES, ProjectTargetReader, ProjectTargetRevision, ProjectTargetSnapshot, ProjectVacantRevision,
)
from services.workspace_service import WorkspaceAccessError, WorkspaceService


MAX_EDITS = 16
MAX_EDIT_BYTES = 64 * 1024
MAX_DIFF_INPUT_LINES = 4096
MAX_DIFF_ROWS = 1200
MAX_DIFF_BYTES = 128 * 1024
MAX_PROPOSAL_RECORD_BYTES = 256 * 1024
_NEWLINE = re.compile(rb"\r\n|\r|\n")
_ENDINGS = {b"\r\n": "crlf", b"\r": "cr", b"\n": "lf"}


class ProjectEdit(BaseModel):
    """Replace one exact UTF-8 anchor at a byte offset in the captured file."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    byte_start: int = Field(ge=0, le=MAX_TARGET_BYTES)
    expected: str = Field(max_length=MAX_EDIT_BYTES, repr=False)
    replacement: str = Field(max_length=MAX_EDIT_BYTES, repr=False)


class ProjectProposalInput(BaseModel):
    """Accept a captured base reference and an ordered set of exact replacements."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    base_ref: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    edits: list[ProjectEdit] = Field(min_length=1, max_length=MAX_EDITS, repr=False)


class ProjectCreateInput(BaseModel):
    """Accept the prospective file name and exact new UTF-8 text."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    path: str = Field(min_length=1)
    content: str = Field(max_length=MAX_EDIT_BYTES, repr=False)


class ProjectDeleteInput(BaseModel):
    """Accept only a previously issued reference to the file proposed for deletion."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    base_ref: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


class ProjectRenameInput(ProjectDeleteInput):
    """Bind a previously read original to a prospective vacant destination."""

    destination: str = Field(min_length=1)


class ProjectProposalError(ValueError):
    """Reject invalid or unverifiable work using content-free diagnostics."""

    def __init__(self, code: str) -> None:
        """Keep one stable proposal error code without preserving user or model content."""
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PreparedProjectProposal:
    """Keep the exact normalized edits, digests, and review projection as one artifact."""

    base: ProjectTargetRevision = field(repr=False)
    edits: tuple[ProjectEdit, ...] = field(repr=False)
    result_sha256: str
    diff: dict = field(repr=False)


@dataclass(frozen=True)
class PreparedProjectCreate:
    """Review exact UTF-8 content to be placed at a verified vacant name."""

    base: ProjectVacantRevision = field(repr=False)
    content: str = field(repr=False)
    result_sha256: str
    diff: dict = field(repr=False)


@dataclass(frozen=True)
class PreparedProjectDelete:
    """Review the removal of the exact existing file and its complete text."""

    base: ProjectTargetRevision = field(repr=False)
    diff: dict = field(repr=False)


@dataclass(frozen=True)
class PreparedProjectRename:
    """Review the transfer of an unchanged file to a verified vacant name."""

    base: ProjectTargetRevision = field(repr=False)
    destination: ProjectVacantRevision = field(repr=False)
    byte_count: int
    diff: dict = field(repr=False)


PreparedProjectOperation = PreparedProjectProposal | PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename


def project_operation_kind(operation: PreparedProjectOperation) -> str:
    """Identify the operation in transport and historical review contracts."""
    return {
        PreparedProjectProposal: "edit", PreparedProjectCreate: "create",
        PreparedProjectDelete: "delete", PreparedProjectRename: "rename",
    }[type(operation)]


def require_editable_text(path: str, data: bytes) -> None:
    """Exclude recognized non-text formats even when their bytes decode as UTF-8."""
    extension = Path(path).suffix.lower()
    if (extension in AttachmentService.OFFICE_EXTENSIONS | AttachmentService.IMAGE_EXTENSIONS
            | AttachmentService.UNSUPPORTED_EXTENSIONS | {".pdf"} or data.startswith(b"%PDF-")):
        raise ProjectProposalError("project_edit_unsupported_format")


def require_change_target(path: str, data: bytes) -> None:
    """Protect the root policy and apply the current bounded text operation policy."""
    if path.casefold() == WORKSPACE_IGNORE_FILE:
        raise ProjectProposalError("proposal_policy_target")
    require_editable_text(path, data)


def _require_change_source(target: ProjectTargetSnapshot) -> None:
    """Verify the exact bounded UTF-8 source used by delete and rename reviews."""
    if len(target.data) > MAX_TARGET_BYTES or sha256(target.data).hexdigest() != target.revision.content_sha256:
        raise ProjectProposalError("proposal_base_mismatch")
    if b"\0" in target.data:
        raise ProjectProposalError("proposal_invalid_text")
    try:
        target.data.decode("utf-8-sig")
    except UnicodeError:
        raise ProjectProposalError("proposal_invalid_text") from None
    require_change_target(target.revision.path, target.data)


def encode_project_edit(edit: ProjectEdit) -> tuple[bytes, bytes]:
    """Encode the exact anchor and replacement as UTF-8 text without NUL bytes."""
    try:
        expected = edit.expected.encode("utf-8")
        replacement = edit.replacement.encode("utf-8")
    except UnicodeError:
        raise ProjectProposalError("proposal_invalid_text") from None
    if b"\0" in expected or b"\0" in replacement:
        raise ProjectProposalError("proposal_invalid_text")
    return expected, replacement


def _diff_line(kind: str, line: bytes) -> dict:
    """Describe one physical line while keeping its ending visible to the reviewer."""
    ending = b"\r\n" if line.endswith(b"\r\n") else line[-1:]
    if ending in _ENDINGS:
        return {"kind": kind, "text": line[:-len(ending)].decode("utf-8"), "ending": _ENDINGS[ending]}
    return {"kind": kind, "text": line.decode("utf-8"), "ending": "none"}


def _physical_lines(data: bytes) -> list[bytes]:
    """Bound line comparison work before allocating a list of complete lines."""
    endings = data.count(b"\r") + data.count(b"\n") - data.count(b"\r\n")
    if endings + bool(data and data[-1:] not in (b"\r", b"\n")) > MAX_DIFF_INPUT_LINES:
        raise ProjectProposalError("proposal_diff_limit")
    return data.splitlines(keepends=True)


def _review_diff(before: bytes, after: bytes) -> dict:
    """Compare complete lines locally and reject a diff that would require truncation."""
    original, proposed = _physical_lines(before), _physical_lines(after)
    hunks = []
    added = removed = rows = 0
    for group in SequenceMatcher(None, original, proposed).get_grouped_opcodes(3):
        check_local_cancelled()
        _, old_start, _, new_start, _ = group[0]
        _, _, old_end, _, new_end = group[-1]
        lines = []
        for action, first, last, begin, end in group:
            rows += (last - first) + (end - begin if action != "equal" else 0)
            if rows > MAX_DIFF_ROWS:
                raise ProjectProposalError("proposal_diff_limit")
            if action == "equal":
                lines.extend(_diff_line("context", line) for line in original[first:last])
            else:
                lines.extend(_diff_line("removed", line) for line in original[first:last])
                lines.extend(_diff_line("added", line) for line in proposed[begin:end])
                removed += last - first
                added += end - begin
        hunks.append({"old_start_line": old_start + 1, "old_line_count": old_end - old_start,
                      "new_start_line": new_start + 1, "new_line_count": new_end - new_start, "lines": lines})
    diff = {"added_lines": added, "removed_lines": removed, "hunks": hunks}
    if len(json.dumps(diff, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_DIFF_BYTES:
        raise ProjectProposalError("proposal_diff_limit")
    return diff


def _replay_project_edits(
    target: ProjectTargetSnapshot, entries: tuple[ProjectEdit, ...], *, normalize_endings: bool,
) -> tuple[bytes, tuple[ProjectEdit, ...]]:
    """Validate and replay exact byte edits, normalizing new input only at review creation."""
    before = target.data
    if len(before) > MAX_TARGET_BYTES or sha256(before).hexdigest() != target.revision.content_sha256:
        raise ProjectProposalError("proposal_base_mismatch")
    if target.revision.path.casefold() == WORKSPACE_IGNORE_FILE:
        raise ProjectProposalError("proposal_policy_target")
    bom = len(codecs.BOM_UTF8) if target.has_bom else 0
    if not 1 <= len(entries) <= MAX_EDITS:
        raise ProjectProposalError("proposal_edit_limit")
    newline = {"lf": b"\n", "crlf": b"\r\n", "cr": b"\r"}.get(target.line_endings) if normalize_endings else None
    parts = [before[:bom]]
    end = bom
    total = 0
    normalized = []
    for edit in entries:
        check_local_cancelled()
        expected, replacement = encode_project_edit(edit)
        if newline is not None:
            replacement = _NEWLINE.sub(lambda _: newline, replacement)
            edit = edit.model_copy(update={"replacement": replacement.decode("utf-8")})
        total += len(expected) + len(replacement)
        if total > MAX_EDIT_BYTES:
            raise ProjectProposalError("proposal_edit_limit")
        start = edit.byte_start
        stop = start + len(expected)
        if start < end:
            raise ProjectProposalError("proposal_edit_order")
        if any(boundary > bom and before[boundary - 1:boundary + 1] == b"\r\n" for boundary in (start, stop)):
            raise ProjectProposalError("proposal_anchor_mismatch")
        if expected:
            if not before.startswith(expected, start):
                raise ProjectProposalError("proposal_anchor_mismatch")
            if before.find(expected, bom) != start or before.find(expected, start + 1) >= 0:
                raise ProjectProposalError("proposal_anchor_ambiguous")
        elif start != bom or before[bom:] or len(entries) != 1:
            raise ProjectProposalError("proposal_anchor_mismatch")
        parts.extend((before[end:start], replacement))
        end = stop
        normalized.append(edit)
    after = b"".join((*parts, before[end:]))
    if len(after) > MAX_TARGET_BYTES:
        raise ProjectProposalError("proposal_edit_limit")
    if after.startswith(codecs.BOM_UTF8) != target.has_bom:
        raise ProjectProposalError("proposal_invalid_text")
    if after == before:
        raise ProjectProposalError("proposal_no_changes")
    return after, tuple(normalized)


def prepare_project_proposal(target: ProjectTargetSnapshot, edits: ProjectProposalInput) -> PreparedProjectProposal:
    """Verify every replacement and build a complete review artifact from the resulting bytes."""
    if edits.base_ref != target.revision.reference:
        raise ProjectProposalError("proposal_base_mismatch")
    after, normalized = _replay_project_edits(target, tuple(edits.edits), normalize_endings=True)
    bom = len(codecs.BOM_UTF8) if target.has_bom else 0
    return PreparedProjectProposal(target.revision, normalized, sha256(after).hexdigest(),
                                   _review_diff(target.data[bom:], after[bom:]))


def prepare_project_create(base: ProjectVacantRevision, content: str) -> PreparedProjectCreate:
    """Build a complete creation review, including empty files and any explicit UTF-8 BOM."""
    if not isinstance(content, str):
        raise ProjectProposalError("proposal_invalid_text")
    if len(content) > MAX_EDIT_BYTES:
        raise ProjectProposalError("proposal_edit_limit")
    try:
        data = content.encode("utf-8")
    except UnicodeError:
        raise ProjectProposalError("proposal_invalid_text") from None
    if b"\0" in data:
        raise ProjectProposalError("proposal_invalid_text")
    if len(data) > MAX_EDIT_BYTES:
        raise ProjectProposalError("proposal_edit_limit")
    require_change_target(base.path, data)
    return PreparedProjectCreate(base, content, sha256(data).hexdigest(), _review_diff(b"", data))


def prepare_project_delete(target: ProjectTargetSnapshot) -> PreparedProjectDelete:
    """Build a complete deletion review within the shared text and diff budgets."""
    _require_change_source(target)
    if len(target.data) > MAX_EDIT_BYTES:
        raise ProjectProposalError("proposal_edit_limit")
    return PreparedProjectDelete(target.revision, _review_diff(target.data, b""))


def prepare_project_rename(target: ProjectTargetSnapshot, destination: ProjectVacantRevision) -> PreparedProjectRename:
    """Review an unchanged existing file and its distinct vacant destination in the same Workspace."""
    _require_change_source(target)
    require_change_target(destination.path, target.data)
    if (target.revision.workspace != destination.workspace or target.revision.policy != destination.policy
            or target.revision.path.casefold() == destination.path.casefold()):
        raise ProjectProposalError("proposal_scope_changed")
    return PreparedProjectRename(target.revision, destination, len(target.data), _review_diff(b"", b""))


def verify_project_edit(
    workspace: WorkspaceService, protected: list[Path], proposal: PreparedProjectProposal, *,
    selected_files: list[str] | None = None, workspace_scope: bool = False,
) -> bytes:
    """Reopen the approved target and reconstruct the exact reviewed replacement in memory."""
    reader = ProjectTargetReader(workspace, proposal.base.path, protected)
    target = reader.verify(proposal.base)
    if workspace_scope:
        require_change_target(target.revision.path, target.data)
    require_unselected_edit_target(workspace, reader.root / target.revision.path, selected_files or [])
    after, _ = _replay_project_edits(target, proposal.edits, normalize_endings=False)
    if sha256(after).hexdigest() != proposal.result_sha256:
        raise ProjectProposalError("proposal_result_mismatch")
    bom = len(codecs.BOM_UTF8) if target.has_bom else 0
    if _review_diff(target.data[bom:], after[bom:]) != proposal.diff:
        raise ProjectProposalError("proposal_review_mismatch")
    return after


def require_unselected_edit_target(workspace: WorkspaceService, target: Path, selected_files: list[str]) -> None:
    """Keep live edits separate from files explicitly selected as fixed inputs."""
    try:
        if any(workspace._resolve(path) == target for path in selected_files):
            raise ProjectProposalError("project_write_selected_input")
    except WorkspaceAccessError:
        raise ProjectProposalError("project_write_selected_input_unavailable") from None


def proposal_freshness(expected: ProjectTargetRevision, workspace: WorkspaceService,
                       protected: list[Path]) -> tuple[str, str | None]:
    """Compare persisted target evidence with current authorized bytes without writing the file."""
    if (expected.workspace[1:3] != (workspace.session_id, workspace.revision)
            or not expected.matches_saved_scope(workspace.root, workspace.read_options)):
        return "stale", "workspace_changed"
    try:
        ProjectTargetReader(workspace, expected.path, protected).verify(expected)
    except ProjectReadError as exc:
        reason = exc.reason or exc.code
        status = "unavailable" if reason in {"target_unavailable", "workspace_required", "file_identity_unavailable"} else "stale"
        return status, reason
    except OSError:
        return "unavailable", "target_unavailable"
    return "ready", None
