"""Retain work runs, ordered provider output, and original tool results.

Run content is durable application data, separate from the content-free usage ledger.
"""

import json
import logging
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import Literal
from uuid import uuid4

from models.message import Message
from models.reasoning import extract_reasoning_summary
from services.context_budget import ContextChangedError
from services.json_storage import decode_storage_json
from services.project_change_set import ProjectChangeSet, project_review_fields
from services.project_checkpoint import CheckpointEntry
from services.project_checkpoint_store import CHECKPOINT_TABLE, initialize_checkpoints, validate_checkpoint_release
from services.project_edit_tool import (
    VerifiedEditRead, edit_base_reference, edit_read_replay, parse_model_change, pinned_edit_target,
    recorded_change_arguments, recorded_edit_base_ref, recorded_workspace_edit_grant, workspace_edit_granted,
)
from services.project_proposal import (
    MAX_EDITS, MAX_EDIT_BYTES, MAX_PROPOSAL_RECORD_BYTES, PreparedProjectCreate, PreparedProjectOperation, PreparedProjectProposal,
    PreparedProjectRename, ProjectCreateInput, ProjectRenameInput, ProjectProposalError, project_operation_kind,
)
from services.project_target import MAX_TARGET_BYTES, ProjectTargetRevision, ProjectVacantRevision
from services.project_tools import FUNCTION_PREFIX, PROJECT_CHANGE_FUNCTIONS, PROJECT_CHANGE_KINDS, RESULT_CONTRACT_VERSION, TOOL_NAMES
from services.project_write_journal import JOURNAL_COLUMNS, JOURNAL_SCHEMA, JOURNAL_TABLE, ProjectWriteAttempt, ProjectWriteJournal
from services.response_outcome import ResponseOutcome
from services.usage_store_calls import CallUsageStore
from services.work_approval import (
    APPROVAL_DENIED, SKIPPED_AFTER_DENIAL, SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE,
    ApprovalRule, WorkActionIntent, approval_rule,
)
from services.work_handoff import (
    WorkHandoffError, build_handoff_material, build_work_history, render_handoff_history,
)
from services.work_resume import WorkspaceCheckpoint
from services.work_resume_evidence import (
    DEFAULT_AUTOMATIC_REFRESH_LIMIT, DEFAULT_WORKSPACE_CHANGE_POLICY, REFRESH_PAUSE_REASONS,
    WORKSPACE_CHANGE_POLICIES, WorkspaceEvidenceChanged, observation_depends_on_write, workspace_write_boundaries,
)

WORK_RUN_SCHEMA_VERSION = "0.15"
OLDER_WORK_RUN_SCHEMAS = {"0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7", "0.8", "0.9", "0.10", "0.11", "0.12", "0.13", "0.14"}
ACTIVE_STATES = {"preparing", "model", "tools", "ready"}
TERMINAL_STATES = {"completed", "failed", "cancelled", "interrupted", "stopped"}
DORMANT_DEADLINES = {"paused": "pause_expires_at", "waiting_approval": "approval_expires_at"}
DORMANT_STATES = frozenset(DORMANT_DEADLINES)
PAUSE_RETENTION = timedelta(hours=24)
_TERMINAL_STATUS_SQL = ", ".join(f"'{status}'" for status in sorted(TERMINAL_STATES))

logger = logging.getLogger(__name__)


def work_metadata_query(tables: set[str] | None = None, *, include_inline: bool = True) -> str:
    """Read run identity and check whether a terminal row still retains private input."""
    checkpoint_tables = ("work_resume_contexts", "work_segment_contexts")
    evidence = [
        f"EXISTS (SELECT 1 FROM {table} WHERE run_id=work_runs.id)"
        for table in checkpoint_tables if tables is None or table in tables
    ]
    if include_inline:
        evidence.append(
            "CASE WHEN json_valid(data) THEN json_type(data, '$.snapshot.resume_context') IS 'object' ELSE 0 END"
        )
    return (f"SELECT id, conversation_id, status, data, CASE WHEN status IN ({_TERMINAL_STATUS_SQL}) "
            f"THEN ({' OR '.join(evidence) or '0'}) ELSE 0 END AS has_checkpoint, "
            "rowid AS storage_order FROM work_runs")


_WORK_PROTECTION_QUERY = (
    f"SELECT *, (status NOT IN ({_TERMINAL_STATUS_SQL}) OR has_checkpoint) AS protected "
    f"FROM ({work_metadata_query()})"
)


class WorkContextUnavailableError(ContextChangedError):
    """A referenced run cannot supply its complete original context."""


@dataclass(frozen=True)
class ProjectActionReview:
    """Keep the validated private review and the exact identity used by its approval."""

    proposal: PreparedProjectOperation = field(repr=False)
    intent: WorkActionIntent = field(repr=False)
    identity: dict
    created_at: str


@dataclass(frozen=True)
class ProjectGroupReview:
    """Bind ordered independent operations to the same private review revision."""

    calls: tuple[dict, ...] = field(repr=False)
    reviews: tuple[ProjectActionReview, ...] = field(repr=False)

    @property
    def identity(self) -> dict:
        """Return the shared private review identity."""
        return self.reviews[0].identity

    def approval_members(self) -> list[dict]:
        """Identify every call by its exact arguments and the shared review checksum."""
        return [{"call_id": call["call_id"], "fingerprint": review.intent.fingerprint(call)}
                for call, review in zip(self.calls, self.reviews)]


