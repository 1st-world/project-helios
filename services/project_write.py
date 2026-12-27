"""Publish approved Workspace file changes on supported NTFS volumes and reconcile interrupted writes."""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from copy import copy
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import anyio

from services.conversation_workspaces import ConversationWorkspaces
from services.context_budget import ContextChangedError
from services.local_work import run_local
from services.project_access import ProjectReadError
from services.project_change_set import ProjectChangeSet, verify_project_change_set
from services.project_checkpoint import require_checkpoint_capture
from services.project_edit_tool import require_native_change_eligible
from services.project_overview import build_project_overview
from services.project_proposal import PreparedProjectCreate, PreparedProjectDelete, PreparedProjectOperation, PreparedProjectProposal, PreparedProjectRename, ProjectProposalError, verify_project_edit
from services.project_target import ProjectTargetConflict, ProjectTargetReader, ProjectTargetRevision, selected_workspace_identity
from services.project_write_journal import ProjectRecoveryAcceptance, ProjectWriteAttempt, ProjectWriteJournal, inspect_project_write
from services.project_write_windows import ProjectWriteMetadataUnverified, WindowsProjectRename, WindowsProjectWrite
from services.work_resume import WorkspaceCheckpoint, _entry_signature, workspace_checkpoint
from services.work_resume_evidence import WorkspaceEvidenceChanged, WorkspaceEvidenceStale
from services.work_run_store import WorkRunStore
from services.workspace_service import WorkspaceService


logger = logging.getLogger(__name__)


def preflight_project_group(workspace: WorkspaceService, protected: list[Path], changes: ProjectChangeSet, *,
                            selected_files: list[str] | None = None) -> None:
    """Validate every approved entry and native writer before a group may dispatch its first member."""
    verify_project_change_set(workspace, protected, changes, selected_files=selected_files)
    for proposal in changes.operations:
        reader = ProjectTargetReader(workspace, proposal.base.path, protected)
        require_native_change_eligible(reader, proposal)


def prepare_project_write_baseline(
    workspace: WorkspaceService, protected: list[Path], verified: WorkspaceCheckpoint, proposal: PreparedProjectOperation,
) -> WorkspaceCheckpoint:
    """Capture the exact present and vacant entries before an approved operation can take effect."""
    paths = (proposal.base.path, proposal.destination.path) if isinstance(proposal, PreparedProjectRename) else (proposal.base.path,)
    try:
        before = workspace_checkpoint(workspace, protected, write_paths=paths)
    except ContextChangedError:
        current = workspace_checkpoint(workspace, protected)
        if current.authority == verified.authority and current.manifest != verified.manifest:
            raise WorkspaceEvidenceStale("Workspace evidence changed before the approved file change could start.") from None
        raise
    expected = (True, False) if isinstance(proposal, PreparedProjectRename) else (not isinstance(proposal, PreparedProjectCreate),)
    if ((before.manifest, before.authority) != (verified.manifest, verified.authority)
            or tuple(entry is not None for _, entry in before.write_entries) != expected):
        raise WorkspaceEvidenceStale("Workspace evidence changed before the approved file change could start.")
    return before


