"""Prepare one model-requested edit for review under a verified single-file grant."""

import json
from codecs import BOM_UTF8
from hashlib import sha256
from pathlib import Path

from pydantic import ValidationError

from services.project_proposal import (
    PreparedProjectProposal, ProjectProposalError, ProjectProposalInput, prepare_project_proposal,
    require_unselected_edit_target,
)
from services.project_target import ProjectTargetReader
from services.project_tools import MAX_TOOL_ARGUMENT_BYTES, PROJECT_EDIT_FUNCTION
from services.workspace_service import WorkspaceService


EDIT_PROJECT_FILE = "edit_project_file"
PROJECT_EDIT_INSTRUCTIONS = (
    "\n\nRead the designated file with `helios_project_read_file` and use its latest `edit_base_ref` as `base_ref`. "
    "Use ascending original UTF-8 byte offsets and exact unique `expected` text. "
    "When `edit_content_start` is present, keep the BOM outside the edit and start at or after that byte. "
    "Use empty `expected` only for an empty file. Approval is required before writing. "
    "Read again after a write or stale reference."
)


def project_edit_functions() -> list[dict]:
    """Expose a bounded edit request without a model-selected path or approval parameter."""
    return [{
        "type": "function", "name": PROJECT_EDIT_FUNCTION,
        "description": "Request approval to edit the designated existing UTF-8 file.",
        "parameters": ProjectProposalInput.model_json_schema(), "strict": False,
    }]


def edit_base_reference(run_id: str, segment_id: str, reference: str) -> str:
    """Retire edit references across runs and replacement execution segments."""
    return sha256(f"edit-base-v1:{run_id}:{segment_id}:{reference}".encode()).hexdigest()


def edit_read_replay(output: str, reference: str) -> dict:
    """Present the native edit reference and any leading BOM boundary without changing the saved read."""
    page = json.loads(output)
    page["edit_base_ref"] = reference
    first = next(iter(page["items"]), None)
    if first and first["byte_start"] == 0 and first["text"].startswith("\ufeff"):
        page["edit_content_start"] = len(BOM_UTF8)
    return page


def capture_edit_base(
    workspace: WorkspaceService, path: str, protected: list[Path], page: dict, run_id: str, segment_id: str,
) -> str:
    """Issue a reference only when the exact target still matches its bounded read."""
    target = ProjectTargetReader(workspace, path, protected).read()
    if (target.revision.path != path or page["file_version"] != target.file_version
            or any(target.data[item["byte_start"]:item["byte_end"]] != item["text"].encode("utf-8")
                   for item in page["items"])):
        raise ProjectProposalError("proposal_base_mismatch")
    return edit_base_reference(run_id, segment_id, target.revision.reference)


def parse_model_edit(call: dict) -> ProjectProposalInput:
    """Check the bounded model input before opening the target."""
    try:
        if len(call["arguments"].encode("utf-8")) > MAX_TOOL_ARGUMENT_BYTES:
            raise ProjectProposalError("mcp_argument_limit")
        return ProjectProposalInput.model_validate(call["parsed_arguments"])
    except (ValidationError, UnicodeError):
        raise ProjectProposalError("invalid_arguments") from None


def prepare_model_edit(
    workspace: WorkspaceService, path: str, protected: list[Path], selected_files: list[str],
    requested: ProjectProposalInput, run_id: str, segment_id: str,
) -> PreparedProjectProposal:
    """Match the visible base reference, then build the exact private approval diff."""
    reader = ProjectTargetReader(workspace, path, protected)
    target = reader.read()
    if (target.revision.path != path
            or requested.base_ref != edit_base_reference(run_id, segment_id, target.revision.reference)):
        raise ProjectProposalError("proposal_base_mismatch")
    require_unselected_edit_target(workspace, reader.root / path, selected_files)
    return prepare_project_proposal(target, requested.model_copy(update={"base_ref": target.revision.reference}))
