"""Represent verified work action intent and evaluate its approval policy."""

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Literal


ApprovalRule = Literal["block", "ask", "allow"]
ActionEffect = Literal["read", "change", "command", "search", "private_search", "apply"]
APPROVAL_DENIED = "approval_denied"
SKIPPED_AFTER_DENIAL = "skipped_after_denial"
SKIPPED_AFTER_GROUP_PAUSE = "skipped_after_group_pause"
SKIPPED_AFTER_WORKSPACE_CHANGE = "skipped_after_workspace_change"


@dataclass(frozen=True)
class WorkActionIntent:
    """Bind a host-verified action to its target, input, and review revision."""

    target_mode: Literal["workspace", "working_copy", "external"]
    target_id: str
    effect: ActionEffect
    revision: str

    def fingerprint(self, call: dict) -> str:
        """Identify the exact action without storing another copy of its inputs."""
        return sha256(json.dumps(
            [asdict(self), call["name"], call["arguments"]],
            sort_keys=True, ensure_ascii=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()


def approval_rule(effect: ActionEffect, *matched_rules: ApprovalRule, eligible: bool) -> ApprovalRule:
    """Evaluate rules already matched to the verified action and its target scope."""
    if not eligible or "block" in matched_rules:
        return "block"
    if effect in {"private_search", "apply"} or "ask" in matched_rules:
        return "ask"
    if effect == "read" or "allow" in matched_rules:
        return "allow"
    return "ask"


def project_reads_require_approval(run: dict) -> bool:
    """Read the run's pinned policy, including automatic reads for legacy runs."""
    return run.get("snapshot", {}).get("project_read_approval") == "ask"