def verify_project_write_baseline(
    workspace: WorkspaceService, protected: list[Path], before: WorkspaceCheckpoint, attempt: ProjectWriteAttempt,
    *, track_overview: bool = False,
) -> WorkspaceCheckpoint:
    """Advance evidence only when all affected entries match the verified journaled operation."""
    paths = attempt.affected_paths
    try:
        after = workspace_checkpoint(workspace, protected, write_paths=paths)
        expected_before, expected_after = {
            "edit": ((True,), (True,)), "create": ((False,), (True,)),
            "delete": ((True,), (False,)), "rename": ((True, False), (False, True)),
        }[attempt.kind]
        if (attempt.status != "applied" or after.authority != before.authority or not before.other_entries
                or not before.other_root_entries
                or tuple(path for path, _ in before.write_entries) != paths
                or tuple(entry is not None for _, entry in before.write_entries) != expected_before
                or tuple(entry is not None for _, entry in after.write_entries) != expected_after):
            raise ProjectTargetConflict("file_changed")
        if attempt.kind == "edit":
            name = attempt.base.path
            reader = ProjectTargetReader(workspace, name, protected)
            target = reader.read().revision
            if (target.path != name or target.workspace != attempt.base.workspace
                    or target.parents != attempt.base.parents or target.policy != attempt.base.policy
                    or target.content_sha256 != attempt.result_sha256
                    or not attempt.matches_replacement_identity(target.file_identity)):
                raise ProjectTargetConflict("file_changed")
            with WindowsProjectWrite(reader, attempt.base, attempt.artifact_id) as writer:
                writer.verify_applied_edit(attempt)
        elif inspect_project_write(attempt, workspace, protected)[0] != "applied":
            raise ProjectTargetConflict("file_changed")
        for name, entry in after.write_entries:
            try:
                current = _entry_signature((workspace.root / name).lstat())
            except FileNotFoundError:
                current = None
            if current != entry:
                raise ProjectTargetConflict("file_changed")
        updated_overview = None
        if track_overview and attempt.kind != "edit" and any("/" not in path for path in paths):
            # The digest is a verification baseline. Keep the original provider input intact.
            overview = build_project_overview(workspace, protected, require_available=True)
            updated_overview = sha256(overview.encode("utf-8")).hexdigest()
            if workspace_checkpoint(workspace, protected, write_paths=paths) != after:
                raise ProjectTargetConflict("file_changed")
    except (ContextChangedError, OSError, ProjectReadError, ProjectProposalError):
        raise WorkspaceEvidenceChanged(
            "The file change was applied, but Workspace evidence changed. Prepare a new request.",
            issue="workspace_changed_after_write",
        ) from None
    return replace(after, overview_sha256=updated_overview)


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
    selected_files: list[str] | None = None,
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
    if not isinstance(proposal, PreparedProjectProposal):
        raise ProjectProposalError("proposal_scope_changed")
    with _checked_workspace_snapshot(lambda: workspace) as snapshot:
        replacement = await run_local(verify_project_edit, snapshot, protected, proposal, selected_files=selected_files)
        if store.claimed_project_change(**claim) != proposal:
            raise ProjectProposalError("proposal_revision_changed")
    return VerifiedProjectEdit(proposal, replacement)


async def publish_claimed_project_edit(
    store: WorkRunStore, workspace: WorkspaceService, protected: list[Path], *,
    run_id: str, conversation_id: str, response_id: str, call_id: str,
    expected_conversation_version: int, expected_execution_revision: int,
    selected_files: list[str] | None = None,
    check_authority: Callable[[], None] | None = None,
) -> ProjectWriteAttempt:
    """Publish an approved call under its conversation request lease and return its durable outcome."""
    journal = store.write_journal
    previous = journal.previous(run_id, conversation_id, response_id, call_id, expected_execution_revision)
    if previous is not None:
        if previous.kind != "edit":
            raise ProjectProposalError("proposal_scope_changed")
        return previous
    claim = {"run_id": run_id, "conversation_id": conversation_id, "response_id": response_id, "call_id": call_id,
             "expected_conversation_version": expected_conversation_version,
             "expected_execution_revision": expected_execution_revision}
    edit = await prepare_claimed_project_edit(store, workspace, protected, selected_files=selected_files, **claim)
    artifact_id = uuid4().hex
    with ExitStack() as resources:
        with _checked_workspace_snapshot(lambda: workspace) as snapshot:
            reader = ProjectTargetReader(snapshot, edit.proposal.base.path, protected)
            writer = resources.enter_context(WindowsProjectWrite(reader, edit.proposal.base, artifact_id))
            try:
                identity = await run_local(writer.stage_edit, edit.replacement, edit.proposal.result_sha256)
                await anyio.lowlevel.checkpoint()
            except OSError:
                raise ProjectProposalError("project_write_target_unavailable") from None
        if check_authority is not None:
            check_authority()
        security = sha256(writer.original_security).hexdigest()
        require_checkpoint_capture(edit.proposal, writer.checkpoint_entries, security)
        attempt, acquired = store.begin_project_write(
            **claim, staged_sha256=edit.proposal.result_sha256, staged_identity=identity, artifact_id=artifact_id,
            security_sha256=security, expected_proposal=edit.proposal, checkpoint_entries=writer.checkpoint_entries,
        )
        if not acquired:
            return attempt
        return await _finish_claimed_publication(journal, workspace, protected, writer, resources, attempt)


