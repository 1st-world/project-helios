"""Encode, validate, and preflight bounded Workspace change reviews for local storage.

Legacy single-file records are read as one edit without changing their sealed bytes.
"""

import json
import re
import stat
from codecs import BOM_UTF8
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path

from services.json_storage import decode_storage_json
from services.project_access import WORKSPACE_IGNORE_FILE, ProjectAccess
from services.project_proposal import (
    MAX_DIFF_BYTES, MAX_DIFF_INPUT_LINES, MAX_DIFF_ROWS, MAX_EDIT_BYTES, MAX_EDITS,
    MAX_PROPOSAL_RECORD_BYTES, PreparedProjectCreate, PreparedProjectDelete, PreparedProjectOperation,
    PreparedProjectProposal, PreparedProjectRename, ProjectEdit, ProjectProposalError, _review_diff,
    encode_project_edit, prepare_project_create, prepare_project_delete, prepare_project_rename, project_operation_kind,
    require_change_target, require_unselected_edit_target, verify_project_edit,
)
from services.project_target import MAX_TARGET_BYTES, ProjectTargetReader, ProjectTargetRevision, ProjectVacantRevision
from services.workspace_service import WorkspaceService


_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASE_FIELDS = {"path", "content_sha256", "workspace", "parents", "file_identity", "policy"}
_VACANT_FIELDS = {"path", "workspace", "parents", "policy"}
_EDIT_FIELDS = {"base", "edits", "result_sha256", "diff"}
_HUNK_FIELDS = {"old_start_line", "old_line_count", "new_start_line", "new_line_count", "lines"}
_LINE_KINDS = {"context", "added", "removed"}
_LINE_ENDINGS = {"lf", "crlf", "cr", "none"}


