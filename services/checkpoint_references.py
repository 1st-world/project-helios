"""Release file checkpoint references after a verified transcript replacement or deletion.

The transcript and work database commit independently. A pending record never
authorizes cleanup, even when the previous transcript is no longer readable.
"""

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Iterator
from hashlib import sha256
from typing import TYPE_CHECKING

from models.conversation import Conversation
from models.message import Message
from services.project_checkpoint_store import reclaim_checkpoint_entries, release_checksum
from services.work_run_store import TERMINAL_STATES, WorkContextUnavailableError, WorkRunStore, work_metadata_query

if TYPE_CHECKING:
    from services.conversation_service import ConversationManager


logger = logging.getLogger(__name__)


def _fingerprint(messages: list[Message], end: int) -> str:
    """Identify the replacement prefix without copying transcript text into the journal."""
    digest = sha256()
    for message in messages[:end]:
        fields = [message.role, message.turn_id, message.run_id, message.created_at.isoformat(), message.content]
        digest.update(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode())
    return digest.hexdigest()


class CheckpointReferences:
    """Track branch ownership independently of receipt retention and recovery holds."""

    def __init__(self, store: WorkRunStore, manager: "ConversationManager") -> None:
        """Use the runtime's single event-loop connection and registered transcripts."""
        self.store = store
        self.manager = manager

    def _runs(self, owner: str, *, state: str | None = None, include_reclaimed: bool = False) -> Iterator[dict]:
        """Read only checkpoint-bearing terminal runs without expiring or changing live work."""
        db = self.store.connection
        condition = (" AND CASE WHEN json_valid(r.data) THEN "
                     "json_extract(r.data, '$.checkpoint_release.state') END=?") if state else ""
        remaining = "" if include_reclaimed else "AND c.reclaimed_at IS NULL"
        identities = db.execute(
            "SELECT id FROM work_runs r WHERE conversation_id=? "
            "AND EXISTS (SELECT 1 FROM work_checkpoint_entries c WHERE c.run_id=r.id "
            f"{remaining}){condition}", (owner, state) if state else (owner,),
        ).fetchall()
        for identity, in identities:
            row = db.execute(f"{work_metadata_query()} WHERE id=?", (identity,)).fetchone()
            _, conversation_id, status, data, checkpoint, _ = row
            if status not in TERMINAL_STATES or checkpoint:
                continue
            try:
                run = self.store.decode_run(identity, conversation_id, status, data)
            except WorkContextUnavailableError:
                continue
            if run.get("file_checkpoint_version") == 1:
                yield run

    def _record(self, run: dict, release: dict | None) -> None:
        """Update only private ownership metadata inside the caller's transaction."""
        if release is not None:
            release = {**release, "checksum": release_checksum(run, release)}
        self.store.connection.execute(
            "UPDATE work_runs SET data=json_patch(data, ?) WHERE id=?",
            (json.dumps({"checkpoint_release": release}), run["id"]),
        )

    def prepare(self, conversation: Conversation, replacement: list[Message]) -> bool:
        """Identify displaced prompts and adopted answers while the old branch is intact."""
        db = self.store.connection
        if not self.manager.matches_saved_transcript(conversation) or not db.execute(
            "SELECT 1 FROM work_runs r JOIN work_checkpoint_entries c ON r.id=c.run_id "
            "WHERE r.conversation_id=? AND c.reclaimed_at IS NULL LIMIT 1", (conversation.id,),
        ).fetchone():
            return False
        old = conversation.messages
        counts = Counter(message.turn_id for message in old if message.role == "user")
        retained = {message.turn_id for message in replacement if message.role == "user"}
        replies = {message.run_id for message in replacement if message.role == "assistant"}
        proof = None
        with db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile_locked(conversation, conversation.version)
            for run in self._runs(conversation.id):
                if "checkpoint_release" in run:
                    continue
                source = run["snapshot"]["source_message"]
                turn = source["turn_id"]
                version = run.get("base_version")
                if type(version) is not int or not 0 <= version <= conversation.version or counts[turn] != 1:
                    continue
                link = self.store.message_link(run, old)
                if link["user_index"] is None or run["id"] in replies:
                    continue
                adopted = link["assistant_index"] is not None
                if (adopted and run["status"] != "completed") or (not adopted and turn in retained):
                    continue
                if proof is None:
                    proof = _fingerprint(replacement, len(replacement))
                self._record(run, {
                    "state": "pending", "version": conversation.version + 1, "length": len(replacement),
                    "prefix": proof, "adopted": adopted,
                })
        return True

    def _reconcile_locked(self, conversation: Conversation, saved_version: int) -> None:
        """Resolve pending release records inside an active write transaction."""
        messages = conversation.messages
        prefixes = {}
        for run in self._runs(conversation.id, state="pending"):
            release = run.get("checkpoint_release")
            if not isinstance(release, dict) or release.get("state") != "pending":
                continue
            version, end = release.get("version"), release.get("length")
            turn = run["snapshot"]["source_message"]["turn_id"]
            link = self.store.message_link(run, messages)
            # A later append or context update can advance the version after a failed save.
            if (saved_version >= version - 1 and link["user_index"] is not None
                    and (link["assistant_index"] is not None) == release["adopted"]):
                self._record(run, None)
                continue
            if (saved_version < version or end > len(messages)
                    or any(message.run_id == run["id"] for message in messages)
                    or (not release["adopted"] and any(message.turn_id == turn for message in messages))):
                continue
            if end not in prefixes:
                prefixes[end] = _fingerprint(messages, end)
            if prefixes[end] == release.get("prefix"):
                self._record(run, {**release, "state": "released"})

    def reconcile(self, conversation: Conversation) -> None:
        """Confirm a committed prefix or cancel an intent whose original branch survived."""
        if not self.manager.matches_saved_transcript(conversation):
            return
        db = self.store.connection
        with db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile_locked(conversation, conversation.version)
        self.reclaim(conversation)

    def reclaim(self, conversation: Conversation) -> None:
        """Retry each durable release independently while preserving restored or unreadable branches."""
        db = self.store.connection
        for run in self._runs(conversation.id, state="released"):
            if (not self.manager.matches_saved_transcript(conversation)
                    or not self.detached(run, conversation.messages, conversation.version)):
                continue
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    reclaim_checkpoint_entries(self.store.write_journal, run)
            except (sqlite3.Error, KeyError, ValueError, TypeError, OverflowError, RecursionError):
                # The committed release and intact originals form the durable retry queue.
                logger.warning("File checkpoint reclamation deferred for run %s", run["id"])

    @staticmethod
    def detached(run: dict, messages: list[Message], version: int) -> bool:
        """Require the released branch to remain absent from the last verified transcript."""
        release = run["checkpoint_release"]
        turn = run["snapshot"]["source_message"]["turn_id"]
        return (version >= release["version"]
                and not any(message.run_id == run["id"] for message in messages)
                and (release["adopted"] or not any(message.turn_id == turn for message in messages)))

    def confirm_deletion(self, conversation: Conversation) -> None:
        """Record the verified unlink before attempting any destructive journal cleanup."""
        owner = conversation.id
        if not conversation.is_deleted or not self.manager.transcript_absent(owner):
            return
        db = self.store.connection
        if not db.execute(
            "SELECT 1 FROM work_runs r JOIN work_checkpoint_entries c ON r.id=c.run_id "
            "WHERE r.conversation_id=? LIMIT 1", (owner,),
        ).fetchone():
            return
        self.store.cancel_deleted_work(owner)
        messages = conversation.messages
        counts = Counter(message.turn_id for message in messages if message.role == "user")
        proof = None
        with db:
            db.execute("BEGIN IMMEDIATE")
            saved_version = conversation.version - 1
            self._reconcile_locked(conversation, saved_version)
            for run in self._runs(owner, include_reclaimed=True):
                release = run.get("checkpoint_release")
                turn = run["snapshot"]["source_message"]["turn_id"]
                if release:
                    if release["state"] == "released" and self.detached(run, messages, saved_version):
                        self._record(run, {**release, "state": "deleted"})
                    continue
                link = self.store.message_link(run, messages)
                adopted = link["assistant_index"] is not None
                version = run.get("base_version")
                if (type(version) is not int or not 0 <= version < conversation.version
                        or counts[turn] != 1 or link["user_index"] is None
                        or (adopted and run["status"] != "completed")):
                    continue
                if proof is None:
                    proof = _fingerprint(messages, len(messages))
                self._record(run, {
                    "state": "deleted", "version": conversation.version, "length": len(messages),
                    "prefix": proof, "adopted": adopted,
                })
        self.reclaim_deleted(owner, forget=True)

    def reclaim_deleted(self, owner: str, *, forget: bool = False) -> None:
        """Retry verified releases without consuming an explicit retained-record decision."""
        db = self.store.connection
        for run in self._runs(owner, state="deleted", include_reclaimed=forget):
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if not self.manager.transcript_absent(owner):
                        return
                    reclaim_checkpoint_entries(self.store.write_journal, run)
                    if forget:
                        self.store.write_journal.forget_resolved(run["id"])
            except (sqlite3.Error, KeyError, ValueError, TypeError, OverflowError, RecursionError):
                logger.warning("Deleted conversation cleanup deferred for run %s", run["id"])

    def retry(self) -> None:
        """Retry interrupted branch commits without inferring ownership from missing files."""
        owners = self.store.connection.execute(
            "SELECT DISTINCT conversation_id FROM work_runs r WHERE EXISTS "
            "(SELECT 1 FROM work_checkpoint_entries c WHERE c.run_id=r.id) "
            "AND CASE WHEN json_valid(data) THEN json_extract(data, '$.checkpoint_release.state') END "
            "IN ('pending', 'released', 'deleted') AND NOT EXISTS "
            "(SELECT 1 FROM work_rewinds w WHERE w.conversation_id=r.conversation_id "
            "AND w.state IN ('running', 'saving'))"
        ).fetchall()
        for owner, in owners:
            conversation = self.manager.get(owner)
            if conversation is not None:
                self.reconcile(conversation)
            else:
                self.reclaim_deleted(owner, forget=True)