async def publish_approved_project_change(
    store: WorkRunStore, workspace: WorkspaceService, protected: list[Path],
    proposal: PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename, *,
    run_id: str, conversation_id: str, response_id: str, call_id: str,
    expected_conversation_version: int, expected_execution_revision: int,
    selected_files: list[str] | None = None, check_authority: Callable[[], None],
) -> ProjectWriteAttempt:
    """Connect an exact additional-operation approval to the durable native publisher."""
    claim = {"run_id": run_id, "conversation_id": conversation_id, "response_id": response_id, "call_id": call_id,
             "expected_conversation_version": expected_conversation_version,
             "expected_execution_revision": expected_execution_revision}
    journal = store.write_journal
    if (journal.previous(run_id, conversation_id, response_id, call_id, expected_execution_revision) is None
            and store.claimed_project_change(**claim) != proposal):
        raise ProjectProposalError("proposal_revision_changed")

    def reserve(**stage):
        """Revalidate the exact claimed review inside the journal reservation transaction."""
        return store.begin_project_write(**claim, expected_proposal=proposal, **stage)

    return await publish_claimed_project_change(
        journal, workspace, protected, proposal, run_id=run_id, conversation_id=conversation_id,
        response_id=response_id, call_id=call_id, expected_execution_revision=expected_execution_revision,
        reserve=reserve, check_authority=check_authority, selected_files=selected_files,
    )


async def publish_claimed_project_create(
    journal: ProjectWriteJournal, workspace: WorkspaceService, protected: list[Path], proposal: PreparedProjectCreate, *,
    run_id: str, conversation_id: str, response_id: str, call_id: str, expected_execution_revision: int,
    reserve: Callable[..., tuple[ProjectWriteAttempt, bool]], check_authority: Callable[[], None],
    selected_files: list[str] | None = None,
) -> ProjectWriteAttempt:
    """Publish a reviewed creation using the shared additional-operation writer."""
    if not isinstance(proposal, PreparedProjectCreate):
        raise ProjectProposalError("proposal_scope_changed")
    return await publish_claimed_project_change(
        journal, workspace, protected, proposal, run_id=run_id, conversation_id=conversation_id,
        response_id=response_id, call_id=call_id, expected_execution_revision=expected_execution_revision,
        reserve=reserve, check_authority=check_authority, selected_files=selected_files,
    )


async def publish_claimed_project_change(
    journal: ProjectWriteJournal, workspace: WorkspaceService, protected: list[Path],
    proposal: PreparedProjectCreate | PreparedProjectDelete | PreparedProjectRename, *, run_id: str, conversation_id: str,
    response_id: str, call_id: str, expected_execution_revision: int,
    reserve: Callable[..., tuple[ProjectWriteAttempt, bool]], check_authority: Callable[[], None],
    selected_files: list[str] | None = None,
) -> ProjectWriteAttempt:
    """Prepare an additional operation and atomically reserve the exact approved attempt."""
    if not isinstance(proposal, (PreparedProjectCreate, PreparedProjectDelete, PreparedProjectRename)):
        raise ProjectProposalError("proposal_scope_changed")
    creating = isinstance(proposal, PreparedProjectCreate)
    renaming = isinstance(proposal, PreparedProjectRename)
    kind = "create" if creating else "rename" if renaming else "delete"
    destination = proposal.destination if renaming else None
    result_sha256 = proposal.result_sha256 if creating else None
    previous = journal.previous(run_id, conversation_id, response_id, call_id, expected_execution_revision)
    if previous is not None:
        if (previous.kind != kind or previous.base != proposal.base or previous.result_sha256 != result_sha256
                or previous.destination != destination):
            raise ProjectProposalError("proposal_scope_changed")
        return previous
    artifact_id = None if renaming else uuid4().hex
    with ExitStack() as resources:
        with _checked_workspace_snapshot(lambda: workspace) as snapshot:
            replacement, = await run_local(verify_project_change_set, snapshot, protected,
                                           ProjectChangeSet((proposal,)), selected_files=selected_files)
            reader = ProjectTargetReader(snapshot, proposal.base.path, protected)
            try:
                if renaming:
                    destination_reader = ProjectTargetReader(snapshot, destination.path, protected)
                    writer = resources.enter_context(WindowsProjectRename(reader, proposal.base, destination_reader, destination))
                    identity = None
                    security = await run_local(writer.prepare)
                else:
                    writer = resources.enter_context(WindowsProjectWrite(reader, proposal.base, artifact_id))
                    if creating:
                        identity, security = await run_local(writer.stage_create, replacement, result_sha256)
                    else:
                        identity = None
                        security = await run_local(writer.prepare_delete)
                await anyio.lowlevel.checkpoint()
            except OSError:
                raise ProjectProposalError("project_write_target_unavailable") from None
        check_authority()
        require_checkpoint_capture(proposal, writer.checkpoint_entries, security)
        attempt, acquired = reserve(staged_sha256=result_sha256, staged_identity=identity,
                                    checkpoint_entries=writer.checkpoint_entries,
                                    artifact_id=artifact_id, security_sha256=security)
        if (attempt.kind != kind or attempt.base != proposal.base or attempt.result_sha256 != result_sha256
                or attempt.destination != destination
                or (attempt.run_id, attempt.conversation_id, attempt.response_id, attempt.call_id, attempt.execution_revision)
                != (run_id, conversation_id, response_id, call_id, expected_execution_revision)
                or journal.get(attempt.id) != attempt):
            raise ProjectProposalError("proposal_scope_changed")
        if not acquired:
            return attempt
        if (attempt.status != "pending" or attempt.artifact_id != artifact_id or attempt.replacement_identity != identity
                or attempt.security_sha256 != security):
            raise ProjectProposalError("project_write_stage_changed")
        return await _finish_claimed_publication(journal, workspace, protected, writer, resources, attempt)


