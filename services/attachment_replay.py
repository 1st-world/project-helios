"""Replay saved text attachments on retained user messages in model input.

Give current selections priority and enforce file-count, byte, and token limits.
"""

import sqlite3
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass
from pathlib import PurePath
from uuid import UUID

from models.attachment import AttachmentSource, UploadedAttachment
from services.attachment_errors import AttachmentError
from services.attachment_service import AttachmentService, PreparedAttachments
from services.context_budget import ContextBudget
from services.local_work import check_local_cancelled
from services.prompt_builder import PromptBuilder


@dataclass
class HistoryAttachments:
    """Hold an augmented reply and the old copies included in it."""

    instructions: str
    inputs: list[dict]
    references: list[dict]
    limited: int = 0
    unavailable: int = 0


def replay_history_attachments(
    instructions: str, inputs: list[dict], slots: list[tuple[int, list[dict]]],
    service: AttachmentService, current: PreparedAttachments, limit: int, *,
    tools: list[dict] | None = None, instructions_suffix: str = "",
    preview_prepare: Callable[[AttachmentService, list[AttachmentSource], int], PreparedAttachments] | None = None,
) -> HistoryAttachments:
    """Give current files priority, then restore each old copy once at its newest message."""
    reply = HistoryAttachments(instructions, list(inputs), [])
    seen = {
        item["reference"]["attachment_id"] for item in current.metadata
        if item.get("reference", {}).get("source") == "upload"
    }
    candidates = []
    for position, sources in slots:
        for number, source in enumerate(sources, start=1):
            if source["source"] != "upload":
                # A legacy Workspace reference can now point to different bytes.
                reply.unavailable += 1
                continue
            identity = source["attachment_id"]
            if identity not in seen:
                seen.add(identity)
                candidates.append((position, number, identity))
    if not candidates:
        return reply

    attachment_instructions = (
        instructions if current.content else instructions + "\n\n" + PromptBuilder.ATTACHMENT_INSTRUCTIONS
    )
    remaining = limit - ContextBudget.estimate(
        attachment_instructions + instructions_suffix, inputs,
        visual_tokens=current.visual_tokens, tools=tools,
    )
    reader = copy(service)
    slots_left = max(0, reader.MAX_FILES - len(current.metadata))
    remaining_bytes = reader.MAX_TOTAL_BYTES - sum(item["size_bytes"] for item in current.metadata)
    metadata = reader.store.describe_copies({identity for _, _, identity in candidates}) if reader.store else {}
    for position, number, identity in candidates:
        check_local_cancelled()
        copy_info = metadata.get(identity)
        filename = copy_info and copy_info["filename"]
        # Keep native media explicit, since the selected model may have changed.
        if filename and PurePath(filename).suffix.lower() in reader.IMAGE_EXTENSIONS | {".pdf"}:
            continue
        if not copy_info or not copy_info["available"]:
            reply.unavailable += 1
            continue
        if remaining <= 0 or not slots_left or copy_info["size_bytes"] > remaining_bytes:
            reply.limited += 1
            continue
        # Charge attempted reads too, including files that eventually fail token admission.
        slots_left -= 1
        reader.MAX_TOTAL_BYTES = remaining_bytes
        remaining_bytes -= copy_info["size_bytes"]
        try:
            sources = [UploadedAttachment(source="upload", attachment_id=UUID(identity))]
            prepared = (
                preview_prepare(reader, sources, number) if preview_prepare is not None
                else reader.prepare_sources(sources, first_number=number)
            )
        except AttachmentError as exc:
            if exc.status_code == 413:
                reply.limited += 1
            else:
                reply.unavailable += 1
            continue
        except (OSError, sqlite3.Error):
            reply.unavailable += 1
            continue
        if not prepared.content or any(part["type"] != "input_text" for part in prepared.content):
            continue

        old = reply.inputs[position]
        body = old["content"]
        if isinstance(body, str):
            body = [{"type": "input_text", "text": body}]
        augmented = {**old, "content": [*body, *prepared.content]}
        cost = ContextBudget.estimate("", [augmented]) - ContextBudget.estimate("", [old])
        if cost > remaining:
            reply.limited += 1
            continue
        remaining -= cost
        reply.instructions = attachment_instructions
        reply.inputs[position] = augmented
        reply.references.append(prepared.metadata[0]["reference"])
    return reply

