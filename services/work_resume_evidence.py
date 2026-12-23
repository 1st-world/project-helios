"""Verify Workspace authority and distinguish stale evidence from an inconclusive check.

Prepare a current overview and bounded tool results when active or paused work refreshes its evidence.
"""

import json
import re
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import PurePosixPath
from time import monotonic
from typing import Literal, get_args

from services.context_budget import ContextChangedError
from services.project_access import ProjectReadError
from services.project_overview import build_project_overview
from services.project_reader import SCAN_WORK_WINDOWS, ProjectReader, has_inaccessible_omissions, uses_scan_budget
from services.project_tools import FUNCTION_PREFIX, TOOL_NAMES, validate_arguments
from services.work_approval import (
    APPROVAL_DENIED, SKIPPED_AFTER_DENIAL, SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE,
)
from services.work_resume import WorkspaceCheckpoint, workspace_checkpoint


MAX_RECHECK_PAGES = 32
RECHECK_SECONDS = 5
DEFAULT_AUTOMATIC_REFRESH_LIMIT = 1
WorkspaceChangePolicy = Literal["pause_for_review", "refresh_evidence", "refresh_and_replan"]
WORKSPACE_CHANGE_POLICIES = get_args(WorkspaceChangePolicy)
DEFAULT_WORKSPACE_CHANGE_POLICY = "refresh_evidence"
REFRESH_PAUSE_REASONS = frozenset({
    "workspace_changed", "workspace_changed_before_write", "workspace_changed_after_write", "refresh_limit",
})
_NON_EVIDENCE_ERRORS = {
    "cursor_expired", "invalid_cursor", "cursor_capacity", "invalid_arguments", "mcp_argument_limit",
    APPROVAL_DENIED, SKIPPED_AFTER_DENIAL, SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE,
}
_INCONCLUSIVE_READ_ERRORS = _NON_EVIDENCE_ERRORS | {
    "workspace_changed", "workspace_required", "ignore_policy_unavailable",
    "directory_changed", "file_changed", "file_identity_unavailable", "result_limit",
}


def observation_depends_on_write(tool: str, arguments: dict, path: str, *, entry_changed: bool = False) -> bool:
    """Identify reads and searches whose coverage is affected by a content or entry change."""
    if not isinstance(arguments, dict):
        return False
    scope = arguments.get("path", ".")
    if not isinstance(scope, str):
        return False
    # Case folding conservatively retires alternate spellings of the edited Windows entry.
    target, scope = PurePosixPath(path.casefold()), PurePosixPath(scope.casefold())
    if tool == FUNCTION_PREFIX + "read_file":
        return target == scope
    if tool == FUNCTION_PREFIX + "search_text" or (entry_changed and tool == FUNCTION_PREFIX + "search_filename"):
        return target.is_relative_to(scope)
    return entry_changed and tool == FUNCTION_PREFIX + "list_files" and scope in {target, target.parent}


def workspace_write_boundaries(saved: dict) -> tuple[dict, dict]:
    """Validate legacy content boundaries and the optional independent directory-entry boundaries."""
    writes = saved.get("workspace_write_boundaries", {})
    entries = saved.get("workspace_entry_boundaries", {})
    for boundaries in (writes, entries):
        if not isinstance(boundaries, dict) or any(
            not isinstance(path, str) or not path or not isinstance(position, list) or len(position) != 2
            or any(type(index) is not int or index < 0 for index in position)
            for path, position in boundaries.items()
        ):
            raise ValueError("Saved Workspace write boundaries are unavailable.")
    if any(path not in writes or position > writes[path] for path, position in entries.items()):
        raise ValueError("Saved Workspace entry boundaries are unavailable.")
    prior = saved.get("workspace_refresh_last_write", [])
    if prior != [] and (not isinstance(prior, list) or len(prior) != 2
                        or any(type(index) is not int or index < 0 for index in prior)
                        or prior > max(writes.values(), default=[])):
        raise ValueError("The saved refresh position is unavailable.")
    return writes, entries