def _encode(value: object) -> bytes:
    """Keep the canonical UTF-8 representation used by the review checksum."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        raise ProjectProposalError("proposal_data_unavailable") from None


def _digest(value: object) -> bool:
    """Check a SHA-256 string before accepting it as review evidence."""
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _tuple_tree(value: object) -> object:
    """Restore nested filesystem identities serialized as JSON arrays."""
    return tuple(map(_tuple_tree, value)) if isinstance(value, list) else value


def _read_entry_evidence(data: dict) -> dict:
    """Restore the shared path, Workspace, parent chain, and policy evidence."""
    path = data["path"]
    if (not isinstance(path, str) or not path or "\\" in path or ":" in path or "\0" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        raise ValueError("Invalid target path.")
    workspace = data["workspace"]
    if (not isinstance(workspace, list) or len(workspace) != 6
            or not all(isinstance(item, str) and item for item in workspace[:2])
            or type(workspace[2]) is not int or workspace[2] < 0
            or not all(type(item) is bool for item in workspace[3:5])
            or not isinstance(workspace[5], list)
            or not isinstance(data["parents"], list) or not isinstance(data["policy"], list)):
        raise ValueError("Invalid target authority.")
    return {name: _tuple_tree(value) for name, value in data.items()}


def read_project_target_revision(data: object, *, current: bool = False) -> ProjectTargetRevision:
    """Recover typed existing-file evidence without consulting the filesystem."""
    if not isinstance(data, dict) or set(data) != _BASE_FIELDS or not _digest(data["content_sha256"]):
        raise ValueError("Invalid edit base.")
    identity = data["file_identity"]
    if (not isinstance(identity, list) or len(identity) != 6
            or not all(type(item) is int for item in identity[:2])):
        raise ValueError("Invalid file identity.")
    base = ProjectTargetRevision(**_read_entry_evidence(data))
    if current:
        _validate_current_entry(base)
    return base


def read_project_vacant_revision(data: object) -> ProjectVacantRevision:
    """Recover typed absence evidence without conflating it with an empty file."""
    if not isinstance(data, dict) or set(data) != _VACANT_FIELDS:
        raise ValueError("Invalid vacant base.")
    base = ProjectVacantRevision(**_read_entry_evidence(data))
    _validate_current_entry(base)
    return base


def _diff_rows(diff: dict, *, allow_empty: bool = False) -> int:
    """Validate counted physical lines before rendering them as exact reviewed changes."""
    if not isinstance(diff, dict) or set(diff) != {"hunks", "added_lines", "removed_lines"}:
        raise ValueError("Invalid review diff.")
    added = removed = rows = 0
    old_end = new_end = 1
    hunks = diff["hunks"]
    if not isinstance(hunks, list) or (not hunks and not allow_empty):
        raise ValueError("Missing review hunks.")
    for hunk in hunks:
        if not isinstance(hunk, dict) or set(hunk) != _HUNK_FIELDS:
            raise ValueError("Invalid review hunk.")
        old, new = hunk["old_start_line"], hunk["new_start_line"]
        old_count, new_count = hunk["old_line_count"], hunk["new_line_count"]
        if (not all(type(value) is int for value in (old, new, old_count, new_count))
                or old < old_end or new < new_end or min(old_count, new_count) < 0
                or max(old + old_count, new + new_count) > MAX_DIFF_INPUT_LINES + 1):
            raise ValueError("Invalid review coordinates.")
        old_end, new_end = old + old_count, new + new_count
        lines = hunk["lines"]
        if not isinstance(lines, list) or not lines:
            raise ValueError("Missing review lines.")
        if rows + len(lines) > MAX_DIFF_ROWS:
            raise ProjectProposalError("proposal_diff_limit")
        counts = dict.fromkeys(_LINE_KINDS, 0)
        for line in lines:
            if (not isinstance(line, dict) or set(line) != {"kind", "text", "ending"}
                    or line["kind"] not in _LINE_KINDS or line["ending"] not in _LINE_ENDINGS
                    or not isinstance(line["text"], str) or any(c in line["text"] for c in ("\r", "\n", "\0"))):
                raise ValueError("Invalid review line.")
            counts[line["kind"]] += 1
        if (old_count != counts["context"] + counts["removed"]
                or new_count != counts["context"] + counts["added"]
                or not counts["added"] + counts["removed"]):
            raise ValueError("Inconsistent review hunk.")
        added += counts["added"]
        removed += counts["removed"]
        rows += len(lines)
    if (type(diff["added_lines"]) is not int or type(diff["removed_lines"]) is not int
            or (diff["added_lines"], diff["removed_lines"]) != (added, removed)):
        raise ValueError("Inconsistent review totals.")
    return rows


def _read_edit(data: dict) -> PreparedProjectProposal:
    """Restore one bounded UTF-8 edit from a stored operation."""
    if (not isinstance(data, dict) or set(data) != _EDIT_FIELDS
            or not _digest(data["result_sha256"]) or not isinstance(data["edits"], list)
            or not 1 <= len(data["edits"]) <= MAX_EDITS):
        raise ValueError("Invalid edit operation.")
    return PreparedProjectProposal(
        read_project_target_revision(data["base"]), tuple(ProjectEdit.model_validate(item) for item in data["edits"]),
        data["result_sha256"], data["diff"],
    )


def _read_operation(item: dict, *, version: int) -> PreparedProjectOperation:
    """Decode a discriminated review operation using its exact field set."""
    if not isinstance(item, dict):
        raise ValueError("Invalid review operation.")
    kind = item.get("kind")
    if kind == "edit":
        return _read_edit({key: value for key, value in item.items() if key != "kind"})
    if version != 3:
        raise ValueError("Unsupported review operation.")
    if kind == "create" and set(item) == {"kind", "base", "content", "result_sha256", "diff"}:
        return PreparedProjectCreate(read_project_vacant_revision(item["base"]), item["content"],
                                     item["result_sha256"], item["diff"])
    if kind == "delete" and set(item) == {"kind", "base", "diff"}:
        return PreparedProjectDelete(read_project_target_revision(item["base"]), item["diff"])
    if kind == "rename" and set(item) == {"kind", "base", "destination", "byte_count", "diff"}:
        return PreparedProjectRename(read_project_target_revision(item["base"]),
                                     read_project_vacant_revision(item["destination"]), item["byte_count"], item["diff"])
    raise ValueError("Unsupported review operation.")


def _encode_operation(operation: PreparedProjectOperation) -> dict:
    """Preserve the sealed edit format and distinguish the additional operation kinds."""
    if isinstance(operation, PreparedProjectProposal):
        return {"kind": "edit", "base": asdict(operation.base), "result_sha256": operation.result_sha256,
                "edits": [edit.model_dump() for edit in operation.edits], "diff": operation.diff}
    if isinstance(operation, PreparedProjectCreate):
        return {"kind": "create", **asdict(operation)}
    if isinstance(operation, PreparedProjectDelete):
        return {"kind": "delete", **asdict(operation)}
    return {"kind": "rename", **asdict(operation)}


def project_operation_entries(operation: PreparedProjectOperation) -> tuple[ProjectTargetRevision | ProjectVacantRevision, ...]:
    """Require the expected present and absent evidence types for each operation."""
    if isinstance(operation, PreparedProjectCreate) and isinstance(operation.base, ProjectVacantRevision):
        return (operation.base,)
    if isinstance(operation, (PreparedProjectProposal, PreparedProjectDelete)) and isinstance(operation.base, ProjectTargetRevision):
        return (operation.base,)
    if (isinstance(operation, PreparedProjectRename) and isinstance(operation.base, ProjectTargetRevision)
            and isinstance(operation.destination, ProjectVacantRevision)):
        return operation.base, operation.destination
    raise ProjectProposalError("proposal_data_unavailable")


def _validate_current_entry(base: ProjectTargetRevision | ProjectVacantRevision) -> None:
    """Check the identity and policy structure required by the new operation format."""
    try:
        if ProjectAccess.normalize(base.path) != base.path or base.path == ".":
            raise ValueError
        root, session, revision, hidden, git, root_identity = base.workspace
        if (not isinstance(root, str) or not root or not isinstance(session, str) or not session
                or type(revision) is not int or revision < 0 or type(hidden) is not bool or git is not False
                or not isinstance(root_identity, tuple) or not root_identity or not isinstance(base.parents, tuple)
                or base.parents[:len(root_identity)] != root_identity
                or len(base.parents) != len(root_identity) + base.path.count("/")
                or any(not isinstance(pair, tuple) or len(pair) != 2 or
                       not all(type(value) is int and value >= 0 for value in pair) for pair in base.parents)):
            raise ValueError
        policy_hidden, policy_git, ((name, (version, digest)),) = base.policy
        if (policy_hidden is not hidden or policy_git is not False or name != WORKSPACE_IGNORE_FILE
                or (version is None and digest is not None)
                or (version is not None and (not isinstance(version, tuple) or len(version) != 5
                    or not all(type(value) is int for value in version) or not _digest(digest)))):
            raise ValueError
        if isinstance(base, ProjectTargetRevision):
            device, inode, created, mode, links, attributes = base.file_identity
            if (not _digest(base.content_sha256) or not all(type(value) is int and value >= 0
                    for value in (device, inode, mode, links, attributes)) or not stat.S_ISREG(mode)
                    or links != 1 or (created is not None and type(created) is not int)):
                raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ProjectProposalError("proposal_data_unavailable") from None


def _edit_cost(operation: PreparedProjectProposal) -> tuple[int, int]:
    """Validate the original ordered replacement recipe and count its shared budget."""
    if not operation.edits or not _digest(operation.result_sha256) or operation.result_sha256 == operation.base.content_sha256:
        raise ProjectProposalError("proposal_data_unavailable")
    if len(operation.edits) > MAX_EDITS:
        raise ProjectProposalError("proposal_edit_limit")
    previous_start = -1
    previous_end = byte_count = 0
    for edit in operation.edits:
        expected, replacement = encode_project_edit(edit)
        if edit.byte_start <= previous_start or edit.byte_start < previous_end:
            raise ProjectProposalError("proposal_edit_order")
        previous_start = edit.byte_start
        previous_end = edit.byte_start + len(expected)
        byte_count += len(expected) + len(replacement)
        if byte_count > MAX_EDIT_BYTES:
            raise ProjectProposalError("proposal_edit_limit")
    return len(operation.edits), byte_count


def _deleted_text(operation: PreparedProjectDelete) -> bytes:
    """Recover the exact complete deletion review, including physical line endings."""
    endings = {"lf": b"\n", "crlf": b"\r\n", "cr": b"\r", "none": b""}
    data = b"".join(line["text"].encode("utf-8") + endings[line["ending"]]
                    for hunk in operation.diff["hunks"] for line in hunk["lines"])
    if len(data) > MAX_EDIT_BYTES:
        raise ProjectProposalError("proposal_edit_limit")
    require_change_target(operation.base.path, data)
    if (sha256(data).hexdigest() != operation.base.content_sha256
            or _review_diff(data, b"") != operation.diff):
        raise ProjectProposalError("proposal_data_unavailable")
    return data


def project_review_fields(operation: PreparedProjectOperation) -> dict:
    """Project one exact review for pending and historical display without disclosing target evidence."""
    fields = {"path": operation.base.path, **operation.diff}
    if isinstance(operation, PreparedProjectProposal):
        return fields
    fields["operation"] = project_operation_kind(operation)
    if isinstance(operation, PreparedProjectRename):
        return {**fields, "destination": operation.destination.path, "byte_count": operation.byte_count}
    data = operation.content.encode("utf-8") if isinstance(operation, PreparedProjectCreate) else _deleted_text(operation)
    return {**fields, "byte_count": len(data), "has_bom": data.startswith(BOM_UTF8)}


def _operation_cost(operation: PreparedProjectOperation) -> tuple[int, int]:
    """Validate operation-specific review evidence and count its shared budget."""
    if isinstance(operation, PreparedProjectProposal):
        return _edit_cost(operation)
    if isinstance(operation, PreparedProjectCreate):
        if prepare_project_create(operation.base, operation.content) != operation:
            raise ProjectProposalError("proposal_data_unavailable")
        return 1, len(operation.content.encode("utf-8"))
    if isinstance(operation, PreparedProjectDelete):
        return 1, len(_deleted_text(operation))
    if isinstance(operation, PreparedProjectRename):
        require_change_target(operation.base.path, b"")
        require_change_target(operation.destination.path, b"")
        if (type(operation.byte_count) is not int or not 0 <= operation.byte_count <= MAX_TARGET_BYTES
                or operation.base.policy != operation.destination.policy or operation.diff != _review_diff(b"", b"")):
            raise ProjectProposalError("proposal_data_unavailable")
        return 1, 0
    raise ProjectProposalError("proposal_data_unavailable")


@dataclass(frozen=True)
class ProjectChangeSet:
    """Keep ordered, disjoint file changes under one Workspace and review budget."""

    operations: tuple[PreparedProjectOperation, ...] = field(repr=False)

    def _validate(self, *, new_record: bool) -> None:
        """Reject aliases, mixed Workspace bindings, and unreviewable cumulative size."""
        if not 1 <= len(self.operations) <= MAX_EDITS:
            raise ProjectProposalError("proposal_edit_limit")
        targets, files = set(), set()
        edits = edit_bytes = diff_rows = diff_bytes = 0
        first = project_operation_entries(self.operations[0])[0]
        workspace, policy = first.workspace, first.policy
        expanded = any(not isinstance(operation, PreparedProjectProposal) for operation in self.operations)
        for operation in self.operations:
            for base in project_operation_entries(operation):
                if expanded:
                    _validate_current_entry(base)
                # Previously saved edit-only reviews may describe distinct case-sensitive files.
                path = base.path.casefold() if new_record else base.path
                if (base.workspace != workspace or path in targets or (new_record and base.policy != policy)):
                    raise ProjectProposalError("proposal_scope_changed")
                targets.add(path)
                if isinstance(base, ProjectTargetRevision):
                    identity = base.file_identity[:2]
                    if identity in files:
                        raise ProjectProposalError("proposal_scope_changed")
                    files.add(identity)
            if expanded and isinstance(operation, PreparedProjectProposal):
                require_change_target(operation.base.path, b"")
            try:
                diff_rows += _diff_rows(operation.diff, allow_empty=not isinstance(operation, PreparedProjectProposal))
                diff_bytes += len(_encode(operation.diff))
                if diff_rows > MAX_DIFF_ROWS or diff_bytes > MAX_DIFF_BYTES:
                    raise ProjectProposalError("proposal_diff_limit")
                count, byte_count = _operation_cost(operation)
            except ProjectProposalError:
                raise
            except (TypeError, ValueError):
                raise ProjectProposalError("proposal_data_unavailable") from None
            edits += count
            edit_bytes += byte_count
            if edits > MAX_EDITS or edit_bytes > MAX_EDIT_BYTES:
                raise ProjectProposalError("proposal_edit_limit")

    def encode(self) -> bytes:
        """Serialize the ordered operations without including a second copy of the source bytes."""
        self._validate(new_record=True)
        version = 2 if all(isinstance(item, PreparedProjectProposal) for item in self.operations) else 3
        data = {"version": version, "operations": [_encode_operation(item) for item in self.operations]}
        payload = _encode(data)
        if len(payload) > MAX_PROPOSAL_RECORD_BYTES:
            raise ProjectProposalError("proposal_record_limit")
        return payload

    @classmethod
    def from_saved(cls, payload: str, digest: str) -> "ProjectChangeSet":
        """Verify the original checksum before decoding a supported private record."""
        try:
            encoded = payload.encode("utf-8")
            if not encoded or len(encoded) > MAX_PROPOSAL_RECORD_BYTES or sha256(encoded).hexdigest() != digest:
                raise ValueError("Invalid review checksum.")
            data = decode_storage_json(payload)
            if not isinstance(data, dict) or type(data.get("version")) is not int:
                raise ValueError("Invalid review record.")
            if data["version"] == 1:
                operations = [_read_edit({key: value for key, value in data.items() if key != "version"})]
            else:
                if (data["version"] not in {2, 3} or set(data) != {"version", "operations"}
                        or not isinstance(data["operations"], list) or not 1 <= len(data["operations"]) <= MAX_EDITS):
                    raise ValueError("Unsupported review record.")
                operations = [_read_operation(item, version=data["version"]) for item in data["operations"]]
                if data["version"] == 3 and all(isinstance(item, PreparedProjectProposal) for item in operations):
                    raise ValueError("Missing expanded review operation.")
            changes = cls(tuple(operations))
            changes._validate(new_record=data["version"] == 3)
            return changes
        except (AttributeError, RecursionError, TypeError, ValueError, OverflowError):
            raise ProjectProposalError("proposal_data_unavailable") from None


def verify_project_change_set(
    workspace: WorkspaceService, protected: list[Path], changes: ProjectChangeSet, *,
    selected_files: list[str] | None = None,
) -> tuple[bytes | None, ...]:
    """Preflight every member and return exact resulting bytes or absence, without writing files."""
    changes.encode()
    results = []
    for operation in changes.operations:
        if isinstance(operation, PreparedProjectProposal):
            results.append(verify_project_edit(workspace, protected, operation, selected_files=selected_files, workspace_scope=True))
            continue
        reader = ProjectTargetReader(workspace, operation.base.path, protected)
        require_unselected_edit_target(workspace, reader.root / operation.base.path, selected_files or [])
        if isinstance(operation, PreparedProjectCreate):
            reader.verify_absence(operation.base)
            verified = prepare_project_create(operation.base, operation.content)
            result = operation.content.encode("utf-8")
        else:
            target = reader.verify(operation.base)
            if isinstance(operation, PreparedProjectDelete):
                verified = prepare_project_delete(target)
                result = None
            else:
                destination = ProjectTargetReader(workspace, operation.destination.path, protected)
                destination.verify_absence(operation.destination)
                require_unselected_edit_target(workspace, destination.root / operation.destination.path, selected_files or [])
                verified = prepare_project_rename(target, operation.destination)
                result = target.data
        if verified != operation:
            raise ProjectProposalError("proposal_review_mismatch")
        results.append(result)
    return tuple(results)
