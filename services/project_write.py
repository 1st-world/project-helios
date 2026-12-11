"""Prepare authorized edits and inspect interrupted publication attempts without modifying the Workspace."""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path

from services.conversation_workspaces import ConversationWorkspaces
from services.local_work import run_local
from services.project_proposal import PreparedProjectProposal, ProjectProposalError, verify_project_edit
from services.project_target import ProjectTargetConflict, ProjectTargetReader, ProjectTargetRevision
from services.project_write_journal import ProjectWriteAttempt, ProjectWriteJournal, inspect_project_write
from services.work_run_store import WorkRunStore
from services.workspace_service import WorkspaceService


logger = logging.getLogger(__name__)


class _WorkspaceBindingConflict(ProjectTargetConflict):
    """Preserve the target conflict while distinguishing a missing binding during recovery."""

    def __init__(self, *, unavailable: bool = False) -> None:
        """Keep the public conflict reason stable and record the recovery reason separately."""
        super().__init__("workspace_changed")
        self.recovery_reason = "workspace_unavailable" if unavailable else "workspace_changed"


@contextmanager
def _checked_workspace_snapshot(workspace_for: Callable[[], WorkspaceService | None]) -> Iterator[WorkspaceService]:
    """Freeze worker inputs and confirm the live Workspace binding before using the result."""
    workspace = workspace_for()
    if workspace is None:
        raise _WorkspaceBindingConflict(unavailable=True)
    snapshot = copy(workspace)
    binding = ConversationWorkspaces.binding(snapshot)
    yield snapshot
    current = workspace_for()
    if current is None:
        raise _WorkspaceBindingConflict(unavailable=True)
    if ConversationWorkspaces.binding(current) != binding:
        raise _WorkspaceBindingConflict()


@dataclass(frozen=True)
class VerifiedProjectEdit:
    """Keep the verified review and its exact replacement bytes for local staging."""

    proposal: PreparedProjectProposal = field(repr=False)
    replacement: bytes = field(repr=False)


async def prepare_claimed_project_edit(
    store: WorkRunStore, workspace: WorkspaceService, protected: list[Path], *,
    run_id: str, conversation_id: str, response_id: str, call_id: str,
    expected_conversation_version: int, expected_execution_revision: int,
) -> VerifiedProjectEdit:
    """Revalidate one claimed review and target before passing bytes to local staging."""
    claim = {
        "run_id": run_id,
        "conversation_id": conversation_id,
        "response_id": response_id,
        "call_id": call_id,
        "expected_conversation_version": expected_conversation_version,
        "expected_execution_revision": expected_execution_revision,
    }
    proposal = store.claimed_project_change(**claim)
    with _checked_workspace_snapshot(lambda: workspace) as snapshot:
        replacement = await run_local(verify_project_edit, snapshot, protected, proposal)
        if store.claimed_project_change(**claim) != proposal:
            raise ProjectProposalError("proposal_revision_changed")
    return VerifiedProjectEdit(proposal, replacement)


async def acknowledge_project_write_recovery(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, reviewed_target: ProjectTargetRevision,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
) -> ProjectWriteAttempt:
    """Reopen the user-reviewed target with current authority before lifting its write restriction."""
    journal.require_recovery_acknowledgement(attempt, reviewed_target)

    def verify(snapshot: WorkspaceService) -> ProjectTargetRevision:
        """Verify both the reviewed file revision and the active Workspace policy in the worker."""
        return ProjectTargetReader(snapshot, reviewed_target.path, protected).verify(reviewed_target).revision

    with _checked_workspace_snapshot(workspace_for) as snapshot:
        verified_target = await run_local(verify, snapshot)
    return journal.acknowledge_recovery(attempt, verified_target=verified_target)


async def recheck_project_write(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path],
) -> ProjectWriteAttempt:
    """Classify an interrupted attempt using an authorized snapshot and preserve any competing decision."""
    if (attempt.status not in {"pending", "needs_recovery"} or attempt.acknowledged_at is not None
            or journal.has_live_run(attempt)):
        return journal.get(attempt.id)
    try:
        with _checked_workspace_snapshot(workspace_for) as snapshot:
            outcome, reason = await run_local(inspect_project_write, attempt, snapshot, protected)
    except _WorkspaceBindingConflict as exc:
        outcome, reason = "needs_recovery", exc.recovery_reason
    return journal.settle(attempt, outcome, reason, recovery=True)


async def reconcile_interrupted_project_writes(
    journal: ProjectWriteJournal, workspace_for: Callable[[str], WorkspaceService | None], protected: list[Path],
) -> None:
    """Check interrupted attempts against a currently authorized Workspace and save the observed outcomes."""
    try:
        interrupted = journal.unfinished()
    except sqlite3.Error:
        logger.warning("Could not read interrupted Workspace write attempts.")
        return
    for attempt_id in interrupted:
        try:
            attempt = journal.get(attempt_id)
            await recheck_project_write(journal, attempt, lambda: workspace_for(attempt.conversation_id), protected)
        except (ProjectProposalError, sqlite3.Error):
            logger.warning("Could not reconcile a Workspace write attempt.")