class WorkspaceEvidenceChanged(ContextChangedError):
    """Keep the Resume conflict code when the available evidence cannot be verified."""

    code = "resume_evidence_changed"

    def __init__(self, message: str, *, issue: str | None = None) -> None:
        """Carry a stable display reason alongside the current explanation."""
        super().__init__(message)
        self.issue = issue

    def detail(self) -> dict:
        """Describe the evidence failure for both stream consumers."""
        return {"code": self.code, "message": str(self), **({"evidence_issue": self.issue} if self.issue else {})}


class WorkspaceEvidenceStale(WorkspaceEvidenceChanged):
    """A stable comparison found a different overview or observation under the saved authority."""


@dataclass(frozen=True)
class WorkspaceRefresh:
    """Carry a current overview and freshly queried pages without old provider state."""

    checkpoint: WorkspaceCheckpoint
    overview: str
    observations: list[dict]
    overview_changed: bool = False
    changed_pages: frozenset[int] = frozenset()
    superseded_changes: tuple[dict, ...] = ()
    applied_changes: tuple[dict, ...] = ()
    changed_entries: frozenset[str] = frozenset()

    def message(self) -> dict:
        """Present current evidence and explicit coverage as provider-neutral data."""
        results = []
        for index, observation in enumerate(self.observations):
            result = json.loads(observation["output"])
            result.pop("next_cursor", None)
            results.append({
                "tool": observation["tool"], "arguments": observation["arguments"], "result": result,
                **({"page_changed": True} if index in self.changed_pages else {}),
            })
        change = "The root overview changed." if self.overview_changed else "Workspace evidence changed."
        data: dict | list = results
        if self.superseded_changes or self.applied_changes:
            data = {"current_observations": results}
        if self.applied_changes:
            change += (
                " Applied changes are historical. Do not repeat them. Current entries show presence only."
                " Read again before relying on file contents."
            )
            data["applied_changes"] = self.applied_changes
            data["current_entries"] = [
                {"path": path, "state": _write_entry_state(entry),
                 **({"changed_since_checkpoint": True} if path in self.changed_entries else {})}
                for path, entry in self.checkpoint.write_entries
            ]
        if self.superseded_changes:
            change += " Pending changes and remaining calls were not executed. Recheck targets before proposing changes for new approval."
            data["unexecuted_changes"] = self.superseded_changes
        return {
            "role": "user",
            "content": (
                f"Refreshed Workspace observations (JSON data). {change} "
                "Reassess the original request against current results. Preserve external changes. "
                "Old cursors and edit references expired. Recheck missing or partial results as needed.\n"
                + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            ),
        }


def _write_entry_state(entry: tuple | None) -> str:
    """Describe a checked write path without exposing excluded or directory contents."""
    if entry is None:
        return "vacant"
    if isinstance(entry[0], str):
        if entry[0] in {"directory", "missing_parent"}:
            return entry[0]
        return "unavailable"
    return "file"


def _evidence_unverified() -> WorkspaceEvidenceChanged:
    """Describe an inconclusive check without exposing file data."""
    return WorkspaceEvidenceChanged("Workspace evidence could not be confirmed.")


def _require_verifiable_page(page: dict, deadline: float) -> None:
    """Reject expired reads and pages that could not cover inaccessible entries."""
    if monotonic() >= deadline or has_inaccessible_omissions(page):
        raise _evidence_unverified()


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
            raise _evidence_unverified()
        if previous.get("error", {}).get("code") in _NON_EVIDENCE_ERRORS:
            continue
        arguments = observation["arguments"]
        validate_arguments(name, arguments)
        seed = observation.get("refresh_seed") is True
        if seed and arguments.get("cursor"):
            raise _evidence_unverified()
        pages.append((name, arguments, previous, seed))
    return pages