async def _finish_claimed_publication(
    journal: ProjectWriteJournal, workspace: WorkspaceService, protected: list[Path],
    writer: WindowsProjectWrite | WindowsProjectRename, resources: ExitStack, attempt: ProjectWriteAttempt,
) -> ProjectWriteAttempt:
    """Finish a journal-owned operation before releasing the caller's Workspace lease."""
    with anyio.CancelScope(shield=True):
        try:
            await run_local(writer.publish, attempt)
        except ProjectWriteMetadataUnverified as exc:
            outcome, reason = "needs_recovery", exc.code
        except (OSError, ProjectReadError, ProjectProposalError):
            resources.close()
            try:
                with _checked_workspace_snapshot(lambda: workspace) as snapshot:
                    outcome, reason = await run_local(inspect_project_write, attempt, snapshot, protected)
            except _WorkspaceBindingConflict as exc:
                outcome, reason = "needs_recovery", exc.recovery_reason
        else:
            outcome, reason = "applied", {
                "delete": "deletion_verified", "rename": "rename_verified", "restore": "restoration_verified",
            }.get(attempt.kind, "replacement_verified")
        settled = journal.settle(attempt, outcome, reason)
        resources.close()
        return await cleanup_project_write_artifacts(journal, settled, lambda: workspace, protected)


def _write_from_evidence(
    workspace: WorkspaceService, attempt: ProjectWriteAttempt, protected: list[Path],
) -> WindowsProjectWrite:
    """Reopen a journaled operation under the same saved root and read options."""
    base = attempt.base
    if attempt.artifact_id is None or not base.matches_saved_scope(workspace.root, workspace.read_options):
        raise ProjectTargetConflict("workspace_changed")
    reader = ProjectTargetReader(workspace, base.path, protected)
    return WindowsProjectWrite(reader, base, attempt.artifact_id)


async def cleanup_project_write_artifacts(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path], *, discard_retained: bool = False,
) -> ProjectWriteAttempt:
    """Finish idempotent artifact cleanup while preserving a settled result on every failure."""
    if attempt.kind == "restore" or attempt.artifact_id is None or attempt.artifacts_cleaned_at:
        return attempt
    if discard_retained:
        attempt = journal.request_retained_discard(attempt)
    discard = attempt.kind == "delete" and attempt.discard_requested_at is not None
    if not discard and not (attempt.status == "unchanged" or (attempt.status == "applied" and attempt.kind != "delete")):
        return attempt

    def clean(snapshot: WorkspaceService) -> bool:
        """Remove exact artifacts using handles with the current Workspace authority."""
        with _write_from_evidence(snapshot, attempt, protected) as writer:
            return writer.discard_deleted_original(attempt) if discard else writer.clean(attempt)

    try:
        current = journal.get(attempt.id)
        if current != attempt:
            return current
        if discard and journal.retained_original_state(attempt) != "discard_pending":
            return attempt
        with _checked_workspace_snapshot(workspace_for) as snapshot:
            removed = await run_local(clean, snapshot)
        if removed:
            return journal.mark_artifacts_cleaned(attempt)
    except (OSError, ProjectReadError, ProjectProposalError, sqlite3.Error):
        logger.warning("Workspace write artifacts remain pending cleanup.")
    return attempt


