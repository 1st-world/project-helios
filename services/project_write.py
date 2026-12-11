"""Prepare authorized edits and inspect interrupted publication attempts without modifying the Workspace."""

import logging
import sqlite3
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path

from services.conversation_workspaces import ConversationWorkspaces
from services.local_work import run_local
from services.project_proposal import PreparedProjectProposal, ProjectProposalError, verify_project_edit
from services.project_target import ProjectTargetConflict
from services.project_write_journal import ProjectWriteJournal, inspect_project_write
from services.work_run_store import WorkRunStore
from services.workspace_service import WorkspaceService


logger = logging.getLogger(__name__)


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
    snapshot = copy(workspace)
    binding = ConversationWorkspaces.binding(snapshot)
    replacement = await run_local(verify_project_edit, snapshot, protected, proposal)
    if store.claimed_project_change(**claim) != proposal:
        raise ProjectProposalError("proposal_revision_changed")
    if ConversationWorkspaces.binding(workspace) != binding:
        raise ProjectTargetConflict("workspace_changed")
    return VerifiedProjectEdit(proposal, replacement)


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
            workspace = workspace_for(attempt.conversation_id)
            if workspace is None:
                journal.settle(attempt, "needs_recovery", "workspace_unavailable")
                continue
            snapshot = copy(workspace)
            binding = ConversationWorkspaces.binding(snapshot)
            outcome, reason = await run_local(inspect_project_write, attempt, snapshot, protected)
            current = workspace_for(attempt.conversation_id)
            if current is None:
                outcome, reason = "needs_recovery", "workspace_unavailable"
            elif ConversationWorkspaces.binding(current) != binding:
                outcome, reason = "needs_recovery", "workspace_changed"
            journal.settle(attempt, outcome, reason)
        except (ProjectProposalError, sqlite3.Error):
            logger.warning("Could not reconcile a Workspace write attempt.")
