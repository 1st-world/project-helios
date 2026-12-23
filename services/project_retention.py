"""Review, restore, and discard retained Workspace deletion originals under current local authority."""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import anyio

from services.conversation_workspaces import ConversationWorkspaces
from services.local_work import run_local
from services.project_access import ProjectReadError
from services.project_proposal import ProjectProposalError
from services.project_target import ProjectTargetConflict, ProjectTargetReader, selected_workspace_identity
from services.project_undo import ProjectUndoReview, publish_project_undo, review_project_undo
from services.project_write import _checked_workspace_snapshot, cleanup_project_write_artifacts, recheck_project_write
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal
from services.project_write_windows import WindowsProjectWrite
from services.workspace_service import WorkspaceService


@dataclass(frozen=True)
class RetainedOriginalReview:
    """Bind a retained-original review to its receipt, current Workspace and observed custody."""

    attempt: ProjectWriteAttempt = field(repr=False)
    binding: dict = field(repr=False)
    state: str
    size_bytes: int | None = None
    reason: str | None = None
    actions: tuple[str, ...] = ()
    restoration: ProjectWriteAttempt | None = field(default=None, repr=False)
    restore_review: ProjectUndoReview | None = field(default=None, repr=False)
    restore_unavailable_reason: str | None = None
    resolved_family: tuple[str, ...] = field(default=(), repr=False)

    @property
    def revision(self) -> str:
        """Invalidate a decision when the retained receipt, authority, or available action changes."""
        return sha256(json.dumps(
            [asdict(self.attempt), self.binding, self.state, self.size_bytes, self.reason,
             asdict(self.restoration) if self.restoration is not None else None,
             self.resolved_family],
            ensure_ascii=False, sort_keys=True,
        ).encode("utf-8")).hexdigest()

    def public_result(self) -> dict:
        """Expose only relative paths, verified sizes, and the local retention decision contract."""
        source = self.attempt
        return {
            "id": source.id, "path": source.base.path, "state": self.state,
            "size_bytes": self.size_bytes, "reason": self.reason, "actions": list(self.actions),
            "revision": self.revision, "created_at": source.created_at, "checked_at": source.checked_at,
            "write_status": source.status, "undo_of": source.undo_of,
            "discard_requested_at": source.discard_requested_at, "artifacts_cleaned_at": source.artifacts_cleaned_at,
            "restoration_result": self.restoration.public_undo_result() if self.restoration is not None else None,
            "restore_review": self.restore_review.public_result() if self.restore_review is not None else None,
            "restore_unavailable_reason": self.restore_unavailable_reason,
        }


def _inspect_original(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path], durable_state: str,
) -> RetainedOriginalReview:
    """Measure only a verified original; retain the competing file and private names untouched."""
    binding = ConversationWorkspaces.binding(workspace).model_dump()
    if durable_state in {"restored", "discarded"}:
        return RetainedOriginalReview(attempt, binding, durable_state, size_bytes=0)
    if durable_state in {"busy", "recovery_required"}:
        return RetainedOriginalReview(attempt, binding, durable_state)
    try:
        if not attempt.base.matches_saved_scope(workspace.root, workspace.read_options):
            raise ProjectTargetConflict("workspace_changed")
        reader = ProjectTargetReader(workspace, attempt.base.path, protected)
        with WindowsProjectWrite(reader, attempt.base, attempt.artifact_id) as writer:
            if durable_state == "original_missing":
                if writer.recovery_original_stamp() is None:
                    return RetainedOriginalReview(attempt, binding, durable_state, size_bytes=0)
                return RetainedOriginalReview(attempt, binding, "unavailable", reason="parked_original_unverified")
            writer.pin_parent()
            size = writer.retained_original_size(attempt)
            writer.check_scope()
    except ProjectTargetConflict as exc:
        reason = exc.reason if exc.reason in {"workspace_changed", "path_changed", "access_changed"} else "parked_original_unverified"
        return RetainedOriginalReview(attempt, binding, "unavailable", reason=reason)
    except ProjectProposalError as exc:
        return RetainedOriginalReview(attempt, binding, "unavailable", reason=exc.code)
    except (OSError, ProjectReadError):
        return RetainedOriginalReview(attempt, binding, "unavailable", reason="parked_original_unverified")
    if size is None:
        if durable_state == "discard_pending":
            return RetainedOriginalReview(attempt, binding, durable_state, size_bytes=0,
                                          reason="original_missing", actions=("discard",))
        return RetainedOriginalReview(attempt, binding, "unavailable", reason="parked_original_unverified")
    return RetainedOriginalReview(attempt, binding, durable_state, size_bytes=size, actions=("discard",))