@dataclass(frozen=True)
class ProjectWriteRecoveryReview:
    """Hold the exact locally observed inputs for a recovery decision."""

    attempt: ProjectWriteAttempt = field(repr=False)
    actions: tuple[str, ...]
    revision: str
    target: ProjectTargetRevision | None = field(default=None, repr=False)
    target_bytes: int | None = None
    observed_reason: str | None = None
    acceptance: ProjectRecoveryAcceptance | None = field(default=None, repr=False)
    resolved_family: tuple[str, ...] = field(default=(), repr=False)

    def public_result(self) -> dict:
        """Expose actions and the review revision without revealing private file identities."""
        return {
            "result": self.attempt.public_undo_result() if self.attempt.undo_of is not None else self.attempt.public_result(),
            "actions": list(self.actions), "revision": self.revision,
            "current_file_bytes": self.target_bytes, "observed_reason": self.observed_reason,
            "entries": [entry.public_result() for entry in self.acceptance.entries] if self.acceptance else [],
            "original_custody": self.acceptance.custody if self.acceptance else None,
        }


def _recovery_acceptance(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path],
) -> ProjectRecoveryAcceptance:
    """Verify all affected names and private custody under the same saved Workspace authority."""
    if not attempt.base.matches_saved_scope(workspace.root, workspace.read_options):
        raise ProjectTargetConflict("workspace_changed")
    bases = (attempt.base, attempt.destination) if attempt.kind == "rename" else (attempt.base,)

    def observe() -> ProjectRecoveryAcceptance:
        """Capture every affected directory entry and any private artifact custody."""
        entries = tuple(ProjectTargetReader(workspace, base.path, protected).recovery_entry(base) for base in bases)
        if attempt.artifact_id is None:
            return ProjectRecoveryAcceptance(entries)
        with _write_from_evidence(workspace, attempt, protected) as writer:
            stamp = writer.recovery_artifact_stamp(attempt.kind)
        return ProjectRecoveryAcceptance(entries, "missing" if stamp is None else "present", stamp)

    observed = observe()
    if observe() != observed:
        raise ProjectTargetConflict("file_changed")
    return observed


def _verify_creation_stage_for_acceptance(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path],
) -> None:
    """Confirm a creation stage is intact or absent before offering non-text acceptance."""
    with _write_from_evidence(workspace, attempt, protected) as writer:
        writer.pin_parent()
        writer.verify_creation_stage(attempt)


def _clean_creation_stage_for_acceptance(
    attempt: ProjectWriteAttempt, workspace: WorkspaceService, protected: list[Path],
) -> None:
    """Remove only a verified creation stage before committing non-text recovery acceptance."""
    with _write_from_evidence(workspace, attempt, protected) as writer:
        writer.pin_parent()
        if not writer.clean_creation_stage(attempt):
            raise ProjectProposalError("project_write_recovery_changed")


