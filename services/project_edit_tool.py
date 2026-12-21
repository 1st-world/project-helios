"""Prepare model-requested Workspace file changes from verified reads and vacant names."""

import json
import re
from codecs import BOM_UTF8
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from models.work_tools import EDIT_PROJECT_FILES
from services.project_proposal import (
    PreparedProjectCreate, PreparedProjectDelete, PreparedProjectOperation, PreparedProjectProposal, PreparedProjectRename,
    ProjectCreateInput, ProjectDeleteInput, ProjectRenameInput,
    ProjectProposalError, ProjectProposalInput, prepare_project_create, prepare_project_delete, prepare_project_proposal,
    prepare_project_rename, require_editable_text, require_unselected_edit_target,
)
from services.project_target import ProjectTargetReader, ProjectTargetRevision
from services.project_tools import (
    MAX_TOOL_ARGUMENT_BYTES, PROJECT_CHANGE_FUNCTIONS, PROJECT_CREATE_FUNCTION, PROJECT_DELETE_FUNCTION,
    PROJECT_EDIT_FUNCTION, PROJECT_RENAME_FUNCTION,
)
from services.project_write_windows import WindowsProjectRename, WindowsProjectWrite
from services.workspace_service import WorkspaceService


EDIT_PROJECT_FILE = "edit_project_file"
PROJECT_EDIT_INSTRUCTIONS = (
    "\n\nRead the designated file with `helios_project_read_file` and use its latest `edit_base_ref` as `base_ref`. "
    "Use ascending original UTF-8 byte offsets and exact unique `expected` text. "
    "When `edit_content_start` is present, keep the BOM outside the edit and start at or after that byte. "
    "Use empty `expected` only for an empty file. Approval is required before writing. "
    "Read again after a write or stale reference."
)
WORKSPACE_EDIT_INSTRUCTIONS = (
    "\n\nEdit only existing UTF-8 Workspace text files. Read each target using `helios_project_read_file` and use its latest `edit_base_ref` as `base_ref`. "
    "Attachment content, including extracted document text, is reference material. Check `edit_base_error` and explain unsupported edits to the user. "
    "Use ascending original UTF-8 byte offsets and exact unique `expected` text. "
    "When `edit_content_start` is present, keep the BOM outside the edit and start at or after that byte. "
    "Use empty `expected` only for an empty file. Approval is required before writing. "
    "Read the file again after a write or stale reference."
)
WORKSPACE_CHANGE_INSTRUCTIONS = (
    "\n\nEdit files is on. Helios asks the user to approve each change or group. Only `status: applied` confirms a change. "
    "Only regular UTF-8 Workspace text files qualify. Attachments, including extracted document text, are references only. "
    "Before editing, deleting or renaming, call `helios_project_read_file`. Copy its latest `edit_base_ref` into `base_ref`. "
    "Explain `edit_base_error`. After a write or `proposal_base_mismatch`, reread before proposing further changes to that file. "
    "For edits, use ascending, nonoverlapping original UTF-8 byte offsets. Start at or after `edit_content_start` (default 0) to preserve the BOM. "
    "Match unique `expected` text exactly, including line endings. Only empty files allow empty `expected`. "
    "Create or rename only to vacant relative paths in existing directories. Batch independent changes only."
)
_CHANGE_INPUTS = {
    PROJECT_EDIT_FUNCTION: ProjectProposalInput, PROJECT_CREATE_FUNCTION: ProjectCreateInput,
    PROJECT_DELETE_FUNCTION: ProjectDeleteInput, PROJECT_RENAME_FUNCTION: ProjectRenameInput,
}


def project_edit_functions(*, workspace_scope: bool = False) -> list[dict]:
    """Expose one bounded edit request whose base reference determines its target."""
    return [{
        "type": "function", "name": PROJECT_EDIT_FUNCTION,
        "description": ("Request approval to edit one existing UTF-8 file using its verified read reference."
                        if workspace_scope else "Request approval to edit the designated existing UTF-8 file."),
        "parameters": ProjectProposalInput.model_json_schema(), "strict": False,
    }]


def project_change_functions() -> list[dict]:
    """Expose the scoped edit and additional single-file actions through the shared approval loop."""
    descriptions = {
        PROJECT_CREATE_FUNCTION: "Request approval to create a UTF-8 file at a vacant Workspace-relative path with exact content, including empty content.",
        PROJECT_DELETE_FUNCTION: "Request approval to delete an existing UTF-8 file using its verified read reference.",
        PROJECT_RENAME_FUNCTION: "Request approval to move an existing UTF-8 file using its verified read reference to a vacant Workspace-relative destination.",
    }
    return project_edit_functions(workspace_scope=True) + [{
        "type": "function", "name": name, "description": description,
        "parameters": _CHANGE_INPUTS[name].model_json_schema(), "strict": False,
    } for name, description in descriptions.items()]


