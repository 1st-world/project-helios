"""Prepare an authorized Workspace edit for the conditional writer.

Preparation replays the reviewed bytes locally without mutating the Workspace.
"""

from dataclasses import dataclass, field
from pathlib import Path

from services.local_work import run_local
from services.project_proposal import PreparedProjectProposal, ProjectProposalError, verify_project_edit
from services.work_run_store import WorkRunStore
from services.workspace_service import WorkspaceService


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
    replacement = await run_local(verify_project_edit, workspace, protected, proposal)
    if store.claimed_project_change(**claim) != proposal:
        raise ProjectProposalError("proposal_revision_changed")
    return VerifiedProjectEdit(proposal, replacement)
