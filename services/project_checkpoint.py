"""Capture private, pre-publication Workspace entries for conversation checkpoints.

These candidates describe the instant before an operation. Only the write journal
can establish whether that operation actually changed the Workspace.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256

from services.project_change_set import project_operation_entries
from services.project_proposal import PreparedProjectOperation, ProjectProposalError
from services.project_target import (
    MAX_TARGET_BYTES, ProjectTargetRevision, ProjectVacantRevision, same_persistent_project_entry,
)


MAX_SECURITY_DESCRIPTOR_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class CheckpointEntry:
    """Keep the original bytes and NTFS metadata, or an explicitly verified vacant name."""

    base: ProjectTargetRevision | ProjectVacantRevision = field(repr=False)
    data: bytes | None = field(default=None, repr=False)
    security: bytes | None = field(default=None, repr=False)
    modified_ns: int | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Reject incomplete evidence and distinguish zero-length files from absence."""
        if isinstance(self.base, ProjectVacantRevision):
            if self.data is not None or self.security is not None or self.modified_ns is not None:
                raise ProjectProposalError("project_write_stage_changed")
        elif (not isinstance(self.base, ProjectTargetRevision)
              or not isinstance(self.data, bytes) or len(self.data) > MAX_TARGET_BYTES
              or sha256(self.data).hexdigest() != self.base.content_sha256
              or not isinstance(self.security, bytes) or not 0 < len(self.security) <= MAX_SECURITY_DESCRIPTOR_BYTES
              or type(self.modified_ns) is not int):
            raise ProjectProposalError("project_write_stage_changed")


def require_checkpoint_capture(
    operation: PreparedProjectOperation, entries: tuple[CheckpointEntry, ...], security_sha256: str,
) -> None:
    """Bind the captured names and original security to the exact reviewed operation."""
    expected = project_operation_entries(operation)
    if not isinstance(entries, tuple) or len(entries) != len(expected):
        raise ProjectProposalError("project_write_stage_changed")
    for entry, base in zip(entries, expected, strict=True):
        if not isinstance(entry, CheckpointEntry) or entry.base != base:
            raise ProjectProposalError("project_write_stage_changed")
        # For creation the security digest describes the stage, not the vacant name.
        if entry.security is not None and sha256(entry.security).hexdigest() != security_sha256:
            raise ProjectProposalError("project_write_metadata_unsupported")


def checkpoint_additions(
    entries: tuple[CheckpointEntry, ...],
    recorded: Mapping[str, ProjectTargetRevision | ProjectVacantRevision],
) -> tuple[CheckpointEntry, ...]:
    """Select first states against one run's case-folded index of confirmed changes.

    Later operations may change the file identity or existence. A spelling,
    parent, or policy mismatch cannot safely be treated as the same entry.
    """
    additions: dict[str, CheckpointEntry] = {}
    for entry in entries:
        key = entry.base.path.casefold()
        if key in additions:
            previous = additions[key].base
        elif key in recorded:
            previous = recorded[key]
        else:
            additions[key] = entry
            continue
        if (not isinstance(previous, (ProjectTargetRevision, ProjectVacantRevision))
                or not same_persistent_project_entry(entry.base, previous)):
            raise ProjectProposalError("proposal_scope_changed")
    return tuple(additions.values())
