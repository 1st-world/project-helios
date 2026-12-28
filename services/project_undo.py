"""Prepare and publish explicitly approved inverses of verified Workspace writes."""

import json
from codecs import BOM_UTF8
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import anyio

from services.bounded_io import read_bounded
from services.local_work import run_local
from services.project_change_set import _diff_rows, project_review_fields
from services.project_proposal import (
    MAX_EDIT_BYTES, PreparedProjectCreate, PreparedProjectDelete, PreparedProjectRename, ProjectProposalError,
    _physical_lines, _review_diff, prepare_project_create, prepare_project_delete, prepare_project_rename,
    project_operation_kind, require_change_target,
)
from services.project_target import (
    MAX_TARGET_BYTES, ProjectTargetReader, ProjectTargetRevision, ProjectTargetSnapshot, ProjectVacantRevision,
    same_persistent_project_entry,
)
from services.project_write import _checked_workspace_snapshot, _finish_claimed_publication
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal, require_undo_source_eligibility
from services.project_write_windows import WindowsProjectRename, WindowsProjectWrite
from services.workspace_service import WorkspaceService


@dataclass(frozen=True)
class PreparedProjectUndoEdit:
    """Hold exact restored bytes independently of the model's replacement-anchor contract."""

    base: ProjectTargetRevision = field(repr=False)
    replacement: bytes = field(repr=False)
    result_sha256: str
    diff: dict = field(repr=False)


UndoChange = PreparedProjectUndoEdit | PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename


