"""Store explicit Work tools choices independently of a transcript or run."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


EXPLORE_PROJECT: Literal["explore_project"] = "explore_project"
EDIT_PROJECT_FILES = "edit_project_files"
SelectableWorkTool = Literal["explore_project", "edit_project_files"]
WorkToolChoices = Annotated[tuple[SelectableWorkTool, ...], Field(max_length=2)]


class WorkToolsSelection(BaseModel):
    """Hold a validated selection and its independent revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: WorkToolChoices = ()
    revision: int = Field(default=0, ge=0, strict=True)

    @field_validator("enabled")
    @classmethod
    def unique_choices(cls, enabled: WorkToolChoices) -> WorkToolChoices:
        """Reject duplicate selections in persisted conversations and browser drafts."""
        if len(set(enabled)) != len(enabled):
            raise ValueError("A Work tool was selected more than once.")
        return enabled

    def with_enabled(self, enabled: WorkToolChoices) -> "WorkToolsSelection":
        """Advance the revision only when the user changes the selection."""
        if set(enabled) == set(self.enabled):
            return self
        return WorkToolsSelection(enabled=tuple(sorted(enabled)), revision=self.revision + 1)