def _now() -> str:
    """Return an aware UTC timestamp for locally persisted state changes."""
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    """Encode durable JSON without accepting non-finite numbers."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _validate_turn_binding(run: dict) -> None:
    """Keep a recorded turn and the branch replacement index inseparable."""
    source = run.get("snapshot", {}).get("source_message")
    if "file_checkpoint_version" in run and (
        type(run["file_checkpoint_version"]) is not int or run["file_checkpoint_version"] != 1
        or not isinstance(source, dict) or "turn_id" not in source
    ):
        raise ValueError("Invalid file checkpoint binding.")
    if not isinstance(source, dict) or "turn_id" not in source:
        return
    Message.validate_turn_id(source["turn_id"])
    index = source.get("user_index")
    if type(index) is not int or index < 0:
        raise ValueError("Invalid work turn index.")
    if run.get("kind") == "regeneration":
        if type(run.get("user_index")) is not int or run["user_index"] != index:
            raise ValueError("Regeneration target does not match its source turn.")
    elif run.get("kind") != "explore" or run.get("user_index") is not None:
        raise ValueError("Invalid work turn binding.")


def _workspace_name(run: dict) -> str | None:
    """Identify the saved Workspace without exposing an absolute host path."""
    root = run.get("snapshot", {}).get("workspace", {}).get("root")
    return root.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] if root else None


def _historical_observation(entry: dict) -> dict:
    """Keep evidence and its original coverage without exposing continuation tokens."""
    output = entry["output"]
    try:
        result = decode_storage_json(output)
    except (ValueError, RecursionError):
        result = output
    failed = isinstance(result, dict) and "error" in result
    if isinstance(result, dict):
        result.pop("next_cursor", None)
    observation = {
        "operation": entry["tool"].removeprefix("helios_project_"),
        "scope": {key: value for key, value in entry["arguments"].items() if key != "cursor"},
        "status": entry.get("status") or ("failed" if failed else "completed"),
        "result": result,
    }
    # Project result pages already include their paths, positions, and file version.
    if entry.get("references") and not (
        isinstance(result, dict) and isinstance(result.get("scope"), str)
        and isinstance(result.get("items"), list)
    ):
        observation["references"] = entry["references"]
    return observation


class WorkRunStore:
    """Persist run transitions and resumable boundaries without executing external work."""

    def __init__(self, path: Path | None = None) -> None:
        """Validate the independent schema and recover work left by another process."""
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path) if path else ":memory:")
        self.on_attachments_released: Callable[[set[str]], None] | None = None
        self.on_pause_changed: Callable[[], None] | None = None
        self._attachment_lock = RLock()
        self._attachment_owners: dict[str, set[str]] = {}
        self._unverified_attachment_owners: set[str] = set()
        self._active_segments: dict[str, float] = {}
        try:
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.execute("PRAGMA synchronous = FULL")
            existing = {name for (name,) in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if existing:
                required = {"work_metadata", "work_runs", "model_steps", "tool_steps"}
                if not required <= existing:
                    raise ValueError("Unsupported work run schema.")
                row = self.connection.execute(
                    "SELECT value FROM work_metadata WHERE key='schema_version'"
                ).fetchone()
                if row is None or row[0] not in OLDER_WORK_RUN_SCHEMAS | {WORK_RUN_SCHEMA_VERSION}:
                    raise ValueError("Unsupported work run schema.")
                if row[0] == WORK_RUN_SCHEMA_VERSION and "work_rewinds" not in existing:
                    raise ValueError("Missing rewind storage.")
                if row[0] in {"0.13", "0.14", WORK_RUN_SCHEMA_VERSION} and CHECKPOINT_TABLE not in existing:
                    raise ValueError("Missing checkpoint storage.")
                if (row[0] != "0.1"
                        and "work_execution_segments" not in existing):
                    raise ValueError("Unsupported work run schema.")
                if (row[0] in {"0.3", "0.4", "0.5", "0.6", "0.7", "0.8", "0.9", "0.10", "0.11", "0.12", "0.13", "0.14", WORK_RUN_SCHEMA_VERSION}
                        and "work_segment_contexts" not in existing):
                    raise ValueError("Unsupported work run schema.")
                if row[0] in {"0.5", "0.6", "0.7", "0.8", "0.9", "0.10", "0.11", "0.12", "0.13", "0.14", WORK_RUN_SCHEMA_VERSION} and JOURNAL_TABLE not in existing:
                    raise ValueError("Unsupported work run schema.")
            self.connection.executescript(
                "BEGIN IMMEDIATE;"
                "CREATE TABLE IF NOT EXISTS work_metadata "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS work_runs ("
                "id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, "
                "status TEXT NOT NULL, data TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS work_execution_segments ("
                "run_id TEXT NOT NULL REFERENCES work_runs(id) ON DELETE CASCADE, "
                "id TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL, "
                "PRIMARY KEY(run_id, id), UNIQUE(run_id, position));"
                "CREATE TABLE IF NOT EXISTS work_resume_contexts ("
                "run_id TEXT PRIMARY KEY REFERENCES work_runs(id) ON DELETE CASCADE, "
                "data TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS work_segment_contexts ("
                "run_id TEXT NOT NULL, segment_id TEXT NOT NULL, data TEXT NOT NULL, "
                "PRIMARY KEY(run_id, segment_id), FOREIGN KEY(run_id, segment_id) "
                "REFERENCES work_execution_segments(run_id, id) ON DELETE CASCADE);"
                "CREATE TABLE IF NOT EXISTS work_refresh_observations ("
                "run_id TEXT PRIMARY KEY REFERENCES work_runs(id) ON DELETE CASCADE, "
                "data TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS work_project_proposals ("
                "run_id TEXT PRIMARY KEY REFERENCES work_runs(id) ON DELETE CASCADE, "
                "segment_id TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL, "
                "published_at TEXT, review_sha256 TEXT NOT NULL, data TEXT NOT NULL, "
                "FOREIGN KEY(run_id, segment_id) REFERENCES work_execution_segments(run_id, id) ON DELETE CASCADE);"
                "CREATE TABLE IF NOT EXISTS work_rewinds ("
                "id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, request_hash TEXT NOT NULL, "
                "prefix_hash TEXT NOT NULL, state TEXT NOT NULL, steps TEXT NOT NULL);"
                "CREATE UNIQUE INDEX IF NOT EXISTS active_rewind ON work_rewinds(conversation_id) "
                "WHERE state IN ('running', 'saving');"
                + JOURNAL_SCHEMA
            )
            with self.connection:
                self.connection.execute(
                    "INSERT OR IGNORE INTO work_metadata VALUES (?, ?)",
                    ("schema_version", WORK_RUN_SCHEMA_VERSION),
                )
                schema_version = self.connection.execute(
                    "SELECT value FROM work_metadata WHERE key='schema_version'",
                ).fetchone()[0]
                if schema_version not in OLDER_WORK_RUN_SCHEMAS | {WORK_RUN_SCHEMA_VERSION}:
                    raise ValueError("Unsupported work run schema.")
                self._migrate_resume_contexts(legacy_schema=schema_version in {"0.1", "0.2", "0.3", "0.4", "0.5"})
                if schema_version == "0.1":
                    self._migrate_execution_segments()
                else:
                    self._create_step_tables()
                if schema_version in {"0.5", "0.6"}:
                    ProjectWriteJournal.add_artifact_cleanup_column(self.connection)
                if schema_version == "0.5":
                    ProjectWriteJournal.migrate_legacy_rows(self.connection)
                if schema_version in {"0.5", "0.6", "0.7"}:
                    ProjectWriteJournal.migrate_retained_deletion_cleanup(self.connection)
                if schema_version == "0.8":
                    ProjectWriteJournal.add_rename_destination_column(self.connection)
                if schema_version in {"0.5", "0.6", "0.7", "0.8", "0.9"}:
                    ProjectWriteJournal.migrate_undo_links(self.connection)
                if schema_version in {"0.10", "0.11"}:
                    ProjectWriteJournal.add_recovery_acceptance(self.connection)
                self.connection.execute(f"SELECT {JOURNAL_COLUMNS} FROM {JOURNAL_TABLE} LIMIT 0")
                self.connection.execute(
                    "SELECT id, conversation_id, request_hash, prefix_hash, state, steps FROM work_rewinds LIMIT 0"
                )
                ProjectWriteJournal.ensure_indexes(self.connection)
                initialize_checkpoints(self.connection, upgrade=schema_version == "0.13")
                self.connection.execute(
                    "UPDATE work_metadata SET value=? WHERE key='schema_version'",
                    (WORK_RUN_SCHEMA_VERSION,),
                )
                for (run_id,) in self.connection.execute(
                    "SELECT id FROM work_runs WHERE status IN "
                    "('preparing', 'model', 'tools', 'ready')"
                ).fetchall():
                    self.connection.execute("SAVEPOINT recover_active_run")
                    try:
                        self._read_run(run_id)
                        self._stop(run_id, "interrupted", "process_exit")
                    except WorkContextUnavailableError:
                        self.connection.execute("ROLLBACK TO SAVEPOINT recover_active_run")
                        self.connection.execute("RELEASE SAVEPOINT recover_active_run")
                        logger.warning("Preserved damaged active work metadata during startup (run_id=%s)", run_id)
                        continue
                    self.connection.execute("RELEASE SAVEPOINT recover_active_run")
            for (run_id,) in self.connection.execute("SELECT id FROM work_runs").fetchall():
                try:
                    self._index_attachments(self.get(run_id))
                except WorkContextUnavailableError:
                    logger.warning("Preserved damaged work metadata during startup (run_id=%s)", run_id)
            self.write_journal = ProjectWriteJournal(self.connection, self._may_publish)
        except Exception:
            self.connection.rollback()
            self.connection.close()
            raise

    def close(self) -> None:
        """Release the database without changing durable run states."""
        self.connection.close()

    def _insert_initial_segment(self, run: dict) -> str:
        """Bind the original policy snapshot without copying any private prepared input."""
        segment_id = str(uuid4())
        snapshot = run.get("snapshot", {})
        segment = {
            "id": segment_id, "position": 0, "kind": "initial", "version": 1,
            "state": "committed",
            "started_at": run["started_at"],
            **{key: snapshot.get(key, {}) for key in (
                "profile", "context_policy", "memory_policy",
            )},
        }
        self.connection.execute(
            "INSERT INTO work_execution_segments VALUES (?, ?, 0, ?)",
            (run["id"], segment_id, _json(segment)),
        )
        run.update(execution_segment_id=segment_id, execution_revision=0)
        return segment_id

    def _create_step_tables(self, *, migration: bool = False) -> None:
        """Use the same identifier and ownership constraints for fresh and migrated data."""
        model_table = "model_steps_segmented" if migration else "model_steps"
        tool_table = "tool_steps_segmented" if migration else "tool_steps"
        self.connection.execute(
            f"CREATE TABLE IF NOT EXISTS {model_table} ("
            "run_id TEXT NOT NULL REFERENCES work_runs(id) ON DELETE CASCADE, "
            "position INTEGER NOT NULL, call_id TEXT NOT NULL UNIQUE, "
            "status TEXT NOT NULL, response_id TEXT, outcome TEXT, "
            "segment_id TEXT NOT NULL, PRIMARY KEY(run_id, position), "
            "UNIQUE(run_id, segment_id, response_id), "
            "FOREIGN KEY(run_id, segment_id) "
            "REFERENCES work_execution_segments(run_id, id) ON DELETE CASCADE)",
        )
        self.connection.execute(
            f"CREATE TABLE IF NOT EXISTS {tool_table} ("
            "run_id TEXT NOT NULL REFERENCES work_runs(id) ON DELETE CASCADE, "
            "response_id TEXT NOT NULL, call_id TEXT NOT NULL, "
            "position INTEGER NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, "
            "segment_id TEXT NOT NULL, "
            "PRIMARY KEY(run_id, segment_id, response_id, call_id), "
            "FOREIGN KEY(run_id, segment_id) "
            "REFERENCES work_execution_segments(run_id, id) ON DELETE CASCADE)",
        )

    def _migrate_execution_segments(self) -> None:
        """Scope earlier provider identifiers to their original segment in one transaction."""
        self._create_step_tables(migration=True)
        for run_id, raw in self.connection.execute(
            "SELECT id, data FROM work_runs",
        ).fetchall():
            run = json.loads(raw)
            segment_id = self._insert_initial_segment(run)
            self.connection.execute(
                "INSERT INTO model_steps_segmented "
                "SELECT run_id, position, call_id, status, response_id, outcome, ? "
                "FROM model_steps WHERE run_id=?", (segment_id, run_id),
            )
            self.connection.execute(
                "INSERT INTO tool_steps_segmented "
                "SELECT run_id, response_id, call_id, position, status, data, ? "
                "FROM tool_steps WHERE run_id=?", (segment_id, run_id),
            )
            self.connection.execute(
                "UPDATE work_runs SET data=? WHERE id=?", (_json(run), run_id),
            )
        self.connection.execute("DROP TABLE tool_steps")
        self.connection.execute("DROP TABLE model_steps")
        self.connection.execute("ALTER TABLE model_steps_segmented RENAME TO model_steps")
        self.connection.execute("ALTER TABLE tool_steps_segmented RENAME TO tool_steps")

    def execution_segments(self, run_id: str) -> list[dict]:
        """Read ordered policy ownership without loading private resume or provider payloads."""
        self.get(run_id)
        return self._read_execution_segments(run_id)

    def _read_execution_segments(self, run_id: str) -> list[dict]:
        """Read execution segments for a run whose metadata was already checked."""
        segments = []
        for segment_id, raw in self.connection.execute(
            "SELECT id, data FROM work_execution_segments WHERE run_id=? ORDER BY position",
            (run_id,),
        ):
            segment = json.loads(raw)
            if not isinstance(segment, dict) or segment.get("id") != segment_id:
                raise WorkContextUnavailableError("The saved model execution segment is unavailable.")
            if "automatic" in segment and not isinstance(segment["automatic"], bool):
                raise WorkContextUnavailableError("The saved refresh origin is invalid.")
            segments.append(segment)
        return segments

    def current_segment(self, run_id: str) -> dict:
        """Read the claimed model policy without expanding its private prepared input."""
        return self._read_current_segment(self.get(run_id))

    def _read_current_segment(self, run: dict) -> dict:
        """Read a validated run's segment without triggering lazy expiry inside a transaction."""
        segment_id = self._segment_id(run)
        raw = self.connection.execute(
            "SELECT data FROM work_execution_segments WHERE run_id=? AND id=?",
            (run["id"], segment_id),
        ).fetchone()[0]
        try:
            segment = decode_storage_json(raw)
        except (TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError("The saved model execution segment is unavailable.") from None
        if not isinstance(segment, dict) or segment.get("id") != segment_id:
            raise WorkContextUnavailableError("The saved model execution segment is unavailable.")
        return segment

    def _read_segment_context(self, run: dict, segment_id: str | None = None) -> dict | None:
        """Load a retained segment's private base inside a transaction without triggering expiry."""
        identity = self._segment_id(run, segment_id)
        if not run.get("snapshot", {}).get("has_resume_context"):
            return None
        segment = next(item for item in self._read_execution_segments(run["id"])
                       if item["id"] == identity)
        if segment["position"] == 0:
            row = self.connection.execute(
                "SELECT data FROM work_resume_contexts WHERE run_id=?", (run["id"],),
            ).fetchone()
            error = "Saved work resume input is damaged."
        else:
            row = self.connection.execute(
                "SELECT data FROM work_segment_contexts WHERE run_id=? AND segment_id=?",
                (run["id"], identity),
            ).fetchone()
            error = "Saved model segment input is damaged."
        try:
            value = decode_storage_json(row[0]) if row else None
        except (TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError(error) from None
        return value if isinstance(value, dict) else None

    def segment_context(self, run_id: str, segment_id: str | None = None) -> dict | None:
        """Load a retained segment's private base while preserving original source input."""
        return self._read_segment_context(self.get(run_id), segment_id)

    def segment_authority(self, run_id: str, segment_id: str) -> dict | None:
        """Project connection authority without loading prepared messages or attachment data."""
        run = self.get(run_id)
        identity = self._segment_id(run, segment_id)
        if not run.get("snapshot", {}).get("has_resume_context"):
            return None
        position = self.connection.execute(
            "SELECT position FROM work_execution_segments WHERE run_id=? AND id=?",
            (run_id, identity),
        ).fetchone()[0]
        table = "work_resume_contexts" if position == 0 else "work_segment_contexts"
        owner = "run_id=?" if position == 0 else "run_id=? AND segment_id=?"
        parameters = (run_id,) if position == 0 else (run_id, identity)
        try:
            row = self.connection.execute(
                "SELECT json_type(data, '$.version'), json_extract(data, '$.version'), "
                "json_type(data, '$.instructions'), json_type(data, '$.input_messages'), "
                "json_array_length(data, '$.input_messages'), "
                "json_type(data, '$.connection_fingerprint_version'), "
                "json_extract(data, '$.connection_fingerprint_version'), "
                "json_type(data, '$.connection_fingerprint'), "
                "json_extract(data, '$.connection_fingerprint') "
                f"FROM {table} WHERE {owner}", parameters,
            ).fetchone()
        except sqlite3.Error:
            raise WorkContextUnavailableError("Saved model authority is damaged.") from None
        if row is None:
            return None
        if (row[0] != "integer" or row[1] != 1 or row[2] != "text"
                or row[3] != "array" or not row[4]
                or row[5] not in {None, "integer"}
                or row[7] != "text" or not row[8]):
            raise WorkContextUnavailableError("Saved model authority is incomplete.")
        return {
            "version": row[1],
            "connection_fingerprint_version": row[6] if row[5] is not None else 1,
            "connection_fingerprint": row[8],
        }

    def _save_segment(self, run_id: str, segment: dict) -> None:
        """Update content-free execution ownership inside the caller's transaction."""
        self.connection.execute(
            "UPDATE work_execution_segments SET data=? WHERE run_id=? AND id=?",
            (_json(segment), run_id, segment["id"]),
        )

    def _save_run(self, run: dict) -> None:
        """Persist metadata using the same durable status in both representations."""
        self.connection.execute(
            "UPDATE work_runs SET status=?, data=? WHERE id=?",
            (run["status"], _json(run), run["id"]),
        )

    def _segment_id(self, run: dict, segment_id: str | None = None) -> str:
        """Resolve only a segment belonging to the requested run."""
        identity = (
            segment_id if segment_id is not None else run.get("execution_segment_id")
        )
        if not isinstance(identity, str) or self.connection.execute(
            "SELECT 1 FROM work_execution_segments WHERE run_id=? AND id=?",
            (run["id"], identity),
        ).fetchone() is None:
            raise WorkContextUnavailableError("The saved model execution segment is unavailable.")
        return identity

    def _migrate_resume_contexts(self, *, legacy_schema: bool) -> None:
        """Move old inline input and retire inline-only checkpoints on legacy terminal rows."""
        rows = self.connection.execute(
            f"SELECT * FROM ({work_metadata_query(include_inline=False)}) "
            "WHERE CASE WHEN json_valid(data) "
            "THEN json_type(data, '$.snapshot.resume_context') IS NOT NULL ELSE 0 END",
        ).fetchall()
        for run_id, owner, status, raw, has_separate_checkpoint, _ in rows:
            if status in TERMINAL_STATES and not legacy_schema:
                continue
            try:
                run = self.decode_run(run_id, owner, status, raw, has_checkpoint=bool(has_separate_checkpoint))
            except WorkContextUnavailableError:
                continue
            snapshot = run.get("snapshot", {})
            context = snapshot.pop("resume_context", None)
            if status in TERMINAL_STATES:
                self._clear_checkpoint_metadata(run)
            elif isinstance(context, dict):
                self.connection.execute(
                    "INSERT OR IGNORE INTO work_resume_contexts VALUES (?, ?)",
                    (run_id, _json(context)),
                )
                snapshot.update(
                    has_resume_context=True,
                    resume_attachment_sources=context.get("attachment_sources") or [],
                )
            self.connection.execute(
                "UPDATE work_runs SET data=? WHERE id=?", (_json(run), run_id),
            )

    def create(
        self, conversation_id: str, base_version: int, *,
        kind: str = "explore", user_index: int | None = None,
        snapshot: dict | None = None, proposal_target: ProjectTargetRevision | None = None,
    ) -> str:
        """Start an explicit run without making a provider request or selecting tools."""
        if (not isinstance(conversation_id, str) or not conversation_id
                or type(base_version) is not int or base_version < 0
                or kind not in {"explore", "regeneration"}
                or (kind == "regeneration" and (
                    type(user_index) is not int or user_index < 0
                )) or (kind == "explore" and user_index is not None)):
            raise ValueError("Invalid work run metadata.")
        run_id = str(uuid4())
        data = {
            "id": run_id, "conversation_id": conversation_id,
            "work_control_id": str(uuid4()),
            "base_version": base_version, "kind": kind,
            "user_index": user_index, "status": "preparing",
            "started_at": _now(), "finished_at": None,
        }
        data.update(active_started_at=data["started_at"], active_elapsed_seconds=0.0)
        context = None
        if snapshot is not None:
            data["snapshot"] = json.loads(_json(snapshot))
            context = data["snapshot"].pop("resume_context", None)
            if isinstance(context, dict):
                data["snapshot"].update(
                    has_resume_context=True,
                    resume_attachment_sources=context.get("attachment_sources") or [],
                )
        captured = data.get("snapshot", {})
        _validate_turn_binding(data)
        if (isinstance(captured.get("source_message"), dict) and "turn_id" in captured["source_message"]
                and workspace_edit_granted(captured)):
            data["file_checkpoint_version"] = 1
        if "proposal_target" in captured:
            raise ValueError("Proposal targets require a verified file revision.")
        if proposal_target is not None:
            if workspace_edit_granted(captured):
                raise ProjectProposalError("proposal_scope_changed")
            workspace = captured.get("workspace", {})
            binding = (workspace.get("root"), workspace.get("session_id"), workspace.get("revision"))
            if binding != proposal_target.workspace[:3]:
                raise ProjectProposalError("proposal_scope_changed")
            captured["proposal_target"] = proposal_target.path
        with self.connection:
            self.connection.execute(
                "INSERT INTO work_runs VALUES (?, ?, ?, ?)",
                (run_id, conversation_id, "preparing", _json(data)),
            )
            self._insert_initial_segment(data)
            self.connection.execute(
                "UPDATE work_runs SET data=? WHERE id=?", (_json(data), run_id),
            )
            if isinstance(context, dict):
                self.connection.execute(
                    "INSERT INTO work_resume_contexts VALUES (?, ?)",
                    (run_id, _json(context)),
                )
        self._index_attachments(data)
        self._active_segments[run_id] = monotonic()
        return run_id

    def _read_run(
        self, run_id: str, conversation_id: str | None = None,
    ) -> tuple[dict, str]:
        """Read the run and its stored JSON without triggering expiry."""
        row = self.connection.execute(f"{_WORK_PROTECTION_QUERY} WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise WorkContextUnavailableError(
                "Saved work context is missing. Restore its data or start a new conversation to explore again."
            )
        if conversation_id is not None and row[1] != conversation_id:
            raise WorkContextUnavailableError("Work context belongs to another conversation.")
        return self._decode_saved_run(row), row[3]

    def _decode_saved_run(self, row: tuple) -> dict:
        """Keep attachment copies protected when an unresolved run cannot be decoded."""
        run_id, owner, status, raw, has_checkpoint, _, protected = row
        try:
            return self.decode_run(run_id, owner, status, raw, has_checkpoint=bool(has_checkpoint))
        except WorkContextUnavailableError:
            if protected:
                with self._attachment_lock:
                    self._unverified_attachment_owners.add(run_id)
            raise

    def _may_publish(self, run_id: str) -> bool:
        """Keep write recovery from releasing a live or unreadable unfinished publisher."""
        row = self.connection.execute(f"{_WORK_PROTECTION_QUERY} WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return False
        try:
            return self._decode_saved_run(row)["status"] in ACTIVE_STATES
        except WorkContextUnavailableError:
            return bool(row[-1])

    @staticmethod
    def decode_run(run_id: str, conversation_id: str, status: str, raw: str, *, has_checkpoint: bool = False) -> dict:
        """Validate saved metadata against the row that owns its state and private input."""
        try:
            data = decode_storage_json(raw)
            if (not isinstance(data, dict) or data.get("id") != run_id
                    or data.get("conversation_id") != conversation_id or data.get("status") != status
                    or status not in ACTIVE_STATES | DORMANT_STATES | TERMINAL_STATES):
                raise ValueError
            if has_checkpoint and status in TERMINAL_STATES:
                raise ValueError
            snapshot = data.get("snapshot", {})
            if not isinstance(snapshot, dict):
                raise ValueError
            _validate_turn_binding(data)
            if "checkpoint_release" in data and status not in TERMINAL_STATES:
                raise ValueError("Unfinished work cannot release a file checkpoint.")
            validate_checkpoint_release(data)
            goals = snapshot.get("goals", {})
            if not isinstance(goals, dict):
                raise ValueError
            refresh_limit = goals.get("automatic_refresh_limit", DEFAULT_AUTOMATIC_REFRESH_LIMIT)
            if type(refresh_limit) is not int or refresh_limit < 1:
                raise ValueError
            if snapshot.get("workspace_change_policy", DEFAULT_WORKSPACE_CHANGE_POLICY) not in WORKSPACE_CHANGE_POLICIES:
                raise ValueError
            sources = snapshot.get("resume_attachment_sources")
            if sources is not None and not isinstance(sources, list):
                raise ValueError
            segment_id = data.get("execution_segment_id")
            if segment_id is not None and not isinstance(segment_id, str):
                raise ValueError
            review_revision = data.get("action_review_revision")
            if review_revision is not None and (type(review_revision) is not int or not 1 <= review_revision < 2 ** 63):
                raise ValueError
            if status in DORMANT_STATES and WorkRunStore._dormant_deadline(data) is None:
                raise ValueError
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise WorkContextUnavailableError(
                "Saved work context is damaged. Restore its data or start a new conversation to explore again."
            ) from None
        return data

    @staticmethod
    def _dormant_deadline(run: dict) -> datetime | None:
        """Return a verified, timezone-aware checkpoint deadline."""
        try:
            deadline = datetime.fromisoformat(run.get(DORMANT_DEADLINES[run["status"]]))
            return deadline if deadline.tzinfo is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _dormant_expired(run: dict, now: datetime) -> bool:
        """Check a dormant run's stored deadline without changing its state."""
        if run["status"] not in DORMANT_STATES:
            return False
        deadline = WorkRunStore._dormant_deadline(run)
        return deadline is not None and deadline <= now

    def has_saved_run(self, run_id: str) -> bool:
        """Check physical run ownership without decoding or changing possibly damaged metadata."""
        return self.connection.execute("SELECT 1 FROM work_runs WHERE id=?", (run_id,)).fetchone() is not None

    def get(self, run_id: str, conversation_id: str | None = None) -> dict:
        """Read one run and finalize expired checkpoints."""
        data, raw = self._read_run(run_id, conversation_id)
        if data["status"] not in DORMANT_STATES or not self._dormant_expired(data, datetime.now(timezone.utc)):
            return data
        identities = self._run_attachment_ids(data)
        previous_status = data["status"]
        reason = "pause_expired" if previous_status == "paused" else "approval_expired"
        data.update(status="stopped", reason=reason, finished_at=_now(),
                    pause_requested=False, active_started_at=None)
        self._clear_checkpoint_metadata(data)
        with self.connection:
            changed = self.connection.execute(
                "UPDATE work_runs SET status='stopped', data=? "
                "WHERE id=? AND status=? AND data=?",
                (_json(data), run_id, previous_status, raw),
            ).rowcount
            if changed:
                self._expire_checkpoint(data)
        if not changed:
            return self.get(run_id, conversation_id)
        self._index_attachments(data)
        self._notify_attachments(identities)
        self._notify_pause_changed()
        return data

    def _expire_checkpoint(self, run: dict) -> None:
        """Release expired input and close unfinished steps across all execution segments."""
        self._clear_terminal_payloads(run)
        self.connection.execute(
            "UPDATE tool_steps SET status='stopped' WHERE run_id=? "
            "AND status IN ('pending', 'in_progress')", (run["id"],),
        )
        self.connection.execute(
            "UPDATE model_steps SET status='stopped' WHERE run_id=? "
            "AND status='in_progress'", (run["id"],),
        )

    def resume_context(self, run_id: str) -> dict | None:
        """Load exact private model input only for explicit checkpoint validation or replay."""
        run = self.get(run_id)
        if not run.get("snapshot", {}).get("has_resume_context"):
            return None
        row = self.connection.execute(
            "SELECT data FROM work_resume_contexts WHERE run_id=?", (run_id,),
        ).fetchone()
        try:
            context = json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            raise WorkContextUnavailableError(
                "Saved resume input is damaged. Prepare a new request."
            ) from None
        return context if isinstance(context, dict) else None

    @staticmethod
    def _run_attachment_ids(run: dict) -> set[str]:
        """Collect immutable upload owners only while a run can still use its checkpoint."""
        if run["status"] not in ACTIVE_STATES | DORMANT_STATES:
            return set()
        snapshot = run.get("snapshot", {})
        return {
            source["attachment_id"]
            for source in snapshot.get("resume_attachment_sources") or []
            if isinstance(source, dict) and source.get("source") == "upload"
            and isinstance(source.get("attachment_id"), str)
        }

    @staticmethod
    def _clear_checkpoint_metadata(run: dict) -> None:
        """Remove lightweight continuation metadata before encoding a terminal transition."""
        run.pop("checkpoint", None)
        run.pop("pending_handoff", None)
        run.pop("pending_approval", None)
        run.pop("approval_expires_at", None)
        if isinstance(run.get("snapshot"), dict):
            run["snapshot"].pop("resume_context", None)
            run["snapshot"].pop("has_resume_context", None)
            run["snapshot"].pop("resume_attachment_sources", None)

    def _clear_checkpoint(self, run: dict) -> None:
        """Remove resumable private payloads inside the owner's terminal transaction."""
        self._clear_checkpoint_metadata(run)
        self.connection.execute(
            "DELETE FROM work_resume_contexts WHERE run_id=?", (run["id"],),
        )
        self.connection.execute(
            "DELETE FROM work_segment_contexts WHERE run_id=?", (run["id"],),
        )

    def _clear_terminal_payloads(self, run: dict) -> None:
        """Release private input and obsolete drafts within a terminal transition."""
        self.connection.execute(
            "DELETE FROM work_project_proposals WHERE run_id=? AND published_at IS NULL "
            "AND (? != 'completed' OR segment_id != ? OR revision IS ?)",
            (run["id"], run["status"], run.get("execution_segment_id"),
             run.get("action_review_revision")),
        )
        self._clear_checkpoint(run)

    def _archive_refresh_observations(self, run_id: str) -> None:
        """Retain only the final evidence scope before private resume input is cleared."""
        row = self.connection.execute(
            "SELECT json_extract(c.data, '$.workspace_refresh_observations'), "
            "json_extract(c.data, '$.workspace_refresh_writes') "
            "FROM work_execution_segments s LEFT JOIN work_segment_contexts c "
            "ON c.run_id=s.run_id AND c.segment_id=s.id WHERE s.run_id=? "
            "AND json_extract(s.data, '$.kind')='refresh' "
            "AND json_extract(s.data, '$.state')='committed' ORDER BY s.position DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is None:
            return
        try:
            source = decode_storage_json(row[0])
            if not isinstance(source, list):
                raise ValueError
            writes = decode_storage_json(row[1]) if row[1] is not None else []
            if not isinstance(writes, list):
                raise ValueError
            observations = [_historical_observation({
                "tool": FUNCTION_PREFIX + change["operation"] + "_file", "arguments": {},
                "output": _json({"status": "applied", **change}),
            }) for change in writes]
            observations.extend(_historical_observation(entry) for entry in source)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError("The refreshed Workspace evidence is incomplete.") from None
        if observations:
            self.connection.execute(
                "INSERT INTO work_refresh_observations VALUES (?, ?)", (run_id, _json(observations)),
            )

    def _notify_attachments(self, identities: set[str]) -> None:
        """Schedule cleanup after ownership changes without undoing durable state."""
        if identities and self.on_attachments_released is not None:
            try:
                self.on_attachments_released(identities)
            except Exception:
                # Cleanup is recoverable; failure must not retry a committed transition.
                pass

    def _notify_pause_changed(self) -> None:
        """Wake the app's deadline scheduler after a dormant-state transition."""
        if self.on_pause_changed is not None:
            try:
                self.on_pause_changed()
            except Exception:
                # A caller can retry scheduling without retrying a durable state change.
                pass

    def _index_attachments(self, run: dict) -> None:
        """Publish committed checkpoint ownership for cleanup worker threads."""
        identities = self._run_attachment_ids(run)
        if run["status"] not in ACTIVE_STATES:
            self._active_segments.pop(run["id"], None)
        with self._attachment_lock:
            self._unverified_attachment_owners.discard(run["id"])
            if identities:
                self._attachment_owners[run["id"]] = identities
            else:
                self._attachment_owners.pop(run["id"], None)

    def attachment_ids(self) -> set[str]:
        """Read committed upload ownership without touching SQLite from cleanup workers."""
        with self._attachment_lock:
            return set().union(*self._attachment_owners.values())

    def attachment_is_referenced(self, identity: str) -> bool:
        """Protect copies while any unfinished checkpoint's references cannot be verified."""
        with self._attachment_lock:
            return bool(self._unverified_attachment_owners) or any(
                identity in identities for identities in self._attachment_owners.values()
            )

    def next_pause_expiry(self) -> float | None:
        """Return the earliest pause or approval deadline for the main-loop scheduler."""
        now = datetime.now(timezone.utc)
        earliest = None
        for row in self.connection.execute(
            f"{_WORK_PROTECTION_QUERY} WHERE status IN ('paused', 'waiting_approval')",
        ):
            try:
                run = self._decode_saved_run(row)
            except WorkContextUnavailableError:
                continue
            deadline = self._dormant_deadline(run)
            if deadline is None:
                continue
            if deadline <= now:
                return now.timestamp()
            if earliest is None or deadline < earliest:
                earliest = deadline
        return earliest.timestamp() if earliest is not None else None

    def prune_paused(self) -> set[str]:
        """Expire due dormant runs on the owning thread and report released upload owners."""
        released = set()
        for row in self._protected_rows():
            try:
                run = self._decode_saved_run(row)
                if run["status"] not in DORMANT_STATES:
                    continue
                run_id = run["id"]
                with self._attachment_lock:
                    before = self._attachment_owners.get(run_id, set()).copy()
                run = self.get(run_id)
            except WorkContextUnavailableError:
                logger.warning("Skipped damaged unfinished work during expiry (run_id=%s)", row[0])
                continue
            self._index_attachments(run)
            if run["status"] not in DORMANT_STATES:
                released.update(before)
        return released

    def _state(self, run_id: str, status: str, **details: object) -> None:
        """Update run metadata within the caller's transaction."""
        data, _ = self._read_run(run_id)
        if status in DORMANT_STATES | TERMINAL_STATES:
            if details.get("reason") == "process_exit":
                data["active_elapsed_seconds"] = data.get("active_elapsed_seconds", 0.0)
                data["active_time_incomplete"] = True
            else:
                data["active_elapsed_seconds"] = self._active_elapsed(data)
            data["active_started_at"] = None
            data["pause_requested"] = False
        data.update(status=status, **details)
        if status in TERMINAL_STATES:
            if status == "completed":
                self._archive_refresh_observations(run_id)
            self._clear_terminal_payloads(data)
            if details.get("reason") == "process_exit":
                data.update(finished_at=None, recovered_at=_now())
            else:
                data["finished_at"] = _now()
        self.connection.execute(
            "UPDATE work_runs SET status=?, data=? WHERE id=?",
            (status, _json(data), run_id),
        )

    def active_elapsed(self, run_id: str) -> float:
        """Return accumulated execution time while excluding completed paused intervals."""
        return self._active_elapsed(self.get(run_id))

    def _active_elapsed(self, run: dict) -> float:
        """Calculate elapsed time from an already loaded run."""
        elapsed = run.get("active_elapsed_seconds", 0.0)
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
            elapsed = 0.0
        if run["status"] not in ACTIVE_STATES:
            return float(elapsed)
        if run["id"] in self._active_segments:
            return float(elapsed + max(0.0, monotonic() - self._active_segments[run["id"]]))
        started = run.get("active_started_at")
        if started is None and "active_started_at" not in run:
            started = run.get("started_at") if run["status"] in ACTIVE_STATES else None
        if started:
            try:
                value = datetime.fromisoformat(started)
                if value.tzinfo is not None:
                    elapsed += max(0.0, (datetime.now(timezone.utc) - value).total_seconds())
            except (TypeError, ValueError):
                pass
        return float(elapsed)

    def request_pause(self, run_id: str, *, work_control_id: str | None = None) -> bool:
        """Record intent to pause without cancelling an in-flight model or tool step."""
        if not self.get(run_id).get("snapshot", {}).get("has_resume_context"):
            return False
        with self.connection:
            changed = self.connection.execute(
                "UPDATE work_runs SET data=json_set(data, '$.pause_requested', json('true')) "
                "WHERE id=? AND status IN ('preparing', 'model', 'tools') "
                "AND (? IS NULL OR json_extract(data, '$.work_control_id')=?)",
                (run_id, work_control_id, work_control_id),
            ).rowcount
        return bool(changed)

    def pause_requested(self, run_id: str) -> bool:
        """Read durable pause intent at a safe step boundary."""
        return self.get(run_id).get("pause_requested") is True

    def _checkpoint_valid(self, run_id: str, phase: str) -> bool:
        """Require complete model output and no claimed tool with an uncertain result."""
        if not isinstance(phase, str) or phase not in {"preparing", "tools", "ready"}:
            return False
        segment_id = self._segment_id(self.get(run_id))
        steps = self.steps(run_id, segment_id=segment_id)
        if not steps:
            return phase == "preparing"
        if phase == "preparing":
            return False
        expected = set()
        for step in steps:
            outcome = step["outcome"]
            if (step["status"] != "completed" or not outcome
                    or outcome.get("status") != "completed"
                    or outcome.get("protocol_errors")):
                return False
            for call in outcome.get("function_calls", []):
                expected.add((outcome["response_id"], call["call_id"]))
        rows = self.connection.execute(
            "SELECT response_id, call_id, status, data FROM tool_steps "
            "WHERE run_id=? AND segment_id=?", (run_id, segment_id),
        ).fetchall()
        if expected != {(response_id, call_id) for response_id, call_id, _, _ in rows}:
            return False
        if phase == "ready" and (steps[-1]["outcome"].get("function_calls")
                                 or any(row[2] == "pending" for row in rows)):
            return False
        for _, _, status, raw in rows:
            data = json.loads(raw)
            if status not in {"pending", "completed", "failed"}:
                return False
            if status == "pending":
                if data.get("started") or data.get("output") is not None:
                    return False
            elif not isinstance(data.get("output"), str):
                return False
        return True

    @staticmethod
    def _checkpoint_matches(run: dict) -> bool:
        """Accept original checkpoints or a versioned boundary bound to its model segment."""
        checkpoint = run.get("checkpoint", {})
        if not isinstance(checkpoint, dict):
            return False
        phase = checkpoint.get("phase")
        if (not isinstance(phase, str) or phase not in {"preparing", "tools", "ready"}
                or (phase == "ready" and run.get("pause_reason") not in REFRESH_PAUSE_REASONS)
                or type(run.get("execution_revision")) is not int
                or run["execution_revision"] < 0):
            return False
        version = checkpoint.get("version")
        if type(version) is not int:
            return False
        if version == 1:
            return run.get("execution_revision", 0) == 0
        return (
            version == 2
            and checkpoint.get("segment_id") == run.get("execution_segment_id")
            and type(checkpoint.get("revision")) is int
            and checkpoint["revision"] > 0
            and type(run.get("checkpoint_revision")) is int
            and checkpoint["revision"] == run.get("checkpoint_revision")
            and type(checkpoint.get("execution_revision")) is int
            and checkpoint.get("execution_revision") == run.get("execution_revision")
        )

    def pause(
        self, run_id: str, *, checkpoint: dict | None = None,
        reason: str = "user_requested",
    ) -> bool:
        """Commit a dormant boundary, closing any unused grouped approval before continuation."""
        with self.connection:
            run = self.get(run_id)
            if run["status"] == "paused":
                return True
            if (run.get("pending_handoff") or not run.get("snapshot", {}).get("has_resume_context")
                    or (run["status"] == "ready" and reason not in REFRESH_PAUSE_REASONS)):
                return False
            if not self._checkpoint_valid(run_id, run["status"]):
                return False
            if run["status"] == "tools":
                self._skip_group_for_pause(run)
            revision = run.get("checkpoint_revision", 0) + 1
            self._state(
                run_id, "paused", paused_at=_now(), pause_reason=reason,
                pause_expires_at=(datetime.now(timezone.utc) + PAUSE_RETENTION).isoformat(),
                checkpoint_revision=revision,
                checkpoint={"version": 2, "phase": run["status"],
                            "revision": revision,
                            "segment_id": self._segment_id(run),
                            "execution_revision": run["execution_revision"],
                            "data": json.loads(_json(checkpoint or {}))},
            )
        self._notify_pause_changed()
        self._active_segments.pop(run_id, None)
        return True

    def _skip_group_for_pause(self, run: dict) -> None:
        """Close the unused group approval at a safe member boundary before pausing."""
        batch = self._pending_tools_for_run(run)
        if not batch:
            return
        approval = batch[0].get("approval")
        if not isinstance(approval, dict) or "members" not in approval:
            return
        members = self._approval_group_members(approval)
        segment_id = self._segment_id(run)
        position = self._approval_group_position(approval)
        if (members is None or position is None or position["member_index"] < 2 or approval.get("decision") != "approve"
                or approval.get("segment_id") != segment_id or approval.get("response_id") != batch[0]["response_id"]
                or approval.get("call_id") != batch[0]["call_id"] or approval.get("revision") != run.get("approval_revision")
                or type(approval.get("execution_revision")) is not int
                or approval.get("execution_revision") != run["execution_revision"] - 1):
            raise WorkContextUnavailableError("The approved change group cannot be paused safely.")
        remaining = members[position["member_index"] - 1:]
        if (len(batch) < len(remaining) or any(call.get("started") or call["response_id"] != approval["response_id"]
                or call["call_id"] != member["call_id"] or call.get("approval") != {**approval, **member}
                for call, member in zip(batch, remaining))):
            raise WorkContextUnavailableError("The approved change group cannot be paused safely.")
        for index, call in enumerate(batch):
            if call["response_id"] != approval["response_id"]:
                break
            fields = {} if index < len(remaining) else {"approval": None}
            self._write_approval_step(run["id"], segment_id, call, "failed", {**fields, "output": _json({
                "contract_version": RESULT_CONTRACT_VERSION, "error": {"code": SKIPPED_AFTER_GROUP_PAUSE},
            })})

    def retire_unpublished_changes(self, expected: dict, response_id: str, call_id: str) -> None:
        """Close an interrupted approval only while no remaining call has a write reservation."""
        run_id = expected["id"]
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id, expected["conversation_id"])
            segment = self._segment_id(run)
            if (run["status"] != "tools" or run.get("pending_handoff")
                    or segment != self._segment_id(expected)
                    or run["execution_revision"] != expected["execution_revision"]):
                raise WorkContextUnavailableError("The interrupted approval is no longer current.")
            rows = self.connection.execute(
                "SELECT call_id, status, data FROM tool_steps WHERE run_id=? AND segment_id=? "
                "AND response_id=? AND status IN ('pending','in_progress') ORDER BY position",
                (run_id, segment, response_id),
            ).fetchall()
            if not rows or rows[0][0] != call_id or self.connection.execute(
                "SELECT 1 FROM tool_steps t JOIN work_project_writes w "
                "ON w.run_id=t.run_id AND w.segment_id=t.segment_id AND w.response_id=t.response_id AND w.call_id=t.call_id "
                "WHERE t.run_id=? AND t.segment_id=? AND t.status IN ('pending','in_progress') LIMIT 1",
                (run_id, segment),
            ).fetchone():
                raise WorkContextUnavailableError("A file change may already have started.")
            if rows[0][1] == "in_progress":
                self._claimed_project_change(run, response_id, call_id, run["base_version"], run["execution_revision"])
            else:
                self._group_member_review(run, {**decode_storage_json(rows[0][2]), "response_id": response_id}, pending=True)
            for index, (identity, status, raw) in enumerate(rows):
                step = decode_storage_json(raw)
                if (step.get("call_id") != identity or step.get("output") is not None
                        or (index and status != "pending") or bool(step.get("started")) != (status == "in_progress")):
                    raise WorkContextUnavailableError("The remaining tool requests cannot be retired safely.")
                if step.get("approval"):
                    self._saved_edit_review(run, segment, response_id, identity, step)
                step.update(started=False, output=_json({
                    "contract_version": RESULT_CONTRACT_VERSION, "error": {"code": SKIPPED_AFTER_WORKSPACE_CHANGE},
                }))
                self.connection.execute(
                    "UPDATE tool_steps SET status='failed', data=? WHERE run_id=? AND segment_id=? "
                    "AND response_id=? AND call_id=?", (_json(step), run_id, segment, response_id, identity),
                )
            if self._pending_tools_for_run(run) or not self._checkpoint_valid(run_id, "tools"):
                raise WorkContextUnavailableError("The interrupted response batch is incomplete.")

    def claim_resume(self, run_id: str, *, expected_run: dict | None = None) -> dict:
        """Atomically claim one paused boundary before any external work is restarted."""
        with self.connection:
            run = self.get(run_id)
            checkpoint = run.get("checkpoint", {})
            phase = checkpoint.get("phase") if isinstance(checkpoint, dict) else None
            if expected_run is not None and any(
                run.get(key) != expected_run.get(key) for key in (
                    "execution_segment_id", "execution_revision",
                    "checkpoint_revision", "checkpoint",
                )
            ):
                raise ValueError("The paused checkpoint changed before continuation.")
            if (run["status"] != "paused" or run.get("pause_reason") in REFRESH_PAUSE_REASONS
                    or not self._checkpoint_matches(run)
                    or not self._checkpoint_valid(run_id, phase)):
                raise ValueError("This work run has no resumable checkpoint.")
            resumed = {
                **run, "status": phase, "pause_requested": False,
                "work_control_id": str(uuid4()),
                "resumed_at": _now(), "active_started_at": _now(),
                "execution_revision": run["execution_revision"] + 1,
            }
            changed = self.connection.execute(
                "UPDATE work_runs SET status=?, data=? WHERE id=? AND status='paused' "
                "AND json_extract(data, '$.execution_segment_id')=? "
                "AND json_extract(data, '$.execution_revision')=? "
                "AND json_extract(data, '$.checkpoint_revision') IS ? "
                "AND json_extract(data, '$.checkpoint.version')=?",
                (phase, _json(resumed), run_id, run["execution_segment_id"],
                 run["execution_revision"], run.get("checkpoint_revision"),
                 checkpoint["version"]),
            ).rowcount
            if not changed:
                raise ValueError("This work run was already resumed.")
        self._active_segments[run_id] = monotonic()
        self._notify_pause_changed()
        return resumed

    def claim_handoff(
        self, run_id: str, *, material: dict, snapshot: dict, resume_context: dict,
        kind: str = "handoff",
    ) -> dict:
        """Claim a model switch or evidence refresh while retaining the source boundary."""
        original = self.get(run_id)
        if (original["status"] != "paused" or not self._checkpoint_matches(original)
                or (original.get("pause_reason") in REFRESH_PAUSE_REASONS and kind != "refresh")
                or material != self.handoff_material(run_id, original["conversation_id"])):
            raise ValueError("The saved handoff boundary changed. Reload before resuming.")
        if (kind not in {"handoff", "refresh"} or not isinstance(snapshot, dict) or not isinstance(resume_context, dict)
                or resume_context.get("version") != 1
                or not isinstance(resume_context.get("instructions"), str)
                or not isinstance(resume_context.get("input_messages"), list)
                or not resume_context["input_messages"]):
            raise ValueError("A target policy and complete prepared input are required.")
        source_id = self._segment_id(original)
        segment_id = str(uuid4())
        position = self.connection.execute(
            "SELECT COALESCE(MAX(position), -1)+1 FROM work_execution_segments WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]
        segment = {
            "id": segment_id, "position": position, "kind": kind, "version": 1,
            "state": "pending", "started_at": _now(), "source_segment_id": source_id,
            **{key: snapshot.get(key, {}) for key in (
                "profile", "context_policy", "memory_policy",
            )},
        }
        context = json.loads(_json(resume_context))
        if kind == "refresh":
            context["workspace_refresh_position"] = position
        run = {
            **original, "status": "preparing", "execution_segment_id": segment_id,
            "execution_revision": original["execution_revision"] + 1,
            "work_control_id": str(uuid4()),
            "active_started_at": _now(), "resumed_at": _now(),
            "pause_requested": False,
            "pending_handoff": {
                "source_segment_id": source_id,
                "target_segment_id": segment_id,
                "source_boundary": {key: original.get(key) for key in (
                    "checkpoint", "paused_at", "pause_expires_at", "pause_reason",
                )},
            },
        }
        with self.connection:
            changed = self.connection.execute(
                "UPDATE work_runs SET status='preparing', data=? WHERE id=? AND status='paused' "
                "AND json_extract(data, '$.execution_segment_id')=? "
                "AND json_extract(data, '$.execution_revision')=? "
                "AND json_extract(data, '$.checkpoint_revision') IS ? "
                "AND json_extract(data, '$.checkpoint.version')=?",
                (_json(run), run_id, source_id, original["execution_revision"],
                 original.get("checkpoint_revision"), original["checkpoint"]["version"]),
            ).rowcount
            if not changed:
                raise ValueError("The saved handoff boundary was already claimed.")
            if kind == "refresh":
                self._check_refresh_writes(original, context)
            self.connection.execute(
                "INSERT INTO work_execution_segments VALUES (?, ?, ?, ?)",
                (run_id, segment_id, position, _json(segment)),
            )
            self.connection.execute(
                "INSERT INTO work_segment_contexts VALUES (?, ?, ?)",
                (run_id, segment_id, _json(context)),
            )
        self._active_segments[run_id] = monotonic()
        self._notify_pause_changed()
        return run

    @staticmethod
    def _automatic_refresh_count(segments: list[dict]) -> int:
        """Count committed automatic refreshes across all profiles and continuations."""
        return sum(
            segment.get("kind") == "refresh" and segment.get("state", "committed") == "committed"
            and segment.get("automatic") is True for segment in segments
        )

    def require_automatic_refresh(self, run: dict) -> None:
        """Check the original run allowance before preparation and again in the claim transaction."""
        if run["snapshot"].get("workspace_change_policy") == "pause_for_review":
            raise WorkspaceEvidenceChanged("Workspace changes require review.", issue="workspace_changed")
        goals = run["snapshot"].get("goals", {})
        limit = goals.get("automatic_refresh_limit", DEFAULT_AUTOMATIC_REFRESH_LIMIT)
        if self._automatic_refresh_count(self._read_execution_segments(run["id"])) >= limit:
            raise WorkspaceEvidenceChanged(
                "Workspace evidence changed again. The automatic refresh limit was reached.", issue="refresh_limit",
            )

    def claim_active_refresh(self, run_id: str, *, expected_segment: str,
                             expected_revision: int, resume_context: dict, retire_pending: bool = False) -> dict:
        """Replace a segment at a safe boundary, optionally retiring its unstarted calls."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id)
            if (run["status"] not in {"preparing", "tools", "ready"} or run.get("pending_handoff")
                    or run.get("pause_requested")
                    or self._segment_id(run) != expected_segment or run["execution_revision"] != expected_revision
                    or not run["snapshot"].get("has_resume_context")
                    or self.connection.execute(
                        "SELECT 1 FROM tool_steps WHERE run_id=? AND segment_id=? "
                        "AND (status='in_progress' OR (status='pending' AND NOT ?)) LIMIT 1",
                        (run_id, expected_segment, retire_pending),
                    ).fetchone()):
                raise WorkContextUnavailableError("The active Workspace boundary changed before refresh.")
            self.require_automatic_refresh(run)
            return self._commit_refresh(run, resume_context, retire_pending=retire_pending)

    def _commit_refresh(self, run: dict, resume_context: dict, *, retire_pending: bool) -> dict:
        """Replace a validated active or waiting segment inside its claim transaction."""
        if (not isinstance(resume_context, dict) or resume_context.get("version") != 1
                or not isinstance(resume_context.get("instructions"), str)
                or not isinstance(resume_context.get("input_messages"), list)
                or not resume_context["input_messages"]):
            raise ValueError("Complete prepared input is required to refresh a segment.")
        run_id = run["id"]
        expected_segment = self._segment_id(run)
        expected_revision = run["execution_revision"]
        automatic = run["status"] != "waiting_approval"
        self._check_refresh_writes(run, resume_context)
        source = self._read_current_segment(run)
        segment_id = str(uuid4())
        position = self.connection.execute(
            "SELECT COALESCE(MAX(position), -1)+1 FROM work_execution_segments WHERE run_id=?", (run_id,),
        ).fetchone()[0]
        now = _now()
        segment = {
            "id": segment_id, "position": position, "kind": "refresh", "version": 1,
            "state": "committed", "started_at": now, "committed_at": now,
            "source_segment_id": expected_segment, "automatic": automatic,
            **{key: source[key] for key in ("profile", "context_policy", "memory_policy")},
        }
        refreshed = {**run, "status": "preparing", "execution_segment_id": segment_id,
                     "execution_revision": expected_revision + 1}
        if not automatic:
            refreshed.pop("pending_approval")
            refreshed.pop("approval_expires_at")
            refreshed.update(active_started_at=now, work_control_id=str(uuid4()))
        changed = self.connection.execute(
            "UPDATE work_runs SET status='preparing', data=? WHERE id=? AND status=? "
            "AND json_extract(data, '$.execution_segment_id')=? "
            "AND json_extract(data, '$.execution_revision')=?",
            (_json(refreshed), run_id, run["status"], expected_segment, expected_revision),
        ).rowcount
        if not changed:
            raise WorkContextUnavailableError("The active Workspace boundary was already changed.")
        if retire_pending:
            self.connection.execute(
                "UPDATE tool_steps SET status='superseded' WHERE run_id=? AND segment_id=? AND status='pending'",
                (run_id, expected_segment),
            )
        self.connection.execute(
            "INSERT INTO work_execution_segments VALUES (?, ?, ?, ?)",
            (run_id, segment_id, position, _json(segment)),
        )
        self.connection.execute(
            "INSERT INTO work_segment_contexts VALUES (?, ?, ?)",
            (run_id, segment_id, _json({**resume_context, "workspace_refresh_position": position})),
        )
        return refreshed

    def _restore_handoff(self, run: dict, *, reason: str, status: str) -> bool:
        """Restore an uncommitted source inside the caller's termination transaction."""
        handoff = run.get("pending_handoff")
        if handoff is None:
            return False
        if not isinstance(handoff, dict) or self._segment_id(run) != handoff.get("target_segment_id"):
            raise WorkContextUnavailableError("The pending handoff ownership is damaged.")
        target_id = handoff["target_segment_id"]
        segment = self._read_current_segment(run)
        source = handoff.get("source_boundary")
        source_id = handoff.get("source_segment_id")
        if (segment.get("state") != "pending" or not isinstance(source_id, str)
                or source_id == target_id or self._segment_id(run, source_id) != segment.get("source_segment_id")
                or not isinstance(source, dict)
                or set(source) != {"checkpoint", "paused_at", "pause_expires_at", "pause_reason"}
                or type(run.get("execution_revision")) is not int
                or type(run.get("checkpoint_revision", 0)) is not int):
            raise WorkContextUnavailableError("The pending handoff boundary is damaged.")
        previous = {**run, **source, "status": "paused", "execution_segment_id": source_id,
                    "execution_revision": run["execution_revision"] - 1}
        if (self._dormant_deadline(previous) is None or not isinstance(source["pause_reason"], (str, type(None)))
                or not self._checkpoint_matches(previous)):
            raise WorkContextUnavailableError("The pending handoff checkpoint is damaged.")
        elapsed = self._active_elapsed(run)
        if reason == "process_exit":
            elapsed = run.get("active_elapsed_seconds", 0.0)
            run["active_time_incomplete"] = True
        revision = run.get("checkpoint_revision", 0) + 1
        execution_revision = run["execution_revision"] + 1
        checkpoint = {
            **source["checkpoint"], "version": 2, "revision": revision,
            "segment_id": handoff["source_segment_id"],
            "execution_revision": execution_revision,
        }
        run.update(
            source, status="paused", execution_segment_id=handoff["source_segment_id"],
            execution_revision=execution_revision, checkpoint_revision=revision,
            checkpoint=checkpoint, active_started_at=None, active_elapsed_seconds=elapsed,
            pause_requested=False, finished_at=None, last_handoff_failure=reason,
        )
        run.pop("pending_handoff", None)
        run.pop("work_control_id", None)
        expired = self._dormant_expired(run, datetime.now(timezone.utc))
        next_status = "stopped" if expired else "paused"
        if expired:
            run.update(status="stopped", reason="pause_expired", finished_at=_now())
            self._clear_checkpoint_metadata(run)
        segment.update(state="aborted", finished_at=_now(), reason=reason)
        changed = self.connection.execute(
            "UPDATE work_runs SET status=?, data=? WHERE id=? "
            "AND status IN ('preparing', 'model', 'tools', 'ready') "
            "AND json_extract(data, '$.execution_segment_id')=? "
            "AND json_extract(data, '$.execution_revision')=? "
            "AND json_extract(data, '$.pending_handoff.target_segment_id')=?",
            (next_status, _json(run), run["id"], target_id, execution_revision - 1, target_id),
        ).rowcount
        if not changed:
            raise ValueError("The handoff changed before its source could be restored.")
        self._save_segment(run["id"], segment)
        self.connection.execute(
            "UPDATE model_steps SET status=? WHERE run_id=? AND segment_id=? AND status='in_progress'",
            (status, run["id"], target_id),
        )
        self.connection.execute(
            "UPDATE tool_steps SET status=? WHERE run_id=? AND segment_id=? "
            "AND status IN ('pending', 'in_progress')", (status, run["id"], target_id),
        )
        self.connection.execute(
            "DELETE FROM work_segment_contexts WHERE run_id=? AND segment_id=?",
            (run["id"], target_id),
        )
        if expired:
            self._expire_checkpoint(run)
        return True

    def restore_handoff(self, run_id: str, *, reason: str = "handoff_failed") -> bool:
        """Retain a failed target attempt without submitting or retrying either model."""
        identities: set[str] = set()
        with self.connection:
            run = self.get(run_id)
            if run["status"] not in ACTIVE_STATES:
                return False
            identities = self._run_attachment_ids(run)
            restored = self._restore_handoff(run, reason=reason, status="failed")
        if restored:
            current = self.get(run_id)
            self._index_attachments(current)
            self._active_segments.pop(run_id, None)
            if current["status"] in TERMINAL_STATES:
                self._notify_attachments(identities)
            self._notify_pause_changed()
            return current["status"] == "paused"
        return False

    def _commit_handoff(self, run: dict, outcome: ResponseOutcome) -> bool:
        """Commit first usable target output before any requested tool can be claimed."""
        handoff = run.get("pending_handoff")
        if not isinstance(handoff, dict):
            return True
        usable = (
            outcome.status == "completed" and not outcome.protocol_errors
            and (outcome.function_calls or outcome.has_text or outcome.refusal.strip())
            and all(
                item.get("type") != "reasoning" or (
                    isinstance(item.get("encrypted_content"), str)
                    and item["encrypted_content"].strip()
                ) for item in outcome.output
            )
        )
        definitions = run.get("snapshot", {}).get("tools")
        if isinstance(definitions, list):
            allowed = {item.get("name") for item in definitions if isinstance(item, dict)}
            usable = usable and all(call.name in allowed for call in outcome.function_calls)
        if not usable:
            return False
        try:
            build_work_history(steps=[{
                "position": 0, "segment_id": run["execution_segment_id"],
                "call_id": "handoff-validation", "status": "completed",
                "outcome": asdict(outcome),
            }], tools=[{
                **asdict(call), "segment_id": run["execution_segment_id"],
                "response_id": outcome.response_id, "position": call.output_index,
                "status": "pending", "output": None, "references": [],
            } for call in outcome.function_calls])
        except WorkHandoffError:
            return False
        segment = self.current_segment(run["id"])
        segment.update(state="committed", committed_at=_now())
        self._save_segment(run["id"], segment)
        self.connection.execute(
            "UPDATE tool_steps SET status='superseded' WHERE run_id=? "
            "AND segment_id=? AND status='pending'",
            (run["id"], handoff["source_segment_id"]),
        )
        run.pop("pending_handoff", None)
        run.pop("last_handoff_failure", None)
        self._save_run(run)
        return True

    def pending_tools(self, run_id: str) -> list[dict]:
        """Return only unclaimed persisted calls in their original response order."""
        return self._pending_tools_for_run(self.get(run_id))

    def _pending_tools_for_run(self, run: dict) -> list[dict]:
        """Read the current segment without causing an expiration inside another transaction."""
        segment_id = self._segment_id(run)
        return [{"response_id": response_id, **json.loads(raw)}
                for response_id, raw in self.connection.execute(
                    "SELECT t.response_id, t.data FROM tool_steps t "
                    "JOIN model_steps m ON m.run_id=t.run_id AND m.segment_id=t.segment_id "
                    "AND m.response_id=t.response_id WHERE t.run_id=? "
                    "AND t.segment_id=? AND t.status='pending' ORDER BY m.position, t.position",
                    (run["id"], segment_id),
                )]

    def request_tool_approval(
        self, run_id: str, response_id: str, call_id: str, intent: WorkActionIntent | None = None, *,
        expected_execution_revision: int, matched_rules: tuple[ApprovalRule, ...] = (),
        proposal_revision: int | None = None,
    ) -> dict:
        """Suspend before dispatch using either a verified intent or a saved change review."""
        if (intent is None) == (proposal_revision is None) or (intent is not None and intent.effect == "change"):
            raise ValueError("A file change requires its saved action review.")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id)
            call = self._require_pending_approval_call(run, response_id, call_id, expected_execution_revision)
            review = None
            if proposal_revision is not None:
                action_review = self._project_action_review(run, proposal_revision, call=call)
                intent, review = action_review.intent, action_review.identity
            self._record_approval_request(run, call, intent, review, matched_rules)
        return self._finish_approval_request(run_id)

    def _require_pending_approval_call(
        self, run: dict, response_id: str, call_id: str, expected_execution_revision: int,
    ) -> dict:
        """Check approval eligibility inside the caller's write transaction."""
        run_id = run["id"]
        if (run["status"] != "tools" or run["execution_revision"] != expected_execution_revision
                or self.segment_context(run_id) is None or not self._checkpoint_valid(run_id, "tools")):
            raise ValueError("This work run cannot wait for tool approval.")
        call = next(iter(self._pending_tools_for_run(run)), None)
        if call is None or (call["response_id"], call["call_id"]) != (response_id, call_id):
            raise ValueError("Only the next pending action can request approval.")
        if isinstance(call.get("approval"), dict) and "members" in call["approval"] and call["approval"].get("decision") == "approve":
            raise ValueError("The next action already belongs to an approved change group.")
        return call

    def _record_approval_request(
        self, run: dict, call: dict, intent: WorkActionIntent, review: dict | None,
        matched_rules: tuple[ApprovalRule, ...] = (), *, members: list[dict] | None = None,
    ) -> dict:
        """Bind the exact call and optional review to a new approval revision."""
        if approval_rule(intent.effect, *matched_rules, eligible=True) != "ask":
            raise ValueError("The verified action does not require an approval decision.")
        revision = run.get("approval_revision", 0) + 1
        approval = {
            "revision": revision, "response_id": call["response_id"], "call_id": call["call_id"],
            "segment_id": self._segment_id(run), "execution_revision": run["execution_revision"],
            "fingerprint": intent.fingerprint(call),
        }
        if review is not None:
            approval["change_review"] = review
        if members is not None:
            approval["members"] = members
            if review is None or self._approval_group_members(approval) is None or members[0]["call_id"] != call["call_id"]:
                raise ValueError("The approval does not match the ordered change group.")
        self._state(
            run["id"], "waiting_approval", approval_revision=revision, pending_approval=approval,
            approval_expires_at=(datetime.now(timezone.utc) + PAUSE_RETENTION).isoformat(),
        )
        return approval

    def _finish_approval_request(self, run_id: str) -> dict:
        """Release the active clock and notify listeners after approval commits."""
        self._active_segments.pop(run_id, None)
        self._notify_pause_changed()
        return self.get(run_id)

    def _verified_change_reviews(self, run: dict, call: dict, group_calls: tuple[dict, ...]) -> ProjectGroupReview:
        """Bind one or more pending calls to their exact reviewed operations."""
        approval = run["pending_approval"]
        review = approval["change_review"]
        if group_calls:
            group = self._project_group_review(run, review["revision"], group_calls)
            if not self._pending_group_matches(run["id"], approval, group):
                raise ProjectProposalError("proposal_revision_changed")
            return group
        candidate = self._project_action_review(run, review["revision"], call=call)
        if candidate.identity != review or candidate.intent.fingerprint(call) != approval["fingerprint"]:
            raise ProjectProposalError("proposal_revision_changed")
        return ProjectGroupReview((call,), (candidate,))

    def reassessment_reviews(self, run: dict) -> ProjectGroupReview:
        """Require an intact, unstarted review with no unresolved dispatch."""
        approval = run.get("pending_approval")
        if (not self.approval_matches(run) or "change_review" not in approval or run.get("pending_handoff")
                or not workspace_edit_granted(run["snapshot"])
                or self.connection.execute(
                    "SELECT 1 FROM tool_steps WHERE run_id=? AND status='in_progress' LIMIT 1", (run["id"],),
                ).fetchone()):
            raise ProjectProposalError("approval_context_changed")
        batch = self._pending_tools_for_run(run)
        if (not batch or batch[0]["call_id"] != approval["call_id"]
                or any(call["response_id"] != approval["response_id"] or call.get("started") for call in batch)):
            raise ProjectProposalError("approval_action_changed")
        calls = self._pending_group_calls(run, batch) if "members" in approval else ()
        group = self._verified_change_reviews(run, batch[0], calls)
        for review in group.reviews:
            self.write_journal.require_available(review.proposal)
        return group

    def claim_review_reassessment(self, expected_run: dict, *, resume_context: dict) -> dict:
        """Retire the reviewed batch and start a fresh segment without authorizing a write."""
        run_id = expected_run["id"]
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id, expected_run["conversation_id"])
            if run != expected_run or self._dormant_expired(run, datetime.now(timezone.utc)):
                raise ValueError("The pending review changed or expired.")
            group = self.reassessment_reviews(run)
            approval = run["pending_approval"]
            recorded = {**approval, "decision": "reassess", "decided_at": _now()}
            for call, review, member in zip(group.calls, group.reviews, approval.get("members", [{}])):
                fields = self._review_step_fields(run_id, {**recorded, **member}, review)
                self._write_approval_step(run_id, approval["segment_id"], call, "superseded", fields)
            refreshed = self._commit_refresh(run, resume_context, retire_pending=True)
        self._active_segments[run_id] = monotonic()
        self._notify_pause_changed()
        return refreshed

    def decide_tool_approval(
        self, run_id: str, conversation_id: str, *, expected_revision: int,
        decision: Literal["approve", "deny"], current_intent: WorkActionIntent | None = None,
        matched_rules: tuple[ApprovalRule, ...] = (),
        expected_proposal_revision: int | None = None,
    ) -> dict:
        """Resume once, claiming an approved action or closing the denied response batch."""
        if decision not in {"approve", "deny"} or type(expected_revision) is not int:
            raise ValueError("Invalid tool approval decision.")
        if current_intent is not None and (
            expected_proposal_revision is not None or current_intent.effect == "change"
        ):
            raise ValueError("A file change decision requires its saved review without a separate intent.")
        run = self.get(run_id, conversation_id)
        if not self.approval_matches(run) or run["approval_revision"] != expected_revision:
            raise ValueError("The pending approval changed or expired.")
        segment_id = self._segment_id(run)
        if self.segment_context(run_id, segment_id) is None:
            raise WorkContextUnavailableError("Saved approval continuation is missing.")
        approval = run["pending_approval"]
        review = approval.get("change_review")
        if expected_proposal_revision is not None and type(expected_proposal_revision) is not int:
            raise ValueError("Invalid action review revision.")
        if expected_proposal_revision != (review["revision"] if review else None):
            raise ValueError("The pending approval does not match the action review.")
        batch = self.pending_tools(run_id)
        if (not batch or (batch[0]["response_id"], batch[0]["call_id"])
                != (approval.get("response_id"), approval.get("call_id"))):
            raise ValueError("The approved action is no longer next in the response.")
        call = batch[0]
        group_calls = self._pending_group_calls(run, batch) if "members" in approval else ()
        resumed = None
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current, _ = self._read_run(run_id, conversation_id)
            if current != run:
                raise ValueError("The pending approval was already resolved.")
            decision_time = datetime.now(timezone.utc)
            if not self._dormant_expired(run, decision_time):
                if self._pending_tools_for_run(current) != batch:
                    raise ValueError("The pending tool requests changed before the decision.")
                saved_review = None
                saved_group = None
                if review is not None and (decision == "approve" or call["name"] in PROJECT_CHANGE_FUNCTIONS):
                    try:
                        group = self._verified_change_reviews(run, call, group_calls)
                        if group_calls:
                            saved_group = group
                        else:
                            saved_review = group.reviews[0]
                    except ProjectProposalError:
                        if decision == "approve":
                            raise
                if decision == "approve":
                    if saved_group is not None:
                        current_intent = saved_group.reviews[0].intent
                    elif saved_review is not None:
                        current_intent = saved_review.intent
                    if (current_intent is None
                            or approval_rule(current_intent.effect, *matched_rules, eligible=True) == "block"
                            or current_intent.fingerprint(call) != approval["fingerprint"]):
                        raise ValueError("The action or its verified target has changed since review.")
                resumed = self._record_tool_approval_decision(run, batch, decision, decision_time.isoformat(), saved_review,
                                                              group_calls=group_calls, saved_group=saved_group)
        if resumed is None:
            # Expiry owns its transaction and publishes cleanup only after committing it.
            self.get(run_id, conversation_id)
            raise ValueError("The pending approval changed or expired.")
        self._active_segments[run_id] = monotonic()
        self._notify_pause_changed()
        return resumed

    def _record_tool_approval_decision(
        self, run: dict, batch: list[dict], decision: Literal["approve", "deny"], decided_at: str,
        saved_review: ProjectActionReview | None, *, group_calls: tuple[dict, ...] = (),
        saved_group: ProjectGroupReview | None = None,
    ) -> dict:
        """Write the resumed run and its ordered tool outcomes in the caller's transaction."""
        run_id = run["id"]
        approval = run["pending_approval"]
        segment_id = approval["segment_id"]
        call = batch[0]
        resumed = {
            **run, "status": "tools", "active_started_at": decided_at,
            "execution_revision": run["execution_revision"] + 1,
            "work_control_id": str(uuid4()),
        }
        resumed.pop("pending_approval")
        resumed.pop("approval_expires_at")
        recorded = {**approval, "decision": decision, "decided_at": decided_at}
        fields = self._review_step_fields(run_id, recorded, saved_review if call["name"] in PROJECT_CHANGE_FUNCTIONS else None)
        changed = self.connection.execute(
            "UPDATE work_runs SET status='tools', data=? WHERE id=? AND conversation_id=? "
            "AND status='waiting_approval' AND json_extract(data, '$.approval_revision')=?",
            (_json(resumed), run_id, run["conversation_id"], approval["revision"]),
        ).rowcount
        if not changed:
            raise ValueError("The pending approval was already resolved.")
        if group_calls:
            self._record_group_approval_steps(run, batch, group_calls, recorded, saved_group)
        elif decision == "approve":
            self._write_approval_step(run_id, segment_id, call, "in_progress", {
                **fields, "started": True,
            })
        else:
            for pending in batch:
                if pending["response_id"] != call["response_id"]:
                    break
                denied = pending["call_id"] == call["call_id"]
                self._write_approval_step(run_id, segment_id, pending, "failed", {
                    **(fields if denied else {"approval": None}),
                    "output": _json({
                        "contract_version": RESULT_CONTRACT_VERSION,
                        "error": {"code": APPROVAL_DENIED if denied else SKIPPED_AFTER_DENIAL},
                    }),
                })
        return resumed

    def _review_step_fields(self, run_id: str, approval: dict, review: ProjectActionReview | None) -> dict:
        """Keep the exact member's review with its own decision and shared group identity."""
        fields = {"approval": approval}
        if review is not None:
            content = {"created_at": review.created_at, **project_review_fields(review.proposal)}
            fields["edit_review"] = {"content": content, "sha256": self._edit_review_checksum(run_id, approval, content)}
        return fields

    def _pending_group_matches(self, run_id: str, approval: dict, group: ProjectGroupReview) -> bool:
        """Check the shared draft and every sealed member preview against the waiting approval."""
        if group.identity != approval["change_review"] or group.approval_members() != approval["members"]:
            return False
        for call, review, member in zip(group.calls, group.reviews, approval["members"]):
            recorded = {**approval, **member, "decision": None, "decided_at": None}
            fields = self._review_step_fields(run_id, recorded, review)
            try:
                if any(_json(call.get(key)) != _json(value) for key, value in fields.items()):
                    return False
            except (TypeError, ValueError, RecursionError):
                return False
        return True

    def _record_group_approval_steps(
        self, run: dict, batch: list[dict], calls: tuple[dict, ...], approval: dict, saved_group: ProjectGroupReview | None,
    ) -> None:
        """Seal every member's decision while granting a dispatch claim to only the first member."""
        run_id = run["id"]
        segment_id = approval["segment_id"]
        approving = approval["decision"] == "approve"
        if approving and saved_group is None:
            raise ProjectProposalError("proposal_data_unavailable")
        for index, (call, member) in enumerate(zip(calls, approval["members"])):
            recorded = {**approval, **member}
            review = saved_group.reviews[index] if saved_group is not None else None
            fields = self._review_step_fields(run_id, recorded, review)
            if review is None:
                # A damaged private draft must remain dismissible. Keep only independently verified review content.
                try:
                    self._saved_edit_review(run, segment_id, call["response_id"], call["call_id"], call)
                    content = call["edit_review"]["content"]
                    fields["edit_review"] = {"content": content, "sha256": self._edit_review_checksum(run_id, recorded, content)}
                except WorkContextUnavailableError:
                    call = {key: value for key, value in call.items() if key != "edit_review"}
            if approving:
                status = "in_progress" if index == 0 else "pending"
                self._write_approval_step(run_id, segment_id, call, status, {**fields, "started": index == 0})
            else:
                self._write_approval_step(run_id, segment_id, call, "failed", {**fields, "output": _json({
                    "contract_version": RESULT_CONTRACT_VERSION, "error": {"code": APPROVAL_DENIED},
                })})
        if not approving:
            for pending in batch[len(calls):]:
                if pending["response_id"] != approval["response_id"]:
                    break
                self._write_approval_step(run_id, segment_id, pending, "failed", {"approval": None, "output": _json({
                    "contract_version": RESULT_CONTRACT_VERSION, "error": {"code": SKIPPED_AFTER_DENIAL},
                })})

    def stop_pending_approval(self, expected_run: dict, *, reason: str) -> None:
        """Close only the reviewed approval and persist its failure in the same transaction."""
        run_id = expected_run["id"]
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run = self.get(run_id, expected_run["conversation_id"])
            if run != expected_run or not self.approval_matches(run):
                raise ValueError("The pending approval changed or expired.")
            identities = self._run_attachment_ids(run)
            self._stop(run_id, "stopped", reason, failure={"code": reason})
        self._index_attachments(self.get(run_id))
        self._notify_attachments(identities)
        self._notify_pause_changed()

    def pending_approval_call(self, run: dict, *, change: bool = False) -> dict | None:
        """Return a pending action of the requested type, or reject an unreadable action."""
        if run["status"] != "waiting_approval":
            return None
        if self.approval_matches(run):
            if ("change_review" in run["pending_approval"]) != change:
                return None
            try:
                call = self._next_approval_call(run)
                if call is not None and isinstance(call.get("name"), str) and isinstance(call.get("parsed_arguments"), dict):
                    return call
            except (KeyError, TypeError, ValueError, RecursionError):
                pass
        if self.get(run["id"], run["conversation_id"]) != run:
            return None
        raise WorkContextUnavailableError("The saved approval action could not be verified.")

    def _next_approval_call(self, run: dict) -> dict | None:
        """Match the recorded approval to the first unclaimed call in the current segment."""
        approval = run["pending_approval"]
        call = next(iter(self.pending_tools(run["id"])), None)
        if call and (call["response_id"], call["call_id"]) == (approval["response_id"], approval["call_id"]):
            return call
        return None

    @staticmethod
    def _approval_group_members(approval: dict) -> list[dict] | None:
        """Validate the shared ordered membership and the current member's fingerprint."""
        members = approval.get("members")
        if (not isinstance(members, list) or not 2 <= len(members) <= MAX_EDITS
                or not all(isinstance(member, dict) and set(member) == {"call_id", "fingerprint"}
                           and isinstance(member["call_id"], str) and member["call_id"]
                           and isinstance(member["fingerprint"], str)
                           and re.fullmatch(r"[0-9a-f]{64}", member["fingerprint"]) for member in members)
                or len({member["call_id"] for member in members}) != len(members)
                or {"call_id": approval.get("call_id"), "fingerprint": approval.get("fingerprint")} not in members):
            return None
        return members

    @staticmethod
    def _approval_group_position(approval: dict) -> dict | None:
        """Expose group order without disclosing the other members' identities or fingerprints."""
        members = WorkRunStore._approval_group_members(approval)
        if members is None or type(approval.get("revision")) is not int or approval["revision"] < 1:
            return None
        if approval.get("decision") not in (None, "approve", "deny", "reassess"):
            return None
        index = next(index for index, member in enumerate(members, start=1) if member["call_id"] == approval["call_id"])
        return {"approval_revision": approval["revision"], "member_index": index, "member_count": len(members),
                "decision": approval.get("decision")}

    def _pending_group_calls(self, run: dict, batch: list[dict]) -> tuple[dict, ...]:
        """Match every group member to the next contiguous calls in the same model response."""
        approval = run["pending_approval"]
        members = self._approval_group_members(approval)
        if members is None:
            raise ProjectProposalError("approval_action_changed")
        calls = tuple(batch[:len(members)])
        if (len(calls) != len(members) or any(call["response_id"] != approval["response_id"]
                or call["call_id"] != member["call_id"] for call, member in zip(calls, members))
                or not self._is_contiguous_group(run, approval["response_id"], tuple(member["call_id"] for member in members))):
            raise ProjectProposalError("approval_action_changed")
        return calls

    def _is_contiguous_group(self, run: dict, response_id: str, call_ids: tuple[str, ...]) -> bool:
        """Check group order against all response calls, including previously completed steps."""
        recorded = [row[0] for row in self.connection.execute(
            "SELECT call_id FROM tool_steps WHERE run_id=? AND segment_id=? AND response_id=? ORDER BY position",
            (run["id"], self._segment_id(run), response_id),
        )]
        if call_ids[0] not in recorded:
            return False
        first = recorded.index(call_ids[0])
        return recorded[first:first + len(call_ids)] == list(call_ids)

    def renew_tool_approval(self, run: dict, call: dict, intent: WorkActionIntent) -> None:
        """Replace a stale review under the same execution, preserving the original deadline."""
        current = self.get(run["id"], run["conversation_id"])
        if current != run or self.pending_approval_call(current) != call:
            raise ValueError("The pending approval changed or expired.")
        approval = current["pending_approval"]
        revision = approval["revision"] + 1
        updated = {
            **current, "approval_revision": revision,
            "pending_approval": {**approval, "revision": revision, "fingerprint": intent.fingerprint(call)},
        }
        updated.pop("work_control_id", None)
        with self.connection:
            changed = self.connection.execute(
                "UPDATE work_runs SET data=? WHERE id=? AND status='waiting_approval' "
                "AND json_extract(data, '$.approval_revision')=?",
                (_json(updated), run["id"], approval["revision"]),
            ).rowcount
            if not changed:
                raise ValueError("The pending approval changed or expired.")

    @staticmethod
    def approval_matches(run: dict) -> bool:
        """Validate the pending decision's stored ownership and action identity."""
        approval = run.get("pending_approval")
        return (
            run["status"] == "waiting_approval" and isinstance(approval, dict)
            and type(approval.get("revision")) is int and approval["revision"] > 0
            and approval["revision"] == run.get("approval_revision")
            and type(approval.get("execution_revision")) is int and approval["execution_revision"] >= 0
            and approval.get("segment_id") == run.get("execution_segment_id")
            and approval.get("execution_revision") == run.get("execution_revision")
            and all(isinstance(approval.get(key), str) and approval[key]
                    for key in ("segment_id", "response_id", "call_id"))
            and isinstance(approval.get("fingerprint"), str)
            and re.fullmatch(r"[0-9a-f]{64}", approval["fingerprint"]) is not None
            and ("change_review" not in approval or WorkRunStore._change_review_matches(run, approval["change_review"]))
            and ("members" not in approval or ("change_review" in approval
                and WorkRunStore._approval_group_members(approval) is not None
                and approval["members"][0]["call_id"] == approval["call_id"]))
        )

    @staticmethod
    def _change_review_matches(run: dict, review: object) -> bool:
        """Validate the saved review identity without blocking denial of damaged review bytes."""
        return (
            isinstance(review, dict)
            and type(review.get("revision")) is int and review["revision"] > 0
            and review["revision"] == run.get("action_review_revision")
            and isinstance(review.get("sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", review["sha256"]) is not None
        )

    def _write_approval_step(
        self, run_id: str, segment_id: str, call: dict, status: str, fields: dict,
    ) -> None:
        """Update an unclaimed step within the transaction that resolved its approval."""
        data = {key: value for key, value in call.items() if key != "response_id"}
        changed = self.connection.execute(
            "UPDATE tool_steps SET status=?, data=? WHERE run_id=? AND segment_id=? "
            "AND response_id=? AND call_id=? AND status='pending'",
            (status, _json({**data, **fields}), run_id, segment_id, call["response_id"], call["call_id"]),
        ).rowcount
        if not changed:
            raise ValueError("The tool request was already claimed.")

    def begin_call(
        self, run_id: str, call_id: str, conversation_id: str | None,
        *, expected_segment_id: str | None = None,
        expected_execution_revision: int | None = None,
    ) -> None:
        """Link one request before submission, refusing open or unfinished prior steps."""
        if conversation_id is None:
            raise ValueError("A work run requires its owning conversation.")
        run = self.get(run_id, conversation_id)
        segment_id = self._segment_id(run)
        if ((expected_segment_id is not None and expected_segment_id != segment_id)
                or (expected_execution_revision is not None
                    and expected_execution_revision != run["execution_revision"])):
            raise WorkContextUnavailableError("The model execution boundary changed before submission.")
        if run["status"] not in {"preparing", "tools"}:
            raise ValueError("This work run cannot start another model call.")
        if self.connection.execute(
            "SELECT 1 FROM tool_steps WHERE run_id=? "
            "AND segment_id=? AND status NOT IN ('completed', 'failed')",
            (run_id, segment_id),
        ).fetchone():
            raise ValueError("Tool results are incomplete.")
        with self.connection:
            changed = self.connection.execute(
                "UPDATE work_runs SET status='model', data=json_set(data, '$.status', 'model') "
                "WHERE id=? AND status=? "
                "AND json_extract(data, '$.execution_segment_id')=? "
                "AND json_extract(data, '$.execution_revision')=?",
                (run_id, run["status"], segment_id, run["execution_revision"]),
            ).rowcount
            if not changed:
                raise WorkContextUnavailableError("The model execution boundary was already claimed.")
            position = self.connection.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM model_steps WHERE run_id=?",
                (run_id,),
            ).fetchone()[0]
            self.connection.execute(
                "INSERT INTO model_steps VALUES (?, ?, ?, 'in_progress', NULL, NULL, ?)",
                (run_id, position, call_id, segment_id),
            )

    def end_call(self, run_id: str, call_id: str, status: str) -> None:
        """Retain terminal request facts independently of later outcome persistence."""
        identities = self._run_attachment_ids(self.get(run_id))
        with self.connection:
            changed = self.connection.execute(
                "UPDATE model_steps SET status=? WHERE run_id=? AND call_id=? "
                "AND status='in_progress'", (status, run_id, call_id),
            ).rowcount
            if changed and status != "completed":
                self._stop(
                    run_id, status if status in TERMINAL_STATES else "failed",
                    "model_call_ended",
                )
        if changed and status != "completed":
            self._index_attachments(self.get(run_id))
            self._notify_attachments(identities)
            if self.get(run_id)["status"] == "paused":
                self._notify_pause_changed()

    def record_outcome(
        self, run_id: str, call_id: str, outcome: ResponseOutcome,
        *, handoff_rejection_reason: str | None = None,
    ) -> None:
        """Save ordered raw output and queue validated calls without executing them."""
        row = self.connection.execute(
            "SELECT status, outcome, segment_id FROM model_steps WHERE run_id=? AND call_id=?",
            (run_id, call_id),
        ).fetchone()
        encoded = _json(asdict(outcome))
        if row is None or row[0] == "in_progress":
            raise ValueError("The model call has not reached a terminal state.")
        if row[1] is not None:
            if json.loads(row[1]) != json.loads(encoded):
                raise ValueError("Conflicting response outcome.")
            return
        identities = self._run_attachment_ids(self.get(run_id))
        with self.connection:
            self.connection.execute(
                "UPDATE model_steps SET response_id=?, outcome=? "
                "WHERE run_id=? AND call_id=?",
                (outcome.response_id, encoded, run_id, call_id),
            )
            run = self.get(run_id)
            if run["status"] != "model" or run.get("execution_segment_id") != row[2]:
                return
            if handoff_rejection_reason is not None and run.get("pending_handoff"):
                self._stop(
                    run_id,
                    "stopped" if handoff_rejection_reason == "authority_changed" else "failed",
                    handoff_rejection_reason,
                )
            elif not self._commit_handoff(run, outcome):
                self._stop(run_id, "failed", "handoff_output_unusable")
            elif outcome.status != "completed" or outcome.protocol_errors:
                self._stop(run_id, "failed", "response_protocol_error")
            elif outcome.function_calls:
                for call in outcome.function_calls:
                    data = {**asdict(call), "output": None, "references": []}
                    self.connection.execute(
                        "INSERT INTO tool_steps VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                        (run_id, outcome.response_id, call.call_id,
                         call.output_index, _json(data), row[2]),
                    )
                self._state(run_id, "tools")
            elif outcome.has_text or outcome.refusal.strip():
                self._state(run_id, "ready")
            else:
                self._stop(run_id, "failed", "empty_response")
        if self.get(run_id)["status"] in TERMINAL_STATES | {"paused"}:
            self._index_attachments(self.get(run_id))
            self._notify_attachments(identities)
            if self.get(run_id)["status"] == "paused":
                self._notify_pause_changed()

    def begin_tool(self, run_id: str, response_id: str, call_id: str) -> bool:
        """Claim a pending tool exactly once before any external action begins."""
        run = self.get(run_id)
        if run["status"] != "tools":
            return False
        segment_id = self._segment_id(run)
        with self.connection:
            return bool(self.connection.execute(
                "UPDATE tool_steps SET status='in_progress', "
                "data=json_set(data, '$.started', json('true')) WHERE run_id=? "
                "AND segment_id=? AND response_id=? AND call_id=? AND status='pending' "
                "AND COALESCE(json_type(data, '$.approval.members'), '')!='array' "
                "AND NOT EXISTS (SELECT 1 FROM tool_steps grouped WHERE grouped.run_id=tool_steps.run_id "
                "AND grouped.segment_id=tool_steps.segment_id AND grouped.status IN ('pending', 'in_progress') "
                "AND json_type(grouped.data, '$.approval.members')='array' AND json_extract(grouped.data, '$.approval.decision')='approve') "
                "AND EXISTS (SELECT 1 FROM work_runs WHERE id=tool_steps.run_id AND status='tools' "
                "AND json_extract(data, '$.execution_revision')=?)",
                (run_id, segment_id, response_id, call_id, run["execution_revision"]),
            ).rowcount)

    def tool_result(
        self, run_id: str, response_id: str, call_id: str, output: str, *,
        failed: bool = False, references: list[dict] | None = None,
        workspace_write: tuple[ProjectWriteAttempt, WorkspaceCheckpoint] | None = None, edit_base_ref: str | None = None,
        edit_base: VerifiedEditRead | None = None, edit_base_error: str | None = None,
    ) -> None:
        """Record the original tool result once, rejecting conflicting retransmissions."""
        if not isinstance(output, str):
            raise ValueError("Tool output must be a string.")
        run = self.get(run_id)
        segment_id = self._segment_id(run)
        row = self.connection.execute(
            "SELECT status, data FROM tool_steps "
            "WHERE run_id=? AND segment_id=? AND response_id=? AND call_id=?",
            (run_id, segment_id, response_id, call_id),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown tool request.")
        data = json.loads(row[1])
        result = {**data, "output": output, "references": references or []}
        if edit_base is not None:
            if (edit_base_ref is not None or not workspace_edit_granted(run.get("snapshot", {}))
                    or not self._matches_target_workspace(run, edit_base.target)):
                raise ValueError("An edit base requires the current Workspace write scope.")
            page = decode_storage_json(output)
            if (not isinstance(page, dict) or "error" in page or page.get("scope") != edit_base.scope
                    or page.get("file_version") != edit_base.file_version):
                raise ValueError("An edit base must match its recorded file read.")
            edit_base_ref = edit_base_reference(run_id, segment_id, edit_base.target.reference)
            result["edit_base_path"] = edit_base.target.path
        if edit_base_ref is not None:
            if failed or data.get("name") != "helios_project_read_file" or not re.fullmatch(r"[a-f0-9]{64}", edit_base_ref):
                raise ValueError("An edit base requires a successful file read.")
            if edit_base is None and workspace_edit_granted(run.get("snapshot", {})):
                raise ValueError("A scoped edit base requires its canonical target revision.")
            result["edit_base_ref"] = edit_base_ref
        if edit_base_error is not None:
            if (failed or data.get("name") != "helios_project_read_file" or edit_base_ref is not None
                    or not workspace_edit_granted(run.get("snapshot", {}))
                    or not isinstance(edit_base_error, str)
                    or not re.fullmatch(r"[a-z0-9_]{1,80}", edit_base_error)):
                raise ValueError("An edit eligibility error requires a successful scoped file read.")
            result["edit_base_error"] = edit_base_error
        status = "failed" if failed else "completed"
        if row[0] in {"completed", "failed"}:
            if row[0] != status or _json(data) != _json(result):
                raise ValueError("Conflicting tool result.")
            return
        if run["status"] != "tools" or row[0] not in {"pending", "in_progress"}:
            raise ValueError("The work run no longer accepts tool results.")
        if row[0] == "pending" and (
            (isinstance(data.get("approval"), dict) and "members" in data["approval"])
            or self.connection.execute(
                "SELECT 1 FROM tool_steps WHERE run_id=? AND segment_id=? AND status IN ('pending', 'in_progress') "
                "AND json_type(data, '$.approval.members')='array' AND json_extract(data, '$.approval.decision')='approve'",
                (run_id, segment_id),
            ).fetchone()
        ):
            raise ValueError("Pending tool results cannot bypass an approved change group.")
        with self.connection:
            changed = self.connection.execute(
                "UPDATE tool_steps SET status=?, data=? "
                "WHERE run_id=? AND segment_id=? AND response_id=? AND call_id=? AND status=? AND data=? "
                "AND EXISTS (SELECT 1 FROM work_runs WHERE id=tool_steps.run_id AND status='tools' "
                "AND json_extract(data, '$.execution_revision')=?)",
                (status, _json(result), run_id, segment_id, response_id, call_id,
                 *row, run["execution_revision"]),
            ).rowcount
            if not changed:
                saved = self.connection.execute(
                    "SELECT status, data FROM tool_steps WHERE run_id=? AND segment_id=? AND response_id=? AND call_id=?",
                    (run_id, segment_id, response_id, call_id),
                ).fetchone()
                if saved != (status, _json(result)):
                    raise ValueError("The tool result could no longer be recorded.")
                return
            if workspace_write is not None:
                attempt, checkpoint = workspace_write
                if (failed or not isinstance(checkpoint, WorkspaceCheckpoint) or attempt.status != "applied" or row[0] != "in_progress"
                        or (attempt.run_id, attempt.segment_id, attempt.response_id, attempt.call_id, attempt.execution_revision)
                        != (run_id, segment_id, response_id, call_id, run["execution_revision"])
                        or self.write_journal.get(attempt.id) != attempt or decode_storage_json(output) != attempt.model_result()):
                    raise ValueError("The verified write no longer matches the claimed action.")
                self._advance_workspace_write(run, attempt, checkpoint)

    def has_edit_base_reference(self, run_id: str, segment_id: str, reference: str) -> bool:
        """Accept a base reference only after it was issued by a saved read in this segment."""
        return self.connection.execute(
            "SELECT 1 FROM tool_steps WHERE run_id=? AND segment_id=? AND status='completed' "
            "AND json_extract(data, '$.name')='helios_project_read_file' "
            "AND json_extract(data, '$.edit_base_ref')=? LIMIT 1",
            (run_id, segment_id, reference),
        ).fetchone() is not None

    def edit_base_path(
        self, run_id: str, segment_id: str, reference: str, *, before_response_id: str, current: bool = True,
    ) -> str | None:
        """Resolve a prior read, requiring a post-write read when authorizing a new action."""
        rows = self.connection.execute(
            "SELECT json_extract(t.data, '$.edit_base_path'), m.position, t.position FROM tool_steps t "
            "JOIN model_steps m ON m.run_id=t.run_id AND m.segment_id=t.segment_id AND m.response_id=t.response_id "
            "JOIN model_steps request ON request.run_id=t.run_id AND request.segment_id=t.segment_id "
            "AND request.response_id=? WHERE t.run_id=? AND t.segment_id=? AND t.status='completed' "
            "AND m.status='completed' AND m.position < request.position "
            "AND json_extract(t.data, '$.name')='helios_project_read_file' "
            "AND json_extract(t.data, '$.edit_base_ref')=?",
            (before_response_id, run_id, segment_id, reference),
        ).fetchall()
        paths = {row[0] for row in rows}
        if len(paths) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
            return None
        path = rows[0][0]
        if current:
            # Project only the boundaries without loading prepared inputs or triggering lazy expiration.
            try:
                row = self.connection.execute(
                    "SELECT json_type(context), json_type(context, '$.workspace_write_boundaries'), "
                    "json_extract(context, '$.workspace_write_boundaries'), "
                    "json_type(context, '$.workspace_entry_boundaries'), "
                    "json_extract(context, '$.workspace_entry_boundaries') FROM ("
                    "SELECT CASE WHEN s.position=0 THEN r.data ELSE c.data END AS context "
                    "FROM work_execution_segments s LEFT JOIN work_resume_contexts r ON r.run_id=s.run_id "
                    "LEFT JOIN work_segment_contexts c ON c.run_id=s.run_id AND c.segment_id=s.id "
                    "WHERE s.run_id=? AND s.id=?)", (run_id, segment_id),
                ).fetchone()
                if row is None or row[0] != "object" or row[1] not in {None, "object"} or row[3] not in {None, "object"}:
                    return None
                boundaries, _ = workspace_write_boundaries({
                    "workspace_write_boundaries": decode_storage_json(row[2]) if row[1] == "object" else {},
                    "workspace_entry_boundaries": decode_storage_json(row[4]) if row[3] == "object" else {},
                })
                boundary = max((position for name, position in boundaries.items() if name.casefold() == path.casefold()), default=None)
                if boundary is not None and not any([model, tool] > boundary for _, model, tool in rows):
                    return None
            except (sqlite3.Error, TypeError, ValueError, RecursionError):
                return None
        return path

    def _advance_workspace_write(
        self, run: dict, attempt: ProjectWriteAttempt, checkpoint: WorkspaceCheckpoint,
    ) -> None:
        """Persist the new manifest and the retirement boundary in the tool result transaction."""
        saved = self._read_segment_context(run, attempt.segment_id)
        if not saved:
            raise WorkContextUnavailableError("Saved Workspace input for the applied change is unavailable.")
        try:
            boundaries, entry_boundaries = workspace_write_boundaries(saved)
        except ValueError as exc:
            raise WorkContextUnavailableError(str(exc)) from None
        tracks_overview = saved.get("workspace_overview_sha256") is not None
        root_entries_changed = attempt.kind != "edit" and any("/" not in path for path in attempt.affected_paths)
        if (not isinstance(checkpoint.manifest, str) or not re.fullmatch(r"[a-f0-9]{64}", checkpoint.manifest)
                or (saved.get("workspace_authority") is not None and checkpoint.authority != saved["workspace_authority"])
                or (checkpoint.overview_sha256 is not None) != (tracks_overview and root_entries_changed)
                or (checkpoint.overview_sha256 is not None and (not isinstance(checkpoint.overview_sha256, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", checkpoint.overview_sha256)))):
            raise WorkContextUnavailableError("The verified Workspace boundary for the applied change is unavailable.")
        model_position, tool_position, segment_position = self.connection.execute(
            "SELECT m.position, t.position, s.position FROM tool_steps t JOIN model_steps m "
            "ON m.run_id=t.run_id AND m.segment_id=t.segment_id AND m.response_id=t.response_id "
            "JOIN work_execution_segments s ON s.run_id=t.run_id AND s.id=t.segment_id "
            "WHERE t.run_id=? AND t.segment_id=? AND t.response_id=? AND t.call_id=?",
            (attempt.run_id, attempt.segment_id, attempt.response_id, attempt.call_id),
        ).fetchone()
        stamps = checkpoint.entry_stamps()
        if tuple(stamps) != attempt.affected_paths:
            raise WorkContextUnavailableError("The verified Workspace entries are unavailable.")
        entries_map = saved.setdefault("workspace_write_entries", {})
        for path in attempt.affected_paths:
            self._retire_case_variants(entries_map, path)
            self._retire_case_variants(boundaries, path)
            prior_entry = self._retire_case_variants(entry_boundaries, path)
            boundaries[path] = [model_position, tool_position]
            if attempt.kind != "edit":
                entry_boundaries[path] = [model_position, tool_position]
            elif prior_entry is not None:
                entry_boundaries[path] = prior_entry
        entries_map.update(stamps)
        saved["workspace_write_boundaries"] = boundaries
        if entry_boundaries:
            saved["workspace_entry_boundaries"] = entry_boundaries
        saved["workspace_fingerprint"] = checkpoint.manifest
        if checkpoint.overview_sha256 is not None:
            saved["workspace_write_overview_sha256"] = checkpoint.overview_sha256
        if segment_position == 0:
            self.connection.execute("UPDATE work_resume_contexts SET data=? WHERE run_id=?",
                                    (_json(saved), attempt.run_id))
        else:
            self.connection.execute("UPDATE work_segment_contexts SET data=? WHERE run_id=? AND segment_id=?",
                                    (_json(saved), attempt.run_id, attempt.segment_id))

    @staticmethod
    def _retire_case_variants(mapping: dict, path: str) -> object:
        """Remove earlier case-variant spellings for the same directory entry."""
        folded = path.casefold()
        prior = None
        for existing in [name for name in mapping if name != path and name.casefold() == folded]:
            value = mapping.pop(existing)
            if isinstance(value, list) and (prior is None or value > prior):
                prior = value
        return prior

    def verified_refresh_writes(self, run: dict, saved: dict) -> list[dict]:
        """Reconcile ordered effects with approvals, journal receipts and both retirement boundaries."""
        run_id = run["id"]
        applied = []
        writes, entries = {}, {}
        try:
            rows = self.connection.execute(
                "SELECT w.id, w.segment_id, w.response_id, w.call_id, m.position, t.position, "
                "t.status, json_extract(t.data, '$.output') FROM work_project_writes w "
                "LEFT JOIN tool_steps t ON t.run_id=w.run_id AND t.segment_id=w.segment_id "
                "AND t.response_id=w.response_id AND t.call_id=w.call_id "
                "LEFT JOIN model_steps m ON m.run_id=w.run_id AND m.segment_id=w.segment_id "
                "AND m.response_id=w.response_id WHERE w.run_id=? AND w.undo_of IS NULL "
                "ORDER BY m.position, t.position", (run_id,),
            )
            for identity, segment, response, call, model_pos, tool_pos, status, output in rows:
                attempt = self.write_attempt(run, segment, response, call)
                if (attempt is None or attempt.id != identity or model_pos is None
                        or decode_storage_json(output) != attempt.model_result()):
                    raise ValueError
                self.write_journal.require_entries_available(attempt.base, attempt.destination)
                if attempt.status == "applied":
                    if status != "completed":
                        raise ValueError
                    applied.append({"operation": attempt.kind, "path": attempt.base.path,
                                    **({"destination": attempt.destination.path} if attempt.destination else {})})
                    for path in attempt.affected_paths:
                        self._retire_case_variants(writes, path)
                        prior_entry = self._retire_case_variants(entries, path)
                        writes[path] = [model_pos, tool_pos]
                        if attempt.kind != "edit":
                            entries[path] = [model_pos, tool_pos]
                        elif prior_entry is not None:
                            entries[path] = prior_entry
                elif attempt.status in {"unchanged", "conflicted"}:
                    if status != "failed":
                        raise ValueError
                else:
                    raise ValueError
            count = self.connection.execute(
                "SELECT COUNT(*) FROM tool_steps WHERE run_id=? AND status='completed' "
                "AND json_extract(data, '$.approval.decision')='approve' "
                "AND json_type(data, '$.approval.change_review')='object'", (run_id,),
            ).fetchone()[0]
            if count != len(applied) or (writes, entries) != workspace_write_boundaries(saved):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError, sqlite3.Error):
            raise WorkContextUnavailableError("The previous Workspace changes could not be verified.") from None
        return applied

    def _check_refresh_writes(self, run: dict, context: dict) -> None:
        """Reject a claim if the confirmed effects changed after input preparation."""
        if self.verified_refresh_writes(run, context) != context.get("workspace_refresh_writes", []):
            raise WorkContextUnavailableError("The previous Workspace changes no longer match the prepared input.")

    def skipped_group_changes(self, run: dict, from_position: int) -> list[dict]:
        """Expose only the operation and paths of reviewed changes known to have been skipped."""
        rows = self.connection.execute(
            "SELECT t.segment_id, t.response_id, t.call_id, t.data FROM tool_steps t "
            "JOIN work_execution_segments s ON s.run_id=t.run_id AND s.id=t.segment_id "
            "WHERE t.run_id=? AND s.position>=? AND t.status='failed' AND json_type(t.data, '$.edit_review')='object' "
            "AND CASE WHEN json_valid(json_extract(t.data, '$.output')) THEN "
            "json_extract(json_extract(t.data, '$.output'), '$.error.code') IN (?, ?) END ORDER BY t.rowid",
            (run["id"], from_position, SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE),
        )
        skipped = []
        for segment, response, call, raw in rows:
            step = decode_storage_json(raw)
            review = self._saved_edit_review(run, segment, response, call, step)
            if (step.get("started") or review["decision"] != "approve"
                    or ("approval_group" not in review and
                        decode_storage_json(step["output"])["error"]["code"] != SKIPPED_AFTER_WORKSPACE_CHANGE)):
                raise WorkContextUnavailableError("The skipped change group could not be verified.")
            skipped.append({"operation": review.get("operation", "edit"), "path": review["path"],
                            **({"destination": review["destination"]} if "destination" in review else {})})
        return skipped

    def steps(self, run_id: str, *, segment_id: str | None = None) -> list[dict]:
        """Return complete model steps in request order, without a page truncation."""
        run = self.get(run_id)
        if segment_id is not None:
            self._segment_id(run, segment_id)
        return [{
            "call_id": call_id, "status": status, "position": position,
            "segment_id": identity,
            "outcome": json.loads(raw) if raw else None,
        } for call_id, status, raw, position, identity in self.connection.execute(
            "SELECT call_id, status, outcome, position, segment_id FROM model_steps "
            "WHERE run_id=? AND (? IS NULL OR segment_id=?) ORDER BY position",
            (run_id, segment_id, segment_id),
        )]

    def _portable_records(self, run_id: str, *, from_position: int = 0) -> tuple[list[dict], list[dict], list[int]]:
        """Exclude aborted attempts only after verifying the complete stored call sequence."""
        segments = {item["id"]: item for item in self.execution_segments(run_id)}
        all_steps = self.steps(run_id)
        selected, positions = [], []
        for position, step in enumerate(all_steps):
            segment = segments.get(step["segment_id"])
            if (step["position"] != position or segment is None
                    or segment.get("state", "committed") not in {"committed", "aborted"}):
                raise WorkContextUnavailableError("Saved model execution history is incomplete.")
            if segment.get("state", "committed") == "aborted" or segment["position"] < from_position:
                continue
            selected.append({**step, "position": len(selected)})
            positions.append(position)
        tools = []
        for identity, response_id, call_id, position, status, raw in self.connection.execute(
            "SELECT segment_id, response_id, call_id, position, status, data "
            "FROM tool_steps WHERE run_id=? ORDER BY rowid", (run_id,),
        ):
            segment = segments.get(identity)
            if segment is None:
                raise WorkContextUnavailableError("Saved tool execution history is incomplete.")
            if segment.get("state", "committed") == "aborted" or segment["position"] < from_position:
                continue
            tools.append({
                **json.loads(raw), "segment_id": identity,
                "response_id": response_id, "call_id": call_id,
                "position": position, "status": status,
            })
        return selected, tools, positions

    def _committed_history(self, run_id: str) -> list[dict]:
        """Validate the committed model and tool results before projecting them."""
        from_position = max((segment["position"] for segment in self.execution_segments(run_id)
                             if segment["kind"] == "refresh" and segment["state"] == "committed"), default=0)
        steps, tools, _ = self._portable_records(run_id, from_position=from_position)
        try:
            return build_work_history(steps=steps, tools=tools)["history"]
        except WorkHandoffError:
            raise WorkContextUnavailableError("Saved work history cannot be replayed completely.") from None

    def verification_observations(
        self, run_id: str, *, limit: int, from_position: int = 0, write_boundaries: dict | None = None,
        entry_boundaries: dict | None = None,
    ) -> list[dict]:
        """Read bounded Workspace evidence without counting actions skipped by approval."""
        if not limit:
            return []
        observations = []
        boundaries = [(path, position, False) for path, position in (write_boundaries or {}).items()]
        boundaries.extend((path, position, True) for path, position in (entry_boundaries or {}).items())
        reads = tuple(FUNCTION_PREFIX + name for name in TOOL_NAMES)
        # Exclude journaled changes while retaining unknown, unclaimed results for fail-closed verification.
        rows = self.connection.execute(
            "SELECT t.data, m.position, t.position FROM tool_steps t JOIN work_execution_segments s "
            "ON s.run_id=t.run_id AND s.id=t.segment_id LEFT JOIN model_steps m "
            "ON m.run_id=t.run_id AND m.segment_id=t.segment_id AND m.response_id=t.response_id "
            "WHERE t.run_id=? AND s.position>=? "
            "AND t.status IN ('completed', 'failed') "
            "AND COALESCE(json_extract(s.data, '$.state'), 'committed')='committed' "
            f"AND COALESCE(json_extract(t.data, '$.name'), '') NOT IN ({', '.join('?' for _ in PROJECT_CHANGE_FUNCTIONS)}) "
            f"AND (json_extract(t.data, '$.name') IN ({', '.join('?' for _ in reads)}) OR NOT EXISTS ("
            "SELECT 1 FROM work_project_writes w WHERE w.run_id=t.run_id AND w.segment_id=t.segment_id "
            "AND w.response_id=t.response_id AND w.call_id=t.call_id AND w.undo_of IS NULL)) "
            "AND COALESCE(CASE WHEN json_valid(json_extract(t.data, '$.output')) "
            "THEN json_extract(json_extract(t.data, '$.output'), '$.error.code') END, '') NOT IN (?, ?, ?, ?) "
            "ORDER BY t.rowid LIMIT ?",
            (run_id, from_position, *PROJECT_CHANGE_FUNCTIONS, *reads, APPROVAL_DENIED, SKIPPED_AFTER_DENIAL,
             SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE, -1 if boundaries else limit),
        )
        for raw, model_position, tool_position in rows:
            tool = json.loads(raw)
            if model_position is not None and any(
                (model_position, tool_position) < tuple(position)
                and observation_depends_on_write(tool.get("name"), tool.get("parsed_arguments"), path, entry_changed=entry_changed)
                for path, position, entry_changed in boundaries
            ):
                continue
            observations.append({"tool": tool.get("name"), "arguments": tool.get("parsed_arguments"),
                                 "output": tool.get("output")})
            if len(observations) == limit:
                break
        return observations

    def _portable_history(self, run_id: str) -> list[dict]:
        """Render all committed observations for replay across execution segments."""
        history = self._committed_history(run_id)
        try:
            return render_handoff_history({"version": 1, "history": history})
        except WorkHandoffError:
            raise WorkContextUnavailableError("Saved work history cannot be replayed completely.") from None

    def completed_observations(self, run_id: str, conversation_id: str) -> dict | None:
        """Project completed tool results as historical evidence for a new turn."""
        run = self.get(run_id, conversation_id)
        if run["status"] != "completed":
            raise WorkContextUnavailableError("Saved work context is incomplete.")
        row = self.connection.execute(
            "SELECT data FROM work_refresh_observations WHERE run_id=?", (run_id,),
        ).fetchone()
        try:
            observations = decode_storage_json(row[0]) if row else []
            if not isinstance(observations, list) or any(not isinstance(item, dict) for item in observations):
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError("Saved Workspace observations are incomplete.") from None
        observations.extend(_historical_observation(entry) for entry in self._committed_history(run_id)
                            if entry["kind"] == "tool_result")
        if not observations:
            return None
        return {
            "workspace": _workspace_name(run),
            "completed_at": run.get("finished_at"),
            "observations": observations,
        }

    def workspace_base_context(self, run_id: str, from_position: int) -> dict:
        """Load the original or refreshed input before any portable handoff history was appended."""
        if from_position:
            segment = next((item for item in self.execution_segments(run_id)
                            if item["position"] == from_position and item["kind"] == "refresh"
                            and item["state"] == "committed"), None)
            saved = self.segment_context(run_id, segment["id"]) if segment else None
            refresh_base_count = saved.get("workspace_refresh_base_count") if saved else None
            if (type(refresh_base_count) is not int or refresh_base_count < 1
                    or not isinstance(saved.get("input_messages"), list)
                    or len(saved["input_messages"]) != refresh_base_count + 1):
                raise WorkContextUnavailableError("The refreshed Workspace input is incomplete.")
        else:
            saved = self.resume_context(run_id)
        if (not saved or saved.get("version") != 1
                or not isinstance(saved.get("instructions"), str)
                or not isinstance(saved.get("input_messages"), list)
                or not saved["input_messages"]):
            raise WorkContextUnavailableError("Saved model handoff input is unavailable.")
        return saved

    def handoff_material(self, run_id: str, conversation_id: str) -> dict:
        """Project a paused boundary without claiming it or changing any saved tool request.

        The caller must separately revalidate branch, connection, and input permissions before
        using this private projection for a target-model request.
        """
        run = self.get(run_id, conversation_id)
        if (run["status"] != "paused" or not self._checkpoint_matches(run)
                or not self._checkpoint_valid(run_id, run["checkpoint"]["phase"])):
            raise WorkContextUnavailableError("A complete paused boundary is required for model handoff.")
        saved = self.segment_context(run_id, self._segment_id(run))
        from_position = saved.get("workspace_refresh_position", 0) if saved else 0
        saved = self.workspace_base_context(run_id, from_position)
        refresh_base_count = saved.get("workspace_refresh_base_count") if from_position else None
        steps, tools, positions = self._portable_records(run_id, from_position=from_position)
        try:
            material = build_handoff_material(
                instructions=saved["instructions"], input_messages=saved["input_messages"],
                steps=steps, tools=tools,
            )
        except WorkHandoffError:
            raise WorkContextUnavailableError("Saved work cannot be transferred without losing or misrepresenting content.") from None
        for origin in material["provenance"]["history"]:
            origin["position"] = positions[origin["position"]]
        if self.get(run_id, conversation_id) != run:
            raise WorkContextUnavailableError("The paused boundary changed while preparing model handoff.")
        material["source"] = {
            "run_id": run_id, "conversation_id": conversation_id,
            "base_version": run["base_version"],
            "segment_id": self._segment_id(run),
            "execution_revision": run["execution_revision"],
            "checkpoint_version": run["checkpoint"]["version"],
            "checkpoint_revision": run.get("checkpoint_revision", 0),
            "checkpoint_sha256": sha256(_json(run["checkpoint"]).encode("utf-8")).hexdigest(),
        }
        if refresh_base_count is not None:
            material["workspace_refresh_base_count"] = refresh_base_count
        return material

    def history(self, conversation_id: str, *, before: int | None = None,
                limit: int = 20, messages: list[Message] | None = None) -> dict:
        """Page run metadata without loading any provider output or tool results."""
        if (not 1 <= limit <= 50
                or (before is not None and not 1 <= before < 2 ** 63)):
            raise ValueError("Invalid work history page.")
        rows = self.connection.execute(
            "SELECT rowid, id FROM work_runs WHERE conversation_id=? "
            "AND (? IS NULL OR rowid < ?) ORDER BY rowid DESC LIMIT ?",
            (conversation_id, before, before, limit + 1),
        ).fetchall()
        return {
            "runs": [
                self._public_metadata(self.get(run_id, conversation_id), messages=messages)
                for _, run_id in rows[:limit]
            ],
            "next_before": rows[limit - 1][0] if len(rows) > limit else None,
        }

    def public_metadata(
        self, run: dict, *, messages: list[Message] | None = None,
    ) -> dict:
        """Project display metadata while omitting the host root and internal policies."""
        return self._public_metadata(self.get(run["id"]), messages=messages)

    def _public_metadata(self, run: dict, *, messages: list[Message] | None) -> dict:
        """Project one validated run without reloading its metadata."""
        snapshot = run.get("snapshot", {})
        segments = self._public_segments(run["id"])
        current = next((segment for segment in segments
                        if segment["id"] == run.get("execution_segment_id")), None)
        if current is None:
            raise WorkContextUnavailableError("The saved model execution segment is unavailable.")
        proposal = self.connection.execute(
            "SELECT revision FROM work_project_proposals WHERE run_id=? AND published_at IS NOT NULL",
            (run["id"],),
        ).fetchone()
        proposal_revision = proposal[0] if proposal else None
        if proposal_revision is None and messages is not None:
            try:
                recovered = self.publish_project_proposal(run, messages)
            except (ProjectProposalError, sqlite3.Error):
                recovered = None
            if recovered is not None:
                proposal_revision = recovered[0]
        approval = run.get("pending_approval")
        approval_revision = run.get("approval_revision")
        pending = {}
        if self.approval_matches(run):
            if "change_review" in approval:
                pending["pending_change_review"] = {
                    "approval_revision": approval["revision"],
                    "proposal_revision": approval["change_review"]["revision"],
                    "approval_expires_at": run.get("approval_expires_at"),
                    **({"member_count": len(approval["members"])} if "members" in approval else {}),
                }
            else:
                pending = {
                    "pending_approval": {key: approval.get(key) for key in ("revision", "response_id", "call_id")},
                    "approval_expires_at": run.get("approval_expires_at"),
                }
        return {
            **{key: run.get(key) for key in (
                "id", "conversation_id", "status", "kind", "started_at",
                "finished_at", "recovered_at", "reason", "user_index",
                "pause_requested", "paused_at", "pause_expires_at", "pause_reason",
                "active_time_incomplete",
                "execution_revision", "execution_segment_id",
                "last_handoff_failure",
            )},
            "checkpoint_revision": run.get("checkpoint_revision", 0),
            **pending,
            "active_elapsed_seconds": self._active_elapsed(run),
            "pause_available": (
                run["status"] in {"preparing", "model", "tools"}
                and snapshot.get("has_resume_context") is True
            ),
            "resume_available": (
                run["status"] == "paused" and snapshot.get("has_resume_context") is True
                and self._checkpoint_matches(run)
            ),
            "workspace_name": _workspace_name(run),
            "has_tool_activity": self._has_tool_activity(run["id"]),
            "has_approval_activity": type(approval_revision) is int and approval_revision > 0,
            "profile": current["profile"],
            "execution_segments": segments,
            **({"proposal_revision": proposal_revision} if proposal_revision is not None else {}),
            "goals": {"automatic_refresh_limit": DEFAULT_AUTOMATIC_REFRESH_LIMIT, **snapshot.get("goals", {})},
            "automatic_refresh_count": self._automatic_refresh_count(segments),
            "workspace_change_policy": snapshot.get("workspace_change_policy", DEFAULT_WORKSPACE_CHANGE_POLICY),
            "failure": WorkRunStore.failure_details(run.get("failure")),
            "message_link": WorkRunStore.message_link(run, messages or []),
        }

    def _public_segments(self, run_id: str) -> list[dict]:
        """Expose model ownership and transition timing without policies or private input."""
        calls = dict(self.connection.execute(
            "SELECT segment_id, COUNT(*) FROM model_steps WHERE run_id=? GROUP BY segment_id",
            (run_id,),
        ))
        return [{
            **{key: segment.get(key) for key in (
                "id", "position", "kind", "started_at", "committed_at",
                "finished_at", "reason", "source_segment_id",
            )},
            "state": segment.get("state", "committed"),
            **({"automatic": segment.get("automatic", False)} if segment.get("kind") == "refresh" else {}),
            "model_calls": calls.get(segment["id"], 0),
            "profile": {key: segment.get("profile", {}).get(key) for key in (
                "id", "name", "deployment",
            )},
        } for segment in self._read_execution_segments(run_id)]

    @staticmethod
    def failure_details(failure: dict | None) -> dict:
        """Allow only content-free diagnostics already intended for client feedback."""
        if not isinstance(failure, dict):
            return {}
        safe = {}
        for key in ("code", "category", "phase", "response_status"):
            value = failure.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", value):
                safe[key] = value
        issue = failure.get("evidence_issue")
        if safe.get("code") == "resume_evidence_changed" and issue in (
            "refresh_limit", "saved_input_unavailable", "workspace_changed_after_write",
        ):
            safe["evidence_issue"] = issue
        request_id = failure.get("request_id")
        if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,256}", request_id):
            safe["request_id"] = request_id
        status = failure.get("http_status")
        if type(status) is int and 100 <= status <= 599:
            safe["http_status"] = status
        retry = failure.get("retry_after_seconds")
        if type(retry) in (int, float) and math.isfinite(retry) and retry >= 0:
            safe["retry_after_seconds"] = retry
        return safe

    def record_failure(self, run_id: str, failure: dict) -> None:
        """Attach safe terminal feedback without changing finish time, steps, or accounting."""
        run = self.get(run_id)
        if run["status"] not in {"failed", "stopped"}:
            return
        run["failure"] = self.failure_details(failure)
        with self.connection:
            self.connection.execute(
                "UPDATE work_runs SET data=? WHERE id=?", (_json(run), run_id),
            )

    def save_project_proposal(
        self, run_id: str, proposal: PreparedProjectProposal, *,
        expected_segment_id: str, expected_execution_revision: int,
        expected_proposal_revision: int | None = None,
        for_action_review: bool = False,
    ) -> int:
        """Save either an adoptable proposal or a private review for a pending file change."""
        change_set = ProjectChangeSet((proposal,))
        encoded = change_set.encode()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id)
            return self._save_project_proposal(
                run, change_set, encoded, expected_segment_id=expected_segment_id,
                expected_execution_revision=expected_execution_revision,
                expected_proposal_revision=expected_proposal_revision, for_action_review=for_action_review,
            )

    def _save_project_proposal(
        self, run: dict, change_set: ProjectChangeSet, encoded: bytes, *,
        expected_segment_id: str, expected_execution_revision: int,
        expected_proposal_revision: int | None = None, for_action_review: bool = False,
        replace_action_review: bool = False,
        call: dict | None = None, group_calls: tuple[dict, ...] = (),
    ) -> int:
        """Write an exact proposal under the caller's transaction and revision checks."""
        run_id = run["id"]
        payload = encoded.decode("utf-8")
        digest = sha256(encoded).hexdigest()
        if ((group_calls and not for_action_review)
                or (not for_action_review and (len(change_set.operations) != 1
                    or not isinstance(change_set.operations[0], PreparedProjectProposal)))
                or run["status"] not in {"preparing", "tools"}
                or run.get("pending_handoff")
                or run["execution_segment_id"] != expected_segment_id
                or run["execution_revision"] != expected_execution_revision
                or not self._owns_project_change_set(run, change_set, call=call if for_action_review else None,
                                                     group_calls=group_calls)):
            raise ProjectProposalError("proposal_scope_changed")
        previous = self.connection.execute(
            "SELECT segment_id, revision, published_at, review_sha256, data FROM work_project_proposals WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if previous is not None and previous[2] is not None:
            raise ProjectProposalError("proposal_already_published")
        current_revision = previous[1] if previous is not None and previous[0] == expected_segment_id else None
        action_revision = run.get("action_review_revision")
        if action_revision is not None and self.connection.execute(
            "SELECT 1 FROM tool_steps WHERE run_id=? AND segment_id=? AND status IN ('pending', 'in_progress') "
            "AND json_extract(data, '$.approval.change_review.revision')=? "
            "AND json_type(data, '$.approval.members')='array' AND json_extract(data, '$.approval.decision')='approve'",
            (run_id, expected_segment_id, action_revision),
        ).fetchone():
            raise ProjectProposalError("proposal_revision_changed")
        if current_revision is not None and (current_revision == action_revision) == for_action_review:
            if (digest, payload) == (previous[3], previous[4]):
                return current_revision
            try:
                if self._proposal_change_set(run, previous[4], previous[3], call=call, group_calls=group_calls) == change_set:
                    return current_revision
            except ProjectProposalError:
                # A damaged draft may be replaced only with its current draft revision.
                pass
        if replace_action_review and current_revision == action_revision:
            expected_proposal_revision = current_revision
        if current_revision != expected_proposal_revision:
            raise ProjectProposalError("proposal_revision_changed")
        if action_revision is not None and self.connection.execute(
            "SELECT 1 FROM tool_steps WHERE run_id=? AND segment_id=? AND status='in_progress' "
            "AND json_extract(data, '$.approval.change_review.revision')=?",
            (run_id, expected_segment_id, action_revision),
        ).fetchone():
            raise ProjectProposalError("proposal_revision_changed")
        revision = previous[1] + 1 if previous else 1
        self.connection.execute(
            "INSERT INTO work_project_proposals VALUES (?, ?, ?, ?, NULL, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET segment_id=excluded.segment_id, "
            "revision=excluded.revision, created_at=excluded.created_at, "
            "review_sha256=excluded.review_sha256, data=excluded.data",
            (run_id, expected_segment_id, revision, _now(), digest, payload),
        )
        if for_action_review:
            run["action_review_revision"] = revision
            self._save_run(run)
        elif run.pop("action_review_revision", None) is not None:
            self._save_run(run)
        return revision

    def _project_action_review(self, run: dict, revision: int, *, call: dict) -> ProjectActionReview:
        """Read the private draft and bind its exact bytes to the action intent."""
        digest, payload, created_at = self._private_review_row(run, revision)
        proposal = self._proposal_change_set(run, payload, digest, call=call).operations[0]
        return self._reviewed_action(proposal, revision, digest, created_at)

    def _private_review_row(self, run: dict, revision: int) -> tuple[str, str, str]:
        """Load the current private draft without publishing or replacing its bytes."""
        if type(revision) is not int or revision < 1 or revision != run.get("action_review_revision"):
            raise ProjectProposalError("proposal_revision_changed")
        row = self.connection.execute(
            "SELECT review_sha256, data, created_at FROM work_project_proposals "
            "WHERE run_id=? AND segment_id=? AND revision=? AND published_at IS NULL",
            (run["id"], self._segment_id(run), revision),
        ).fetchone()
        if row is None:
            raise ProjectProposalError("proposal_revision_changed")
        return row

    @staticmethod
    def _reviewed_action(proposal: PreparedProjectOperation, revision: int, digest: str, created_at: str) -> ProjectActionReview:
        """Bind one operation to the revision and checksum of its complete private review."""
        intent = WorkActionIntent("workspace", proposal.base.path, "change", f"{revision}:{digest}")
        return ProjectActionReview(proposal, intent, {"revision": revision, "sha256": digest}, created_at)

    def _project_group_review(self, run: dict, revision: int, calls: tuple[dict, ...], *, current: bool = True) -> ProjectGroupReview:
        """Validate all operations in order, retaining historical bases for a partially executed group."""
        digest, payload, created_at = self._private_review_row(run, revision)
        changes = self._proposal_change_set(run, payload, digest, group_calls=calls, current=current)
        return ProjectGroupReview(calls, tuple(self._reviewed_action(proposal, revision, digest, created_at)
                                              for proposal in changes.operations))

    def request_project_edit_approval(
        self, run_id: str, response_id: str, call_id: str, proposal: PreparedProjectProposal, *,
        expected_segment_id: str, expected_execution_revision: int,
    ) -> dict:
        """Retain the single-edit approval entry point for existing callers."""
        if not isinstance(proposal, PreparedProjectProposal):
            raise ProjectProposalError("proposal_scope_changed")
        return self.request_project_change_approval(
            run_id, response_id, call_id, proposal, expected_segment_id=expected_segment_id,
            expected_execution_revision=expected_execution_revision,
        )

    def request_project_change_approval(
        self, run_id: str, response_id: str, call_id: str, proposal: PreparedProjectOperation, *,
        expected_segment_id: str, expected_execution_revision: int,
    ) -> dict:
        """Commit the exact next file-change review and approval boundary in one transaction."""
        change_set = ProjectChangeSet((proposal,))
        encoded = change_set.encode()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id)
            call = self._require_pending_approval_call(run, response_id, call_id, expected_execution_revision)
            if PROJECT_CHANGE_KINDS.get(call["name"]) != project_operation_kind(proposal):
                raise ProjectProposalError("proposal_scope_changed")
            revision = self._save_project_proposal(
                run, change_set, encoded, expected_segment_id=expected_segment_id,
                expected_execution_revision=expected_execution_revision,
                for_action_review=True, replace_action_review=True, call=call,
            )
            review = self._project_action_review(run, revision, call=call)
            self._record_approval_request(run, call, review.intent, review.identity)
        return self._finish_approval_request(run_id)

    def request_project_group_approval(
        self, run_id: str, response_id: str, call_ids: tuple[str, ...], change_set: ProjectChangeSet, *,
        expected_segment_id: str, expected_execution_revision: int,
    ) -> dict:
        """Freeze a disjoint change set and its contiguous model calls in one approval transaction."""
        encoded = change_set.encode()
        if (not 2 <= len(call_ids) == len(change_set.operations) <= MAX_EDITS
                or not all(isinstance(call_id, str) and call_id for call_id in call_ids)
                or len(set(call_ids)) != len(call_ids)):
            raise ProjectProposalError("proposal_scope_changed")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id)
            first = self._require_pending_approval_call(run, response_id, call_ids[0], expected_execution_revision)
            calls = tuple(self._pending_tools_for_run(run)[:len(call_ids)])
            if (tuple(call["call_id"] for call in calls) != call_ids
                    or any(call.get("started") or call["response_id"] != response_id for call in calls)
                    or not self._is_contiguous_group(run, response_id, call_ids)):
                raise ProjectProposalError("proposal_scope_changed")
            revision = self._save_project_proposal(
                run, change_set, encoded, expected_segment_id=expected_segment_id,
                expected_execution_revision=expected_execution_revision, for_action_review=True,
                replace_action_review=True, group_calls=calls,
            )
            group = self._project_group_review(run, revision, calls)
            members = group.approval_members()
            approval = self._record_approval_request(run, first, group.reviews[0].intent, group.identity, members=members)
            # Seal each member before waiting so Stop or expiry preserves the review without granting a write.
            for call, review, member in zip(calls, group.reviews, members):
                recorded = {**approval, **member, "decision": None, "decided_at": None}
                self._write_approval_step(run_id, expected_segment_id, call, "pending",
                                          self._review_step_fields(run_id, recorded, review))
        return self._finish_approval_request(run_id)

    def pending_project_group_review(
        self, run: dict, *, approval_revision: int, proposal_revision: int,
    ) -> ProjectGroupReview | None:
        """Return the complete group only for its exact outstanding approval."""
        approval = run.get("pending_approval")
        if run["status"] != "waiting_approval" or not isinstance(approval, dict) or "members" not in approval:
            return None
        if not self.approval_matches(run):
            raise ProjectProposalError("proposal_data_unavailable")
        if (approval_revision, proposal_revision) != (approval["revision"], approval["change_review"]["revision"]):
            raise ProjectProposalError("approval_conflict")
        calls = self._pending_group_calls(run, self.pending_tools(run["id"]))
        if self.get(run["id"], run["conversation_id"]) != run:
            raise ProjectProposalError("approval_conflict")
        group = self._project_group_review(run, proposal_revision, calls)
        if not self._pending_group_matches(run["id"], approval, group):
            raise ProjectProposalError("approval_action_changed")
        return group

    def pending_project_change_review(
        self, run: dict, *, approval_revision: int, proposal_revision: int,
    ) -> ProjectActionReview | None:
        """Return an exact private review only while its matching change approval is pending."""
        approval = run.get("pending_approval")
        if run["status"] != "waiting_approval" or not isinstance(approval, dict) or "change_review" not in approval:
            return None
        if not self.approval_matches(run):
            raise ProjectProposalError("proposal_data_unavailable")
        if "members" in approval:
            raise ProjectProposalError("approval_action_changed")
        review = approval["change_review"]
        if (approval_revision, proposal_revision) != (approval["revision"], review["revision"]):
            raise ProjectProposalError("approval_conflict")
        try:
            call = self._next_approval_call(run)
            if call is not None and not all(isinstance(call.get(key), str) for key in ("name", "arguments")):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ProjectProposalError("proposal_data_unavailable") from None
        if self.get(run["id"], run["conversation_id"]) != run:
            raise ProjectProposalError("approval_conflict")
        if call is None:
            raise ProjectProposalError("approval_action_changed")
        saved = self._project_action_review(run, proposal_revision, call=call)
        if saved.identity != review or saved.intent.fingerprint(call) != approval["fingerprint"]:
            raise ProjectProposalError("approval_action_changed")
        return saved

    def claimed_project_change(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, *,
        expected_conversation_version: int, expected_execution_revision: int,
    ) -> PreparedProjectOperation:
        """Load the exact review held by a claimed change call in the current execution."""
        run = self.get(run_id, conversation_id)
        proposal, _ = self._claimed_project_change(
            run, response_id, call_id, expected_conversation_version, expected_execution_revision,
        )
        return proposal

    def _claimed_project_change(
        self, run: dict, response_id: str, call_id: str,
        expected_conversation_version: int, expected_execution_revision: int,
    ) -> tuple[PreparedProjectOperation, dict]:
        """Validate the active tool claim and return its verified review evidence."""
        if (run["status"] != "tools" or run.get("pending_handoff")
                or type(expected_conversation_version) is not int
                or run["base_version"] != expected_conversation_version
                or type(expected_execution_revision) is not int
                or run["execution_revision"] != expected_execution_revision):
            raise ProjectProposalError("proposal_scope_changed")
        segment_id = self._segment_id(run)
        row = self.connection.execute(
            "SELECT data FROM tool_steps WHERE run_id=? AND segment_id=? AND response_id=? "
            "AND call_id=? AND status='in_progress'",
            (run["id"], segment_id, response_id, call_id),
        ).fetchone()
        try:
            call = decode_storage_json(row[0]) if row else {}
            approval = call["approval"]
            review = approval["change_review"]
            if (call["call_id"] != call_id or call["started"] is not True
                    or approval["decision"] != "approve" or approval["segment_id"] != segment_id
                    or approval["response_id"] != response_id or approval["call_id"] != call_id
                    or type(approval["revision"]) is not int or approval["revision"] != run["approval_revision"]
                    or type(approval["execution_revision"]) is not int
                    or approval["execution_revision"] + 1 != expected_execution_revision
                    or not self._change_review_matches(run, review)):
                raise ValueError
            fingerprint = approval["fingerprint"]
            arguments = call["arguments"]
            name = call["name"]
            if not all(isinstance(value, str) for value in (fingerprint, arguments, name)):
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ProjectProposalError("proposal_approval_required") from None
        if "members" in approval:
            member = self._group_member_review(run, {**call, "response_id": response_id}, pending=False)
            return member.proposal, member.identity
        saved = self._project_action_review(run, review["revision"], call={**call, "response_id": response_id})
        if saved.identity != review or saved.intent.fingerprint(call) != fingerprint:
            raise ProjectProposalError("proposal_revision_changed")
        return saved.proposal, review

    def _group_member_review(self, run: dict, call: dict, *, pending: bool) -> ProjectActionReview:
        """Verify the ordered group, prior applied receipts, and the next member's live authorization."""
        try:
            approval = call["approval"]
            members = self._approval_group_members(approval)
            segment_id, response_id = self._segment_id(run), call["response_id"]
            if (members is None or approval.get("decision") != "approve"
                    or approval.get("segment_id") != segment_id or approval.get("response_id") != response_id
                    or approval.get("call_id") != call["call_id"] or approval.get("revision") != run["approval_revision"]
                    or type(approval.get("revision")) is not int
                    or type(approval.get("execution_revision")) is not int
                    or approval["execution_revision"] + 1 != run["execution_revision"]
                    or not self._change_review_matches(run, approval.get("change_review"))):
                raise ValueError
            rows = self.connection.execute(
                "SELECT t.call_id, t.status, t.data, m.position, t.position FROM tool_steps t JOIN model_steps m "
                "ON m.run_id=t.run_id AND m.segment_id=t.segment_id AND m.response_id=t.response_id "
                "WHERE t.run_id=? AND t.segment_id=? AND t.response_id=? ORDER BY t.position",
                (run["id"], segment_id, response_id),
            ).fetchall()
            call_ids = [member["call_id"] for member in members]
            first = next(index for index, row in enumerate(rows) if row[0] == call_ids[0])
            rows = rows[first:first + len(members)]
            if [row[0] for row in rows] != call_ids:
                raise ValueError
            position = call_ids.index(call["call_id"])
            if pending and position == 0:
                raise ValueError
            calls = tuple({**decode_storage_json(row[2]), "response_id": response_id} for row in rows)
            for index, (row, candidate, identity) in enumerate(zip(rows, calls, members)):
                status = "completed" if index < position else "in_progress" if index == position and not pending else "pending"
                if (row[1] != status or _json(candidate.get("approval")) != _json({**approval, **identity})
                            or candidate.get("started") is not (status != "pending")):
                    raise ValueError
            group = self._project_group_review(run, approval["change_review"]["revision"], calls, current=False)
            if group.identity != approval["change_review"] or group.approval_members() != members:
                raise ValueError
            review = group.reviews[position]
            if not self._owns_project_operation(run, review.proposal, call=call):
                raise ValueError
            if position:
                saved = self.segment_context(run["id"], segment_id)
                boundaries, entries = workspace_write_boundaries(saved or {})
                for row, previous_call in zip(rows[:position], calls[:position]):
                    attempt = self.write_attempt(run, segment_id, response_id, row[0])
                    if (attempt is None or attempt.status != "applied" or decode_storage_json(previous_call["output"]) != attempt.model_result()
                            or any(boundaries.get(path) != [row[3], row[4]] for path in attempt.affected_paths)
                            or (attempt.kind != "edit" and any(entries.get(path) != [row[3], row[4]] for path in attempt.affected_paths))):
                        raise ValueError
            return review
        except (AttributeError, KeyError, StopIteration, TypeError, ValueError, RecursionError):
            raise ProjectProposalError("proposal_approval_required") from None

    def claim_project_group_member(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, *,
        expected_conversation_version: int, expected_execution_revision: int,
    ) -> PreparedProjectOperation:
        """Claim the next approved member only after its predecessors have verified applied outcomes."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            run, _ = self._read_run(run_id, conversation_id)
            if (run["status"] != "tools" or run.get("pending_handoff") or run.get("pause_requested")
                    or type(expected_conversation_version) is not int or run["base_version"] != expected_conversation_version
                    or type(expected_execution_revision) is not int or run["execution_revision"] != expected_execution_revision):
                raise ProjectProposalError("proposal_scope_changed")
            call = next(iter(self._pending_tools_for_run(run)), None)
            if call is None or (call["response_id"], call["call_id"]) != (response_id, call_id):
                raise ProjectProposalError("proposal_approval_required")
            review = self._group_member_review(run, call, pending=True)
            self._write_approval_step(run_id, self._segment_id(run), call, "in_progress", {"started": True})
        return review.proposal

    def begin_project_write(
        self, run_id: str, conversation_id: str, response_id: str, call_id: str, *,
        expected_conversation_version: int, expected_execution_revision: int,
        staged_sha256: str | None, staged_identity: tuple | None, artifact_id: str | None = None,
        security_sha256: str | None = None, expected_proposal: PreparedProjectOperation | None = None,
        checkpoint_entries: tuple[CheckpointEntry, ...] = (),
    ) -> tuple[ProjectWriteAttempt, bool]:
        """Commit the approved attempt before publication and report repeated calls without reauthorizing them."""
        if type(expected_execution_revision) is not int:
            raise ProjectProposalError("proposal_scope_changed")
        kind = project_operation_kind(expected_proposal) if expected_proposal is not None else "edit"
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            previous = self.write_journal.previous(run_id, conversation_id, response_id, call_id,
                                                   expected_execution_revision)
            if previous is not None:
                if (previous.kind != kind or (expected_proposal is not None and (
                    previous.base != expected_proposal.base
                    or previous.result_sha256 != getattr(expected_proposal, "result_sha256", None)
                    or previous.destination != getattr(expected_proposal, "destination", None)
                ))):
                    raise ProjectProposalError("proposal_scope_changed")
                return previous, False
            run, _ = self._read_run(run_id, conversation_id)
            proposal, review = self._claimed_project_change(
                run, response_id, call_id, expected_conversation_version, expected_execution_revision,
            )
            if project_operation_kind(proposal) != kind or (expected_proposal is not None and proposal != expected_proposal):
                raise ProjectProposalError("proposal_revision_changed")
            attempt = self.write_journal.record(
                run, response_id, call_id, proposal, review=review, checkpoint_entries=checkpoint_entries,
                staged_sha256=staged_sha256, staged_identity=staged_identity, artifact_id=artifact_id, security_sha256=security_sha256,
            )
        return attempt, True

    @staticmethod
    def _matches_target_workspace(run: dict, base: ProjectTargetRevision | ProjectVacantRevision) -> bool:
        """Require exact Workspace binding before resolving any proposed file target."""
        workspace = run.get("snapshot", {}).get("workspace", {})
        binding = (workspace.get("root"), workspace.get("session_id"), workspace.get("revision"))
        return binding == base.workspace[:3]

    def _owns_project_operation(self, run: dict, operation: PreparedProjectOperation, *, call: dict | None = None,
                                current: bool = True) -> bool:
        """Bind an operation to its saved grant, exact request, and any preceding read reference."""
        snapshot = run.get("snapshot", {})
        base = operation.base
        if not self._matches_target_workspace(run, base):
            return False
        if "proposal_target" in snapshot:
            return isinstance(operation, PreparedProjectProposal) and pinned_edit_target(snapshot) == base.path
        if (call is None or not isinstance(call.get("name"), str)
                or PROJECT_CHANGE_KINDS.get(call["name"]) != project_operation_kind(operation)
                or not recorded_workspace_edit_grant(snapshot, call["name"]) or not workspace_edit_granted(snapshot)):
            return False
        try:
            requested = parse_model_change(call)
            if isinstance(operation, PreparedProjectCreate):
                return isinstance(requested, ProjectCreateInput) and (requested.path, requested.content) == (base.path, operation.content)
            if isinstance(operation, PreparedProjectRename) and (
                not isinstance(requested, ProjectRenameInput) or requested.destination != operation.destination.path
                or not self._matches_target_workspace(run, operation.destination)
            ):
                return False
            segment_id = self._segment_id(run)
            reference = edit_base_reference(run["id"], segment_id, base.reference)
            return (requested.base_ref == reference
                    and self.edit_base_path(run["id"], segment_id, reference,
                                            before_response_id=call["response_id"], current=current) == base.path)
        except (KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def proposal_matches_branch(run: dict, messages: list[Message]) -> bool:
        """Require the exact original user message and its adopted adjacent reply."""
        source = run.get("snapshot", {}).get("source_message", {})
        link = WorkRunStore.message_link(run, messages)
        index = link["user_index"]
        if (not isinstance(source, dict) or index is None or index != source.get("user_index")
                or link["assistant_index"] != index + 1):
            return False
        user = messages[index]
        return (("turn_id" not in source or user.turn_id == source["turn_id"])
                and user.created_at.isoformat() == source.get("created_at")
                and sha256(user.content.encode("utf-8")).hexdigest() == source.get("content_sha256"))

    def _proposal_row(self, run: dict, revision: int | None = None) -> tuple | None:
        """Select a published review or a draft owned by the final execution segment."""
        if run["status"] != "completed" or pinned_edit_target(run.get("snapshot", {})) is None:
            return None
        return self.connection.execute(
            "SELECT revision, created_at, published_at, review_sha256, data FROM work_project_proposals "
            "WHERE run_id=? AND (published_at IS NOT NULL OR (segment_id=? AND revision IS NOT ?)) "
            "AND (? IS NULL OR revision=?)",
            (run["id"], run["execution_segment_id"], run.get("action_review_revision"), revision, revision),
        ).fetchone()

    def _owns_project_change_set(self, run: dict, changes: ProjectChangeSet, *, call: dict | None = None,
                                 group_calls: tuple[dict, ...] = (), current: bool = True) -> bool:
        """Verify a legacy single-file draft or every member of an exact scoped group."""
        if group_calls:
            return (call is None and 2 <= len(group_calls) == len(changes.operations) <= MAX_EDITS
                    and workspace_edit_granted(run.get("snapshot", {}))
                    and all(self._owns_project_operation(run, operation, call=member, current=current)
                            for operation, member in zip(changes.operations, group_calls)))
        return (len(changes.operations) == 1 and (call is not None or isinstance(changes.operations[0], PreparedProjectProposal))
                and self._owns_project_operation(run, changes.operations[0], call=call, current=current))

    def _proposal_change_set(self, run: dict, payload: str, digest: str, *, call: dict | None = None,
                             group_calls: tuple[dict, ...] = (), current: bool = True) -> ProjectChangeSet:
        """Read the exact review under its pinned or action-specific grant."""
        change_set = ProjectChangeSet.from_saved(payload, digest)
        if not self._owns_project_change_set(run, change_set, call=call, group_calls=group_calls, current=current):
            raise ProjectProposalError("proposal_data_unavailable")
        if group_calls and change_set.encode() != payload.encode("utf-8"):
            raise ProjectProposalError("proposal_data_unavailable")
        return change_set

    def _seal_project_proposal(self, run: dict, revision: int, digest: str) -> str | None:
        """Publish the validated revision only if its completed execution still owns it."""
        identity = (run["id"], run["execution_segment_id"], revision, digest)
        with self.connection:
            self.connection.execute(
                "UPDATE work_project_proposals SET published_at=? WHERE run_id=? "
                "AND segment_id=? AND revision=? AND review_sha256=? AND published_at IS NULL AND EXISTS ("
                "SELECT 1 FROM work_runs WHERE id=work_project_proposals.run_id AND status='completed' "
                "AND json_extract(data, '$.execution_segment_id')=work_project_proposals.segment_id)",
                (_now(), *identity),
            )
            row = self.connection.execute(
                "SELECT published_at FROM work_project_proposals WHERE run_id=? AND segment_id=? "
                "AND revision=? AND review_sha256=?", identity,
            ).fetchone()
        return row[0] if row else None

    def publish_project_proposal(self, run: dict, messages: list[Message]) -> tuple[int, str] | None:
        """Seal the current intact draft once the matching assistant reply exists."""
        row = self._proposal_row(run)
        if row is None or not self.proposal_matches_branch(run, messages):
            return None
        revision, _, published_at, digest, payload = row
        if published_at is None:
            self._proposal_change_set(run, payload, digest)
            published_at = self._seal_project_proposal(run, revision, digest)
        return (revision, published_at) if published_at else None

    def recover_project_proposals(self, conversation_id: str, messages: list[Message]) -> None:
        """Reconcile adopted proposals before the transcript loses their branch references."""
        rows = self.connection.execute(
            "SELECT w.id FROM work_runs w JOIN work_project_proposals p ON p.run_id=w.id "
            "WHERE w.conversation_id=? AND w.status='completed' AND p.published_at IS NULL",
            (conversation_id,),
        ).fetchall()
        for (run_id,) in rows:
            try:
                run = self.get(run_id, conversation_id)
                self.publish_project_proposal(run, messages)
            except (ProjectProposalError, WorkContextUnavailableError):
                continue

    def project_proposal(self, run: dict, messages: list[Message], *, revision: int | None) -> dict | None:
        """Read a sealed, intact proposal and reconcile publication after an interrupted reply save."""
        row = self._proposal_row(run, revision)
        if row is None:
            return None
        number, created_at, published_at, digest, payload = row
        if published_at is None and not self.proposal_matches_branch(run, messages):
            return None
        change_set = self._proposal_change_set(run, payload, digest)
        if published_at is None:
            published_at = self._seal_project_proposal(run, number, digest)
            if published_at is None:
                return None
        return {"revision": number, "created_at": created_at, "published_at": published_at,
                "review_sha256": digest, "change_set": change_set}

    @staticmethod
    def message_link(run: dict, messages: list[Message]) -> dict:
        """Resolve only exact current transcript references, leaving old branches unlinked."""
        empty = {"user_index": None, "assistant_index": None}
        answers = [
            index for index, message in enumerate(messages)
            if message.role == "assistant" and message.run_id == run["id"]
        ]
        if len(answers) > 1:
            return empty
        source = run.get("snapshot", {}).get("source_message")
        if answers and (not isinstance(source, dict) or "turn_id" not in source):
            # Older replies can be linked by their unique run ID alone.
            index = answers[0]
            return {
                "user_index": index - 1 if index > 0 and messages[index - 1].role == "user" else None,
                "assistant_index": index,
            }
        if not isinstance(source, dict):
            return empty
        index = source.get("user_index")
        if type(index) is not int or not 0 <= index < len(messages):
            return empty
        message = messages[index]
        if (message.role != "user"
                or source.get("turn_id") != message.turn_id
                or source.get("created_at") != message.created_at.isoformat()
                or source.get("content_sha256") != sha256(
                    message.content.encode("utf-8")
                ).hexdigest()):
            return empty
        if answers and answers[0] != index + 1:
            return empty
        return {"user_index": index, "assistant_index": answers[0] if answers else None}

    def activity(self, run_id: str, *, offset: int = 0, limit: int = 30) -> dict:
        """Page ordered model and tool facts without returning opaque model content."""
        run = self.get(run_id)
        if not 1 <= limit <= 50 or not 0 <= offset < 2 ** 63:
            raise ValueError("Invalid work activity page.")
        rows = self.connection.execute(
            "SELECT kind, call_id, status, response_id, segment_id FROM ("
            "SELECT 'model' AS kind, call_id, status, response_id, segment_id, "
            "position AS model_position, -1 AS tool_position "
            "FROM model_steps WHERE run_id=? UNION ALL "
            "SELECT 'tool', t.call_id, t.status, t.response_id, t.segment_id, "
            "m.position, t.position "
            "FROM tool_steps t JOIN model_steps m ON m.run_id=t.run_id "
            "AND m.segment_id=t.segment_id AND m.response_id=t.response_id WHERE t.run_id=?"
            ") ORDER BY model_position, tool_position LIMIT ? OFFSET ?",
            (run_id, run_id, limit + 1, offset),
        ).fetchall()
        names = {
            "helios_project_list_files", "helios_project_search_filename",
            "helios_project_search_text", "helios_project_read_file",
            *PROJECT_CHANGE_FUNCTIONS,
        }
        steps = []
        for kind, call_id, status, response_id, segment_id in rows[:limit]:
            name, available, edit_review, approval_outcome, write_result, group = None, False, False, None, None, None
            undo_result = None
            if kind == "tool":
                name, available, edit_review, code, approval, group_approval, started = self.connection.execute(
                    "SELECT json_extract(data, '$.name'), "
                    "json_type(data, '$.output')='text', "
                    "json_type(data, '$.edit_review')='object', "
                    "CASE WHEN status='failed' AND json_valid(json_extract(data, '$.output')) "
                    "THEN json_extract(json_extract(data, '$.output'), '$.error.code') END, "
                    "CASE WHEN json_extract(data, '$.approval.decision')='approve' "
                    "AND json_type(data, '$.approval.change_review') IS NOT NULL "
                    "THEN json_object('approval', json_extract(data, '$.approval'), "
                    "'arguments', json_extract(data, '$.arguments')) END, "
                    "CASE WHEN json_type(data, '$.approval.members')='array' THEN json_extract(data, '$.approval') END, "
                    "json_type(data, '$.started')='true' "
                    "FROM tool_steps "
                    "WHERE run_id=? AND segment_id=? AND response_id=? AND call_id=?",
                    (run_id, segment_id, response_id, call_id),
                ).fetchone()
                if code in {APPROVAL_DENIED, SKIPPED_AFTER_DENIAL, SKIPPED_AFTER_GROUP_PAUSE, SKIPPED_AFTER_WORKSPACE_CHANGE}:
                    approval_outcome = code
                if group_approval is not None:
                    try:
                        record = decode_storage_json(group_approval)
                        if isinstance(record, dict) and (record.get("segment_id"), record.get("response_id"), record.get("call_id")) == (segment_id, response_id, call_id):
                            group = self._approval_group_position(record)
                            if group is not None:
                                group["started"] = bool(started)
                    except (ValueError, TypeError, RecursionError):
                        pass
                if approval is not None:
                    try:
                        attempt = self._activity_write_attempt(
                            self.write_journal, run, segment_id, response_id, call_id, name, approval,
                        )
                        write_result = attempt.public_result() if attempt is not None else None
                    except ProjectProposalError:
                        write_result = {"status": "unavailable"}
                    else:
                        if attempt is not None:
                            try:
                                inverse = self.write_journal.find_undo(attempt.id)
                                if inverse is not None:
                                    undo_result = self.write_journal.public_undo_result(inverse)
                            except ProjectProposalError:
                                undo_result = {"status": "unavailable"}
            steps.append({
                "kind": kind, "call_id": call_id, "status": status,
                "response_id": response_id, "segment_id": segment_id,
                "name": name if name in names else None,
                "result_available": bool(available),
                **({"edit_review_available": True} if name in PROJECT_CHANGE_FUNCTIONS and edit_review else {}),
                **({"approval_outcome": approval_outcome} if approval_outcome else {}),
                **({"write_result": write_result} if write_result is not None else {}),
                **({"undo_result": undo_result} if undo_result is not None else {}),
                **({"approval_group": group} if group is not None else {}),
            })
            if kind == "model":
                parts = self._call_reasoning_summary(run_id, call_id, status)
                if parts:
                    steps[-1]["reasoning_summary"] = parts
                text = self._call_intermediate_text(run_id, call_id)
                if text:
                    steps[-1]["intermediate_text"] = text
        return {
            "steps": steps,
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    def write_attempt(self, run: dict, segment_id: str, response_id: str, call_id: str) -> ProjectWriteAttempt | None:
        """Resolve a recovery request through its exact historical approval step."""
        return self.read_write_attempt(self.write_journal, run, segment_id, response_id, call_id)

    @classmethod
    def read_write_attempt(
        cls, journal: ProjectWriteJournal, run: dict, segment_id: str, response_id: str, call_id: str,
    ) -> ProjectWriteAttempt | None:
        """Verify a historical approval without starting recovery or opening a writable store."""
        row = journal.connection.execute(
            "SELECT json_extract(data, '$.name'), "
            "json_object('approval', json_extract(data, '$.approval'), 'arguments', json_extract(data, '$.arguments')) "
            "FROM tool_steps WHERE run_id=? AND segment_id=? AND response_id=? AND call_id=? "
            "AND CASE WHEN json_valid(data) THEN json_extract(data, '$.approval.decision')='approve' "
            "AND json_type(data, '$.approval.change_review') IS NOT NULL ELSE 0 END",
            (run["id"], segment_id, response_id, call_id),
        ).fetchone()
        if row is None:
            return None
        return cls._activity_write_attempt(journal, run, segment_id, response_id, call_id, *row)

    @classmethod
    def _activity_write_attempt(
        cls, journal: ProjectWriteJournal, run: dict, segment_id: str, response_id: str,
        call_id: str, name: str, raw_claim: str,
    ) -> ProjectWriteAttempt | None:
        """Bind a verified journal receipt to the exact historical approval."""
        try:
            claim = decode_storage_json(raw_claim)
            approval = claim["approval"]
            execution_revision = approval["execution_revision"]
            if (type(execution_revision) is not int or not 0 <= execution_revision < 2 ** 63 - 1
                    or (approval["segment_id"], approval["response_id"], approval["call_id"])
                    != (segment_id, response_id, call_id)):
                raise ValueError("Invalid historical write approval.")
            attempt = journal.previous(
                run["id"], run["conversation_id"], response_id, call_id, execution_revision + 1,
            )
            if attempt is None:
                return None
            review = approval["change_review"]
            intent = WorkActionIntent("workspace", attempt.base.path, "change",
                                      f"{attempt.review_revision}:{attempt.review_sha256}")
            snapshot = run.get("snapshot", {})
            expected_kind = PROJECT_CHANGE_KINDS.get(name) if isinstance(name, str) else None
            legacy_edit = attempt.kind == "edit" and pinned_edit_target(snapshot) == attempt.base.path and expected_kind is None
            if (attempt.segment_id != segment_id or type(approval["revision"]) is not int
                    or approval["revision"] != attempt.approval_revision
                    or type(review["revision"]) is not int
                    or review != {"revision": attempt.review_revision, "sha256": attempt.review_sha256}
                    or not isinstance(name, str) or not isinstance(claim["arguments"], str)
                    or (expected_kind != attempt.kind and not legacy_edit)
                    or ("members" in approval and cls._approval_group_members(approval) is None)
                    or ((attempt.kind != "edit" or "members" in approval) and not recorded_workspace_edit_grant(snapshot, name))
                    or approval["fingerprint"] != intent.fingerprint({"name": name, "arguments": claim["arguments"]})):
                raise ValueError("The write receipt does not match the historical approval.")
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ProjectProposalError("project_write_recovery_unavailable") from None
        return attempt

    def _call_intermediate_text(self, run_id: str, call_id: str) -> str:
        """Project public progress messages without loading opaque output or final answers."""
        rows = self.connection.execute(
            "SELECT CASE json_extract(part.value, '$.type') "
            "WHEN 'output_text' THEN json_extract(part.value, '$.text') "
            "WHEN 'refusal' THEN json_extract(part.value, '$.refusal') END "
            "FROM model_steps m, json_each(m.outcome, '$.output') item, "
            "json_each(item.value, '$.content') part "
            "WHERE m.run_id=? AND m.call_id=? "
            "AND json_extract(item.value, '$.type')='message' "
            "AND (json_extract(m.outcome, '$.status')!='completed' "
            "OR json_array_length(m.outcome, '$.protocol_errors')>0 "
            "OR EXISTS (SELECT 1 FROM json_each(m.outcome, '$.output') tool "
            "WHERE json_extract(tool.value, '$.type')='function_call')) "
            "ORDER BY CAST(item.key AS INTEGER), CAST(part.key AS INTEGER)",
            (run_id, call_id),
        ).fetchall()
        return "\n".join(text for (text,) in rows if isinstance(text, str) and text.strip())

    def evidence(self, run_id: str, response_id: str, call_id: str, *,
                 segment_id: str | None = None) -> dict:
        """Return one saved tool result, never resolve a model-supplied filesystem path."""
        run = self.get(run_id)
        if segment_id is not None:
            self._segment_id(run, segment_id)
        rows = self.connection.execute(
            "SELECT segment_id, data FROM tool_steps WHERE run_id=? AND response_id=? AND call_id=? "
            "AND (? IS NULL OR segment_id=?)",
            (run_id, response_id, call_id, segment_id, segment_id),
        ).fetchall()
        if len(rows) > 1:
            raise WorkContextUnavailableError("Select the model execution segment for this saved result.")
        row = rows[0] if rows else None
        if row is None:
            raise WorkContextUnavailableError("This saved tool result is unavailable.")
        try:
            data = decode_storage_json(row[1])
            if not isinstance(data, dict):
                raise ValueError
        except (TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError("This saved tool result could not be verified.") from None
        review = self._saved_edit_review(run, row[0], response_id, call_id, data) if "edit_review" in data else None
        if data.get("output") is None and review is None:
            raise WorkContextUnavailableError("This saved tool result is unavailable.")
        return {"output": data.get("output"), "references": data.get("references", []),
                **({"edit_review": review} if review is not None else {})}

    @staticmethod
    def _edit_review_checksum(run_id: str, approval: dict, content: dict) -> str:
        """Seal the exact review against the run, approval, and call identities."""
        return sha256(_json([run_id, approval, content]).encode("utf-8")).hexdigest()

    def _saved_edit_review(self, run: dict, segment_id: str, response_id: str, call_id: str, data: dict) -> dict:
        """Return the locally sealed file-change review independently of current file contents."""
        try:
            approval, saved = data["approval"], data["edit_review"]
            content = saved["content"]
            review = approval["change_review"]
            name = data["name"]
            kind = PROJECT_CHANGE_KINDS[name]
            group = self._approval_group_position(approval) if "members" in approval else None
            fields = {"path", "created_at", "hunks", "added_lines", "removed_lines"}
            if kind != "edit":
                fields |= {"operation", "byte_count"}
                fields.add("destination" if kind == "rename" else "has_bom")
            if (data["call_id"] != call_id
                    or (approval["segment_id"], approval["response_id"], approval["call_id"]) != (segment_id, response_id, call_id)
                    or ("members" in approval and group is None)
                    or (approval["decision"] not in {"approve", "deny", "reassess"}
                        and not (group is not None and approval["decision"] is None))
                    or set(content) != fields
                    or len(_json(content).encode("utf-8")) > MAX_PROPOSAL_RECORD_BYTES
                    or WorkRunStore._edit_review_checksum(run["id"], approval, content) != saved["sha256"]):
                raise ValueError
            if kind != "edit" and (
                content["operation"] != kind or type(content["byte_count"]) is not int
                or not 0 <= content["byte_count"] <= (MAX_TARGET_BYTES if kind == "rename" else MAX_EDIT_BYTES)
                or (kind != "rename" and type(content["has_bom"]) is not bool)
            ):
                raise ValueError
            snapshot = run["snapshot"]
            if not isinstance(snapshot, dict):
                raise ValueError
            if "proposal_target" in snapshot:
                if kind != "edit" or group is not None:
                    raise ValueError
                target = pinned_edit_target(snapshot)
            elif recorded_workspace_edit_grant(snapshot, name):
                if kind == "create":
                    arguments = recorded_change_arguments(data)
                    target = arguments["path"]
                    text = arguments["content"]
                    if not isinstance(text, str) or len(text.encode("utf-8")) != content["byte_count"] or text.startswith("\ufeff") != content["has_bom"]:
                        raise ValueError
                else:
                    reference = recorded_edit_base_ref(data)
                    target = self.edit_base_path(run["id"], segment_id, reference, before_response_id=response_id, current=False)
                    if kind == "rename" and (not isinstance(content["destination"], str) or not content["destination"]
                            or recorded_change_arguments(data).get("destination") != content["destination"]):
                        raise ValueError
            else:
                raise ValueError
            if not isinstance(target, str) or content["path"] != target:
                raise ValueError
            intent = WorkActionIntent("workspace", content["path"], "change", f'{review["revision"]}:{review["sha256"]}')
            if intent.fingerprint(data) != approval["fingerprint"]:
                raise ValueError
        except (KeyError, TypeError, ValueError, RecursionError):
            raise WorkContextUnavailableError("This saved edit review could not be verified.") from None
        return {**content, "run_id": run["id"], "revision": review["revision"], "approval_revision": approval["revision"],
                "decision": approval["decision"], "status": "recorded", "workspace_name": _workspace_name(run),
                **({"approval_group": group} if group is not None else {})}

    def model_call_count(self, run_id: str, *, segment_id: str | None = None) -> int:
        """Count submitted model steps without loading their stored response bodies."""
        run = self.get(run_id)
        if segment_id is not None:
            self._segment_id(run, segment_id)
        return self.connection.execute(
            "SELECT COUNT(*) FROM model_steps WHERE run_id=? "
            "AND (? IS NULL OR segment_id=?)", (run_id, segment_id, segment_id),
        ).fetchone()[0]

    def has_tool_activity(self, run_id: str) -> bool:
        """Detect claimed calls and legacy results without counting unstarted plans."""
        self.get(run_id)
        return self._has_tool_activity(run_id)

    def _has_tool_activity(self, run_id: str) -> bool:
        """Check for claimed calls on an already validated run."""
        return bool(self.connection.execute(
            "SELECT EXISTS(SELECT 1 FROM tool_steps WHERE run_id=? AND ("
            "json_extract(data, '$.started')=1 OR status='in_progress' OR "
            "json_type(data, '$.output')='text'))", (run_id,),
        ).fetchone()[0])

    def usage(self, run_id: str, call_store: CallUsageStore) -> dict:
        """Aggregate the ledger against every durable model-call reference."""
        self.get(run_id)
        call_ids = [call_id for (call_id,) in self.connection.execute(
            "SELECT call_id FROM model_steps WHERE run_id=? ORDER BY position",
            (run_id,),
        )]
        return call_store.run_totals(
            run_id, expected_call_ids=call_ids,
        )

    def response_metadata(
        self, run_id: str, conversation_id: str, call_store: CallUsageStore,
    ) -> dict:
        """Project whole-response display facts without persisting aggregate usage twice."""
        run = self.get(run_id, conversation_id)
        usage = self.usage(run_id, call_store)
        totals = usage["totals"]
        profile = self.current_segment(run_id).get("profile", {})
        recorded = totals["calls"]
        metadata = {
            "usage_scope": "work_run", "response_calls": usage["expected_calls"],
            "has_tool_activity": self.has_tool_activity(run_id),
            "recorded_response_calls": recorded,
            "usage_status": totals["usage_status"] if recorded else "unavailable",
            "cost_status": totals["cost_status"] if recorded else "unavailable",
            "coverage_incomplete": totals["coverage_incomplete"],
            "partial_token_fields": [],
            "execution_segments": self._public_segments(run_id),
            "estimated_cost": (
                totals["known_estimated_cost"]
                if recorded and totals["cost_status"] != "unavailable" else None
            ),
            **{key: profile.get(source) for key, source in (
                ("profile_id", "id"), ("profile_name", "name"),
                ("deployment", "deployment"),
            ) if profile.get(source) is not None},
        }
        for field in (
            "input_tokens", "output_tokens", "total_tokens",
            "uncached_input_tokens", "cache_read_tokens", "cache_write_tokens",
            "reasoning_tokens",
        ):
            metadata[field] = (
                totals[field] if recorded > totals[f"unknown_{field}_calls"]
                else None
            )
            if metadata[field] is not None and (
                totals[f"unknown_{field}_calls"] or usage["missing_call_ids"]
            ):
                metadata["partial_token_fields"].append(field)
        metadata["response_time_ms"] = None
        if "active_elapsed_seconds" in run and run.get("finished_at"):
            metadata["response_time_ms"] = self.active_elapsed(run_id) * 1000
            metadata["active_time"] = True
        elif run.get("started_at") and run.get("finished_at"):
            try:
                start = datetime.fromisoformat(run["started_at"])
                finish = datetime.fromisoformat(run["finished_at"])
                if start.tzinfo is not None and finish.tzinfo is not None:
                    elapsed = (finish - start).total_seconds() * 1000
                    if elapsed >= 0:
                        metadata["response_time_ms"] = elapsed
            except (TypeError, ValueError):
                pass
        return metadata

    def context(self, run_id: str, conversation_id: str, *,
                completed: bool = True, segment_id: str | None = None) -> list[dict]:
        """Replay stored outputs and results without reading the current project files."""
        run = self.get(run_id, conversation_id)
        allowed = {"completed"} if completed else {"tools", "ready", "completed"}
        if run["status"] not in allowed:
            raise WorkContextUnavailableError("Saved work context is incomplete.")
        if segment_id is None:
            committed = [segment for segment in self.execution_segments(run_id)
                         if segment.get("state", "committed") == "committed"]
            if len(committed) != 1:
                if run["status"] in {"ready", "completed"}:
                    return self._portable_history(run_id)
                raise WorkContextUnavailableError("Multi-model work requires an explicit segment for raw replay.")
            segment_id = committed[0]["id"]
        segment_id = self._segment_id(run, segment_id)
        return self._segment_context_items(run_id, segment_id)

    def paused_context(self, run_id: str, conversation_id: str) -> list[dict]:
        """Read the saved portion of a continuation before pending tools produce results."""
        run = self.get(run_id, conversation_id)
        if (run["status"] != "paused" or run.get("pause_reason") in REFRESH_PAUSE_REASONS
                or not self._checkpoint_matches(run)
                or not self._checkpoint_valid(run_id, run["checkpoint"]["phase"])):
            raise WorkContextUnavailableError("The paused checkpoint is unavailable.")
        return self._segment_context_items(run_id, self._segment_id(run), allow_pending=True)

    def _segment_context_items(
        self, run_id: str, segment_id: str, *, allow_pending: bool = False,
    ) -> list[dict]:
        """Rebuild responses and confirmed results within a single model segment."""
        items = []
        for step in self.steps(run_id, segment_id=segment_id):
            outcome = step["outcome"]
            if step["status"] != "completed" or not outcome:
                raise WorkContextUnavailableError("A saved model response is missing.")
            items.extend(
                {**item, "summary": []} if item.get("type") == "reasoning" else item
                for item in outcome["output"]
            )
            for call in outcome["function_calls"]:
                row = self.connection.execute(
                    "SELECT status, data FROM tool_steps WHERE run_id=? "
                    "AND segment_id=? AND response_id=? AND call_id=?",
                    (run_id, segment_id, outcome["response_id"], call["call_id"]),
                ).fetchone()
                if row is not None and allow_pending and row[0] == "pending":
                    continue
                result = json.loads(row[1]) if row and row[0] in {"completed", "failed"} else {}
                output = result.get("output")
                if output is None:
                    raise WorkContextUnavailableError("A saved tool result is missing.")
                if "edit_base_ref" in result or "edit_base_error" in result:
                    output = _json(edit_read_replay(output, result.get("edit_base_ref"), result.get("edit_base_error")))
                items.append({
                    "type": "function_call_output", "call_id": call["call_id"],
                    "output": output,
                })
        return items

    def reasoning_summary(self, run_id: str) -> list[dict]:
        """Collect public summaries for display without changing provider replay output."""
        self.get(run_id)
        return [part for call_id, status in self.connection.execute(
            "SELECT call_id, status FROM model_steps WHERE run_id=? ORDER BY position",
            (run_id,),
        ) for part in self._call_reasoning_summary(run_id, call_id, status)]

    def _call_reasoning_summary(self, run_id: str, call_id: str, status: str) -> list[dict]:
        """Project public summary fields in SQL without loading private reasoning or tool payloads."""
        result = []
        rows = self.connection.execute(
            "SELECT j.key, json_extract(j.value, '$.id'), json_extract(j.value, '$.summary') "
            "FROM model_steps m, json_each(m.outcome, '$.output') j "
            "WHERE m.run_id=? AND m.call_id=? AND json_extract(j.value, '$.type')='reasoning' "
            "AND json_type(j.value, '$.summary')='array' "
            "ORDER BY CAST(j.key AS INTEGER)", (run_id, call_id),
        )
        for index, item_id, raw in rows:
            output = [{"type": "reasoning", "id": item_id,
                       "summary": json.loads(raw) if raw else []}]
            result.extend({**part, "output_index": index} for part in extract_reasoning_summary(
                output, call_id, status="completed" if status == "completed" else "incomplete",
            ))
        return result

    def answer(self, run_id: str) -> str:
        """Read only the last response's visible text for atomic transcript adoption."""
        return self.read_answer(self.get(run_id))

    def read_answer(self, run: dict) -> str:
        """Read the final answer from a run snapshot without expiring work."""
        row = self.connection.execute(
            "SELECT outcome FROM model_steps WHERE run_id=? AND segment_id=? AND status='completed' "
            "ORDER BY position DESC LIMIT 1", (run["id"], self._segment_id(run)),
        ).fetchone()
        outcome = json.loads(row[0]) if row and row[0] else None
        if not outcome or outcome["function_calls"] or outcome["protocol_errors"]:
            raise ValueError("No final answer is available.")
        return "".join(
            part.get("text", "") if part["type"] == "output_text"
            else part.get("refusal", "")
            for item in outcome["output"] if item.get("type") == "message"
            for part in item.get("content", [])
            if part["type"] in {"output_text", "refusal"}
        )

    def finish(
        self, run_id: str, status: str, *, reason: str | None = None, expected_run: dict | None = None,
    ) -> None:
        """Finalize a run once, leaving recorded calls and original results intact."""
        if status not in TERMINAL_STATES:
            raise ValueError("Invalid terminal work run state.")
        run = self.get(run_id)
        if expected_run is not None and run != expected_run:
            raise ValueError("The work run changed before it could be stopped.")
        identities = self._run_attachment_ids(run)
        if run["status"] in TERMINAL_STATES:
            if run["status"] != status:
                raise ValueError("The work run is already terminal.")
            return
        if status == "completed":
            if run["status"] != "ready" or not self.answer(run_id).strip():
                raise ValueError("The work run has no complete final answer.")
            self.context(run_id, run["conversation_id"], completed=False)
        with self.connection:
            if expected_run is not None:
                self.connection.execute("BEGIN IMMEDIATE")
                current, _ = self._read_run(run_id)
                if current != expected_run:
                    raise ValueError("The work run changed before it could be stopped.")
            self._stop(run_id, status, reason)
        self._index_attachments(self.get(run_id))
        self._notify_attachments(identities)
        if run["status"] in DORMANT_STATES or self.get(run_id)["status"] in DORMANT_STATES:
            self._notify_pause_changed()

    def _stop(
        self, run_id: str, status: str, reason: str | None, *, failure: dict | None = None,
    ) -> None:
        """Close pending steps in the surrounding run-state transaction."""
        run, _ = self._read_run(run_id)
        if (status != "completed" and run.get("pending_handoff")
                and reason not in {
                    "user_stopped", "authority_changed", "resume_context_changed",
                    "conversation_deleted", "pause_expired",
                } and self._restore_handoff(
                    run, reason=reason or "handoff_failed", status=status,
                )):
            return
        if run.get("pending_handoff"):
            segment = self._read_current_segment(run)
            segment.update(state="aborted", finished_at=_now(), reason=reason)
            self._save_segment(run_id, segment)
        details = {"failure": self.failure_details(failure)} if failure is not None else {}
        self._state(run_id, status, reason=reason, **details)
        self.connection.execute(
            "UPDATE model_steps SET status=? WHERE run_id=? AND status='in_progress'",
            (status, run_id),
        )
        self.connection.execute(
            "UPDATE tool_steps SET status=? WHERE run_id=? "
            "AND status IN ('pending', 'in_progress')",
            (status, run_id),
        )

    def delete(self, run_id: str) -> None:
        """Delete dormant or terminal content while retaining separate usage rows."""
        run = self.get(run_id)
        if run["status"] not in TERMINAL_STATES | DORMANT_STATES:
            raise ValueError("Active work runs cannot be deleted.")
        identities = self._run_attachment_ids(run)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.write_journal.forget_resolved(run_id)
            self.connection.execute("DELETE FROM work_runs WHERE id=?", (run_id,))
        with self._attachment_lock:
            self._attachment_owners.pop(run_id, None)
            self._unverified_attachment_owners.discard(run_id)
        self._active_segments.pop(run_id, None)
        self._notify_attachments(identities)
        if run["status"] in DORMANT_STATES:
            self._notify_pause_changed()

    def cancel_deleted_work(self, conversation_id: str) -> None:
        """Release dormant work before evaluating file checkpoint ownership."""
        for row in self._protected_rows(conversation_id):
            try:
                run = self._decode_saved_run(row)
                if run["status"] in DORMANT_STATES:
                    run = self.get(run["id"], conversation_id)
                    if run["status"] in DORMANT_STATES:
                        try:
                            self.finish(run["id"], "cancelled", reason="conversation_deleted")
                        except ValueError:
                            if self.get(run["id"], conversation_id)["status"] not in TERMINAL_STATES:
                                raise
            except WorkContextUnavailableError:
                logger.warning("Skipped damaged unfinished work while forgetting conversation (run_id=%s)", row[0])

    def forget_conversation(self, conversation_id: str) -> None:
        """Discard dormant checkpoints for a deleted conversation while retaining its history."""
        self.cancel_deleted_work(conversation_id)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.write_journal.forget_resolved(conversation_id, conversation=True)
            self.connection.execute(
                "DELETE FROM work_project_proposals WHERE run_id IN ("
                f"SELECT id FROM ({_WORK_PROTECTION_QUERY}) WHERE conversation_id=? AND NOT protected)",
                (conversation_id,),
            )

    def _protected_rows(self, conversation_id: str | None = None) -> list[tuple]:
        """Find work whose state or private checkpoint keeps it from being treated as history."""
        query = f"SELECT * FROM ({_WORK_PROTECTION_QUERY})"
        if conversation_id is None:
            return self.connection.execute(f"{query} WHERE protected ORDER BY storage_order DESC").fetchall()
        return self.connection.execute(
            f"{query} WHERE conversation_id=? AND protected ORDER BY storage_order DESC", (conversation_id,),
        ).fetchall()

    def paused_run(self, conversation_id: str) -> dict | None:
        """Find unresolved paused work without discarding its input when the branch changes."""
        return self.dormant_run(conversation_id, status="paused")

    def dormant_run(self, conversation_id: str, *, status: str | None = None) -> dict | None:
        """Find an unresolved continuation after expiring any due checkpoint."""
        selected = None
        now = datetime.now(timezone.utc)
        for row in self._protected_rows(conversation_id):
            run = self._decode_saved_run(row)
            if self._dormant_expired(run, now):
                run = self.get(run["id"], conversation_id)
            if run["status"] == "waiting_approval":
                approval = run.get("pending_approval")
                self.pending_approval_call(
                    run, change=isinstance(approval, dict) and "change_review" in approval,
                )
            if run["status"] in DORMANT_STATES and (status is None or run["status"] == status):
                if selected is None:
                    selected = run
        return selected

    def unfinished_status(self, conversation_id: str) -> str | None:
        """Return the current protection state without expiring or loading private input."""
        states = [self._decode_saved_run(row)["status"] for row in self._protected_rows(conversation_id)]
        return next((status for status in states if status in DORMANT_STATES), states[0] if states else None)
