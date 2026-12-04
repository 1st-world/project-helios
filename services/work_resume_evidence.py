"""Verify Workspace authority at Work run checkpoints and recheck saved evidence on Resume.

Prepare a current overview and bounded tool results when a resumed run refreshes its evidence.
"""

import json
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from time import monotonic

from services.context_budget import ContextChangedError
from services.project_access import ProjectReadError
from services.project_overview import build_project_overview
from services.project_reader import SCAN_WORK_WINDOWS, ProjectReadLimits, ProjectReader, uses_scan_budget
from services.project_tools import FUNCTION_PREFIX, TOOL_NAMES, validate_arguments
from services.work_resume import WorkspaceCheckpoint, workspace_checkpoint


MAX_RECHECK_PAGES = 32
RECHECK_SECONDS = 5
_NON_EVIDENCE_ERRORS = {"cursor_expired", "invalid_cursor", "cursor_capacity", "invalid_arguments", "mcp_argument_limit"}


class WorkspaceEvidenceChanged(ContextChangedError):
    """A saved observation changed or could not be confirmed within the recheck limits."""

    code = "resume_evidence_changed"


@dataclass(frozen=True)
class WorkspaceRefresh:
    """Carry a current overview and freshly queried pages without old provider state."""

    checkpoint: WorkspaceCheckpoint
    overview: str
    observations: list[dict]

    def message(self) -> dict:
        """Present current evidence and explicit coverage as provider-neutral data."""
        results = []
        for observation in self.observations:
            result = json.loads(observation["output"])
            result.pop("next_cursor", None)
            results.append({
                "tool": observation["tool"], "arguments": observation["arguments"], "result": result,
            })
        return {
            "role": "user",
            "content": (
                "Refreshed Workspace observations (JSON data). Earlier attempts and cursors were retired. "
                "Continue the original request. Use current project tools for missing or partial results.\n"
                + json.dumps(results, ensure_ascii=False, separators=(",", ":"))
            ),
        }


def _evidence_changed() -> WorkspaceEvidenceChanged:
    """Describe a changed or unverified observation without exposing file data."""
    return WorkspaceEvidenceChanged("Workspace evidence could not be confirmed.")


def _comparable_page(page: dict, name: str, arguments: dict) -> dict:
    """Compare observed data and coverage while ignoring generated cursor values."""
    result = {key: value for key, value in page.items() if key not in {"next_cursor", "bytes_processed"}}
    if (page.get("complete") and not arguments.get("cursor")
            and name in {"list_files", "search_filename", "search_text"}):
        result["items"] = sorted(result["items"], key=lambda item: (
            item["path"], item.get("line", 0), item.get("column", 0),
        ))
    return result


def _replay_pages(observations: list[dict]) -> list[tuple[str, dict, dict, bool]]:
    """Keep only saved observations that can participate in local verification."""
    pages = []
    for observation in observations:
        name = observation["tool"].removeprefix(FUNCTION_PREFIX)
        previous = json.loads(observation["output"])
        if observation["tool"] != FUNCTION_PREFIX + name or name not in TOOL_NAMES:
            raise _evidence_changed()
        if previous.get("error", {}).get("code") in _NON_EVIDENCE_ERRORS:
            continue
        arguments = observation["arguments"]
        validate_arguments(name, arguments)
        seed = observation.get("refresh_seed") is True
        if seed and arguments.get("cursor"):
            raise _evidence_changed()
        pages.append((name, arguments, previous, seed))
    return pages


def recheck_project_evidence(reader: ProjectReader, observations: list[dict]) -> None:
    """Repeat saved read-only scopes with fresh local cursors and bounded verification work."""
    if len(observations) > MAX_RECHECK_PAGES:
        raise _evidence_changed()
    deadline = monotonic() + RECHECK_SECONDS
    limits = reader.limits
    cursors: dict[str, str] = {}
    try:
        pages = _replay_pages(observations)
        referenced_cursors = {arguments["cursor"] for _, arguments, _, _ in pages if arguments.get("cursor")}
        for name, arguments, previous, seed in pages:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _evidence_changed()
            token = arguments.get("cursor")
            replay_cursor = None
            if token:
                if name != "read_file" and "error" in previous:
                    raise _evidence_changed()
                replay_cursor = cursors.pop(token)
                arguments = {**arguments, "cursor": replay_cursor}
            windows = SCAN_WORK_WINDOWS if uses_scan_budget(name, arguments.get("start_line", 1)) else 1
            reader.limits = replace(limits, call_seconds=min(limits.call_seconds, remaining / windows))
            try:
                current = reader.call(name, arguments)
            except (ProjectReadError, OSError) as exc:
                current = {"contract_version": "0.1", "error": {"code": getattr(exc, "code", "file_access_error")}}
            finally:
                if replay_cursor is not None:
                    reader.discard_cursor(replay_cursor)
            previous_cursor = previous.get("next_cursor")
            current_cursor = current.get("next_cursor")
            try:
                partial = previous.get("complete") is False if seed else bool(previous_cursor)
                if (monotonic() >= deadline or partial != bool(current_cursor)
                        or _comparable_page(previous, name, arguments) != _comparable_page(current, name, arguments)):
                    raise _evidence_changed()
                if seed:
                    continue
                if current_cursor and previous_cursor in referenced_cursors:
                    cursors[previous_cursor] = current_cursor
                    current_cursor = None
                if current_cursor and name != "read_file":
                    raise _evidence_changed()
            finally:
                if current_cursor:
                    reader.discard_cursor(current_cursor)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise _evidence_changed() from None
    finally:
        for cursor in cursors.values():
            reader.discard_cursor(cursor)
        reader.limits = limits


