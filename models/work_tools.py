"""Store the explicit Work tools selection independently of a transcript or run."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


WorkToolChoices = Annotated[tuple[Literal["explore_project"], ...], Field(max_length=1)]


class WorkToolsSelection(BaseModel):
    """Hold a validated selection and its independent revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: WorkToolChoices = ()
    revision: int = Field(default=0, ge=0, strict=True)

    def with_enabled(self, enabled: WorkToolChoices) -> "WorkToolsSelection":
        """Advance the revision only when the user changes the selection."""
        if enabled == self.enabled:
            return self
        return WorkToolsSelection(enabled=enabled, revision=self.revision + 1)