@dataclass(frozen=True)
class ProjectUndoReview:
    """Bind a new inverse review to the original receipt and the currently verified metadata."""

    source: ProjectWriteAttempt = field(repr=False)
    change: UndoChange = field(repr=False)
    security_sha256: str = field(repr=False)
    previous_undo_id: str | None = field(default=None, repr=False)

    @property
    def revision(self) -> str:
        """Invalidate the review if the receipt, current authority, or exact inverse changes."""
        change = self.change
        destination = change.destination.reference if isinstance(change, PreparedProjectRename) else None
        result = change.result_sha256 if isinstance(change, (PreparedProjectUndoEdit, PreparedProjectCreate)) else None
        return sha256(json.dumps(
            [asdict(self.source), change.base.reference, destination, result, self.security_sha256,
             change.diff, self.previous_undo_id],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()

    def public_result(self) -> dict:
        """Return the exact reviewed operation without exposing native identities or private paths."""
        change = self.change
        if isinstance(change, PreparedProjectUndoEdit):
            details = {"operation": "edit", "path": change.base.path, **change.diff}
        else:
            details = {"operation": project_operation_kind(change), **project_review_fields(change)}
        return {"revision": self.revision, "source": {"operation": self.source.kind, **self.source.public_result()}, **details,
                "restores_retained_original": self.source.kind == "delete"}


def _require_same_entry(
    current: ProjectTargetRevision | ProjectVacantRevision, recorded: ProjectTargetRevision | ProjectVacantRevision,
) -> None:
    """Match persisted evidence while allowing a newly started Workspace session."""
    if not same_persistent_project_entry(current, recorded):
        raise ProjectProposalError("project_undo_target_changed")


def _restore_reviewed_edit(target: ProjectTargetSnapshot, diff: dict, original_sha256: str) -> bytes:
    """Replay complete historical hunks backwards and verify the original byte digest."""
    try:
        _diff_rows(diff)
        prefix = BOM_UTF8 if target.has_bom else b""
        current = _physical_lines(target.data[len(prefix):])
        original = []
        offset = 0
        endings = {"lf": b"\n", "crlf": b"\r\n", "cr": b"\r", "none": b""}
        for hunk in diff["hunks"]:
            start = hunk["new_start_line"] - 1
            end = start + hunk["new_line_count"]
            if start < offset or end > len(current):
                raise ValueError
            original.extend(current[offset:start])
            if len(original) != hunk["old_start_line"] - 1:
                raise ValueError
            rows = [(line["kind"], line["text"].encode("utf-8") + endings[line["ending"]])
                    for line in hunk["lines"]]
            if current[start:end] != [line for kind, line in rows if kind != "removed"]:
                raise ValueError
            original.extend(line for kind, line in rows if kind != "added")
            offset = end
        original.extend(current[offset:])
        data = prefix + b"".join(original)
        if len(data) > MAX_TARGET_BYTES or sha256(data).hexdigest() != original_sha256:
            raise ValueError
        return data
    except (KeyError, TypeError, ValueError):
        raise ProjectProposalError("project_undo_review_unavailable") from None


def _prepare_edit_undo(attempt: ProjectWriteAttempt, target: ProjectTargetSnapshot, review: dict | None) -> PreparedProjectUndoEdit:
    """Reconstruct the exact pre-edit text from the sealed historical approval."""
    if (not isinstance(review, dict) or review.get("decision") != "approve"
            or review.get("path") != attempt.base.path or review.get("run_id") != attempt.run_id
            or review.get("revision") != attempt.review_revision
            or review.get("approval_revision") != attempt.approval_revision):
        raise ProjectProposalError("project_undo_review_unavailable")
    diff = {key: review.get(key) for key in ("hunks", "added_lines", "removed_lines")}
    replacement = _restore_reviewed_edit(target, diff, attempt.base.content_sha256)
    require_change_target(target.revision.path, replacement)
    bom = len(BOM_UTF8) if target.has_bom else 0
    return PreparedProjectUndoEdit(target.revision, replacement, attempt.base.content_sha256,
                                   _review_diff(target.data[bom:], replacement[bom:]))


def _prepare_deletion_undo(
    attempt: ProjectWriteAttempt, reader: ProjectTargetReader,
) -> tuple[PreparedProjectCreate, str]:
    """Preview restoration of the verified retained original to its still-vacant name."""
    vacant = reader.capture_absence()
    _require_same_entry(vacant, attempt.base)
    with WindowsProjectWrite(reader, attempt.base, attempt.artifact_id) as writer:
        original = writer.open_deleted_original(attempt)
        original.seek(0)
        data = read_bounded(original, MAX_EDIT_BYTES)
        if len(data) > MAX_EDIT_BYTES or sha256(data).hexdigest() != attempt.base.content_sha256:
            raise ProjectProposalError("project_undo_target_changed")
        # Recheck the vacant entry while the verified original is held.
        reader.verify_absence(vacant)
        change = prepare_project_create(vacant, data.decode("utf-8"))
    return change, attempt.security_sha256


def prepare_project_undo(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path], *, edit_review: dict | None = None,
    verify_entry: Callable | None = None,
) -> ProjectUndoReview:
    """Inspect the exact current entries and construct a review without staging or moving files."""
    require_undo_source_eligibility(attempt, rewind=verify_entry is not None)
    if not attempt.base.matches_saved_scope(workspace.root, workspace.read_options):
        raise ProjectProposalError("project_undo_target_changed")
    try:
        reader = ProjectTargetReader(workspace, attempt.base.path, protected)
        if attempt.kind == "delete":
            change, security = _prepare_deletion_undo(attempt, reader)
        elif attempt.kind == "rename":
            destination_reader = ProjectTargetReader(workspace, attempt.destination.path, protected)
            target = destination_reader.read()
            vacant = reader.capture_absence()
            _require_same_entry(target.revision, attempt.destination)
            _require_same_entry(vacant, attempt.base)
            if ((verify_entry is None and target.revision.file_identity != attempt.base.file_identity)
                    or target.revision.content_sha256 != attempt.base.content_sha256):
                raise ProjectProposalError("project_undo_target_changed")
            change = prepare_project_rename(target, vacant)
            with WindowsProjectRename(destination_reader, change.base, reader, change.destination) as writer:
                security = writer.prepare()
        else:
            target = reader.read()
            _require_same_entry(target.revision, attempt.base)
            if (target.revision.content_sha256 != attempt.result_sha256
                    or (verify_entry is None and not attempt.matches_replacement_identity(target.revision.file_identity))):
                raise ProjectProposalError("project_undo_target_changed")
            require_change_target(target.revision.path, target.data)
            with WindowsProjectWrite(reader, target.revision, uuid4().hex) as writer:
                if attempt.kind in {"create", "restore"}:
                    change = prepare_project_delete(target)
                    security = writer.prepare_delete()
                else:
                    change = _prepare_edit_undo(attempt, target, edit_review)
                    writer.open_edit_target()
                    security = sha256(writer.original_security).hexdigest()
                writer.check_scope()
        if attempt.security_sha256 is not None and security != attempt.security_sha256:
            raise ProjectProposalError("project_undo_target_changed")
        if verify_entry is not None:
            verify_entry(change.base, None if attempt.kind == "delete" else security)
        return ProjectUndoReview(attempt, change, security)
    except (OSError, UnicodeError):
        raise ProjectProposalError("project_undo_target_unavailable") from None


async def review_project_undo(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path], *, edit_review: dict | None = None,
    verify_entry: Callable | None = None,
) -> ProjectUndoReview:
    """Check that the source and target reservations still permit the prepared read-only review."""
    journal.require_undo_source(attempt)
    previous = journal.find_undo(attempt.id)
    journal.require_entries_available(attempt.base, attempt.destination)
    with _checked_workspace_snapshot(workspace_for) as workspace:
        result = await run_local(prepare_project_undo, attempt, workspace, protected, edit_review=edit_review,
                                 verify_entry=verify_entry)
        journal.require_undo_source(attempt)
        if journal.find_undo(attempt.id) != previous:
            raise ProjectProposalError("project_undo_review_changed")
        change = result.change
        journal.require_entries_available(change.base, change.destination if isinstance(change, PreparedProjectRename) else None)
    return replace(result, previous_undo_id=previous.id if previous is not None else None)