async def _review_receipt(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace: WorkspaceService,
    protected: list[Path], root_identity: tuple,
) -> RetainedOriginalReview | None:
    """Ensure the receipt belongs to the selected physical root before disclosing its relative path."""
    if attempt.base.workspace[0] != str(workspace.root) or attempt.base.workspace[5] != root_identity:
        return None
    state = journal.retained_original_state(attempt)
    restoration = journal.find_undo(attempt.id)
    result = await run_local(_inspect_original, attempt, workspace, protected, state)
    if journal.retained_original_state(attempt) != state or journal.find_undo(attempt.id) != restoration:
        raise ProjectProposalError("project_retained_original_review_changed")
    return replace(result, restoration=restoration)


async def list_retained_originals(
    journal: ProjectWriteJournal, workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
    *, offset: int, limit: int, include_resolved: bool = False,
) -> tuple[list[RetainedOriginalReview], int | None, int]:
    """Page retained originals by selected physical root, including those whose owner was removed."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        root_identity = await run_local(selected_workspace_identity, workspace, protected)
        results = []
        unverifiable_records = 0
        cursor = offset
        next_offset = None
        batch_size = max(limit, 20)
        while True:
            identities, more_offset = journal.retained_deletion_ids(
                str(workspace.root), offset=cursor, limit=batch_size, include_resolved=include_resolved,
            )
            if not identities:
                break
            for index, identity in enumerate(identities):
                try:
                    attempt = journal.get(identity)
                except ProjectProposalError:
                    unverifiable_records += 1
                    continue
                try:
                    review = await _review_receipt(journal, attempt, workspace, protected, root_identity)
                except ProjectProposalError as exc:
                    if exc.code != "project_write_journal_unavailable":
                        raise
                    unverifiable_records += 1
                    continue
                if review is not None and (include_resolved or review.state not in {"discarded", "restored", "original_missing"}):
                    if len(results) < limit:
                        results.append(review)
                    else:
                        next_offset = cursor + index
                        break
            if next_offset is not None or more_offset is None:
                break
            cursor = more_offset
        if await run_local(selected_workspace_identity, workspace, protected) != root_identity:
            raise ProjectTargetConflict("workspace_changed")
    return results, next_offset, unverifiable_records


async def review_retained_original(
    journal: ProjectWriteJournal, attempt_id: str, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path], *, owner_removed: Callable[[ProjectWriteAttempt], bool] | None = None,
) -> RetainedOriginalReview | None:
    """Review the exact retained original with a fresh selected Workspace binding."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        root_identity = await run_local(selected_workspace_identity, workspace, protected)
        attempt = journal.retained_deletion(attempt_id, str(workspace.root))
        if attempt is None:
            return None
        review = await _review_receipt(journal, attempt, workspace, protected, root_identity)
        if review is not None:
            if review.state == "retained":
                try:
                    restore = await review_project_undo(journal, attempt, workspace_for, protected)
                except (ProjectReadError, ProjectProposalError) as exc:
                    if exc.code == "project_write_journal_unavailable":
                        raise
                    review = replace(review, restore_unavailable_reason=exc.code)
                else:
                    review = replace(review, restore_review=restore, actions=(*review.actions, "restore"))
            elif (review.state == "recovery_required" and review.restoration is not None
                    and review.restoration.status in {"pending", "needs_recovery"}
                    and attempt.base.matches_saved_scope(workspace.root, workspace.read_options)):
                review = replace(review, actions=("recheck",))
            elif review.state in {"restored", "discarded", "original_missing"} and owner_removed is not None and owner_removed(attempt):
                family = journal.resolved_family(attempt)
                if family:
                    review = replace(review, actions=("forget",), resolved_family=family)
            state = journal.retained_original_state(attempt)
            if ((review.state != "unavailable" and state != review.state)
                    or journal.find_undo(attempt.id) != review.restoration):
                raise ProjectProposalError("project_retained_original_review_changed")
        if await run_local(selected_workspace_identity, workspace, protected) != root_identity:
            raise ProjectTargetConflict("workspace_changed")
    return review


