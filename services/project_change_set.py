"""Encode and validate bounded, ordered Workspace edit reviews for local storage.

Legacy single-file records are read as one edit without changing their sealed bytes.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from hashlib import sha256

from services.json_storage import decode_storage_json
from services.project_proposal import (
    MAX_DIFF_BYTES, MAX_DIFF_INPUT_LINES, MAX_DIFF_ROWS, MAX_EDIT_BYTES, MAX_EDITS,
    MAX_PROPOSAL_RECORD_BYTES, PreparedProjectProposal, ProjectEdit, ProjectProposalError, encode_project_edit,
)
from services.project_target import ProjectTargetRevision


_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASE_FIELDS = {"path", "content_sha256", "workspace", "parents", "file_identity", "policy"}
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


def read_project_target_revision(data: object) -> ProjectTargetRevision:
    """Recover typed target evidence without consulting the current filesystem."""
    if not isinstance(data, dict) or set(data) != _BASE_FIELDS:
        raise ValueError("Invalid edit base.")
    path = data["path"]
    if (not isinstance(path, str) or not path or "\\" in path or ":" in path or "\0" in path
            or any(part in {"", ".", ".."} for part in path.split("/")) or not _digest(data["content_sha256"])):
        raise ValueError("Invalid edit path or digest.")
    workspace, identity = data["workspace"], data["file_identity"]
    if (not isinstance(workspace, list) or len(workspace) != 6
            or not all(isinstance(item, str) and item for item in workspace[:2])
            or type(workspace[2]) is not int or workspace[2] < 0
            or not all(type(item) is bool for item in workspace[3:5])
            or not isinstance(workspace[5], list)
            or not isinstance(identity, list) or len(identity) != 6
            or not all(type(item) is int for item in identity[:2])
            or not isinstance(data["parents"], list) or not isinstance(data["policy"], list)):
        raise ValueError("Invalid edit authority.")
    return ProjectTargetRevision(**{name: _tuple_tree(value) for name, value in data.items()})


def _diff_rows(diff: dict) -> int:
    """Validate counted physical lines before rendering them as exact reviewed changes."""
    if not isinstance(diff, dict) or set(diff) != {"hunks", "added_lines", "removed_lines"}:
        raise ValueError("Invalid review diff.")
    added = removed = rows = 0
    old_end = new_end = 1
    hunks = diff["hunks"]
    if not isinstance(hunks, list) or not hunks:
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


@dataclass(frozen=True)
class ProjectChangeSet:
    """Keep an ordered edit list within one verified Workspace and one review budget."""

    operations: tuple[PreparedProjectProposal, ...] = field(repr=False)

    def _validate(self, *, new_record: bool) -> None:
        """Reject aliases, mixed Workspace bindings, and unreviewable cumulative size."""
        if not 1 <= len(self.operations) <= MAX_EDITS:
            raise ProjectProposalError("proposal_edit_limit")
        targets, files = set(), set()
        edits = edit_bytes = diff_rows = diff_bytes = 0
        workspace = self.operations[0].base.workspace
        for operation in self.operations:
            base = operation.base
            # Previously saved reviews may describe distinct case-sensitive files.
            path = base.path.casefold() if new_record else base.path
            identity = base.file_identity[:2]
            if base.workspace != workspace or path in targets or identity in files:
                raise ProjectProposalError("proposal_scope_changed")
            if not operation.edits or not _digest(operation.result_sha256) or operation.result_sha256 == base.content_sha256:
                raise ProjectProposalError("proposal_data_unavailable")
            targets.add(path)
            files.add(identity)
            edits += len(operation.edits)
            if edits > MAX_EDITS:
                raise ProjectProposalError("proposal_edit_limit")
            previous_start = -1
            previous_end = 0
            for edit in operation.edits:
                expected, replacement = encode_project_edit(edit)
                if edit.byte_start <= previous_start or edit.byte_start < previous_end:
                    raise ProjectProposalError("proposal_edit_order")
                previous_start = edit.byte_start
                previous_end = edit.byte_start + len(expected)
                edit_bytes += len(expected) + len(replacement)
                if edit_bytes > MAX_EDIT_BYTES:
                    raise ProjectProposalError("proposal_edit_limit")
            try:
                diff_rows += _diff_rows(operation.diff)
            except (TypeError, ValueError):
                raise ProjectProposalError("proposal_data_unavailable") from None
            diff_bytes += len(_encode(operation.diff))
            if diff_rows > MAX_DIFF_ROWS or diff_bytes > MAX_DIFF_BYTES:
                raise ProjectProposalError("proposal_diff_limit")

    def encode(self) -> bytes:
        """Serialize the ordered operations without including a second copy of the source bytes."""
        self._validate(new_record=True)
        data = {"version": 2, "operations": [
            {"kind": "edit", "base": asdict(item.base), "result_sha256": item.result_sha256,
             "edits": [edit.model_dump() for edit in item.edits], "diff": item.diff}
            for item in self.operations
        ]}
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
                if (data["version"] != 2 or set(data) != {"version", "operations"}
                        or not isinstance(data["operations"], list) or not 1 <= len(data["operations"]) <= MAX_EDITS):
                    raise ValueError("Unsupported review record.")
                operations = []
                for item in data["operations"]:
                    if not isinstance(item, dict) or item.get("kind") != "edit":
                        raise ValueError("Unsupported review operation.")
                    operations.append(_read_edit({key: value for key, value in item.items() if key != "kind"}))
            changes = cls(tuple(operations))
            changes._validate(new_record=False)
            return changes
        except (AttributeError, RecursionError, TypeError, ValueError):
            raise ProjectProposalError("proposal_data_unavailable") from None