def recheck_project_evidence(
    reader: ProjectReader, observations: list[dict], *, strict_reads: bool = False,
) -> None:
    """Compare bounded read-only pages and replay only their recorded continuations."""
    if len(observations) > MAX_RECHECK_PAGES:
        raise _evidence_unverified()
    deadline = monotonic() + RECHECK_SECONDS
    limits = reader.limits
    cursors: dict[str, str] = {}
    try:
        pages = _replay_pages(observations)
        if strict_reads and pages:
            # A changed manifest invalidates consent to replay prior scopes, even for comparison.
            raise WorkspaceEvidenceStale("Workspace changes require fresh read approval.")
        referenced_cursors = {arguments["cursor"] for _, arguments, _, _ in pages if arguments.get("cursor")}
        for name, arguments, previous, seed in pages:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _evidence_unverified()
            token = arguments.get("cursor")
            replay_cursor = None
            if token:
                if name != "read_file" and "error" in previous:
                    raise _evidence_unverified()
                replay_cursor = cursors.pop(token)
                arguments = {**arguments, "cursor": replay_cursor}
            windows = SCAN_WORK_WINDOWS if uses_scan_budget(name, arguments.get("start_line", 1)) else 1
            reader.limits = replace(limits, call_seconds=min(limits.call_seconds, remaining / windows))
            try:
                current = reader.call(name, arguments)
            except ProjectReadError as exc:
                if exc.code in _INCONCLUSIVE_READ_ERRORS:
                    raise _evidence_unverified() from None
                current = {"contract_version": "0.1", "error": {"code": exc.code}}
            except (FileNotFoundError, NotADirectoryError):
                current = {"contract_version": "0.1", "error": {"code": "file_access_error"}}
            finally:
                if replay_cursor is not None:
                    reader.discard_cursor(replay_cursor)
            previous_cursor = previous.get("next_cursor")
            current_cursor = current.get("next_cursor")
            try:
                _require_verifiable_page(current, deadline)
                partial = previous.get("complete") is False if seed else bool(previous_cursor)
                if (partial != bool(current_cursor)
                        or _comparable_page(previous, name, arguments) != _comparable_page(current, name, arguments)):
                    raise WorkspaceEvidenceStale("A saved Workspace observation changed.")
                if seed:
                    continue
                if current_cursor and previous_cursor in referenced_cursors:
                    cursors[previous_cursor] = current_cursor
                    current_cursor = None
            finally:
                if current_cursor:
                    reader.discard_cursor(current_cursor)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise _evidence_unverified() from None
    finally:
        for cursor in cursors.values():
            reader.discard_cursor(cursor)
        reader.limits = limits


def require_workspace_authority(
    workspace, protected, saved: dict, *, for_resume: bool = False, write_paths: tuple[str, ...] = (),
    allow_nonfile_write_paths: bool = False,
) -> WorkspaceCheckpoint:
    """Check pinned authority, allowing Resume to retain a modern checkpoint on scan failure."""
    authority = saved.get("workspace_authority")
    try:
        current = workspace_checkpoint(
            workspace, protected, previous_manifest=saved.get("workspace_fingerprint"),
            write_paths=write_paths, allow_nonfile_write_paths=allow_nonfile_write_paths,
        )
    except ContextChangedError:
        if not for_resume or authority is None:
            raise
        raise _evidence_unverified() from None
    if authority is None and not current.matches_manifest(saved.get("workspace_fingerprint")):
        raise ContextChangedError("Workspace files changed while paused. Prepare a new request instead of resuming saved work.")
    if authority is not None and current.authority != authority:
        raise ContextChangedError("Workspace access or identity changed. Prepare a new request to continue.")
    return current


def _evidence_checkpoint(workspace, protected, saved: dict) -> WorkspaceCheckpoint:
    """Track the last verified file or vacancy even when its previous reads have been retired."""
    try:
        writes, _ = workspace_write_boundaries(saved)
    except ValueError:
        raise _evidence_unverified() from None
    stamps = saved.get("workspace_write_entries", {})
    if (not isinstance(stamps, dict) or set(stamps) != set(writes)
            or any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value))
                   for value in stamps.values())):
        raise _evidence_unverified()
    digest = saved.get("workspace_write_overview_sha256")
    if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise _evidence_unverified()
    return require_workspace_authority(
        workspace, protected, saved, for_resume=True, write_paths=tuple(stamps),
        allow_nonfile_write_paths=True,
    )