async def discard_retained_original(
    journal: ProjectWriteJournal, attempt_id: str, expected_revision: str,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path], *,
    owner_removed: Callable[[ProjectWriteAttempt], bool] | None = None,
) -> RetainedOriginalReview | None:
    """Revalidate an explicit discard and finish its durable request before releasing the lease."""
    review = await review_retained_original(journal, attempt_id, workspace_for, protected, owner_removed=owner_removed)
    if review is None:
        return None
    if review.revision != expected_revision or "discard" not in review.actions:
        raise ProjectProposalError("project_retained_original_review_changed")
    await anyio.lowlevel.checkpoint()
    with anyio.CancelScope(shield=True):
        workspace = workspace_for()
        if workspace is None or ConversationWorkspaces.binding(workspace).model_dump() != review.binding:
            raise ProjectTargetConflict("workspace_changed")
        await cleanup_project_write_artifacts(journal, review.attempt, workspace_for, protected, discard_retained=True)
        return await review_retained_original(journal, attempt_id, workspace_for, protected, owner_removed=owner_removed)


async def restore_retained_original(
    journal: ProjectWriteJournal, attempt_id: str, expected_revision: str,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path], *,
    owner_removed: Callable[[ProjectWriteAttempt], bool] | None = None,
) -> tuple[RetainedOriginalReview, ProjectWriteAttempt] | None:
    """Reuse the exact inverse review and replay its receipt without requiring the original owner."""
    review = await review_retained_original(journal, attempt_id, workspace_for, protected, owner_removed=owner_removed)
    if review is None:
        return None
    previous = journal.find_undo(review.attempt.id, revision=expected_revision)
    if previous is not None:
        return review, previous
    if review.restore_review is None or review.restore_review.revision != expected_revision:
        raise ProjectProposalError("project_retained_original_review_changed")

    def check_authority() -> None:
        """Confirm current selection before the native publisher reserves an inverse."""
        current = workspace_for()
        if current is None or ConversationWorkspaces.binding(current).model_dump() != review.binding:
            raise ProjectTargetConflict("workspace_changed")

    check_authority()
    workspace = workspace_for()
    if workspace is None:
        raise ProjectTargetConflict("workspace_changed")
    result = await publish_project_undo(journal, review.restore_review, workspace, protected, check_authority=check_authority)
    refreshed = await review_retained_original(journal, attempt_id, workspace_for, protected, owner_removed=owner_removed)
    if refreshed is None:
        raise ProjectProposalError("project_retained_original_review_changed")
    return refreshed, result


async def recheck_retained_restoration(
    journal: ProjectWriteJournal, review: RetainedOriginalReview,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path], *,
    owner_removed: Callable[[ProjectWriteAttempt], bool] | None = None,
) -> RetainedOriginalReview | None:
    """Settle an interrupted restoration under the current authority without moving its original."""
    if "recheck" not in review.actions or review.restoration is None:
        raise ProjectProposalError("project_retained_original_review_changed")
    await recheck_project_write(journal, review.restoration, workspace_for, protected)
    return await review_retained_original(journal, review.attempt.id, workspace_for, protected, owner_removed=owner_removed)