async def publish_project_undo(
    journal: ProjectWriteJournal, review: ProjectUndoReview, workspace: WorkspaceService, protected: list[Path],
    *, check_authority: Callable[[], None],
) -> ProjectWriteAttempt:
    """Hold the reviewed entries, reserve the exact inverse, and settle its native outcome."""
    source, change = review.source, review.change
    journal.require_undo_source(source)
    destination = change.destination if isinstance(change, PreparedProjectRename) else None
    journal.require_entries_available(change.base, destination)
    artifact_id = source.artifact_id if source.kind == "delete" else (None if destination is not None else uuid4().hex)
    identity = result_sha256 = None
    with ExitStack() as resources:
        with _checked_workspace_snapshot(lambda: workspace) as snapshot:
            try:
                reader = ProjectTargetReader(snapshot, change.base.path, protected)
                if isinstance(change, PreparedProjectRename):
                    destination_reader = ProjectTargetReader(snapshot, destination.path, protected)
                    writer = resources.enter_context(WindowsProjectRename(reader, change.base, destination_reader, destination))
                    security = await run_local(writer.prepare)
                elif isinstance(change, PreparedProjectCreate):
                    writer = resources.enter_context(WindowsProjectWrite(reader, source.base, artifact_id))
                    security = await run_local(writer.prepare_restoration, source, change.base)
                    identity, result_sha256 = source.base.file_identity, change.result_sha256
                else:
                    writer = resources.enter_context(WindowsProjectWrite(reader, change.base, artifact_id))
                    if isinstance(change, PreparedProjectUndoEdit):
                        result_sha256 = change.result_sha256
                        identity = await run_local(writer.stage_edit, change.replacement, result_sha256)
                        security = sha256(writer.original_security).hexdigest()
                    else:
                        security = await run_local(writer.prepare_delete)
                if security != review.security_sha256:
                    raise ProjectProposalError("project_undo_review_changed")
                await anyio.lowlevel.checkpoint()
            except OSError:
                raise ProjectProposalError("project_undo_target_unavailable") from None
        check_authority()
        attempt = journal.reserve_undo(
            source, base=change.base, review_sha256=review.revision, security_sha256=security,
            artifact_id=artifact_id, replacement_identity=identity, result_sha256=result_sha256,
            destination=destination, previous_undo_id=review.previous_undo_id,
        )
        with journal.publishing_undo(attempt):
            return await _finish_claimed_publication(journal, workspace, protected, writer, resources, attempt)
