"""Resolve approved Work tools into the function schemas and instructions for one request."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace

from models.work_tools import EXPLORE_PROJECT
from services.project_edit_tool import (
    EDIT_PROJECT_FILE, EDIT_PROJECT_FILES, PROJECT_EDIT_INSTRUCTIONS, WORKSPACE_CHANGE_INSTRUCTIONS, WORKSPACE_EDIT_INSTRUCTIONS,
    project_change_functions, project_edit_functions,
)
from services.project_exploration import EXPLORATION_INSTRUCTIONS, project_function_tools


WORKSPACE_SCOPE = "workspace"
WORK_TOOL_CONTRACT_VERSION = 1


class WorkToolSelectionError(ValueError):
    """Reject a selection that cannot produce an authorized set of tool functions."""


@dataclass(frozen=True)
class WorkToolBinding:
    """Supply the model-facing contract for one supported scope of a tool."""

    functions: Callable[[], list[dict]]
    instructions: str


@dataclass(frozen=True)
class WorkToolSpec:
    """Register a tool's explicit scope and any required scoped child tools."""

    default_scope: str
    bindings: Mapping[str, WorkToolBinding]
    requires: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class WorkToolGrant:
    """Describe one effective tool scope and the jobs that require it."""

    id: str
    scope: str
    required_by: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedWorkTools:
    """Pin a request's explicit selections, effective grants, and model input contract."""

    requested: tuple[str, ...]
    grants: tuple[WorkToolGrant, ...]
    functions: list[dict]
    instructions: str

    @property
    def uses_workspace(self) -> bool:
        """Identify work that needs access to the selected Workspace."""
        return any(grant.scope == WORKSPACE_SCOPE for grant in self.grants)

    def metadata(self) -> dict:
        """Serialize authority without duplicating schemas or exposing host paths."""
        return {
            "version": WORK_TOOL_CONTRACT_VERSION,
            "requested": list(self.requested),
            "effective": [
                {**asdict(grant), "required_by": list(grant.required_by)}
                for grant in self.grants
            ],
        }


_REGISTERED_TOOLS = {
    EXPLORE_PROJECT: WorkToolSpec(WORKSPACE_SCOPE, {
        WORKSPACE_SCOPE: WorkToolBinding(lambda: project_function_tools(), EXPLORATION_INSTRUCTIONS),
    }),
    # Preserve the original designated-file grant for saved runs and fixtures.
    EDIT_PROJECT_FILE: WorkToolSpec(WORKSPACE_SCOPE, {
        WORKSPACE_SCOPE: WorkToolBinding(project_edit_functions, PROJECT_EDIT_INSTRUCTIONS),
    }),
    EDIT_PROJECT_FILES: WorkToolSpec(WORKSPACE_SCOPE, {
        WORKSPACE_SCOPE: WorkToolBinding(project_change_functions, WORKSPACE_CHANGE_INSTRUCTIONS),
    }, requires=((EXPLORE_PROJECT, WORKSPACE_SCOPE),)),
}


def resolve_work_tools(
    requested: tuple[str, ...], *, registry: Mapping[str, WorkToolSpec] = _REGISTERED_TOOLS,
) -> ResolvedWorkTools:
    """Compile scoped dependencies with inherited scope taking precedence over a standalone choice."""
    if len(set(requested)) != len(requested):
        raise WorkToolSelectionError("A Work tool was selected more than once.")
    if EDIT_PROJECT_FILE in requested and EXPLORE_PROJECT not in requested:
        raise WorkToolSelectionError("Single-file editing requires a separately authorized Explore scope.")
    requested = tuple(sorted(requested))
    grants: dict[str, WorkToolGrant] = {}

    def include(tool: str, scope: str, ancestors: tuple[str, ...] = ()) -> None:
        """Add one authorized registration and its required actions in stable order."""
        spec = registry.get(tool)
        if spec is None or scope not in spec.bindings or tool in ancestors:
            raise WorkToolSelectionError("A Work tools prerequisite is unavailable.")
        current = grants.get(tool)
        required_by = ()
        if current and current.required_by:
            if ancestors and current.scope != scope:
                raise WorkToolSelectionError("Work tools require incompatible scopes.")
            scope, required_by = current.scope, current.required_by
        if ancestors:
            required_by = tuple(sorted({*required_by, ancestors[-1]}))
        grants[tool] = WorkToolGrant(tool, scope, required_by)
        for child, child_scope in spec.requires:
            include(child, child_scope, (*ancestors, tool))

    for tool in requested:
        if tool not in registry:
            raise WorkToolSelectionError("A selected Work tool is unavailable.")
        include(tool, registry[tool].default_scope)

    ordered_grants = tuple(grants[tool] for tool in sorted(grants))
    bindings = [registry[grant.id].bindings[grant.scope] for grant in ordered_grants]
    functions = [definition for binding in bindings for definition in binding.functions()]
    if len({definition["name"] for definition in functions}) != len(functions):
        raise WorkToolSelectionError("Work tools registered the same function more than once.")
    return ResolvedWorkTools(
        requested, ordered_grants, functions,
        "".join(binding.instructions for binding in bindings),
    )


def restore_work_tools(snapshot: dict) -> ResolvedWorkTools:
    """Validate a recorded scope and schemas while allowing compatible description updates."""
    saved = snapshot.get("work_tool_scope")
    requested = saved.get("requested") if isinstance(saved, dict) else None
    recorded = snapshot.get("tools")
    if (not isinstance(requested, list) or not all(isinstance(tool, str) for tool in requested)
            or not isinstance(recorded, list)):
        raise WorkToolSelectionError("The saved tool selection is unavailable.")
    resolved = resolve_work_tools(tuple(requested))
    candidates = [resolved]
    if EDIT_PROJECT_FILES in requested:
        # An earlier scoped run retains its exact edit-only grant, including on Resume and handoff.
        legacy = WorkToolSpec(WORKSPACE_SCOPE, {
            WORKSPACE_SCOPE: WorkToolBinding(lambda: project_edit_functions(workspace_scope=True), WORKSPACE_EDIT_INSTRUCTIONS),
        }, requires=((EXPLORE_PROJECT, WORKSPACE_SCOPE),))
        candidates.append(resolve_work_tools(tuple(requested), registry={**_REGISTERED_TOOLS, EDIT_PROJECT_FILES: legacy}))
    for candidate in candidates:
        if (candidate.metadata() == saved and candidate.functions and len(recorded) == len(candidate.functions)
                and all(isinstance(previous, dict) and isinstance(previous.get("description"), str)
                        and {**current, "description": previous["description"]} == previous
                        for current, previous in zip(candidate.functions, recorded))):
            return replace(candidate, functions=recorded)
    raise WorkToolSelectionError("The saved tool contract changed.")