def workspace_edit_granted(snapshot: dict) -> bool:
    """Validate a scope-based grant against the current executable tool contract."""
    scope = snapshot.get("work_tool_scope")
    requested = scope.get("requested") if isinstance(scope, dict) else None
    if ("proposal_target" in snapshot or not isinstance(requested, list)
            or EDIT_PROJECT_FILES not in requested or not all(isinstance(item, str) for item in requested)):
        return False
    # Resolve through the registry after initialization to avoid a store/registry import cycle.
    from services.work_tool_registry import restore_work_tools

    try:
        return EDIT_PROJECT_FILES in restore_work_tools(snapshot).requested
    except ValueError:
        return False


def recorded_workspace_edit_grant(snapshot: dict, function_name: str = PROJECT_EDIT_FUNCTION) -> bool:
    """Recognize a saved scoped change grant and its original function without today's schemas."""
    if not isinstance(snapshot, dict) or "proposal_target" in snapshot:
        return False
    scope = snapshot.get("work_tool_scope")
    if not isinstance(scope, dict) or type(scope.get("version")) is not int or scope["version"] != 1:
        return False
    requested, effective, tools = scope.get("requested"), scope.get("effective"), snapshot.get("tools")
    if (not isinstance(requested, list) or not all(isinstance(item, str) for item in requested)
            or len(set(requested)) != len(requested) or EDIT_PROJECT_FILES not in requested
            or EDIT_PROJECT_FILE in requested or not isinstance(effective, list)
            or not all(isinstance(grant, dict) for grant in effective) or not isinstance(tools, list)):
        return False
    edits = [grant for grant in effective if grant.get("id") == EDIT_PROJECT_FILES]
    reads = [grant for grant in effective if grant.get("id") == "explore_project"]
    definitions = [tool for tool in tools if isinstance(tool, dict) and tool.get("name") == function_name]
    return (function_name in PROJECT_CHANGE_FUNCTIONS and len(edits) == len(reads) == len(definitions) == 1
            and edits[0].get("scope") == reads[0].get("scope") == "workspace"
            and isinstance(edits[0].get("required_by"), list)
            and isinstance(reads[0].get("required_by"), list) and EDIT_PROJECT_FILES in reads[0]["required_by"]
            and definitions[0].get("type") == "function"
            and isinstance(definitions[0].get("parameters"), dict))


def pinned_edit_target(snapshot: dict) -> str | None:
    """Recognize a legacy target without falling back to it for a damaged scoped grant."""
    path = snapshot.get("proposal_target")
    if not isinstance(path, str) or not path:
        return None
    if "work_tool_scope" in snapshot:
        scope = snapshot["work_tool_scope"]
        requested = scope.get("requested") if isinstance(scope, dict) else None
        if not isinstance(requested, list) or EDIT_PROJECT_FILES in requested:
            return None
    return path


def edit_base_reference(run_id: str, segment_id: str, reference: str) -> str:
    """Retire edit references across runs and replacement execution segments."""
    return sha256(f"edit-base-v1:{run_id}:{segment_id}:{reference}".encode()).hexdigest()


def edit_read_replay(output: str, reference: str | None, error: str | None = None) -> dict:
    """Present edit eligibility and any leading BOM boundary in native replay only."""
    page = json.loads(output)
    if reference is None:
        page["edit_base_error"] = {"code": error}
        return page
    page["edit_base_ref"] = reference
    first = next(iter(page["items"]), None)
    if first and first["byte_start"] == 0 and first["text"].startswith("\ufeff"):
        page["edit_content_start"] = len(BOM_UTF8)
    return page


@dataclass(frozen=True)
class VerifiedEditRead:
    """Bind a captured canonical revision to the read result that established it."""

    target: ProjectTargetRevision
    scope: str
    file_version: str


def capture_edit_base(
    workspace: WorkspaceService, path: str, protected: list[Path], page: dict, run_id: str, segment_id: str,
) -> str:
    """Issue a reference only when the exact target still matches its bounded read."""
    target = capture_edit_target(workspace, path, protected, page, workspace_scope=False).target
    if target.path != path:
        raise ProjectProposalError("proposal_base_mismatch")
    return edit_base_reference(run_id, segment_id, target.reference)


def capture_edit_target(
    workspace: WorkspaceService, path: str, protected: list[Path], page: dict, *, workspace_scope: bool = True,
) -> VerifiedEditRead:
    """Recover the canonical file revision corresponding to a successful bounded read."""
    target = ProjectTargetReader(workspace, path, protected).read()
    if (page.get("scope") != path or page["file_version"] != target.file_version
            or any(target.data[item["byte_start"]:item["byte_end"]] != item["text"].encode("utf-8")
                   for item in page["items"])):
        raise ProjectProposalError("proposal_base_mismatch")
    if workspace_scope:
        require_editable_text(target.revision.path, target.data)
    return VerifiedEditRead(target.revision, path, target.file_version)


def parse_model_edit(call: dict) -> ProjectProposalInput:
    """Check the bounded model input before opening the target."""
    return _parse_model_input(call, ProjectProposalInput)


def parse_model_change(call: dict) -> ProjectProposalInput | ProjectCreateInput | ProjectDeleteInput | ProjectRenameInput:
    """Validate a known file-change function and its exact raw and parsed input."""
    name = call.get("name")
    schema = _CHANGE_INPUTS.get(name) if isinstance(name, str) else None
    if schema is None:
        raise ProjectProposalError("invalid_arguments")
    return _parse_model_input(call, schema)