def require_workspace_evidence(
    workspace, protected, saved: dict, observations: list[dict], *, strict_reads: bool = False,
) -> WorkspaceCheckpoint:
    """Permit changed entries only after confirming the pinned authority and saved observations."""
    current = _evidence_checkpoint(workspace, protected, saved)
    entries_changed = current.entry_stamps() != saved.get("workspace_write_entries", {})
    if current.matches_manifest(saved.get("workspace_fingerprint")) and not entries_changed:
        return current
    overview_digest = saved.get("workspace_write_overview_sha256") or saved.get("workspace_overview_sha256")
    if not overview_digest:
        raise _evidence_unverified()
    try:
        if entries_changed:
            raise WorkspaceEvidenceStale("A previously changed Workspace entry changed again.")
        overview = build_project_overview(workspace, protected, require_available=True)
        if sha256(overview.encode("utf-8")).hexdigest() != overview_digest:
            raise WorkspaceEvidenceStale("The saved Workspace overview changed.")
        with closing(ProjectReader(workspace.root, protected, options=workspace.read_options)) as reader:
            recheck_project_evidence(reader, observations, strict_reads=strict_reads)
    except WorkspaceEvidenceStale:
        if _evidence_checkpoint(workspace, protected, saved) != current:
            raise _evidence_unverified() from None
        raise
    except (OSError, ProjectReadError):
        raise _evidence_unverified() from None
    if _evidence_checkpoint(workspace, protected, saved) != current:
        raise _evidence_unverified()
    return current


def prepare_workspace_refresh(workspace, protected, saved: dict, observations: list[dict]) -> WorkspaceRefresh:
    """Refresh previously used scopes under the same authority and fixed local limits."""
    if not saved.get("workspace_overview_sha256") or len(observations) > MAX_RECHECK_PAGES:
        raise _evidence_unverified()
    checkpoint = _evidence_checkpoint(workspace, protected, saved)
    fresh = []
    pages = {}
    changed_pages = set()
    deadline = monotonic() + RECHECK_SECONDS
    try:
        overview = build_project_overview(workspace, protected, require_available=True)
        with closing(ProjectReader(workspace.root, protected, options=workspace.read_options)) as reader:
            limits = reader.limits
            for name, arguments, previous, _ in _replay_pages(observations):
                if arguments.get("cursor"):
                    continue
                key = (name, json.dumps(arguments, ensure_ascii=False, sort_keys=True))
                prior = _comparable_page(previous, name, arguments)
                if key in pages:
                    index, page = pages[key]
                    if prior != page:
                        changed_pages.add(index)
                    continue
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise _evidence_unverified()
                windows = SCAN_WORK_WINDOWS if uses_scan_budget(name, arguments.get("start_line", 1)) else 1
                reader.limits = replace(limits, call_seconds=min(limits.call_seconds, remaining / windows))
                try:
                    result = reader.call(name, arguments)
                except ProjectReadError as exc:
                    if exc.code in _INCONCLUSIVE_READ_ERRORS:
                        raise _evidence_unverified() from exc
                    result = {"contract_version": "0.1", "error": {"code": exc.code}}
                except (FileNotFoundError, NotADirectoryError):
                    result = {"contract_version": "0.1", "error": {"code": "file_access_error"}}
                cursor = result.pop("next_cursor", None)
                if cursor:
                    reader.discard_cursor(cursor)
                _require_verifiable_page(result, deadline)
                page = _comparable_page(result, name, arguments)
                pages[key] = (len(fresh), page)
                if prior != page:
                    changed_pages.add(len(fresh))
                fresh.append({
                    "tool": FUNCTION_PREFIX + name, "arguments": arguments,
                    "output": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                })
        if (monotonic() >= deadline
                or _evidence_checkpoint(workspace, protected, saved) != checkpoint):
            raise _evidence_unverified()
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise _evidence_unverified() from None
    prior = saved.get("workspace_write_overview_sha256") or saved["workspace_overview_sha256"]
    overview_changed = sha256(overview.encode("utf-8")).hexdigest() != prior
    changed_entries = frozenset(path for path, stamp in checkpoint.entry_stamps().items()
                                if saved["workspace_write_entries"][path] != stamp)
    return WorkspaceRefresh(checkpoint, overview, fresh, overview_changed, frozenset(changed_pages),
                            changed_entries=changed_entries)