async def review_project_write_recovery(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path],
) -> ProjectWriteRecoveryReview:
    """Inspect available recovery choices without settling or changing the target."""
    workspace = workspace_for()
    binding = ConversationWorkspaces.binding(workspace) if workspace is not None else None
    actions = []
    target = None
    target_bytes = None
    observed_reason = None
    acceptance = None
    if attempt.status in {"pending", "needs_recovery"} and attempt.acknowledged_at is None and not journal.has_live_run(attempt):
        actions.append("recheck")
        if attempt.status == "needs_recovery" and binding is not None and binding.root == attempt.base.workspace[0]:
            with _checked_workspace_snapshot(workspace_for) as snapshot:
                if attempt.kind in {"rename", "restore"}:
                    observed = await run_local(inspect_project_write, attempt, snapshot, protected)
                    observed_reason = observed[1]
                    if observed[0] == "needs_recovery":
                        try:
                            candidate = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                            journal.require_recovery_acceptance(attempt, candidate)
                        except (OSError, ProjectReadError, ProjectProposalError):
                            pass
                        else:
                            acceptance = candidate
                            actions.append("acknowledge")
                elif attempt.artifact_id is not None:
                    observed = await run_local(inspect_project_write, attempt, snapshot, protected)
                    observed_reason = observed[1]
                    if (observed == ("needs_recovery", "original_parked")
                            or (attempt.kind == "delete" and observed == ("applied", "deletion_verified"))):
                        actions.append("restore")
                    elif attempt.kind in {"create", "delete"} and observed[0] == "needs_recovery":
                        def read_artifact_target():
                            """Review the current entry and verify the operation's protected artifact."""
                            with _write_from_evidence(snapshot, attempt, protected) as writer:
                                writer.pin_parent()
                                if attempt.kind == "create":
                                    writer.verify_creation_stage(attempt)
                                elif not writer.verify_deleted_original(attempt):
                                    raise ProjectProposalError("project_write_recovery_required")
                                return writer.reader.read()

                        try:
                            current = await run_local(read_artifact_target)
                            journal.require_recovery_acknowledgement(attempt, current.revision)
                        except (OSError, ProjectReadError, ProjectProposalError):
                            try:
                                if attempt.kind == "create":
                                    await run_local(_verify_creation_stage_for_acceptance, attempt, snapshot, protected)
                                candidate = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                                journal.require_recovery_acceptance(attempt, candidate)
                            except (OSError, ProjectReadError, ProjectProposalError):
                                pass
                            else:
                                acceptance = candidate
                                actions.append("acknowledge")
                        else:
                            actions.append("acknowledge")
                            target, target_bytes = current.revision, len(current.data)
                    elif (attempt.kind == "edit" and observed[0] == "needs_recovery"
                          and observed[1] != "publication_target_occupied"):
                        try:
                            candidate = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                            journal.require_recovery_acceptance(attempt, candidate)
                        except (OSError, ProjectReadError, ProjectProposalError):
                            pass
                        else:
                            acceptance = candidate
                            actions.append("acknowledge")
                else:
                    def read_target():
                        """Read the current entry under the selected Workspace policy."""
                        return ProjectTargetReader(snapshot, attempt.base.path, protected).read()

                    try:
                        current = await run_local(read_target)
                        journal.require_recovery_acknowledgement(attempt, current.revision)
                    except (OSError, ProjectReadError, ProjectProposalError):
                        observed = await run_local(inspect_project_write, attempt, snapshot, protected)
                        observed_reason = observed[1]
                        if observed[0] == "needs_recovery":
                            try:
                                candidate = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                                journal.require_recovery_acceptance(attempt, candidate)
                            except (OSError, ProjectReadError, ProjectProposalError):
                                pass
                            else:
                                acceptance = candidate
                                actions.append("acknowledge")
                    else:
                        actions.append("acknowledge")
                        target, target_bytes = current.revision, len(current.data)
    if journal.get(attempt.id) != attempt:
        raise ProjectProposalError("project_write_recovery_changed")
    revision = sha256(json.dumps(
        [asdict(attempt), binding.model_dump() if binding else None, actions, observed_reason,
         target.reference if target else None, acceptance.reference if acceptance else None],
        ensure_ascii=False, sort_keys=True,
    ).encode("utf-8")).hexdigest()
    return ProjectWriteRecoveryReview(
        attempt, tuple(actions), revision, target=target, target_bytes=target_bytes, observed_reason=observed_reason,
        acceptance=acceptance,
    )


