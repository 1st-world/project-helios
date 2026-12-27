"""Persist transcripts, memory, and independently versioned composer choices as local JSON."""

import json
import logging
import os
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import UUID, uuid4

from models.conversation import Conversation
from models.message import Message
from models.work_tools import WorkToolsSelection
from models.workspace import WorkspaceBinding
from services.attachment_errors import AttachmentReferencesUnavailableError
from services.checkpoint_references import CheckpointReferences
from services.project_access import signature
from services.project_proposal import ProjectProposalError
from services.work_run_store import WorkRunStore

logger = logging.getLogger(__name__)


class ConversationUnavailableError(ValueError):
    """A pending operation holds a deleted or unregistered conversation."""


class ConversationProfileConflictError(ValueError):
    """A model selection was updated after the caller read its independent revision."""


class ConversationManager:
    """Mutations run synchronously on one event loop in a single server process."""

    def __init__(
        self, storage_root: Path, *,
        default_profile_id: Callable[[], str | None] | None = None,
    ) -> None:
        """Create the storage directory and load existing conversations into memory."""
        self._storage_root = storage_root
        self._default_profile_id = default_profile_id or (lambda: None)
        self._storage_root.mkdir(parents=True, exist_ok=True)
        self._conversations: dict[str, Conversation] = {}
        self._file_revisions: dict[str, tuple] = {}
        self._reference_lock = RLock()
        self._attachment_references: dict[str, set[str]] = {}
        self._attachment_counts: Counter[str] = Counter()
        self._references_available = True
        self.on_attachments_released: Callable[[set[str]], None] | None = None
        self.recover_project_proposals: Callable[[str, list[Message]], None] | None = None
        self.checkpoint_references: CheckpointReferences | None = None
        self._load()

    def _path_for(self, conversation_id: str) -> Path:
        """Map only UUID conversation identifiers to a file inside storage_root."""
        try:
            safe_id = str(UUID(conversation_id))
        except ValueError as exc:
            raise ValueError("Invalid conversation identifier.") from exc
        return self._storage_root / f"{safe_id}.json"

    @staticmethod
    def _file_revision(path: Path) -> tuple | None:
        """Capture the file identity for later cleanup without changing save semantics."""
        try:
            return signature(path.lstat())
        except OSError:
            return None

    def _load(self) -> None:
        """Load valid conversation files while logging and skipping invalid records."""
        try:
            paths = list(self._storage_root.iterdir())
        except OSError:
            self._references_available = False
            logger.exception("Could not read the conversation directory.")
            return
        for path in paths:
            if path.suffix != ".json":
                continue
            try:
                revision = self._file_revision(path)
                conversation = Conversation.from_dict(
                    json.loads(path.read_text(encoding="utf-8"))
                )
                if self._path_for(conversation.id) != path:
                    raise ValueError(
                        "Conversation file name does not match its id."
                    )
                self._conversations[conversation.id] = conversation
                if revision is not None and self._file_revision(path) == revision:
                    self._file_revisions[conversation.id] = revision
                self._index_attachments(conversation.id, self._message_attachment_ids(conversation))
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                json.JSONDecodeError,
            ):
                self._references_available = False
                logger.exception(
                    "Could not load conversation file: %s", path.name
                )

    def is_active(self, conversation: Conversation) -> bool:
        """Return whether this exact conversation object remains registered and live."""
        return (
            not conversation.is_deleted
            and self._conversations.get(conversation.id) is conversation
        )

    def _require_active(self, conversation: Conversation) -> None:
        """Reject operations on deleted or superseded conversation objects."""
        if not self.is_active(conversation):
            raise ConversationUnavailableError(
                "Conversation is no longer available."
            )

    def _save(self, conversation: Conversation) -> None:
        """Persist a live conversation using a unique temporary file, fsync, and atomic replacement."""
        self._require_active(conversation)
        target = self._path_for(conversation.id)
        temporary: Path | None = None
        identities = self._message_attachment_ids(conversation)
        try:
            serialized = json.dumps(
                conversation.to_dict(), ensure_ascii=False, indent=2
            ).encode("utf-8")
            with NamedTemporaryFile(
                mode="wb", dir=target.parent,
                prefix=f".{target.stem}-", suffix=".tmp", delete=False,
            ) as output:
                temporary = Path(output.name)
                output.write(serialized)
                output.flush()
                os.fsync(output.fileno())
                try:
                    staged = signature(os.fstat(output.fileno()))
                except OSError:
                    staged = None
            # Request leases protect new copies until this committed index is published.
            with self._reference_lock:
                temporary.replace(target)
                temporary = None
                published = self._file_revision(target)
                # Rename can change ctime. The identity, size, and mtime must still match.
                if staged is not None and published is not None and staged[:4] == published[:4]:
                    self._file_revisions[conversation.id] = published
                else:
                    self._file_revisions.pop(conversation.id, None)
                released = self._index_attachments(conversation.id, identities)
        except Exception:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Could not remove temporary conversation file: %s",
                        temporary.name,
                        exc_info=True,
                    )
            raise
        self._notify_attachments(released)

    def _commit_changes(
        self, conversation: Conversation, *, advance_version: bool = True,
        **changes: object,
    ) -> None:
        """Persist a change, restoring the live object if atomic file replacement fails.

        The version advances for context changes. Callers supply new lists/messages rather than mutating shared values. There must be no await between validation, mutation, saving, and rollback.
        """
        self._require_active(conversation)
        if advance_version:
            changes["version"] = conversation.version + 1
        changes["updated_at"] = datetime.now(timezone.utc)
        previous = {name: getattr(conversation, name) for name in changes}
        for name, value in changes.items():
            setattr(conversation, name, value)
        try:
            self._save(conversation)
        except Exception:
            for name, value in previous.items():
                setattr(conversation, name, value)
            raise

    def create(
        self, workspace: WorkspaceBinding | None = None, *,
        profile_id: str | None = None,
        work_tools: WorkToolsSelection | None = None,
    ) -> Conversation:
        """Register and persist an empty conversation, rolling back on save failure."""
        conversation = Conversation(
            workspace=workspace or WorkspaceBinding(),
            work_tools=work_tools or WorkToolsSelection(),
            profile_id=(
                profile_id if profile_id is not None else self._default_profile_id()
            ),
        )
        self._conversations[conversation.id] = conversation
        try:
            self._save(conversation)
        except Exception:
            self._conversations.pop(conversation.id)
            conversation.is_deleted = True
            raise
        return conversation

    def set_profile(
        self, conversation: Conversation, profile_id: str | None, *,
        expected_revision: int | None = None,
    ) -> None:
        """Save model selection atomically without changing transcript authority or recency."""
        self._require_active(conversation)
        if (
            expected_revision is not None
            and expected_revision != conversation.profile_revision
        ):
            raise ConversationProfileConflictError(
                "The model selection changed. Review the current model before selecting again."
            )
        if (
            conversation.profile_initialized
            and conversation.profile_id == profile_id
        ):
            return
        previous = (
            conversation.profile_id, conversation.profile_revision,
            conversation.profile_initialized,
        )
        conversation.profile_id = profile_id
        conversation.profile_revision += int(conversation.profile_initialized)
        conversation.profile_initialized = True
        try:
            self._save(conversation)
        except Exception:
            (
                conversation.profile_id, conversation.profile_revision,
                conversation.profile_initialized,
            ) = previous
            raise

    def set_workspace(
        self, conversation: Conversation, workspace: WorkspaceBinding,
    ) -> None:
        """Persist a changed Workspace and revoke its saved tool selection together."""
        if conversation.workspace != workspace:
            self._commit_changes(
                conversation, workspace=workspace,
                work_tools=conversation.work_tools.with_enabled(()),
            )

    def set_work_tools(self, conversation: Conversation, selection: WorkToolsSelection) -> None:
        """Save the selected tools without changing transcript authority or recency."""
        self._require_active(conversation)
        previous = conversation.work_tools
        if selection == previous:
            return
        conversation.work_tools = selection
        try:
            self._save(conversation)
        except Exception:
            conversation.work_tools = previous
            raise

    def get(self, conversation_id: str) -> Conversation | None:
        """Return a registered conversation by identifier, or None if absent."""
        return self._conversations.get(conversation_id)

    def saved_conversations(self) -> tuple[Conversation, ...]:
        """Snapshot the registered conversations on the event loop for storage review."""
        return tuple(self._conversations.values())

    def saved_transcript(self, conversation_id: str) -> tuple[Path, tuple | None]:
        """Return the transcript path and the revision last loaded or saved by Helios."""
        return self._path_for(conversation_id), self._file_revisions.get(conversation_id)

    def matches_saved_transcript(self, conversation: Conversation) -> bool:
        """Require a stable file revision before confirming a branch replacement."""
        path, revision = self.saved_transcript(conversation.id)
        return self.is_active(conversation) and revision is not None and self._file_revision(path) == revision

    def transcript_absent(self, conversation_id: str) -> bool:
        """Reject reappearing transcripts, inaccessible storage and invalid owner paths."""
        if self.get(conversation_id) is not None:
            return False
        try:
            path, _ = self.saved_transcript(conversation_id)
            try:
                path.lstat()
            except FileNotFoundError:
                return path.parent.is_dir()
        except (OSError, ValueError):
            return False
        return False

    def get_or_create(self, conversation_id: str | None) -> Conversation:
        """Return the requested conversation when found, otherwise create one."""
        return (
            self.get(conversation_id)
            if conversation_id and self.get(conversation_id)
            else self.create()
        )

    def rename(self, conversation_id: str, title: str) -> Conversation | None:
        """Save a nonempty title capped at 100 characters without advancing the context version."""
        conversation = self.get(conversation_id)
        if not conversation:
            return None
        cleaned_title = title.strip()
        if not cleaned_title:
            raise ValueError("Conversation title cannot be empty.")
        self._commit_changes(conversation, advance_version=False, title=cleaned_title[:100])
        return conversation

    def delete(self, conversation_id: str, *, before_unlink: Callable[[], None] | None = None) -> bool:
        """Remove the file before releasing the conversation and its references."""
        conversation = self._conversations.get(conversation_id)
        if not conversation:
            return False
        with self._reference_lock:
            if before_unlink is not None:
                before_unlink()
            verified = self.matches_saved_transcript(conversation)
            try:
                self._path_for(conversation_id).unlink()
            except FileNotFoundError:
                verified = False
            self._conversations.pop(conversation_id)
            conversation.is_deleted = True
            conversation.version += 1
            released = self._index_attachments(conversation_id, set())
            self._attachment_references.pop(conversation_id, None)
            self._file_revisions.pop(conversation_id, None)
        if verified and self.checkpoint_references is not None:
            try:
                self.checkpoint_references.confirm_deletion(conversation)
            except sqlite3.Error:
                logger.exception("Could not confirm file checkpoint deletion for %s", conversation_id)
        self._notify_attachments(released)
        return True

    def ensure_work_turn(self, conversation: Conversation, index: int) -> Message:
        """Persist a legacy prompt identity before any work can outlive regeneration."""
        self._require_active(conversation)
        if not 0 <= index < len(conversation.messages) or conversation.messages[index].role != "user":
            raise ValueError("Invalid work turn.")
        message = conversation.messages[index]
        if message.turn_id is None:
            message = replace(message, turn_id=str(uuid4()))
            messages = conversation.messages.copy()
            messages[index] = message
            self._commit_changes(conversation, advance_version=False, messages=messages)
        return message

    def edit_user_message(
        self, conversation_id: str, message_index: int, content: str
    ) -> Conversation | None:
        """Replace user content, discard later messages, and invalidate overlapping memory."""
        conversation = self.get(conversation_id)
        if not conversation:
            return None
        if message_index < 0 or message_index >= len(conversation.messages):
            raise ValueError("Message not found.")
        message = conversation.messages[message_index]
        if message.role != "user":
            raise ValueError("Only user messages can be edited.")
        cleaned_content = content.strip()
        if not cleaned_content:
            raise ValueError("Message cannot be empty.")
        # An edit invalidates all later replies and any memory that may include them.
        messages = conversation.messages[:message_index] + [
            replace(message, content=cleaned_content, turn_id=str(uuid4()))
        ]
        changes = {"messages": messages}
        if conversation.summarized_message_count > message_index:
            changes.update(memory_summary="", summarized_message_count=0)
        self._replace_branch(conversation, changes)
        return conversation

    def rewind_to_prompt(self, conversation: Conversation, index: int, version: int) -> bool:
        """Save the reviewed prefix without releasing originals for changes left on disk."""
        if (conversation.version != version or not 0 <= index < len(conversation.messages)
                or conversation.messages[index].role != "user" or not self.matches_saved_transcript(conversation)):
            return False
        self._recover_proposals_before_branch_change(conversation)
        changes = {"messages": conversation.messages[:index]}
        if conversation.summarized_message_count > index:
            changes.update(memory_summary="", summarized_message_count=0)
        self._commit_changes(conversation, **changes)
        return True

    def _replace_branch(self, conversation: Conversation, changes: dict) -> None:
        """Keep both old and new branch evidence across the atomic transcript save."""
        self._recover_proposals_before_branch_change(conversation)
        references = self.checkpoint_references
        prepared = False
        if references is not None:
            try:
                prepared = references.prepare(conversation, changes["messages"])
            except sqlite3.Error:
                logger.warning("Retaining file checkpoints after a failed branch review for %s", conversation.id)
        try:
            self._commit_changes(conversation, **changes)
        finally:
            if prepared:
                try:
                    references.reconcile(conversation)
                except sqlite3.Error:
                    logger.warning("File checkpoint release remains pending for %s", conversation.id)

    def _recover_proposals_before_branch_change(self, conversation: Conversation) -> None:
        """Give interrupted review publication one last check against the intact branch."""
        if self.recover_project_proposals is not None:
            try:
                self.recover_project_proposals(conversation.id, conversation.messages)
            except sqlite3.Error:
                logger.warning("Could not recover saved Workspace proposals for conversation %s", conversation.id)

    def update_memory_if_version_matches(
        self,
        conversation: Conversation,
        summary: str,
        summarized_message_count: int,
        *,
        expected_version: int,
    ) -> bool:
        """Save advancing summary coverage only while the conversation version still matches."""
        if (
            not self.is_active(conversation)
            or conversation.version != expected_version
        ):
            return False
        if type(
            summarized_message_count
        ) is not int or not conversation.summarized_message_count < summarized_message_count <= len(
            conversation.messages
        ):
            raise ValueError("Invalid summarized message count.")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Conversation memory cannot be empty.")
        self._commit_changes(
            conversation,
            memory_summary=summary.strip(),
            summarized_message_count=summarized_message_count,
        )
        return True

    def list(self) -> list[dict]:
        """Return metadata-only conversation summaries in most-recent-update order."""
        ordered = sorted(
            self._conversations.values(),
            key=lambda item: item.updated_at,
            reverse=True,
        )
        return [item.to_dict(include_messages=False) for item in ordered]

    def attachment_ids(self) -> set[str]:
        """Return committed reference identities without rereading transcript files."""
        with self._reference_lock:
            self._require_attachment_index()
            return set(self._attachment_counts)

    def attachment_is_referenced(self, identity: str) -> bool:
        """Check one copy against the committed index and fail closed after an invalid startup."""
        with self._reference_lock:
            self._require_attachment_index()
            return identity in self._attachment_counts

    def _require_attachment_index(self) -> None:
        """Preserve copies if startup skipped a transcript or its directory is unavailable."""
        if not self._references_available:
            raise AttachmentReferencesUnavailableError(
                "Saved conversation references could not be verified at startup."
            )
        self._storage_root.stat()

    @staticmethod
    def _message_attachment_ids(conversation: Conversation) -> set[str]:
        """Extract unique upload references from one committed transcript."""
        return {
            source["attachment_id"] for message in conversation.messages
            for source in message.attachment_sources if source["source"] == "upload"
        }

    def _index_attachments(self, conversation_id: str, identities: set[str]) -> set[str]:
        """Publish reference changes only after the matching disk mutation succeeds."""
        previous = self._attachment_references.get(conversation_id, set())
        for identity in previous - identities:
            self._attachment_counts[identity] -= 1
            if not self._attachment_counts[identity]:
                del self._attachment_counts[identity]
        self._attachment_counts.update(identities - previous)
        self._attachment_references[conversation_id] = identities
        return previous - identities

    def _notify_attachments(self, identities: set[str]) -> None:
        """Notify cleanup after commitment without rolling back a successfully saved transcript."""
        if identities and self.on_attachments_released is not None:
            try:
                self.on_attachments_released(identities)
            except Exception:
                logger.exception("Could not schedule released attachment copies for cleanup.")

    def replace_reply(
        self,
        conversation: Conversation,
        user_index: int,
        content: str,
        *,
        expected_messages: "list[Message]",
        user_attachment_sources: "list[dict] | None" = None,
        **metadata: object,
    ) -> Message:
        """Replace a branch only after a successful response against the same transcript."""
        self._require_active(conversation)
        if conversation.messages is not expected_messages:
            raise ValueError(
                "Conversation changed during regeneration. Please retry."
            )
        if (
            not 0 <= user_index < len(expected_messages)
            or expected_messages[user_index].role != "user"
        ):
            raise ValueError("Regeneration requires a user message.")
        message = Message(role="assistant", content=content, **metadata)
        changes = {"messages": [*expected_messages[: user_index + 1], message]}
        if user_attachment_sources is not None:
            changes["messages"][user_index] = replace(
                expected_messages[user_index], attachment_sources=user_attachment_sources,
            )
        # Summaries may have advanced in the background while the reply streamed.
        if conversation.summarized_message_count > user_index:
            changes.update(memory_summary="", summarized_message_count=0)
        self._replace_branch(conversation, changes)
        return message

    def add_message(
        self,
        conversation: Conversation,
        role: str,
        content: str,
        profile_id: str | None = None,
        profile_name: str | None = None,
        deployment: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        response_time_ms: int | None = None,
        estimated_cost: float | None = None,
        is_long_context: bool = False,
        uncached_input_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        usage_status: str | None = None,
        cost_status: str | None = None,
        provider_usage: dict | None = None,
        usage_call_id: str | None = None,
        run_id: str | None = None,
        attachment_sources: "list[dict] | None" = None,
        reasoning_summary: "list[dict] | None" = None,
        client_message_id: str | None = None,
    ) -> Message:
        """Persist a new message and derive the initial title from the first user content."""
        message = Message(
            role=role,  # type: ignore[arg-type]
            content=content,
            profile_id=profile_id,
            profile_name=profile_name,
            deployment=deployment,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            response_time_ms=response_time_ms,
            estimated_cost=estimated_cost,
            is_long_context=is_long_context,
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            usage_status=usage_status,
            cost_status=cost_status,
            provider_usage=provider_usage,
            usage_call_id=usage_call_id,
            run_id=run_id,
            attachment_sources=attachment_sources or [],
            reasoning_summary=reasoning_summary or [],
            client_message_id=client_message_id,
            turn_id=str(uuid4()) if role == "user" else None,
        )
        title = conversation.title
        if role == "user" and conversation.title == "New conversation":
            title = content.strip().replace("\n", " ")[:60] or title
        self._commit_changes(
            conversation,
            messages=[*conversation.messages, message],
            title=title,
        )
        return message

    def adopt_run_reply(
        self, conversation: Conversation, run_id: str, run_store: WorkRunStore, *,
        expected_messages: "list[Message]",
        user_attachment_sources: "list[dict] | None" = None,
    ) -> Message:
        """Adopt a final run answer only against its original conversation version."""
        self._require_active(conversation)
        run = run_store.get(run_id, conversation.id)
        if (conversation.version != run["base_version"]
                or conversation.messages is not expected_messages
                or run["status"] != "ready"):
            raise ValueError("Conversation or work run changed before adoption.")
        source = run.get("snapshot", {}).get("source_message")
        if isinstance(source, dict) and "turn_id" in source:
            target = run["user_index"] if run["kind"] == "regeneration" else len(expected_messages) - 1
            link = run_store.message_link(run, expected_messages)
            if link["user_index"] != target or link["assistant_index"] is not None:
                raise ValueError("The work run no longer matches the original user turn.")
        answer = run_store.answer(run_id)
        summary = run_store.reasoning_summary(run_id)
        # A completed orphan is retained if the later JSON write fails or is interrupted.
        run_store.finish(run_id, "completed")
        if run["kind"] == "regeneration":
            message = self.replace_reply(
                conversation, run["user_index"], answer,
                expected_messages=expected_messages, run_id=run_id,
                user_attachment_sources=user_attachment_sources,
                reasoning_summary=summary,
            )
        else:
            message = self.add_message(conversation, "assistant", answer, run_id=run_id,
                                       reasoning_summary=summary)
        if run.get("snapshot", {}).get("proposal_target"):
            try:
                run_store.publish_project_proposal({**run, "status": "completed"}, conversation.messages)
            except (ProjectProposalError, sqlite3.Error):
                logger.warning("Could not publish a saved Workspace proposal for run %s", run_id)
        return message