def _parse_model_input(call: dict, schema):
    """Apply the common model argument byte limit and equality check."""
    arguments = call.get("arguments")
    if not isinstance(arguments, str):
        raise ProjectProposalError("invalid_arguments")
    try:
        if len(arguments.encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
            raise ProjectProposalError("mcp_argument_limit")
        parsed = schema.model_validate(call.get("parsed_arguments"))
        if schema.model_validate_json(arguments) != parsed:
            raise ProjectProposalError("invalid_arguments")
        return parsed
    except (ValidationError, UnicodeError):
        raise ProjectProposalError("invalid_arguments") from None


def recorded_change_arguments(call: dict) -> dict:
    """Read matching raw and parsed historical arguments independently of current schemas."""
    arguments = call.get("arguments")
    if not isinstance(arguments, str):
        raise ProjectProposalError("invalid_arguments")
    try:
        parsed = json.loads(arguments)
    except (ValueError, RecursionError):
        raise ProjectProposalError("invalid_arguments") from None
    if not isinstance(parsed, dict) or parsed != call.get("parsed_arguments"):
        raise ProjectProposalError("invalid_arguments")
    return parsed


def recorded_edit_base_ref(call: dict) -> str:
    """Read the original source reference without applying the current edit input schema."""
    parsed = recorded_change_arguments(call)
    reference = parsed.get("base_ref")
    if not isinstance(reference, str) or not re.fullmatch(r"[a-f0-9]{64}", reference):
        raise ProjectProposalError("invalid_arguments")
    return reference


def require_native_change_eligible(reader: ProjectTargetReader, proposal: PreparedProjectOperation) -> None:
    """Check writer support and metadata using only verified handles, without staging or publication."""
    try:
        if isinstance(proposal, PreparedProjectRename):
            destination = ProjectTargetReader(reader.workspace, proposal.destination.path, reader.protected)
            with WindowsProjectRename(reader, proposal.base, destination, proposal.destination) as writer:
                writer.prepare()
            return
        with WindowsProjectWrite(reader, proposal.base, uuid4().hex) as writer:
            if isinstance(proposal, PreparedProjectCreate):
                writer.pin_parent()
                reader.verify_absence(proposal.base)
            elif isinstance(proposal, PreparedProjectProposal):
                writer.open_edit_target()
            elif isinstance(proposal, PreparedProjectDelete):
                writer.prepare_delete()
            else:
                raise ProjectProposalError("proposal_scope_changed")
    except OSError:
        raise ProjectProposalError("project_write_target_unavailable") from None


def prepare_model_edit(
    workspace: WorkspaceService, path: str, protected: list[Path], selected_files: list[str],
    requested: ProjectProposalInput, run_id: str, segment_id: str, *, workspace_scope: bool = False,
) -> PreparedProjectProposal:
    """Match the visible base reference, then build the exact private approval diff."""
    reader = ProjectTargetReader(workspace, path, protected)
    target = reader.read()
    if (target.revision.path != path
            or requested.base_ref != edit_base_reference(run_id, segment_id, target.revision.reference)):
        raise ProjectProposalError("proposal_base_mismatch")
    if workspace_scope:
        require_editable_text(target.revision.path, target.data)
    require_unselected_edit_target(workspace, reader.root / path, selected_files)
    proposal = prepare_project_proposal(target, requested.model_copy(update={"base_ref": target.revision.reference}))
    if workspace_scope:
        require_native_change_eligible(reader, proposal)
    return proposal


def prepare_model_change(
    workspace: WorkspaceService, path: str, protected: list[Path], selected_files: list[str],
    requested: ProjectCreateInput | ProjectDeleteInput | ProjectRenameInput, run_id: str, segment_id: str,
) -> PreparedProjectOperation:
    """Build an exact additional-operation review and verify native eligibility without effects."""
    reader = ProjectTargetReader(workspace, path, protected)
    require_unselected_edit_target(workspace, reader.root / path, selected_files)
    try:
        if isinstance(requested, ProjectCreateInput):
            base = reader.capture_absence()
            if base.path != requested.path:
                raise ProjectProposalError("proposal_scope_changed")
            proposal = prepare_project_create(base, requested.content)
            require_native_change_eligible(reader, proposal)
            return proposal
        target = reader.read()
        if (target.revision.path != path
                or requested.base_ref != edit_base_reference(run_id, segment_id, target.revision.reference)):
            raise ProjectProposalError("proposal_base_mismatch")
        if isinstance(requested, ProjectRenameInput):
            destination_reader = ProjectTargetReader(workspace, requested.destination, protected)
            destination = destination_reader.capture_absence()
            if destination.path != requested.destination:
                raise ProjectProposalError("proposal_scope_changed")
            require_unselected_edit_target(workspace, destination_reader.root / destination.path, selected_files)
            proposal = prepare_project_rename(target, destination)
        else:
            proposal = prepare_project_delete(target)
        require_native_change_eligible(reader, proposal)
        return proposal
    except OSError:
        raise ProjectProposalError("project_write_target_unavailable") from None