async def list_workspace_write_recoveries(
    journal: ProjectWriteJournal, workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
    *, offset: int, limit: int, include_resolved: bool = False,
) -> tuple[list[ProjectWriteAttempt], int | None, int]:
    """Discover interrupted writes solely within the currently selected physical Workspace."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        identity = await run_local(selected_workspace_identity, workspace, protected)
        attempts = []
        unverifiable = 0
        cursor = offset
        next_offset = None
        batch_size = max(limit, 20)
        while True:
            ids, more_offset = journal.workspace_recovery_ids(
                str(workspace.root), offset=cursor, limit=batch_size, include_resolved=include_resolved,
            )
            if not ids:
                break
            for index, attempt_id in enumerate(ids):
                try:
                    attempt = journal.get(attempt_id)
                except ProjectProposalError:
                    unverifiable += 1
                    continue
                if (attempt.base.workspace[0] == str(workspace.root) and attempt.base.workspace[5] == identity
                        and not journal.has_live_run(attempt)):
                    if len(attempts) < limit:
                        attempts.append(attempt)
                    else:
                        next_offset = cursor + index
                        break
            if next_offset is not None or more_offset is None:
                break
            cursor = more_offset
        if await run_local(selected_workspace_identity, workspace, protected) != identity:
            raise ProjectTargetConflict("workspace_changed")
    return attempts, next_offset, unverifiable


async def review_workspace_write_recovery(
    journal: ProjectWriteJournal, attempt_id: str, workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
    *, owner_removed: Callable[[ProjectWriteAttempt], bool] | None = None,
) -> ProjectWriteRecoveryReview | None:
    """Review the exact receipt using the selected Workspace instead of a historical owner."""
    with _checked_workspace_snapshot(workspace_for) as workspace:
        identity = await run_local(selected_workspace_identity, workspace, protected)
        attempt = journal.workspace_attempt(attempt_id, str(workspace.root))
        if attempt is None or attempt.base.workspace[0] != str(workspace.root) or attempt.base.workspace[5] != identity:
            return None
        review = await review_project_write_recovery(journal, attempt, workspace_for, protected)
        if not review.actions and owner_removed is not None and owner_removed(attempt):
            family = journal.resolved_family(attempt, allow_retained=False)
            if family:
                revision = sha256(json.dumps([review.revision, family]).encode("utf-8")).hexdigest()
                review = replace(review, actions=("forget",), revision=revision, resolved_family=family)
        if await run_local(selected_workspace_identity, workspace, protected) != identity:
            raise ProjectTargetConflict("workspace_changed")
    return review


async def restore_interrupted_project_write(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, workspace_for: Callable[[], WorkspaceService | None],
    protected: list[Path],
) -> ProjectWriteAttempt:
    """Restore a reviewed parked original only into a vacant name and reconcile the result."""
    if (attempt.kind not in {"edit", "delete"} or attempt.status != "needs_recovery" or attempt.artifact_id is None or attempt.acknowledged_at is not None
            or journal.get(attempt.id) != attempt or journal.has_live_run(attempt)):
        raise ProjectProposalError("project_write_recovery_changed")

    try:
        with ExitStack() as resources:
            with _checked_workspace_snapshot(workspace_for) as snapshot:
                writer = resources.enter_context(_write_from_evidence(snapshot, attempt, protected))
                if attempt.kind == "delete":
                    original = await run_local(writer.open_deleted_original, attempt)
                elif attempt.security_sha256 is not None:
                    original = await run_local(writer.open_parked, security_sha256=attempt.security_sha256)
                else:
                    original = await run_local(writer.open_parked)
                await anyio.lowlevel.checkpoint()
            if journal.get(attempt.id) != attempt or journal.has_live_run(attempt):
                raise ProjectProposalError("project_write_recovery_changed")
            with anyio.CancelScope(shield=True):
                if attempt.kind == "delete":
                    await run_local(writer.restore_deleted_original, attempt, original)
                elif attempt.security_sha256 is not None:
                    await run_local(writer.restore, original, security_sha256=attempt.security_sha256)
                else:
                    await run_local(writer.restore, original)
    except (OSError, ProjectReadError, ProjectWriteMetadataUnverified):
        pass  # Even a raced restore must retain the observed outcome and any competing file.
    with anyio.CancelScope(shield=True):
        recovered = await recheck_project_write(journal, attempt, workspace_for, protected)
        return await cleanup_project_write_artifacts(journal, recovered, workspace_for, protected)


async def acknowledge_project_write_recovery(
    journal: ProjectWriteJournal, attempt: ProjectWriteAttempt, reviewed_target: ProjectTargetRevision,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
) -> ProjectWriteAttempt:
    """Reopen the user-reviewed target with current authority before lifting its write restriction."""
    journal.require_recovery_acknowledgement(attempt, reviewed_target)

    def verify(snapshot: WorkspaceService) -> ProjectTargetRevision:
        """Verify both the reviewed file revision and the active Workspace policy in the worker."""
        reader = ProjectTargetReader(snapshot, reviewed_target.path, protected)
        if attempt.kind == "create":
            with _write_from_evidence(snapshot, attempt, protected) as writer:
                writer.pin_parent()
                reader.verify(reviewed_target)
                if not writer.clean_creation_stage(attempt):
                    raise ProjectProposalError("project_write_recovery_required")
                return reader.verify(reviewed_target).revision
        if attempt.kind == "delete":
            with _write_from_evidence(snapshot, attempt, protected) as writer:
                writer.pin_parent()
                reader.verify(reviewed_target)
                if not writer.verify_deleted_original(attempt):
                    raise ProjectProposalError("project_write_recovery_required")
                return reader.verify(reviewed_target).revision
        return reader.verify(reviewed_target).revision

    with _checked_workspace_snapshot(workspace_for) as snapshot:
        verified_target = await run_local(verify, snapshot)
    return journal.acknowledge_recovery(attempt, verified_target=verified_target,
                                        creation_stage_cleared=attempt.kind == "create",
                                        deletion_original_verified=attempt.kind == "delete")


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


async def decide_project_write_recovery(
    journal: ProjectWriteJournal, review: ProjectWriteRecoveryReview, action: str, expected_revision: str,
    workspace_for: Callable[[], WorkspaceService | None], protected: list[Path],
) -> ProjectWriteAttempt:
    """Apply a freshly reviewed recovery decision through the shared journal and authority checks."""
    if review.revision != expected_revision or action not in review.actions:
        raise ProjectProposalError("project_write_recovery_changed")
    attempt = review.attempt
    if action == "restore":
        return await restore_interrupted_project_write(journal, attempt, workspace_for, protected)
    if action == "acknowledge":
        try:
            if review.acceptance is not None:
                journal.require_recovery_acceptance(attempt, review.acceptance)
                with _checked_workspace_snapshot(workspace_for) as snapshot:
                    observed = await run_local(inspect_project_write, attempt, snapshot, protected)
                    if observed[0] != "needs_recovery" or observed[1] != review.observed_reason:
                        raise ProjectProposalError("project_write_recovery_changed")
                    verified = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                    if verified != review.acceptance:
                        raise ProjectProposalError("project_write_recovery_changed")
                    if attempt.kind == "create":
                        await run_local(_clean_creation_stage_for_acceptance, attempt, snapshot, protected)
                        verified = await run_local(_recovery_acceptance, attempt, snapshot, protected)
                        if verified.entries != review.acceptance.entries or verified.custody != "missing":
                            raise ProjectProposalError("project_write_recovery_changed")
                return journal.accept_recovery(attempt, verified)
            if review.target is None:
                raise ProjectProposalError("project_write_recovery_changed")
            return await acknowledge_project_write_recovery(journal, attempt, review.target, workspace_for, protected)
        except OSError:
            raise ProjectProposalError("project_write_recovery_changed") from None
    if action != "recheck":
        raise ProjectProposalError("project_write_recovery_changed")
    result = await recheck_project_write(journal, attempt, workspace_for, protected)
    return await cleanup_project_write_artifacts(journal, result, workspace_for, protected)


async def reconcile_interrupted_project_writes(
    journal: ProjectWriteJournal, workspace_for: Callable[[str], WorkspaceService | None], protected: list[Path],
) -> set[str]:
    """Reconcile interrupted writes and report owners whose checkpoint holds may have changed."""
    changed = set()
    try:
        interrupted = journal.unfinished()
    except sqlite3.Error:
        logger.warning("Could not read interrupted Workspace write attempts.")
        return changed
    for attempt_id in interrupted:
        try:
            attempt = journal.get(attempt_id)
            result = await recheck_project_write(journal, attempt, lambda: workspace_for(attempt.conversation_id), protected)
            if result.status != attempt.status:
                changed.add(attempt.conversation_id)
        except (ProjectProposalError, sqlite3.Error):
            logger.warning("Could not reconcile a Workspace write attempt.")
    try:
        cleanup = journal.awaiting_artifact_cleanup()
    except sqlite3.Error:
        logger.warning("Could not read settled Workspace writes awaiting cleanup.")
        return changed
    for attempt_id in cleanup:
        try:
            attempt = journal.get(attempt_id)
            result = await cleanup_project_write_artifacts(
                journal, attempt, lambda: workspace_for(attempt.conversation_id), protected,
            )
            if result.artifacts_cleaned_at != attempt.artifacts_cleaned_at:
                changed.add(attempt.conversation_id)
        except (ProjectProposalError, sqlite3.Error):
            logger.warning("Could not resume Workspace write artifact cleanup.")
    return changed