def require_workspace_authority(workspace, protected, saved: dict) -> WorkspaceCheckpoint:
    """Check Workspace authority while preserving strict legacy manifest validation."""
    current = workspace_checkpoint(workspace, protected)
    authority = saved.get("workspace_authority")
    if authority is None and current.manifest != saved.get("workspace_fingerprint"):
        raise ContextChangedError("Workspace files changed while paused. Prepare a new request instead of resuming saved work.")
    if authority is not None and current.authority != authority:
        raise ContextChangedError("Workspace access or identity changed. Prepare a new request to continue.")
    return current


def require_workspace_evidence(
    workspace, protected, saved: dict, observations: list[dict],
) -> WorkspaceCheckpoint:
    """Permit changed entries only after confirming the pinned authority and saved observations."""
    current = require_workspace_authority(workspace, protected, saved)
    if current.manifest == saved.get("workspace_fingerprint"):
        return current
    overview = build_project_overview(workspace, protected)
    if sha256(overview.encode("utf-8")).hexdigest() != saved.get("workspace_overview_sha256"):
        raise _evidence_changed()
    try:
        with closing(ProjectReader(workspace.root, protected, options=workspace.read_options)) as reader:
            recheck_project_evidence(reader, observations)
        if workspace_checkpoint(workspace, protected) != current:
            raise _evidence_changed()
    except (OSError, ProjectReadError):
        raise _evidence_changed() from None
    return current


def prepare_workspace_refresh(workspace, protected, saved: dict, observations: list[dict]) -> WorkspaceRefresh:
    """Refresh previously used scopes under the same authority and fixed local limits."""
    if not saved.get("workspace_overview_sha256") or len(observations) > MAX_RECHECK_PAGES:
        raise _evidence_changed()
    checkpoint = require_workspace_authority(workspace, protected, saved)
    fresh = []
    seen = set()
    deadline = monotonic() + RECHECK_SECONDS
    try:
        overview = build_project_overview(workspace, protected, require_available=True)
        with closing(ProjectReader(workspace.root, protected, options=workspace.read_options)) as reader:
            limits = reader.limits
            for name, arguments, _, _ in _replay_pages(observations):
                if arguments.get("cursor"):
                    continue
                key = (name, json.dumps(arguments, ensure_ascii=False, sort_keys=True))
                if key in seen:
                    continue
                seen.add(key)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise _evidence_changed()
                windows = SCAN_WORK_WINDOWS if uses_scan_budget(name, arguments.get("start_line", 1)) else 1
                reader.limits = replace(limits, call_seconds=min(limits.call_seconds, remaining / windows))
                try:
                    result = reader.call(name, arguments)
                except ProjectReadError as exc:
                    if exc.code in {"workspace_changed", "file_changed", "directory_changed", "ignore_policy_unavailable"}:
                        raise _evidence_changed() from exc
                    result = {"contract_version": "0.1", "error": {"code": exc.code}}
                except OSError as exc:
                    if not isinstance(exc, FileNotFoundError):
                        raise _evidence_changed() from exc
                    result = {"contract_version": "0.1", "error": {"code": "file_access_error"}}
                cursor = result.pop("next_cursor", None)
                if cursor:
                    reader.discard_cursor(cursor)
                fresh.append({
                    "tool": FUNCTION_PREFIX + name, "arguments": arguments,
                    "output": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                })
        if monotonic() >= deadline or require_workspace_authority(workspace, protected, saved) != checkpoint:
            raise _evidence_changed()
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise _evidence_changed() from None
    return WorkspaceRefresh(checkpoint, overview, fresh)
