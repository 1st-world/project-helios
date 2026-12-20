"""Review and discard retained Workspace deletion originals under current local authority."""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path

import anyio

from services.conversation_workspaces import ConversationWorkspaces
from services.local_work import run_local
from services.project_access import ProjectAccess, ProjectReadError, directory_identity
from services.project_proposal import ProjectProposalError
from services.project_target import ProjectTargetConflict, ProjectTargetReader
from services.project_write import _checked_workspace_snapshot, cleanup_project_write_artifacts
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

    @property
    def revision(self) -> str:
        """Invalidate a decision when the retained receipt, authority, or available action changes."""
        return sha256(json.dumps(
            [asdict(self.attempt), self.binding, self.state, self.size_bytes, self.reason, self.actions],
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
        }


def _scope_identity(workspace: WorkspaceService, protected: list[Path]) -> tuple:
    """Require an exact selected physical root without consulting stored paths outside it."""
    root = workspace.root
    if root is None:
        raise ProjectTargetConflict("workspace_changed")
    try:
        access = ProjectAccess(root, protected, options=workspace.read_options)
        if str(access.root) != str(root):
            raise ProjectTargetConflict("workspace_changed")
        identity = directory_identity(root)
        access.check_root()
        return identity
    except OSError:
        raise ProjectTargetConflict("workspace_changed") from None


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
    result = await run_local(_inspect_original, attempt, workspace, protected, state)
    if journal.retained_original_state(attempt) != state:
        raise ProjectProposalError("project_retained_original_review_changed")
    return result


async def list_retained_originals(
    journal: ProjectWriteJournal, workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
    *, offset: int, limit: int,
) -> tuple[list[RetainedOriginalReview], int | None, int]:
    """Page retained originals by selected physical root, including those whose owner was removed."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        root_identity = await run_local(_scope_identity, workspace, protected)
        identities, next_offset = journal.retained_deletion_ids(str(workspace.root), offset=offset, limit=limit)
        results = []
        unverifiable_records = 0
        for identity in identities:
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
            if review is not None and review.state not in {"discarded", "restored"}:
                results.append(review)
        if await run_local(_scope_identity, workspace, protected) != root_identity:
            raise ProjectTargetConflict("workspace_changed")
    return results, next_offset, unverifiable_records


async def review_retained_original(
    journal: ProjectWriteJournal, attempt_id: str, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path],
) -> RetainedOriginalReview | None:
    """Review the exact retained original with a fresh selected Workspace binding."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        root_identity = await run_local(_scope_identity, workspace, protected)
        attempt = journal.retained_deletion(attempt_id, str(workspace.root))
        if attempt is None:
            return None
        review = await _review_receipt(journal, attempt, workspace, protected, root_identity)
        if await run_local(_scope_identity, workspace, protected) != root_identity:
            raise ProjectTargetConflict("workspace_changed")
    return review


async def discard_retained_original(
    journal: ProjectWriteJournal, attempt_id: str, expected_revision: str,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
) -> RetainedOriginalReview | None:
    """Revalidate an explicit discard and finish its durable request before releasing the lease."""
    review = await review_retained_original(journal, attempt_id, workspace_for, protected)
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
        return await review_retained_original(journal, attempt_id, workspace_for, protected)
