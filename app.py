"""Serve the Helios web client and API, connecting application services and managing their lifecycle."""

import asyncio
import ipaddress
import json
import logging
import mimetypes
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, contextmanager
from copy import copy, deepcopy
from dataclasses import asdict, replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import anyio
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from config import Settings, settings as default_settings
from models.app_settings import AppSettings
from models.attachment import (
    ATTACHMENT_SOURCES, AttachmentPath, AttachmentSource, WorkspaceAttachment,
)
from models.input_budget import normalize_input_budget_settings
from models.profile import (
    PROFILE_POLICY_FIELDS, DEFAULT_LONG_CONTEXT_THRESHOLD, ConnectionProfile,
    normalize_output_limit_settings, normalize_profile_context_settings,
)
from models.work_tools import EXPLORE_PROJECT, WorkToolChoices, WorkToolsSelection
from models.workspace import WorkspaceReadOptions
from services.ai_service import AIService
from services.app_runtime import AppRuntime, bind_runtime, configure_logging, current_runtime
from services.attachment_errors import ProviderAttachmentError
from services.attachment_replay import replay_history_attachments
from services.attachment_service import (
    AttachmentError, AttachmentService, PreparedAttachments,
)
from services.cache_staging import CacheWriteBusy
from services.context_budget import (
    ContextBudget,
    ContextBudgetExceeded,
    ContextChangedError,
    ContextWindowExceeded,
    SummaryUnavailableError,
)
from services import rewind_execution
from services.conversation_rewind import review_rewind
from services.rewind_file_plan import review_file_plan
from services.conversation_service import (
    ConversationProfileConflictError,
    ConversationUnavailableError,
)
from services.context_policy import ContextPolicy
from services.work_approval import SKIPPED_AFTER_WORKSPACE_CHANGE, project_reads_require_approval
from services.work_run_store import (
    ACTIVE_STATES, DORMANT_STATES, WorkContextUnavailableError, WorkRunStore,
)
from services.work_resume import (
    CONNECTION_FINGERPRINT_VERSION, WorkspaceCheckpoint, connection_fingerprint,
    selected_files_fingerprint, workspace_checkpoint,
)
from services.work_resume_evidence import (
    DEFAULT_WORKSPACE_CHANGE_POLICY, MAX_RECHECK_PAGES, REFRESH_PAUSE_REASONS, WorkspaceChangePolicy,
    WorkspaceEvidenceChanged, WorkspaceEvidenceStale, WorkspaceRefresh,
    observation_depends_on_write, prepare_workspace_refresh, require_workspace_authority, require_workspace_evidence,
    workspace_write_boundaries,
)
from services.work_handoff import render_handoff_history
from services.work_tool_registry import ResolvedWorkTools, WorkToolSelectionError, resolve_work_tools, restore_work_tools
from services.folder_picker_service import (
    FolderPickerService,
    PickerReconnectingError,
)
from services.context_recovery import RecoveryError
from services.memory_service import (
    MemoryPolicyChangedError, MemoryPreparation,
)
from services.local_work import check_local_cancelled, run_local
from services.model_context import reply_input_capacity
from services.prompt_builder import PromptBuilder
from services.project_write import (
    decide_project_write_recovery, list_workspace_write_recoveries, preflight_project_group, prepare_project_write_baseline,
    publish_approved_project_change, publish_claimed_project_edit,
    reconcile_interrupted_project_writes, review_project_write_recovery, review_workspace_write_recovery,
    verify_project_write_baseline,
)
from services.project_write_journal import ProjectWriteAttempt
from services.project_undo import publish_project_undo, review_project_undo
from services.project_retention import (
    RetainedOriginalReview, discard_retained_original, list_retained_originals, recheck_retained_restoration,
    restore_retained_original, review_retained_original,
)
from services.project_access import ProjectReadError
from services.project_change_set import ProjectChangeSet, project_review_fields, verify_project_change_set
from services.project_write_windows import require_edit_volume
from services.project_edit_tool import EDIT_PROJECT_FILES, pinned_edit_target, workspace_edit_granted
from services.project_exploration import (
    RESUMED_INSTRUCTIONS, ExplorationError,
    ExplorationLimits, ProjectExplorer, check_exploration_limits, project_read_intent,
)
from services.project_overview import (
    build_project_overview, describe_project_policy, validate_project_policy,
)
from services.project_proposal import (
    PreparedProjectProposal, PreparedProjectRename, ProjectProposalError,
    project_operation_kind, proposal_freshness, verify_project_edit,
)
from services.project_reader import ProjectReadLimits
from services.project_target import ProjectTargetConflict
from services.project_tools import PROJECT_CHANGE_FUNCTIONS, PROJECT_EDIT_FUNCTION
from services.profile_service import (
    ProfileNotFoundError, ProfileStorageError,
)
from services.provider_errors import ConnectionConfigurationError, ProviderFailure
from services.settings_service import SettingsStorageError
from services.storage_attachment_cleanup import AttachmentCleanupRequest
from services.storage_backup_cleanup import (
    BackupRemovalRequest, inspect_migration_backups, remove_migration_backups,
)
from services.storage_cache_cleanup import (
    CacheEntryUnavailable, CacheStagingScope, remove_cache_staging, remove_damaged_check_cache,
    remove_tokenizer_cache, review_storage_cache, review_tokenizer_cache,
)
from services.storage_conversation_cleanup import (
    ConversationCleanupRequest, ConversationFileChanged, ConversationFileUnavailable,
    cleanup_timestamp, require_reviewed_transcript, review_transcripts,
)
from services.storage_diagnostics_live import inspect_live_storage
from services.storage_maintenance import (
    RECOVERY_APPLY, RECOVERY_PREVIEW, CheckScope, MaintenanceBusy, MaintenanceSession, RecoveryOperation,
    load_check_result, load_recovery_result, own_storage,
    prepare_recovery_copy, reconcile_recovery_records, remove_check_result,
    resolve_preview_backup, result_path, save_basic_check,
)
from services.storage_recovery import RecoveryError as StorageRecoveryError, resolve_recovery_backup
from services.storage_references import WORK_RUNS
from services.storage_usage import measure_storage_usage
from services.token_estimator import (
    VocabularyDownloadError, VocabularyDownloadProgress, estimation_metadata, install_vocabulary, vocabulary_status,
)
from services.workspace_service import WorkspaceAccessError, WorkspaceService

if __name__ == "__main__":
    from services.managed_server import main

    raise SystemExit(main())


logger = logging.getLogger(__name__)
router = APIRouter()

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
WEBSOCKET_ORIGIN_SCHEMES = {"ws": "http", "wss": "https"}
ORIGIN_DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_ip_literal(hostname: str) -> bool:
    """Return whether a hostname is a literal IPv4 or IPv6 address."""
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def _parse_host_header(value: str) -> tuple[str, int | None] | None:
    """Parse a Host header into a normalized hostname and optional port."""
    cleaned = value.strip()
    if not cleaned or any(ord(char) <= 32 or ord(char) == 127 for char in cleaned):
        return None
    try:
        parsed = urlsplit(f"http://{cleaned}")
        port = parsed.port
    except ValueError:
        return None
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment):
        return None
    return parsed.hostname.lower(), port


def _host_allowed(hostname: str, server: tuple | None) -> bool:
    """Check whether the requested Host matches the server's loopback or bound host."""
    server_host = server[0].strip("[]").lower() if server and server[0] else ""
    if not server_host or server_host in LOOPBACK_HOSTS:
        return hostname in LOOPBACK_HOSTS
    if server_host in {"0.0.0.0", "::"}:
        return hostname in LOOPBACK_HOSTS or _is_ip_literal(hostname)
    return hostname == server_host


def _origin_matches_host(
    origin: str, expected_host: tuple[str, int | None] | None, request_scheme: str,
) -> bool:
    """Compare the scheme, hostname, and effective port of the request and Origin."""
    expected_scheme = WEBSOCKET_ORIGIN_SCHEMES.get(request_scheme, request_scheme)
    default_port = ORIGIN_DEFAULT_PORTS.get(expected_scheme)
    if expected_host is None or default_port is None:
        return False
    try:
        parsed = urlsplit(origin.strip())
    except ValueError:
        return False
    if (
        parsed.scheme != expected_scheme
        or parsed.path != ""
        or parsed.query
        or parsed.fragment
    ):
        return False
    origin_host = _parse_host_header(parsed.netloc)
    if origin_host is None:
        return False
    hostname, port = expected_host
    origin_hostname, origin_port = origin_host
    origin_port = origin_port if origin_port is not None else default_port
    port = port if port is not None else default_port
    return (origin_hostname, origin_port) == (hostname, port)


def _websocket_origin_matches_host(websocket: WebSocket) -> bool:
    """Require a same-origin header before accepting a browser WebSocket."""
    host = _parse_host_header(websocket.headers.get("host", ""))
    return _origin_matches_host(
        websocket.headers.get("origin", ""), host, websocket.scope.get("scheme", "ws"),
    )


class LocalSecurityMiddleware:
    """Reject DNS-rebinding Host headers and cross-origin mutating or socket requests."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the ASGI application."""
        self.app = app

    @staticmethod
    async def _reject(
        scope: Scope, receive: Receive, send: Send, detail: str,
    ) -> None:
        """Reject disallowed HTTP requests with 403 or close disallowed WebSockets."""
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse({"detail": detail}, status_code=403)(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Validate Host, Origin, and Sec-Fetch-Site before dispatching requests."""
        scope_type = scope["type"]
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers") or ()
        host_headers = [
            value.decode("latin-1") for key, value in headers if key.lower() == b"host"
        ]
        origin_headers = [
            value.decode("latin-1") for key, value in headers if key.lower() == b"origin"
        ]
        fetch_sites = [
            value.decode("latin-1").strip().lower()
            for key, value in headers if key.lower() == b"sec-fetch-site"
        ]
        if len(host_headers) != 1:
            await self._reject(scope, receive, send, "Invalid Host header.")
            return
        parsed_host = _parse_host_header(host_headers[0])
        if parsed_host is None or not _host_allowed(parsed_host[0], scope.get("server")):
            await self._reject(scope, receive, send, "Host header is not allowed.")
            return
        check_origin = (
            scope_type == "websocket"
            or scope.get("method", "GET").upper() not in SAFE_HTTP_METHODS
        )
        if check_origin:
            if any(site not in {"same-origin", "none"} for site in fetch_sites):
                await self._reject(scope, receive, send, "Cross-origin request rejected.")
                return
            if origin_headers and (
                len(origin_headers) != 1
                or not _origin_matches_host(
                    origin_headers[0], parsed_host, scope.get("scheme", "http"),
                )
            ):
                await self._reject(scope, receive, send, "Cross-origin request rejected.")
                return
        await self.app(scope, receive, send)


class RuntimeMiddleware:
    """Bind a request and its streaming or background work to the owning app."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the ASGI application."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Keep the runtime bound until a request or WebSocket has fully exited."""
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        with bind_runtime(scope["app"].state.runtime):
            await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Own storage from initialization through cleanup and acknowledge a completed drain."""
    settings = application.state.settings
    maintenance = application.state.storage_maintenance
    with own_storage(settings.profiles_path.parent), ExitStack() as logging_resources:
        configure_logging(settings, logging_resources)
        reconcile_recovery_records(settings.profiles_path.parent)
        with ExitStack() as stores:
            runtime = AppRuntime(settings, stores, maintenance=maintenance)
            async with AsyncExitStack() as services:
                services.push_async_callback(runtime.ai_service.close_clients)
                services.push_async_callback(runtime.attachment_picker_service.close)
                services.push_async_callback(runtime.folder_picker_service.close)
                if maintenance is not None:
                    runtime.conversation_workspaces.restore_drafts(maintenance.take_drafts())
                application.state.runtime = runtime

                async def recover_project_writes_on_startup() -> None:
                    """Serialize startup reconciliation with explicit recovery decisions."""
                    async with runtime.project_write_recovery_lock:
                        changed = await reconcile_interrupted_project_writes(
                            runtime.work_run_store.write_journal, project_write_workspace, project_protected_paths(),
                        )
                        reconciled = rewind_execution.reconcile_rewinds(
                            runtime.work_run_store.write_journal, runtime.conversation_manager,
                        )
                        if reconciled and runtime.conversation_manager.checkpoint_references is not None:
                            try:
                                runtime.conversation_manager.checkpoint_references.retry()
                            except sqlite3.Error:
                                logger.warning("File checkpoint reclamation deferred after startup rewind recovery.")
                        for owner_id in changed:
                            retry_released_checkpoints(owner_id)

                with bind_runtime(runtime):
                    pending = runtime.work_run_store.connection.execute(
                        "SELECT 1 FROM work_rewinds WHERE state IN ('running','saving') LIMIT 1",
                    ).fetchone()
                    write_recovery = asyncio.create_task(recover_project_writes_on_startup())
                    if pending:
                        await write_recovery
                cleanup = asyncio.create_task(runtime.attachment_cleanup.run())
                expiry = asyncio.create_task(runtime.expire_paused_runs())
                logger.info("Helios started")
                try:
                    yield
                finally:
                    del application.state.runtime
                    cleanup.cancel()
                    expiry.cancel()
                    write_recovery.cancel()
                    await asyncio.gather(cleanup, expiry, write_recovery, return_exceptions=True)
        if maintenance is not None and maintenance.pending is not None:
            maintenance.mark_drained(runtime.conversation_workspaces.snapshot_drafts())
        logger.info("Helios stopped")


async def collect_attachments(candidates: set[str] | None = None) -> None:
    """Defer cleanup when storage or any saved reference cannot be verified safely."""
    try:
        await run_local(current_runtime().attachment_store.collect, candidates)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        logger.warning("Attachment cleanup was deferred because stored references could not be verified.", exc_info=True)


@router.get("/api/usage/summaries")
async def summary_usage(conversation_id: str | None = None):
    """Return recorded summary usage for one conversation or all conversations."""
    runtime = current_runtime()
    return runtime.summary_usage_store.totals(conversation_id)


@router.get("/api/usage")
async def call_usage(
    conversation_id: str | None = None,
    kind: Literal[
        "chat", "regeneration", "summary", "legacy_reply"
    ] | None = None,
    timezone: str = "UTC", start_date: date | None = None,
    end_date: date | None = None,
):
    """Return cumulative call usage and daily buckets in the requested IANA timezone."""
    runtime = current_runtime()
    try:
        conversation = (
            runtime.conversation_manager.get(conversation_id)
            if conversation_id is not None else None
        )
        report = runtime.call_usage_store.totals(
            conversation_id=conversation_id, kind=kind,
            timezone_name=timezone, start_date=start_date, end_date=end_date,
            conversation_created_at=(
                conversation.created_at if conversation is not None else None
            ),
        )
        report["revision"] = runtime.call_usage_store.revision(conversation_id)
        return report
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.websocket("/api/usage/changes")
async def call_usage_changes(
    websocket: WebSocket, revision: str, conversation_id: str | None = None,
):
    """Notify a same-origin browser when recorded usage changes over one connection."""
    runtime = current_runtime()
    if not _websocket_origin_matches_host(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()

    async def wait_for_disconnect() -> None:
        """Release the usage observer when the browser closes its connection."""
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    update = None
    disconnected = asyncio.create_task(wait_for_disconnect())
    try:
        while not disconnected.done():
            update = asyncio.create_task(runtime.call_usage_store.wait_for_change(
                revision, conversation_id,
            ))
            finished, _ = await asyncio.wait(
                (update, disconnected), return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnected in finished:
                break
            current = update.result()
            if current != revision:
                revision = current
                await websocket.send_json({"revision": revision})
    except WebSocketDisconnect:
        pass
    finally:
        if update is not None:
            update.cancel()
        disconnected.cancel()
        pending = [disconnected] if update is None else [update, disconnected]
        await asyncio.gather(*pending, return_exceptions=True)
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


@router.get("/api/usage/calls")
async def call_usage_records(
    conversation_id: str | None = None,
    kind: Literal[
        "chat", "regeneration", "summary", "legacy_reply"
    ] | None = None,
    timezone: str = "UTC", start_date: date | None = None,
    end_date: date | None = None, limit: int = 100, offset: int = 0,
):
    """Return a bounded page of call results, saved prices, and its filtered total."""
    runtime = current_runtime()
    try:
        calls, total = runtime.call_usage_store.record_page(
            conversation_id=conversation_id, kind=kind,
            timezone_name=timezone, start_date=start_date, end_date=end_date,
            limit=limit, offset=offset,
        )
        return {"calls": calls, "total": total}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ReadFileRequest(BaseModel):
    """Validate the relative workspace path requested for reading."""

    path: str = Field(min_length=1, max_length=4096)
    conversation_id: str | None = None
    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)


class ContextRequestOptions(BaseModel):
    """Allow request-level estimate policy overrides without changing profile settings."""

    allow_partial_input_budget: ClassVar[bool] = False
    context_preflight_mode: Literal["warn", "block", "off"] | None = None
    context_input_budget: int | None = Field(default=None, ge=1, strict=True)
    context_input_budget_mode: Literal["inherit", "unlimited", "custom"] | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_input_budget(cls, values: object) -> object:
        """Preserve numeric request compatibility without exposing complete request bodies."""
        if not isinstance(values, dict):
            return values
        try:
            normalized = normalize_input_budget_settings(values)
            if (
                not cls.allow_partial_input_budget
                and normalized.get("context_input_budget_mode") == "custom"
                and normalized.get("context_input_budget") is None
            ):
                raise ValueError("A custom input budget requires a positive token limit.")
            return normalized
        except ValueError as exc:
            raise ValidationError.from_exception_data(cls.__name__, [{
                "type": "value_error", "loc": ("context_input_budget",),
                "input": values.get("context_input_budget"), "ctx": {"error": exc},
            }]) from exc


class UpdateSettingsRequest(BaseModel):
    """Validate partial app preferences while allowing null to restore defaults."""

    model_config = ConfigDict(extra="forbid")
    summary_trigger_tokens: int | None = Field(default=None, ge=0, strict=True)
    memory_generation_enabled: bool | None = Field(default=None, strict=True)
    memory_use_saved_summaries: bool | None = Field(default=None, strict=True)
    memory_background_enabled: bool | None = Field(default=None, strict=True)
    keep_recent_tokens: int | None = Field(default=None, ge=1, strict=True)
    context_token_budget: int | None = Field(default=None, ge=1, strict=True)
    context_output_reserve: int | None = Field(default=None, ge=1, strict=True)
    max_summary_calls: int | None = Field(default=None, ge=1, strict=True)
    context_preflight_mode: Literal["warn", "block", "off"] | None = None
    context_input_budget_mode: Literal["unlimited", "custom", "legacy"] | None = None
    context_input_budget: int | None = Field(default=None, ge=1, strict=True)
    attachment_max_files: int | None = Field(default=None, ge=1, strict=True)
    attachment_max_file_bytes: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_total_bytes: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_text_bytes: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_zip_bytes: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_zip_members: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_image_pixels: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_pdf_pages: int | None = Field(
        default=None, ge=1, strict=True
    )
    attachment_max_sheet_cells: int | None = Field(
        default=None, ge=1, strict=True
    )


class RecoveryPreviewRequest(BaseModel):
    """Accept the selected local backup folder for an attachment recovery preview."""

    model_config = ConfigDict(extra="forbid")
    backup_path: str = Field(min_length=1, max_length=4096)


class RecoverySelectionRequest(RecoveryPreviewRequest):
    """Identify the saved preview to use with the selected backup folder."""

    preview_id: UUID


class RecoveryCopyRequest(RecoverySelectionRequest):
    """Apply one reviewed preview into a selected output directory."""

    output_dir: str = Field(min_length=1, max_length=4096)


class WorkspaceStructureRequest(BaseModel):
    """Select the relative scope and visible range of an optional project manifest."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(default="", max_length=4096)
    max_depth: int | None = Field(default=None, ge=1, strict=True)
    max_entries: int | None = Field(default=None, ge=1, strict=True)
    include_absolute_path: bool = Field(default=False, strict=True)


class WorkspaceStructurePreviewRequest(WorkspaceStructureRequest):
    """Pin a local structure preview to the workspace shown in the browser."""

    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    conversation_id: str | None = None
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)


class WorkspaceContextPreviewRequest(BaseModel):
    """Pin the automatic project overview preview to the browser's selected workspace."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = None
    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)


class ContextEstimateRequest(BaseModel):
    """Pin the Composer input to the selected model, Workspace, and paused boundary."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = None
    workspace_revision: int = Field(ge=0, strict=True)
    workspace_session_id: str = Field(min_length=1, max_length=64)
    profile_id: str = Field(min_length=1)
    prompt: str = ""
    attachment_sources: list[AttachmentSource] = Field(default_factory=list)
    paused_run_id: str | None = Field(default=None, min_length=1)


class ChatRequest(ContextRequestOptions):
    """Validate a new chat turn or regeneration request and its context selection."""

    prompt: str = Field(min_length=1)
    stream_preparation: bool = Field(default=False, strict=True)
    report_input_context: bool = Field(default=False, strict=True)
    conversation_id: str | None = None
    workspace_file: str | None = None
    workspace_files: list[str] = Field(default_factory=list)
    attachment_files: list[AttachmentPath] = Field(default_factory=list)
    attachment_sources: list[AttachmentSource] | None = None
    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)
    workspace_structure: WorkspaceStructureRequest | None = None
    explore_project: bool = Field(default=False, strict=True)
    work_tools: WorkToolChoices | None = None
    project_read_approval: Literal["automatic", "ask"] = "automatic"
    workspace_change_policy: WorkspaceChangePolicy = DEFAULT_WORKSPACE_CHANGE_POLICY
    expected_work_tools_revision: int | None = Field(default=None, ge=0, strict=True)
    exploration_limits: ExplorationLimits | None = None
    profile_id: str | None = Field(default=None, min_length=1, strict=True)
    expected_profile_revision: int | None = Field(default=None, ge=0, strict=True)
    regenerate_message_index: int | None = Field(default=None, ge=0)
    expected_conversation_version: int | None = Field(default=None, ge=0)
    recovery_id: UUID | None = None
    operation_id: UUID | None = None
    client_message_id: UUID | None = None

    @model_validator(mode="after")
    def validate_operation(self):
        """Require recovery identifiers together and reserve send receipts for new messages."""
        if (self.recovery_id is None) != (self.operation_id is None):
            raise ValueError("Recovery and operation identifiers must be supplied together.")
        if self.client_message_id is not None and (
            self.regenerate_message_index is not None or self.recovery_id is not None
        ):
            raise ValueError("A client message identifier requires a new message.")
        if (
            self.work_tools is not None and "explore_project" in self.model_fields_set
            and self.explore_project != (EXPLORE_PROJECT in self.work_tools)
        ):
            raise ValueError("The Work tools choice disagrees with explore_project.")
        uses_project = any(tool in (EXPLORE_PROJECT, EDIT_PROJECT_FILES) for tool in self.requested_work_tools)
        if uses_project and (
            self.workspace_revision is None or self.workspace_session_id is None
            or self.recovery_id is not None
        ):
            raise ValueError("Project tools require the current Workspace revision and session and cannot reuse a recovery receipt.")
        if self.exploration_limits is not None and not uses_project:
            raise ValueError("Exploration limits require a project tool.")
        if self.project_read_approval == "ask" and not uses_project:
            raise ValueError("Read approval requires a project tool.")
        if "workspace_change_policy" in self.model_fields_set and not uses_project:
            raise ValueError("Workspace change handling requires a project tool.")
        if self.expected_work_tools_revision is not None and (
            self.workspace_revision is None or self.workspace_session_id is None
            or self.recovery_id is not None
        ):
            raise ValueError("A Work tools selection requires the current Workspace revision and session.")
        if self.work_tools is not None and self.recovery_id is not None:
            raise ValueError("A recovery request uses its prepared inputs.")
        return self

    @property
    def requested_work_tools(self) -> WorkToolChoices:
        """Adapt legacy Explore requests to the same explicit selection contract."""
        if self.work_tools is not None:
            return self.work_tools
        return (EXPLORE_PROJECT,) if self.explore_project else ()


class WorkToolsSelectionRequest(BaseModel):
    """Update a saved conversation or browser draft against its current scope."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = None
    workspace_revision: int = Field(ge=0, strict=True)
    workspace_session_id: str = Field(min_length=1, max_length=64)
    enabled: WorkToolChoices
    expected_revision: int = Field(ge=0, strict=True)
    include_effective: bool = Field(default=False, strict=True)


class WorkRunControlRequest(BaseModel):
    """Identify the conversation that owns a work run."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)


class WorkRunPauseRequest(WorkRunControlRequest):
    """Pause the execution that issued the active stream's control ID."""

    work_control_id: UUID


class WorkRunStopRequest(WorkRunControlRequest):
    """Stop one active stream or discard one reviewed dormant boundary."""

    work_control_id: UUID | None = None
    expected_conversation_version: int | None = Field(default=None, ge=0, strict=True)
    expected_execution_revision: int | None = Field(default=None, ge=0, strict=True)
    expected_checkpoint_revision: int | None = Field(default=None, ge=0, strict=True)
    expected_approval_revision: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def validate_boundary(self) -> "WorkRunStopRequest":
        """Require either a stream ID or all revisions for one dormant state."""
        paused = self.expected_checkpoint_revision is not None
        waiting = self.expected_approval_revision is not None
        revisions = (self.expected_conversation_version, self.expected_execution_revision)
        if self.work_control_id is not None:
            valid = not paused and not waiting and all(value is None for value in revisions)
        else:
            valid = paused != waiting and all(value is not None for value in revisions)
        if not valid:
            raise ValueError("Stop requires a stream control ID or the revisions of one saved boundary.")
        return self


class WorkRunResumeRequest(WorkRunControlRequest):
    """Pin an optional model handoff to a confirmed selection and paused boundary."""

    expected_conversation_version: int = Field(ge=0, strict=True)
    expected_checkpoint_revision: int = Field(ge=0, strict=True)
    expected_execution_revision: int = Field(ge=0, strict=True)
    target_profile_id: str | None = Field(default=None, min_length=1)
    report_input_context: bool = Field(default=False, strict=True)
    expected_profile_revision: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_target(self) -> "WorkRunResumeRequest":
        """Require the selection revision when resuming with an explicit model."""
        if (self.target_profile_id is None) != (self.expected_profile_revision is None):
            raise ValueError("An explicit target model requires its selection revision.")
        return self


class WorkRunApprovalRequest(WorkRunControlRequest):
    """Resolve one displayed action within its original conversation branch."""

    expected_conversation_version: int = Field(ge=0, strict=True)
    expected_approval_revision: int = Field(gt=0, strict=True)
    expected_proposal_revision: int | None = Field(default=None, gt=0, lt=2 ** 63, strict=True)
    decision: Literal["approve", "deny", "reassess"]
    report_input_context: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def require_change_for_reassessment(self):
        """Keep reassessment separate from read approval and denial."""
        if self.decision == "reassess" and self.expected_proposal_revision is None:
            raise ValueError("Reassessment requires the pending change review revision.")
        return self


class ProjectWriteRecoveryRequest(BaseModel):
    """Name an available recovery action from the exact reviewed write state."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["recheck", "restore", "acknowledge"]
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProjectWriteUndoRequest(BaseModel):
    """Approve the exact displayed inverse review."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class WorkspaceWriteRecoveryRequest(ProjectWriteRecoveryRequest):
    """Allow explicit cleanup of unowned resolved write records under a selected Workspace."""

    action: Literal["recheck", "restore", "acknowledge", "forget"]


class RetainedOriginalDecisionRequest(BaseModel):
    """Approve an explicit action against a reviewed retained original."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["discard", "restore", "recheck", "forget"]
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class AttachmentSelectionRequest(ContextRequestOptions):
    """Validate files for the backend attachment API without changing GUI selection."""

    paths: list[AttachmentPath] = Field(default_factory=list)
    conversation_id: str | None = None
    attachment_sources: list[AttachmentSource] = Field(default_factory=list)
    profile_id: str | None = None
    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_selection(self):
        """Require at least one legacy path or explicit source reference."""
        if not self.paths and not self.attachment_sources:
            raise ValueError("Select at least one attachment.")
        return self


class AttachmentDraftRequest(BaseModel):
    """Retain or close one browser tab's current selection of opaque upload identifiers."""

    model_config = ConfigDict(extra="forbid")
    attachment_ids: list[UUID] = Field(default_factory=list)
    released_attachment_ids: list[UUID] = Field(default_factory=list)
    close: bool = False

    @model_validator(mode="after")
    def require_empty_selection_on_close(self):
        """Reject a request that closes and retains the same draft."""
        if self.close and self.attachment_ids:
            raise ValueError("A closing attachment draft must have an empty selection.")
        return self


class RenameConversationRequest(BaseModel):
    """Validate the requested conversation title."""

    title: str = Field(min_length=1, max_length=100)


class ConversationProfileRequest(BaseModel):
    """Validate an explicit conversation model selection against its own revision."""

    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1, strict=True)
    expected_profile_revision: int = Field(ge=0, strict=True)


class RewindReviewRequest(BaseModel):
    """Pin a review to the exact displayed user message without resending its text."""

    model_config = ConfigDict(extra="forbid")
    expected_conversation_version: int = Field(ge=0, strict=True)
    turn_id: str | None
    created_at: str
    content_sha256: str = Field(pattern="^[0-9a-f]{64}$")


class ReviewedRewindRequest(RewindReviewRequest):
    """Bind follow-up actions to a previously reviewed suffix."""

    expected_revision: str = Field(pattern="^[0-9a-f]{64}$")


class ConversationRewindRequest(ReviewedRewindRequest):
    """Require a reviewed scope and explicit consent to replace the composer draft."""

    replace_draft: bool = Field(strict=True)
    expected_file_revision: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    operation_id: UUID | None = None

    @model_validator(mode="after")
    def require_file_confirmation(self):
        """Never downgrade an incomplete combined request to conversation-only execution."""
        supplied = self.model_fields_set & {"operation_id", "expected_file_revision"}
        if supplied and (self.operation_id is None or self.expected_file_revision is None):
            raise ValueError("File restoration requires both a plan revision and an operation ID.")
        return self


class EditMessageRequest(BaseModel):
    """Validate replacement content for a user message."""

    content: str = Field(min_length=1)
    expected_conversation_version: int | None = Field(default=None, ge=0, strict=True)


WorkspaceFolderPath = Annotated[str, Field(min_length=1, max_length=4096)]


class WorkspacePathCheckRequest(BaseModel):
    """Accept a folder path for validation without changing the selection."""

    path: WorkspaceFolderPath


class WorkspaceRootRequest(BaseModel):
    """Validate the submitted workspace folder path."""

    path: WorkspaceFolderPath | None
    conversation_id: str | None = None
    workspace_revision: int | None = Field(default=None, ge=0, strict=True)
    workspace_session_id: str | None = Field(default=None, min_length=1, max_length=64)
    include_entries: bool = Field(default=True, strict=True)
    read_options: WorkspaceReadOptions | None = None


class ProfileContextSettings(ContextRequestOptions):
    """Validate separate user limits and model declarations with legacy cap aliases."""

    allow_partial_input_budget: ClassVar[bool] = True
    output_token_limit: int | None = Field(default=None, ge=1, strict=True)
    model_context_window: int | None = Field(default=None, ge=1, strict=True)
    model_max_input_tokens: int | None = Field(default=None, ge=1, strict=True)
    declared_model_max_output_tokens: int | None = Field(default=None, ge=1, strict=True)
    context_input_budget_mode: Literal["inherit", "unlimited", "custom", "legacy"] | None = None
    memory_enabled: bool | None = Field(default=False, strict=True)
    memory_output_headroom: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="before")
    @classmethod
    def normalize_output_limit(cls, values: object) -> object:
        """Keep legacy output cap requests compatible without reinterpreting metadata."""
        if not isinstance(values, dict):
            return values
        try:
            return normalize_output_limit_settings(values)
        except ValueError as exc:
            # Field-scoped errors must not echo credentials from the full profile body.
            raise ValidationError.from_exception_data(cls.__name__, [{
                "type": "value_error",
                "loc": ("output_token_limit",),
                "input": values.get("output_token_limit"),
                "ctx": {"error": exc},
            }]) from exc


class ProfileContextPreviewRequest(ProfileContextSettings):
    """Accept only draft policy fields and the optional profile they extend."""

    model_config = ConfigDict(extra="forbid")
    profile_id: str | None = Field(default=None, min_length=1)


class CreateProfileRequest(ProfileContextSettings):
    """Validate connection credentials, deployment, and optional pricing for a profile."""

    name: str = Field(min_length=1, max_length=100)
    endpoint: str = Field(min_length=1, max_length=2048)
    api_key: str = Field(min_length=1, max_length=1024)
    deployment: str = Field(min_length=1, max_length=256)
    reasoning_summary: Literal["off", "auto"] = "off"
    input_price_per_million: float | None = Field(default=None, ge=0)
    output_price_per_million: float | None = Field(default=None, ge=0)
    long_context_threshold: int | None = Field(
        default=DEFAULT_LONG_CONTEXT_THRESHOLD, ge=1,
    )
    long_input_price_per_million: float | None = Field(default=None, ge=0)
    long_output_price_per_million: float | None = Field(default=None, ge=0)
    cache_read_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    long_cache_read_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    long_cache_write_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class UpdateProfileRequest(ProfileContextSettings):
    """Validate partial profile changes and explicit requests to clear pricing."""

    name: str | None = Field(default=None, max_length=100)
    endpoint: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=1024)
    deployment: str | None = Field(default=None, max_length=256)
    reasoning_summary: Literal["off", "auto"] | None = None
    input_price_per_million: float | None = Field(default=None, ge=0)
    output_price_per_million: float | None = Field(default=None, ge=0)
    clear_input_price: bool = False
    clear_output_price: bool = False
    long_context_threshold: int | None = Field(default=None, ge=1)
    long_input_price_per_million: float | None = Field(default=None, ge=0)
    long_output_price_per_million: float | None = Field(default=None, ge=0)
    clear_long_input_price: bool = False
    clear_long_output_price: bool = False
    cache_read_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    long_cache_read_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    long_cache_write_price_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    clear_cache_read_price: bool = False
    clear_cache_write_price: bool = False
    clear_long_cache_read_price: bool = False
    clear_long_cache_write_price: bool = False


@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Render the main assistant page with the active deployment name."""
    runtime = current_runtime()
    return runtime.templates.TemplateResponse(
        request, "index.html", {"model_name": runtime.ai_service.active_deployment}
    )


@router.get("/api/health")
async def health():
    """Report whether the active AI connection is configured and name its deployment."""
    runtime = current_runtime()
    return {
        "configured": runtime.ai_service.configured,
        "model": runtime.ai_service.active_deployment,
    }


@router.get("/api/profiles")
async def list_profiles():
    """Return connection profiles and the active selection without API keys."""
    runtime = current_runtime()
    return runtime.profile_service.get_summary()


@router.post("/api/profiles")
async def create_profile(payload: CreateProfileRequest):
    """Create a connection profile and return the refreshed profile summary."""
    runtime = current_runtime()
    try:
        profile = runtime.profile_service.create_profile(
            payload.name,
            payload.endpoint,
            payload.api_key,
            payload.deployment,
            payload.input_price_per_million,
            payload.output_price_per_million,
            payload.long_context_threshold,
            payload.long_input_price_per_million,
            payload.long_output_price_per_million,
            reasoning_summary=payload.reasoning_summary,
            cache_read_price_per_million=payload.cache_read_price_per_million,
            cache_write_price_per_million=payload.cache_write_price_per_million,
            long_cache_read_price_per_million=payload.long_cache_read_price_per_million,
            long_cache_write_price_per_million=payload.long_cache_write_price_per_million,
            **{name: getattr(payload, name) for name in PROFILE_POLICY_FIELDS},
        )
    except ProfileStorageError:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        logger.exception("Could not create profile")
        raise HTTPException(
            status_code=400, detail="Could not create connection profile."
        )
    return runtime.profile_service.get_summary()


@router.put("/api/profiles/{profile_id}")
async def update_profile(profile_id: str, payload: UpdateProfileRequest):
    """Apply profile changes and return the refreshed profile summary."""
    runtime = current_runtime()
    previous = runtime.profile_service.get_profile(profile_id)
    previous_settings = (
        previous.request_settings() if previous is not None else None
    )
    try:
        updated = runtime.profile_service.update_profile(
            profile_id,
            name=payload.name,
            endpoint=payload.endpoint,
            api_key=payload.api_key,
            deployment=payload.deployment,
            reasoning_summary=payload.reasoning_summary,
            input_price_per_million=payload.input_price_per_million,
            output_price_per_million=payload.output_price_per_million,
            clear_input_price=payload.clear_input_price,
            clear_output_price=payload.clear_output_price,
            long_context_threshold=payload.long_context_threshold,
            long_input_price_per_million=payload.long_input_price_per_million,
            long_output_price_per_million=payload.long_output_price_per_million,
            clear_long_input_price=payload.clear_long_input_price,
            clear_long_output_price=payload.clear_long_output_price,
            cache_read_price_per_million=payload.cache_read_price_per_million,
            cache_write_price_per_million=payload.cache_write_price_per_million,
            long_cache_read_price_per_million=payload.long_cache_read_price_per_million,
            long_cache_write_price_per_million=payload.long_cache_write_price_per_million,
            clear_cache_read_price=payload.clear_cache_read_price,
            clear_cache_write_price=payload.clear_cache_write_price,
            clear_long_cache_read_price=payload.clear_long_cache_read_price,
            clear_long_cache_write_price=payload.clear_long_cache_write_price,
            context_settings={
                name: getattr(payload, name) for name in PROFILE_POLICY_FIELDS
                if name in payload.model_fields_set
            },
        )
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ProfileStorageError:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:
        logger.exception("Could not update profile %s", profile_id)
        raise HTTPException(
            status_code=400, detail="Could not update connection profile."
        )
    if previous_settings != updated.request_settings():
        runtime.memory_service.invalidate_policy(profile_id)
    return runtime.profile_service.get_summary()


async def profile_storage_failure(_: Request, exc: ProfileStorageError):
    """Report a failed or conflicting save without echoing connection data."""
    conflict = exc.reason in {"conflict", "locked"}
    return JSONResponse(status_code=409 if conflict else 500, content={"detail": {
        "code": "profiles_storage_conflict" if conflict else "profiles_save_failed",
        "message": str(exc),
    }})


def _validation_input_contains_api_key(value: object) -> bool:
    """Find API key fields in validation inputs with arbitrary JSON nesting."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if "api_key" in item:
                return True
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
    return False


async def validation_error_response(request: Request, exc: RequestValidationError):
    """Keep submitted credentials out of Pydantic validation error responses."""
    writes_profile = request.scope.get("endpoint") in (create_profile, update_profile)
    sanitized = []
    for error in exc.errors():
        item = dict(error)
        loc = item.get("loc") or ()
        if writes_profile or "api_key" in loc or _validation_input_contains_api_key(item.get("input")):
            item.pop("input", None)
            item.pop("ctx", None)
        else:
            ctx = item.get("ctx")
            if isinstance(ctx, dict) and isinstance(ctx.get("error"), Exception):
                item["ctx"] = {**ctx, "error": str(ctx["error"])}
        sanitized.append(item)
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(sanitized)})


@router.delete("/api/profiles/{profile_id}")
async def delete_profile(profile_id: str):
    """Delete a connection profile or report that it does not exist."""
    runtime = current_runtime()
    deleted = runtime.profile_service.delete_profile(profile_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Profile not found.")
    runtime.memory_service.invalidate_policy(profile_id)
    return runtime.profile_service.get_summary()


@router.post("/api/profiles/{profile_id}/active")
async def set_active_profile(profile_id: str):
    """Select an existing connection profile for subsequent requests."""
    runtime = current_runtime()
    try:
        runtime.profile_service.set_active_profile(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return runtime.profile_service.get_summary()


@router.get("/api/conversations")
async def conversations():
    """Return conversation summaries ordered by their latest update."""
    runtime = current_runtime()
    items = runtime.conversation_manager.list()
    for item in items:
        conversation = runtime.conversation_manager.get(item["id"])
        item.update(conversation_profile_selection(conversation))
    return items


@router.post("/api/conversations")
async def create_conversation():
    """Create and persist an empty conversation."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.create()
    return {
        **conversation.to_dict(), **conversation_profile_selection(conversation),
    }


def conversation_profile_selection(conversation) -> dict:
    """Initialize a durable choice without publishing uncommitted selection metadata."""
    runtime = current_runtime()
    try:
        return runtime.conversation_profiles.selection(conversation)
    except OSError as exc:
        logger.error("Could not save conversation profile (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={
            "code": "conversation_profile_save_failed",
            "message": "Could not save this conversation's model selection. Please try again.",
        }) from None


def resolve_conversation_profile(
    conversation, explicit_id: str | None, expected_revision: int | None = None,
) -> str:
    """Pin an explicit selection or the durable preference without a default fallback."""
    runtime = current_runtime()
    selection = conversation_profile_selection(conversation)
    if (
        expected_revision is not None
        and expected_revision != selection["profile_revision"]
    ):
        raise HTTPException(status_code=409, detail={
            "code": "conversation_profile_changed",
            "message": "The model selection changed. Review the current model before sending again.",
        })
    selected_id = (
        explicit_id if explicit_id is not None else selection["profile_id"]
    )
    if selected_id is None or (
        explicit_id is None and not selection["profile_available"]
    ):
        raise HTTPException(status_code=409, detail={
            "code": "conversation_profile_unavailable",
            "message": "Choose an available model profile for this conversation before sending a message.",
        })
    return runtime.ai_service.resolve_profile_id(selected_id)


@router.get("/api/conversations/{conversation_id}/profile")
async def get_conversation_profile(conversation_id: str):
    """Read the next-response model selection without loading the full transcript."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conversation_profile_selection(conversation)


@router.patch("/api/conversations/{conversation_id}/profile")
async def select_conversation_profile(
    conversation_id: str, payload: ConversationProfileRequest,
):
    """Change the next response's saved model without invalidating active or paused work."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    try:
        return runtime.conversation_profiles.select(
            conversation, payload.profile_id,
            expected_revision=payload.expected_profile_revision,
        )
    except ConversationProfileConflictError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "conversation_profile_changed", "message": str(exc),
        }) from None
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except OSError as exc:
        logger.error("Could not save conversation profile (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={
            "code": "conversation_profile_save_failed",
            "message": "Could not save this conversation's model selection. Your previous selection is unchanged.",
        }) from None


def response_display_metadata(run_id: str, conversation_id: str) -> dict:
    """Keep a saved answer readable when its independent accounting is unavailable."""
    runtime = current_runtime()
    try:
        return runtime.work_run_store.response_metadata(
            run_id, conversation_id, runtime.call_usage_store,
        )
    except (WorkContextUnavailableError, sqlite3.Error):
        return {
            "usage_scope": "work_run", "usage_status": "unavailable",
            "cost_status": "unavailable", "coverage_incomplete": True,
        }


@router.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    """Return a conversation with its complete transcript or report it missing."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    selection = conversation_profile_selection(conversation)
    data = conversation.to_dict()
    data.update(selection)
    data["effective_work_tools"] = effective_saved_work_tools(conversation.work_tools)
    try:
        data.update(paused_run=paused_work_metadata(conversation), approval_run=approval_work_metadata(conversation))
    except WorkContextUnavailableError:
        logger.warning("Could not load saved work for conversation (conversation_id=%s)", conversation_id)
        data.update(paused_run=None, approval_run=None, work_context_unavailable=True)
    for message in data["messages"]:
        if message["role"] != "assistant" or not message.get("run_id"):
            continue
        message["response_metadata"] = response_display_metadata(
            message["run_id"], conversation_id,
        )
    workspace = runtime.conversation_workspaces.for_conversation(conversation)
    attachment_ids = {
        source["attachment_id"] for message in data["messages"]
        for source in message.get("attachment_sources", []) if source["source"] == "upload"
    }
    data["attachment_files"] = (
        await run_local(runtime.attachment_store.describe_copies, attachment_ids) if attachment_ids else {}
    )
    data["workspace_available"] = await run_local(workspace.is_available)
    return data


@router.websocket("/api/conversations/{conversation_id}/memory/updates")
async def conversation_memory_updates(websocket: WebSocket, conversation_id: str):
    """Send background summary status for one conversation to a same-origin viewer."""
    runtime = current_runtime()
    if not _websocket_origin_matches_host(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    conversation = runtime.conversation_manager.get(conversation_id)
    if conversation is None:
        await websocket.close(code=1008)
        return

    async with anyio.create_task_group() as tasks:
        async def watch_disconnect() -> None:
            """Release an idle subscription when the browser leaves the conversation."""
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass
            tasks.cancel_scope.cancel()

        tasks.start_soon(watch_disconnect)
        try:
            async with aclosing(runtime.memory_service.background_updates.watch(conversation_id)) as updates:
                async for phase in updates:
                    if not runtime.conversation_manager.is_active(conversation):
                        break
                    await websocket.send_json({"phase": phase})
        except WebSocketDisconnect:
            pass
        finally:
            tasks.cancel_scope.cancel()
    try:
        await websocket.close()
    except (RuntimeError, WebSocketDisconnect):
        pass


@router.patch("/api/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str, payload: RenameConversationRequest
):
    """Save a validated conversation title and return its summary."""
    runtime = current_runtime()
    try:
        conversation = runtime.conversation_manager.rename(
            conversation_id, payload.title
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conversation.to_dict(include_messages=False)


def require_work_run(
    conversation_id: str, run_id: str, *, error_headers: dict[str, str] | None = None,
) -> dict:
    """Require an existing conversation and its own run before returning saved work."""
    runtime = current_runtime()
    if not runtime.conversation_manager.get(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found.", headers=error_headers)
    try:
        return runtime.work_run_store.get(run_id, conversation_id)
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=404, detail="Work run not found.", headers=error_headers) from exc


def paused_work_metadata(conversation) -> dict | None:
    """Expose the unresolved pause independently of paged work history."""
    runtime = current_runtime()
    run = runtime.work_run_store.paused_run(conversation.id)
    if run is None:
        return None
    return {
        **runtime.work_run_store.public_metadata(run, messages=conversation.messages),
        "usage": runtime.work_run_store.usage(run["id"], runtime.call_usage_store),
    }


def approval_work_metadata(conversation, run: dict | None = None) -> dict | None:
    """Expose the pending action independently of paged history and opaque model state."""
    runtime = current_runtime()
    store = runtime.work_run_store
    if run is None:
        run = store.dormant_run(conversation.id, status="waiting_approval")
    if run is None:
        return None
    public = store.public_metadata(run, messages=conversation.messages)
    change = "pending_change_review" in public
    call = store.pending_approval_call(run, change=change)
    if public["status"] != "waiting_approval" or call is None:
        return None
    return {
        **public,
        **({} if change else {"action": {"name": call["name"], "arguments": call["parsed_arguments"]}}),
        "usage": store.usage(run["id"], runtime.call_usage_store),
    }


def close_work_boundary(operation, conversation, event: dict) -> None:
    """Release the active leases before publishing a saved continuation."""
    operation.close()
    runtime = current_runtime()
    store = runtime.work_run_store
    run = store.get(event["run_id"], conversation.id)
    if event["type"] == "approval_required":
        pending = approval_work_metadata(conversation, run)
        if pending is not None:
            event["run"] = pending
            return
        event.update(
            type="error", code="approval_conflict", run_status=run["status"],
            message="The pending approval changed or expired. Reload the run.",
        )
    event["run"] = store.public_metadata(run, messages=conversation.messages)


def read_work_wait(conversation_id: str) -> dict | None:
    """Report unreadable unfinished work as a conflict without dropping its protection."""
    try:
        return current_runtime().work_run_store.dormant_run(conversation_id)
    except WorkContextUnavailableError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "work_context_unavailable", "message": str(exc)},
        ) from exc


def require_resolved_work_wait(conversation_id: str) -> None:
    """Protect a saved continuation from a competing turn or branch edit."""
    run = read_work_wait(conversation_id)
    if run is None:
        return
    waiting = run["status"] == "waiting_approval"
    raise HTTPException(status_code=409, detail={
        "code": "work_run_waiting_approval" if waiting else "work_run_paused", "run_id": run["id"],
        "message": (
            "This conversation has a pending approval. Resolve it or stop the work before starting another turn."
            if waiting else "This conversation has a paused run. Resume or discard it before sending another message or editing this branch."
        ),
    })


def require_idle_conversation(conversation_id: str) -> None:
    """Protect a conversation from mutations while its request owns the branch."""
    if current_runtime().context_recovery.is_busy(conversation_id):
        raise HTTPException(status_code=409, detail={
            "code": "conversation_request_in_progress",
            "message": "Wait for this conversation's active request to finish before trying again.",
        })


def work_resume_configuration(
    app_settings=None, *, recorded_tools: list[dict] | None = None,
    selected_tools: ResolvedWorkTools | None = None,
) -> dict:
    """Fingerprint execution policy independently of the saved private model input."""
    runtime = current_runtime()
    tools = (selected_tools or resolve_work_tools((EXPLORE_PROJECT,))).functions
    if isinstance(recorded_tools, list):
        tools = deepcopy(tools)
        # Use the recorded wording to keep description edits compatible with saved fingerprints.
        definitions = {
            tool["name"]: tool for tool in recorded_tools
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
            and isinstance(tool.get("description"), str)
        }
        # Older fingerprints predate filename lookup within the same read-only scope.
        if "helios_project_search_filename" not in definitions:
            tools = [tool for tool in tools if tool["name"] != "helios_project_search_filename"]
        for tool in tools:
            recorded = definitions.get(tool["name"])
            if recorded is None:
                continue
            tool["description"] = recorded["description"]
            if tool["name"] == "helios_project_search_filename":
                parameters = recorded.get("parameters")
                properties = parameters.get("properties") if isinstance(parameters, dict) else None
                if isinstance(properties, dict):
                    # Optional filename conditions extend the old exact lookup contract.
                    for option in ("match", "alternatives"):
                        if option not in properties:
                            tool["parameters"]["properties"].pop(option, None)
    return {
        "version": 1,
        "settings": (app_settings or runtime.settings_service.current).to_dict(),
        "tools": tools,
        "resource_limits": asdict(ProjectReadLimits()),
    }


def work_connection_fingerprint(
    profile_id: str, run: dict, *, version: int = CONNECTION_FINGERPRINT_VERSION,
    legacy_name: str | None = None,
) -> str:
    """Compare current credentials and memory permission without persisting either."""
    runtime = current_runtime()
    profile = runtime.profile_service.get_profile(profile_id)
    if profile is None:
        raise ContextChangedError("The saved connection is no longer available. Prepare a new request.")
    return connection_fingerprint(
        profile, runtime.memory_service.capture_policy(profile_id),
        context=work_resume_configuration(
            recorded_tools=run.get("snapshot", {}).get("tools"),
            selected_tools=saved_work_tools(run),
        ),
        version=version, legacy_name=legacy_name,
    )


def saved_work_tools(run: dict) -> ResolvedWorkTools:
    """Restore pinned work authority and use the Explore contract for old checkpoints."""
    snapshot = run.get("snapshot", {})
    if "work_tool_scope" not in snapshot:
        return resolve_work_tools((EXPLORE_PROJECT,))
    try:
        resolved = restore_work_tools(snapshot)
        edit_scope_valid = (
            "proposal_target" not in snapshot if EDIT_PROJECT_FILES in resolved.requested
            else not any(tool["name"] in PROJECT_CHANGE_FUNCTIONS for tool in resolved.functions)
            or pinned_edit_target(snapshot) is not None
        )
        if edit_scope_valid:
            return resolved
    except WorkToolSelectionError:
        pass
    raise ContextChangedError("Saved Work tools are unavailable. Prepare a new request instead of resuming this run.")


def work_profile_snapshot(profile: ConnectionProfile) -> dict:
    """Retain model identity and accounting policy without copying connection credentials."""
    return {name: getattr(profile, name) for name in (
        "id", "name", "deployment", "reasoning_summary", "input_price_per_million",
        "output_price_per_million", "long_context_threshold",
        "long_input_price_per_million", "long_output_price_per_million",
        "cache_read_price_per_million", "cache_write_price_per_million",
        "long_cache_read_price_per_million", "long_cache_write_price_per_million",
    )}


def require_resume_authority(run: dict, conversation, workspace, saved: dict | None = None) -> dict:
    """Reject changed branches, bindings, tools, connections, and memory permissions."""
    runtime = current_runtime()
    snapshot = run.get("snapshot", {})
    if saved is None:
        saved = runtime.work_run_store.resume_context(run["id"]) or {}
    binding = snapshot.get("workspace", {})
    if (not runtime.conversation_manager.is_active(conversation)
            or conversation.version != run["base_version"]
            or WorkRunStore.message_link(run, conversation.messages)["user_index"] is None
            or saved.get("version") != 1
            or not isinstance(saved.get("instructions"), str)
            or not isinstance(saved.get("input_messages"), list)
            or not saved.get("input_messages")
            or not all(isinstance(item, dict) for item in saved["input_messages"])
            or str(workspace.root) != binding.get("root")
            or workspace.revision != binding.get("revision")
            or workspace.session_id != binding.get("session_id")
            or work_connection_fingerprint(
                snapshot.get("profile", {}).get("id"), run,
                version=saved.get("connection_fingerprint_version", 1),
                legacy_name=snapshot.get("profile", {}).get("name"),
            )
            != saved.get("connection_fingerprint")):
        raise ContextChangedError("The conversation, Workspace, connection, or input policy changed. Prepare a new request instead of resuming this run.")
    for segment in runtime.work_run_store.execution_segments(run["id"]):
        if segment.get("kind") == "initial" or segment.get("state", "committed") != "committed":
            continue
        context = runtime.work_run_store.segment_authority(run["id"], segment["id"])
        profile = segment.get("profile", {})
        if (not context or work_connection_fingerprint(
                profile.get("id"), run,
                version=context.get("connection_fingerprint_version", 1),
                legacy_name=profile.get("name"),
        ) != context.get("connection_fingerprint")):
            raise ContextChangedError("A connection or policy used by this work changed. Prepare a new request.")
    return saved


def require_fixed_workspace_inputs(workspace: WorkspaceService, saved: dict, protected: list[Path]) -> None:
    """Verify fixed selections and uploaded originals independently of refreshable observations."""
    runtime = current_runtime()
    try:
        selected = selected_files_fingerprint(
            workspace, saved.get("selected_files", []),
            protected=protected,
            max_total_bytes=saved.get("selected_files_max_bytes", runtime.attachment_service.MAX_TOTAL_BYTES),
        )
    except ContextChangedError:
        # Check whether the Workspace itself is unavailable before invalidating the selected input.
        require_workspace_authority(workspace, protected, saved, for_resume=True)
        raise
    if selected != saved.get("selected_files_fingerprint"):
        raise ContextChangedError("Selected Workspace files changed while paused. Prepare a new request.")
    runtime.attachment_store.validate_originals([
        source["attachment_id"] for source in saved.get("attachment_sources", [])
        if source.get("source") == "upload"
    ])


def require_resume_local_inputs(
    workspace: WorkspaceService, saved: dict, observations: list[dict], *, strict_reads: bool,
    purpose: Literal["verify", "resume", "refresh", "reassess"] = "verify",
) -> WorkspaceCheckpoint | WorkspaceRefresh:
    """Only an explicit continuation can replace stale evidence during preflight."""
    protected = project_protected_paths()
    require_fixed_workspace_inputs(workspace, saved, protected)
    if purpose in {"verify", "resume"}:
        try:
            return require_workspace_evidence(workspace, protected, saved, observations, strict_reads=strict_reads)
        except WorkspaceEvidenceStale:
            if purpose == "verify":
                raise
    # A stale checkpoint always requires fresh input, even if the original files reappeared.
    if not saved.get("workspace_authority") or not saved.get("workspace_fingerprint"):
        raise ContextChangedError("The saved Workspace cannot be reassessed.")
    refresh = prepare_workspace_refresh(workspace, protected, saved, [] if strict_reads else observations)
    if purpose == "reassess" and refresh.checkpoint.matches_manifest(saved["workspace_fingerprint"]):
        raise HTTPException(status_code=409, detail={
            "code": "approval_not_stale", "message": "No Workspace change was detected. The review is still pending.",
        })
    return refresh


def resume_workspace_action(run: dict) -> Literal["resume", "refresh"]:
    """Use the same refresh boundary for an estimate, Resume, and model handoff."""
    return "refresh" if run.get("pause_reason") in REFRESH_PAUSE_REASONS else "resume"


def resume_observations(store: WorkRunStore, run_id: str, saved: dict) -> list[dict]:
    """Combine the refreshed input observations with subsequent results from its execution scope."""
    try:
        boundaries, entry_boundaries = workspace_write_boundaries(saved)
    except ValueError as exc:
        raise WorkContextUnavailableError(str(exc)) from None
    # A refresh seed already reflects all writes up to its own boundary.
    prior = saved.get("workspace_refresh_last_write", [])
    seed = [{**item, "refresh_seed": True} for item in saved.get("workspace_refresh_observations", [])
            if not (any(position > prior and observation_depends_on_write(item["tool"], item["arguments"], path)
                        for path, position in boundaries.items())
                    or any(observation_depends_on_write(item["tool"], item["arguments"], path, entry_changed=True)
                           for path, position in entry_boundaries.items() if position > prior))]
    position = saved.get("workspace_refresh_position", 0)
    return [*seed, *store.verification_observations(
        run_id, limit=max(0, MAX_RECHECK_PAGES + 1 - len(seed)), from_position=position, write_boundaries=boundaries,
        entry_boundaries=entry_boundaries,
    )]


def portable_resume_inputs(
    store: WorkRunStore, run: dict, saved: dict, refresh: WorkspaceRefresh | None,
    *, reassess: bool = False,
) -> tuple[dict, list[dict], dict]:
    """Build portable input for preview, Resume, or reassessment of a pending change."""
    try:
        if reassess:
            # Pending reviews need the original input without the unexecuted response batch.
            material = store.workspace_base_context(run["id"], saved.get("workspace_refresh_position", 0))
        else:
            material = store.handoff_material(run["id"], run["conversation_id"])
        if refresh is None:
            return material, [*material["input_messages"], *render_handoff_history(material)], {}
        inputs, metadata = refreshed_workspace_inputs(store, run, material, saved, refresh)
    except WorkContextUnavailableError as exc:
        if refresh is None:
            raise
        raise WorkspaceEvidenceChanged(str(exc), issue="saved_input_unavailable") from None
    return material, inputs, metadata


def refreshed_workspace_inputs(
    store: WorkRunStore, run: dict, base_context: dict, saved: dict, refresh: WorkspaceRefresh,
) -> tuple[list[dict], dict]:
    """Swap the overview and retire previous run history while keeping the prepared request."""
    applied = store.verified_refresh_writes(run, saved)
    skipped = store.skipped_group_changes(run, saved.get("workspace_refresh_position", 0))
    refresh = replace(refresh, applied_changes=tuple(applied),
                      superseded_changes=(*skipped, *refresh.superseded_changes))
    original = base_context["input_messages"]
    base = PromptBuilder.replace_workspace_overview(
        original[:base_context.get("workspace_refresh_base_count", len(original))],
        saved["workspace_overview_sha256"], refresh.overview,
    )
    return [*base, refresh.message()], {
        "workspace_fingerprint": refresh.checkpoint.manifest,
        "workspace_overview_sha256": sha256(refresh.overview.encode("utf-8")).hexdigest(),
        "workspace_refresh_base_count": len(base),
        "workspace_refresh_observations": refresh.observations,
        "workspace_refresh_writes": applied,
        "workspace_refresh_last_write": max(saved.get("workspace_write_boundaries", {}).values(), default=[]),
        "workspace_write_entries": refresh.checkpoint.entry_stamps(),
        "workspace_write_overview_sha256": None,
    }


def work_workspace_checks(
    store: WorkRunStore, run_id: str, workspace: WorkspaceService, *, verified: WorkspaceCheckpoint,
    refresh_allowed: Callable[[dict], bool] | None = None,
) -> tuple[Callable[[], Awaitable[None]], Callable[[], Awaitable[dict]]]:
    """Share checks of the authorized evidence for an exclusively owned live execution."""
    segment_id = store.current_segment(run_id)["id"]
    strict_reads = project_reads_require_approval(store.get(run_id))
    manifest = verified.manifest

    async def recheck() -> None:
        """Recheck completed evidence and remember the latest verified manifest for this segment."""
        nonlocal manifest, segment_id
        current = store.current_segment(run_id)["id"]
        try:
            saved = store.segment_context(run_id, current)
            if not saved:
                raise WorkContextUnavailableError("The saved Workspace input is unavailable.")
            baseline = manifest if current == segment_id else saved["workspace_fingerprint"]
            latest = await run_local(
                require_resume_local_inputs, workspace, {**saved, "workspace_fingerprint": baseline},
                resume_observations(store, run_id, saved), strict_reads=strict_reads,
            )
        except WorkContextUnavailableError as exc:
            raise WorkspaceEvidenceChanged(str(exc), issue="saved_input_unavailable") from None
        except AttachmentError as exc:
            raise ContextChangedError(str(exc)) from exc
        manifest, segment_id = latest.manifest, current

    async def refresh() -> dict:
        """Prepare an isolated refresh using the original or latest accepted overview packet."""
        try:
            saved = store.segment_context(run_id)
            if not saved:
                raise WorkContextUnavailableError("The saved Workspace input is unavailable.")
            if refresh_allowed is not None and not refresh_allowed(saved):
                raise WorkspaceEvidenceChanged("The prepared Workspace input cannot be refreshed safely.")
            refreshed = await run_local(
                prepare_workspace_refresh, workspace, project_protected_paths(), saved,
                [] if strict_reads else resume_observations(store, run_id, saved),
            )
            base = store.workspace_base_context(run_id, saved.get("workspace_refresh_position", 0))
            inputs, metadata = refreshed_workspace_inputs(store, store.get(run_id), base, saved, refreshed)
        except WorkContextUnavailableError as exc:
            raise WorkspaceEvidenceChanged(str(exc), issue="saved_input_unavailable") from None
        return {**saved, **metadata, "input_messages": inputs}

    return recheck, refresh


def work_control_conflict() -> HTTPException:
    """Report a stale stream or saved-work action without changing its replacement."""
    return HTTPException(status_code=409, detail={
        "code": "work_control_changed", "message": "The work run changed. Reload the conversation before trying again.",
    })


@router.post("/api/work-runs/{run_id}/pause")
async def pause_work_run(run_id: str, payload: WorkRunPauseRequest):
    """Request a safe boundary while allowing the current paid step to finish."""
    runtime = current_runtime()
    run = require_work_run(payload.conversation_id, run_id)
    if run.get("work_control_id") != str(payload.work_control_id) or run["status"] not in ACTIVE_STATES:
        raise work_control_conflict()
    if not run.get("snapshot", {}).get("has_resume_context"):
        raise HTTPException(status_code=409, detail={
            "code": "pause_unavailable", "message": "A safe checkpoint is unavailable for this run. Stop remains available.",
        })
    if not runtime.work_run_store.request_pause(run_id, work_control_id=str(payload.work_control_id)):
        raise work_control_conflict()
    conversation = runtime.conversation_manager.get(payload.conversation_id)
    return {"run": runtime.work_run_store.public_metadata(
        runtime.work_run_store.get(run_id), messages=conversation.messages,
    )}


@router.post("/api/work-runs/{run_id}/stop")
async def stop_work_run(run_id: str, payload: WorkRunStopRequest):
    """Persist explicit Stop intent without releasing an active request's cleanup leases."""
    runtime = current_runtime()
    run = require_work_run(payload.conversation_id, run_id)
    conversation = runtime.conversation_manager.get(payload.conversation_id)
    if payload.work_control_id is not None:
        if run.get("work_control_id") != str(payload.work_control_id):
            raise work_control_conflict()
    else:
        reviewed = (
            (run["status"] == "paused"
             and payload.expected_checkpoint_revision == run.get("checkpoint_revision", 0))
            or (run["status"] == "waiting_approval"
                and payload.expected_approval_revision is not None
                and payload.expected_approval_revision == run.get("approval_revision"))
        )
        if (not reviewed or conversation.version != payload.expected_conversation_version
                or run["execution_revision"] != payload.expected_execution_revision):
            raise work_control_conflict()
    if run["status"] in ACTIVE_STATES | DORMANT_STATES:
        try:
            runtime.work_run_store.finish(run_id, "cancelled", reason="user_stopped", expected_run=run)
        except ValueError:
            raise work_control_conflict() from None
    return {"run": runtime.work_run_store.public_metadata(
        runtime.work_run_store.get(run_id), messages=conversation.messages,
    ), "usage": runtime.work_run_store.usage(run_id, runtime.call_usage_store)}


@router.post("/api/work-runs/{run_id}/resume")
async def resume_work_run(run_id: str, payload: WorkRunResumeRequest, request: Request = None):
    """Resume a saved pause with an optional, explicitly selected model handoff."""
    return await continue_work_run(run_id, payload, request)


@router.post("/api/work-runs/{run_id}/approval")
async def resolve_work_approval(run_id: str, payload: WorkRunApprovalRequest, request: Request):
    """Accept a decision for a pending action and stream the original execution."""
    return await continue_work_run(run_id, payload, request)


async def continue_work_run(
    run_id: str, payload: WorkRunResumeRequest | WorkRunApprovalRequest, request: Request | None,
):
    """Validate an explicit continuation before claiming any new tool or Provider work."""
    runtime = current_runtime()
    run = None
    operation = None
    approval = payload if isinstance(payload, WorkRunApprovalRequest) else None
    change_approval = approval is not None and approval.expected_proposal_revision is not None
    reassess = approval is not None and approval.decision == "reassess"
    denying = approval is not None and approval.decision == "deny"
    approved_changes = []
    group_changes = None
    approved_read = None
    try:
        conversation = runtime.conversation_manager.get(payload.conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        store = runtime.work_run_store
        read_work_wait(conversation.id)
        run = require_work_run(conversation.id, run_id)
        strict_reads = project_reads_require_approval(run)
        approval_call = None
        if approval is not None:
            approval_call = store.pending_approval_call(run, change=change_approval)
            review = run.get("pending_approval", {}).get("change_review", {})
            if (approval_call is None or run["approval_revision"] != approval.expected_approval_revision
                    or (change_approval and review.get("revision") != approval.expected_proposal_revision)
                    or (not change_approval and not strict_reads)):
                raise HTTPException(status_code=409, detail={
                    "code": "approval_conflict", "message": "The pending approval changed or expired. Reload the run.",
                })

        def check_resume_selection(boundary):
            """Require the displayed checkpoint and optional profile selection until claim."""
            if approval is not None:
                return
            if (boundary["status"] != "paused"
                    or boundary.get("checkpoint_revision", 0) != payload.expected_checkpoint_revision
                    or boundary["execution_revision"] != payload.expected_execution_revision
                    or (payload.target_profile_id is not None and (
                        conversation.profile_id != payload.target_profile_id
                        or conversation.profile_revision != payload.expected_profile_revision
                    ))):
                raise HTTPException(status_code=409, detail={
                    "code": "handoff_conflict",
                    "message": "The selected model or paused boundary changed. Reload before resuming.",
                })

        check_resume_selection(run)
        if payload.expected_conversation_version != conversation.version:
            raise ContextChangedError("Conversation changed. Reload before resuming saved work.")
        workspace = runtime.conversation_workspaces.for_conversation(conversation)
        saved = require_resume_authority(run, conversation, workspace)
        active_tools = saved_work_tools(run)
        if approval_call is not None:
            active_names = {tool["name"] for tool in active_tools.functions}
            eligible = approval_call["name"] in active_names
            if change_approval:
                # Pre-registry change reviews still carry their exact verified target and approval.
                legacy = "work_tool_scope" not in run.get("snapshot", {}) and active_tools.uses_workspace
                eligible = (approval_call["name"] in PROJECT_CHANGE_FUNCTIONS
                            and (eligible or (legacy and approval_call["name"] == PROJECT_EDIT_FUNCTION)))
            if not eligible:
                raise ContextChangedError("The pending action is outside the saved Work tools scope.")
        original_segment = store.current_segment(run_id)
        active_saved = store.segment_context(run_id, original_segment["id"])
        if not active_saved:
            raise ContextChangedError("The current model's saved input is unavailable. Prepare a new request.")
        operation = runtime.context_recovery.begin(conversation.id)
        operation.release_workspace = claim_workspace(workspace)
        upload_ids = [
            source["attachment_id"] for source in saved.get("attachment_sources", [])
            if source.get("source") == "upload"
        ]
        operation.release_attachments = runtime.attachment_store.claim(upload_ids)

        observations = resume_observations(store, run_id, active_saved)
        if reassess:
            try:
                superseded = store.reassessment_reviews(run)
            except ProjectProposalError as exc:
                raise HTTPException(status_code=409, detail={
                    "code": exc.code, "message": "This review cannot be reassessed. Reload the run.",
                }) from None
            preparation = await until_disconnect(
                request, run_local, require_resume_local_inputs, workspace, active_saved, observations,
                purpose="reassess", strict_reads=strict_reads,
            )
            # Identify abandoned operations without replaying their bodies, edits, or stale references.
            preparation = replace(preparation, superseded_changes=tuple({
                "operation": project_operation_kind(item.proposal), "path": item.proposal.base.path,
                **({"destination": item.proposal.destination.path} if isinstance(item.proposal, PreparedProjectRename) else {}),
            } for item in superseded.reviews))
        elif denying:
            # A stale observation must not veto denial. Check continuation after closing the batch.
            preparation = None
        else:
            preparation = await until_disconnect(
                request, run_local, require_resume_local_inputs, workspace, active_saved, observations,
                purpose=resume_workspace_action(run) if approval is None else "verify", strict_reads=strict_reads,
            )
        refresh = preparation if isinstance(preparation, WorkspaceRefresh) else None
        verified_workspace = refresh.checkpoint if refresh else preparation
        require_resume_authority(run, conversation, workspace, saved)
        if change_approval and approval.decision == "approve":
            try:
                if not active_saved.get("workspace_authority"):
                    raise ProjectProposalError("approval_context_changed")
                revisions = {"approval_revision": approval.expected_approval_revision,
                             "proposal_revision": approval.expected_proposal_revision}
                group = store.pending_project_group_review(run, **revisions)
                protected = project_protected_paths()
                selected_files = active_saved.get("selected_files", [])
                if group is not None:
                    if any(call["name"] not in active_names for call in group.calls):
                        raise ProjectProposalError("approval_context_changed")
                    group_changes = ProjectChangeSet(tuple(review.proposal for review in group.reviews))
                    await until_disconnect(request, run_local, preflight_project_group, copy(workspace), protected,
                                           group_changes, selected_files=selected_files)
                    approved_changes = list(zip(group.calls, group.reviews))
                else:
                    approved_change = store.pending_project_change_review(run, **revisions)
                    if approved_change is None:
                        raise ProjectProposalError("approval_conflict")
                    if isinstance(approved_change.proposal, PreparedProjectProposal):
                        await until_disconnect(request, run_local, verify_project_edit, copy(workspace), protected,
                                               approved_change.proposal, selected_files=selected_files)
                    else:
                        await until_disconnect(request, run_local, verify_project_change_set, copy(workspace), protected,
                                               ProjectChangeSet((approved_change.proposal,)), selected_files=selected_files)
                    approved_changes = [(approval_call, approved_change)]
                for _, review in approved_changes:
                    store.write_journal.require_available(review.proposal)
            except (ProjectProposalError, ProjectReadError) as exc:
                raise HTTPException(status_code=409, detail={
                    "code": exc.code if isinstance(exc, ProjectProposalError) else "approval_action_changed",
                    "message": "The approved file change cannot be applied to the saved Workspace input. The decision is still pending.",
                }) from None
        elif approval is not None and approval.decision == "approve":
            try:
                intent = await until_disconnect(
                    request, run_local, project_read_intent, workspace, project_protected_paths(), active_saved, approval_call,
                    verified=verified_workspace,
                )
                if intent.fingerprint(approval_call) != run["pending_approval"]["fingerprint"]:
                    store.renew_tool_approval(run, approval_call, intent)
                    raise HTTPException(status_code=409, detail={
                        "code": "approval_action_changed",
                        "message": "The Workspace changed. Review the current action before approving again.",
                        "approval_run": approval_work_metadata(conversation),
                    })
            except (ProjectReadError, ValueError) as exc:
                raise HTTPException(status_code=409, detail={
                    "code": "approval_conflict", "message": "The pending action is no longer available for this decision.",
                }) from exc
            approved_read = (approval_call, intent)
        request_messages = conversation.messages
        original_profile = original_segment["profile"]
        target_profile_id = payload.target_profile_id if approval is None else None
        profile_id = target_profile_id or original_profile["id"]
        switching = profile_id != original_profile["id"]

        if approval is None:
            check_resume_selection(store.get(run_id, conversation.id))
        profile = runtime.profile_service.get_profile(profile_id)
        if profile is None or not profile.is_configured:
            raise HTTPException(status_code=409, detail={
                "code": "approval_context_changed" if approval is not None else "handoff_target_unavailable",
                "message": "The model connection is unavailable. The saved work is retained.",
            })
        profile = replace(profile, name=profile.name if switching else original_profile["name"])
        request_memory = runtime.memory_service
        resume_memory_policy = request_memory.capture_policy(profile_id)
        source_memory_policies = {
            segment["profile"]["id"]: request_memory.capture_policy(segment["profile"]["id"])
            for segment in runtime.work_run_store.execution_segments(run_id)
            if segment.get("state", "committed") == "committed"
        }
        material = None
        limits = ExplorationLimits(**run["snapshot"].get("goals", {}))
        target_fingerprint = work_connection_fingerprint(profile_id, run)
        memory_used = bool(saved.get("memory_used")) or PromptBuilder.has_memory_context(
            saved["instructions"], saved["input_messages"],
        )
        if memory_used and (
            not resume_memory_policy.policy["use_saved_summaries"]
            or any(not snapshot.policy["use_saved_summaries"] for snapshot in source_memory_policies.values())
        ):
            raise HTTPException(status_code=409, detail={
                "code": "approval_context_changed" if approval is not None else "handoff_memory_policy",
                "message": "Saved work uses conversation memory that the current policy does not allow. The saved work is retained.",
            })
        policy = (resolve_context_policy(profile_id, profile_data=profile) if switching
                  else ContextPolicy(**original_segment["context_policy"]))
        if switching or refresh:
            try:
                check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                material, handoff_inputs, refresh_context = portable_resume_inputs(
                    store, run, active_saved, refresh, reassess=reassess,
                )
            except (WorkContextUnavailableError, ExplorationError) as exc:
                raise HTTPException(status_code=409, detail={
                    "code": getattr(exc, "code", "handoff_input_unavailable"),
                    "message": str(exc),
                }) from None
            active_saved = {
                **active_saved, **refresh_context, "instructions": material["instructions"],
                "input_messages": handoff_inputs,
                "memory_used": bool(memory_used),
                "connection_fingerprint_version": CONNECTION_FINGERPRINT_VERSION,
                "connection_fingerprint": target_fingerprint,
            }
            assessment = policy.assess(
                active_saved["instructions"] + active_tools.instructions + RESUMED_INSTRUCTIONS,
                active_saved["input_messages"], tools=active_tools.functions,
                visual_tokens=active_saved.get("visual_tokens", 0),
            )
            if assessment["blocked"]:
                raise HTTPException(status_code=413, detail={
                    "code": "resume_refresh_input_blocked" if refresh else "handoff_input_blocked",
                    "message": ("The reassessment exceeds the model's input budget. The review is still pending."
                                if reassess else "The continuation exceeds the selected model's input budget. The paused work is retained."),
                    "assessment": assessment,
                })
        request_ai = runtime.ai_service.with_output_limit(policy.max_output_tokens).with_profile(profile)
        if payload.report_input_context:
            request_ai = request_ai.with_reply_input_report(active_saved.get("visual_tokens", 0))
        background_tasks = BackgroundTasks()

        def authority():
            """Require the validated branch and permissions before every resumed action."""
            require_resume_authority(run, conversation, workspace, saved)
            if conversation.messages is not request_messages:
                raise ContextChangedError("Conversation changed during resumed work.")
            if any(not request_memory.memory_use_is_current(snapshot)
                   for snapshot in source_memory_policies.values()):
                raise ContextChangedError("The saved connection or memory policy changed during resumed work. Prepare a new request.")
            try:
                target_current = work_connection_fingerprint(profile_id, run) == target_fingerprint
            except ContextChangedError:
                target_current = False
            if not request_memory.memory_use_is_current(resume_memory_policy) or not target_current:
                raise ExplorationError(
                    "handoff_target_changed", "The selected model connection or policy changed. No further work was started.", stopped=True,
                )

        def inputs():
            """Replay the exact prepared base input without generating a fresh summary."""
            authority()
            return active_saved["instructions"], active_saved["input_messages"]

        async def events():
            """Stream the claimed continuation and adopt its answer exactly once."""
            claimed = False
            claimed_run = None
            completed = False
            final_delta = None
            explorer = None
            reported_assessment = None
            current_assessment = None

            def owns_claim(current):
                """Keep an old request's cleanup from terminating a newer execution segment."""
                if explorer is not None:
                    return (current["execution_segment_id"] == explorer.segment_id
                            and current["execution_revision"] == explorer.execution_revision)
                return claimed_run is not None and all(
                    current.get(key) == claimed_run.get(key)
                    for key in ("execution_segment_id", "execution_revision")
                )

            def assess_input(assessment):
                """Publish the pinned model's actual per-call admission estimate."""
                nonlocal current_assessment
                current_assessment = assessment

            def failure_packet(error: dict) -> str:
                """Send the continuation error even when optional saved work details cannot be read."""
                event = {"type": "error", **error, "run_id": run_id, "run_status": "unavailable", "run_usage": None}
                try:
                    current = store.get(run_id, conversation.id)
                    event["run_status"] = current["status"]
                    event["run"] = store.public_metadata(current, messages=conversation.messages)
                except Exception as exc:
                    logger.warning("Could not read continuation status (error_type=%s)", type(exc).__name__)
                try:
                    event["run_usage"] = store.usage(run_id, runtime.call_usage_store)
                except Exception as exc:
                    logger.warning("Could not read continuation usage (error_type=%s)", type(exc).__name__)
                return f"data: {json.dumps(event)}\n\n"

            try:
                read_work_wait(conversation.id)
                authority()
                if approval is None:
                    check_resume_selection(store.get(run_id, conversation.id))
                try:
                    if reassess:
                        check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                        claimed_run = store.claim_review_reassessment(run, resume_context=active_saved)
                    elif approval is not None:
                        if group_changes is not None and store.get(run_id, conversation.id) != run:
                            raise ValueError("The preflighted change group changed before approval.")
                        if approved_read is not None or approved_changes:
                            try:
                                check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                            except ExplorationError as exc:
                                store.stop_pending_approval(run, reason=exc.code)
                                raise
                        claimed_run = store.decide_tool_approval(
                            run_id, conversation.id, expected_revision=approval.expected_approval_revision,
                            decision=approval.decision, current_intent=approved_read[1] if approved_read else None,
                            expected_proposal_revision=approval.expected_proposal_revision,
                            matched_rules=("ask",),
                        )
                    elif material is not None:
                        check_exploration_limits(runtime.work_run_store, run_id, runtime.call_usage_store, limits)
                        claimed_run = runtime.work_run_store.claim_handoff(
                            run_id, material=material,
                            snapshot={"profile": work_profile_snapshot(profile),
                                      "context_policy": asdict(policy),
                                      "memory_policy": resume_memory_policy.policy},
                            resume_context=active_saved,
                            kind="refresh" if refresh else "handoff",
                        )
                    else:
                        claimed_run = runtime.work_run_store.claim_resume(run_id, expected_run=run)
                except ValueError:
                    raise ExplorationError(
                        "approval_conflict" if approval is not None else "handoff_conflict",
                        "The saved boundary changed before it could be claimed. Reload before continuing.",
                    ) from None
                claimed = True
                start = {
                    "type": "start", "conversation_id": conversation.id, "run_id": run_id,
                    "work_control_id": claimed_run["work_control_id"],
                    "user_index": run["snapshot"]["source_message"]["user_index"], "pause_available": True,
                    "active_elapsed_seconds": store.active_elapsed(run_id),
                    "run": store.public_metadata(claimed_run, messages=conversation.messages),
                }
                if refresh:
                    start['workspace_refreshed'] = True
                yield f"data: {json.dumps(start)}\n\n"
                checkpoint = verified_workspace
                interrupted = None
                if denying:
                    try:
                        checkpoint = await run_local(
                            require_resume_local_inputs, workspace, active_saved, observations, strict_reads=strict_reads,
                        )
                    except AttachmentError as exc:
                        raise ContextChangedError(str(exc)) from exc
                if approved_changes:
                    def check_write_claim() -> None:
                        """Do not cross the write reservation after losing this stream's claim."""
                        authority()
                        current = store.get(run_id, conversation.id)
                        if not owns_claim(current) or current["status"] != "tools":
                            raise ExplorationError("request_cancelled", "This file change was stopped.", stopped=True)

                    protected = project_protected_paths()
                    selected_files = active_saved.get("selected_files", [])

                    async def retire_interrupted(index: int, conflict: Exception, *, after_write: bool = False) -> str:
                        """Retire the unused batch only for verified drift before a write reservation."""
                        if isinstance(conflict, ProjectTargetConflict) and conflict.reason not in {
                            "target_exists", "path_changed", "file_changed",
                        }:
                            raise ContextChangedError("The approved file is no longer accessible.") from conflict
                        current = await run_local(require_workspace_authority, workspace, protected, active_saved)
                        if after_write and current.manifest != checkpoint.manifest:
                            raise WorkspaceEvidenceChanged("The Workspace changed again during verification.") from conflict
                        if not after_write and current.matches_manifest(checkpoint.manifest):
                            raise WorkspaceEvidenceChanged("The file change could not be verified.") from conflict
                        try:
                            await run_local(require_fixed_workspace_inputs, workspace, active_saved, protected)
                        except AttachmentError as exc:
                            raise ContextChangedError(str(exc)) from exc
                        check_write_claim()
                        call = approved_changes[index][0]
                        try:
                            store.retire_unpublished_changes(claimed_run, call["response_id"], call["call_id"])
                        except ProjectProposalError as exc:
                            raise ContextChangedError("The interrupted approval could not be verified.") from exc
                        return "workspace_changed_after_write" if index else "workspace_changed_before_write"

                    async def recheck_surroundings(index: int, before: WorkspaceCheckpoint) -> str | None:
                        """Recheck surviving evidence and outstanding approvals after a verified write."""
                        check_write_claim()
                        saved_input = store.segment_context(run_id)
                        if not saved_input:
                            raise WorkspaceEvidenceChanged("The saved Workspace input is unavailable.", issue="saved_input_unavailable")
                        remaining = approved_changes[index + 1:]
                        try:
                            # Force a comparison against the observations that survived this write.
                            current = await run_local(
                                require_resume_local_inputs, workspace,
                                {**saved_input, "workspace_fingerprint": before.manifest},
                                resume_observations(store, run_id, saved_input), strict_reads=strict_reads,
                            )
                            if current.manifest != checkpoint.manifest:
                                raise WorkspaceEvidenceChanged("The Workspace changed again during verification.")
                            if remaining:
                                check_write_claim()
                                await run_local(
                                    preflight_project_group, copy(workspace), protected,
                                    ProjectChangeSet(tuple(review.proposal for _, review in remaining)),
                                    selected_files=selected_files,
                                )
                        except (WorkspaceEvidenceStale, ProjectTargetConflict) as exc:
                            if remaining:
                                return await retire_interrupted(index + 1, exc, after_write=True)
                            return "workspace_changed"
                        except AttachmentError as exc:
                            raise ContextChangedError(str(exc)) from exc
                        except (ProjectReadError, ProjectProposalError) as exc:
                            raise WorkspaceEvidenceChanged("The remaining file changes could not be verified.") from exc
                        return None

                    check_write_claim()
                    try:
                        if group_changes is not None:
                            # Recheck the entire reviewed batch before any member can write.
                            await run_local(preflight_project_group, copy(workspace), protected, group_changes,
                                            selected_files=selected_files)
                        check_write_claim()
                        for _, review in approved_changes:
                            store.write_journal.require_available(review.proposal)
                    except ProjectTargetConflict as exc:
                        interrupted = await retire_interrupted(0, exc)
                    except (ProjectProposalError, ProjectReadError) as exc:
                        action = "change group" if group_changes is not None else "file change"
                        raise ExplorationError(exc.code, f"The approved {action} could not start. Check the Workspace and work activity.",
                                               stopped=True) from None
                    for index, (change_call, review) in enumerate(approved_changes):
                        if interrupted:
                            break
                        check_write_claim()
                        if index and store.pause_requested(run_id):
                            break
                        check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                        try:
                            before = await run_local(
                                prepare_project_write_baseline, copy(workspace), protected, checkpoint, review.proposal,
                            )
                        except WorkspaceEvidenceStale as exc:
                            interrupted = await retire_interrupted(index, exc)
                            break
                        check_write_claim()
                        claim = {
                            "run_id": run_id, "conversation_id": conversation.id, "response_id": change_call["response_id"],
                            "call_id": change_call["call_id"], "expected_conversation_version": payload.expected_conversation_version,
                            "expected_execution_revision": claimed_run["execution_revision"],
                        }
                        if index:
                            # Pause may arrive during the preceding result or the local baseline scan.
                            if store.pause_requested(run_id):
                                break
                            check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                            try:
                                store.write_journal.require_available(review.proposal)
                                if store.claim_project_group_member(**claim) != review.proposal:
                                    raise ProjectProposalError("proposal_revision_changed")
                            except ProjectProposalError as exc:
                                check_write_claim()
                                if store.pause_requested(run_id):
                                    break
                                raise ExplorationError(exc.code, "The next approved change could not start. Check the Workspace and work activity.",
                                                       stopped=True) from None
                        tool_event = {
                            "type": "work_progress", "run_id": run_id, "segment_id": claimed_run["execution_segment_id"],
                            "response_id": change_call["response_id"], "call_id": change_call["call_id"],
                            "name": change_call["name"],
                        }
                        yield f"data: {json.dumps({**tool_event, 'phase': 'tool'})}\n\n"
                        check_write_claim()
                        check_exploration_limits(store, run_id, runtime.call_usage_store, limits)
                        try:
                            options = {**claim, "selected_files": selected_files, "check_authority": check_write_claim}
                            if isinstance(review.proposal, PreparedProjectProposal):
                                attempt = await publish_claimed_project_edit(store, workspace, protected, **options)
                            else:
                                attempt = await publish_approved_project_change(store, workspace, protected, review.proposal, **options)
                        except ProjectTargetConflict as exc:
                            interrupted = await retire_interrupted(index, exc)
                            skipped = {**tool_event, "phase": "tool_completed", "failed": True,
                                       "approval_outcome": SKIPPED_AFTER_WORKSPACE_CHANGE, "edit_review_available": True}
                            yield f"data: {json.dumps(skipped)}\n\n"
                            break
                        except (ProjectProposalError, ProjectReadError) as exc:
                            message = (
                                "Helios could not save the file checkpoint. This change was not applied. Check local storage."
                                if exc.code == "project_checkpoint_unavailable" else
                                "The approved file change could not finish. Check the Workspace and work activity."
                            )
                            raise ExplorationError(exc.code, message, stopped=True) from None
                        check_write_claim()
                        failed = attempt.status != "applied"
                        result = attempt.model_result()
                        evidence_error = None
                        if not failed:
                            try:
                                checkpoint = await run_local(
                                    verify_project_write_baseline, copy(workspace), protected, before, attempt,
                                    track_overview=active_saved.get("workspace_overview_sha256") is not None,
                                )
                                if checkpoint.overview_sha256 and before.other_root_entries != checkpoint.other_root_entries:
                                    # Do not accept a concurrent root listing change as part of our own write.
                                    saved_input = store.segment_context(run_id)
                                    if not saved_input or not saved_input.get("workspace_overview_sha256"):
                                        raise WorkspaceEvidenceChanged("The saved Workspace input is unavailable.", issue="saved_input_unavailable")
                                    prior = saved_input.get("workspace_write_overview_sha256") or saved_input["workspace_overview_sha256"]
                                    checkpoint = replace(checkpoint, overview_sha256=prior)
                            except WorkspaceEvidenceChanged as exc:
                                evidence_error = exc
                        check_write_claim()
                        store.tool_result(
                            run_id, attempt.response_id, attempt.call_id, json.dumps(result, ensure_ascii=False), failed=failed,
                            workspace_write=(attempt, checkpoint) if not failed and evidence_error is None else None,
                        )
                        yield f"data: {json.dumps({**tool_event, 'phase': 'tool_completed', 'failed': failed, 'edit_review_available': True, 'write_result': attempt.public_result()})}\n\n"
                        if evidence_error is not None:
                            raise evidence_error
                        if not failed and before.other_entries != checkpoint.other_entries:
                            interrupted = await recheck_surroundings(index, before)
                            check_write_claim()
                            if interrupted:
                                break
                        if attempt.status in {"pending", "needs_recovery"}:
                            raise ExplorationError("project_write_needs_recovery", "The file change needs recovery before work can continue.", stopped=True)
                        if failed and group_changes is not None:
                            raise ExplorationError(f"project_write_{attempt.status}", "The change group stopped at an unapplied member. Check the recorded outcomes.",
                                                   stopped=True)
                recheck, refresh_live = (work_workspace_checks(store, run_id, workspace, verified=checkpoint)
                                         if saved.get("workspace_authority") is not None else (None, None))
                explorer = ProjectExplorer(
                    request_ai, runtime.work_run_store, run_id, workspace,
                    prepare_input=inputs, check_authority=authority, policy=policy,
                    tools=active_tools.functions, instructions=active_tools.instructions,
                    visual_tokens=active_saved.get("visual_tokens", 0), limits=limits,
                    protected=project_protected_paths(), resumed=True,
                    on_assessment=assess_input,
                    recheck_evidence=recheck, refresh_evidence=refresh_live,
                )
                async with aclosing(explorer.stream(profile_id, approved_read=approved_read, interrupted=interrupted)) as source:
                    async for event in source:
                        if event["type"] == "done":
                            completed = True
                            continue
                        event["segment_id"] = explorer.segment_id
                        if event["type"] == "delta":
                            final_delta = event
                            continue
                        if current_assessment is not None and current_assessment != reported_assessment:
                            reported_assessment = dict(current_assessment)
                            yield f"data: {json.dumps({'type': 'context_policy', **current_assessment})}\n\n"
                            if current_assessment["warning"]:
                                yield f"data: {json.dumps({'type': 'context_warning', 'code': 'context_estimate_exceeded', 'message': 'The estimated input exceeds the selected input budget. This request is allowed in warning mode.'})}\n\n"
                        if event["type"] == "work_output" and "delta" in event:
                            # A model's text is only classified as a tool update or final answer at completion.
                            continue
                        at_boundary = event["type"] in {"paused", "approval_required"}
                        if at_boundary:
                            close_work_boundary(operation, conversation, event)
                        yield f"data: {json.dumps(event)}\n\n"
                        if at_boundary:
                            return
                if not completed or final_delta is None:
                    raise RuntimeError("Resumed work ended without a saved boundary.")
                authority()
                message = runtime.conversation_manager.adopt_run_reply(
                    conversation, run_id, runtime.work_run_store,
                    expected_messages=request_messages,
                    user_attachment_sources=saved.get("message_attachment_sources", saved.get("attachment_sources")),
                )
                background_tasks.add_task(
                    request_memory.compact_if_needed, conversation,
                    profile_id=profile_id, summary_policy=resume_memory_policy,
                )
                yield f"data: {json.dumps(final_delta)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'run_id': run_id, 'created_at': message.created_at.isoformat(), 'response_metadata': response_display_metadata(run_id, conversation.id)})}\n\n"
            except (ContextChangedError, ContextBudgetExceeded, ExplorationError, ProviderFailure) as exc:
                code = getattr(exc, "code", None) or (
                    "input_policy_blocked" if isinstance(exc, ContextBudgetExceeded) else "authority_changed"
                )
                error = (exc.detail() if isinstance(exc, (ProviderFailure, WorkspaceEvidenceChanged))
                         else {"code": code, "message": str(exc)})
                try:
                    current = store.get(run_id, conversation.id)
                    same_boundary = all(current.get(key) == run.get(key) for key in (
                        "execution_segment_id", "execution_revision", "checkpoint_revision",
                    ))
                    owned = owns_claim(current)
                    stop_saved_pause = (
                        not claimed and same_boundary and isinstance(exc, ContextChangedError)
                        and current["status"] == "paused"
                    )
                    if (owned and current["status"] in ACTIVE_STATES) or stop_saved_pause:
                        status = "stopped" if isinstance(exc, (ContextChangedError, ContextBudgetExceeded)) or (
                            isinstance(exc, ExplorationError) and exc.stopped
                        ) else "failed"
                        store.finish(run_id, status, reason=code)
                    if owned or stop_saved_pause:
                        store.record_failure(run_id, error)
                except Exception as storage_error:
                    logger.warning("Could not retain continuation outcome (error_type=%s)", type(storage_error).__name__)
                yield failure_packet(error)
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {
                    "code": "handoff_conflict", "message": str(exc.detail),
                }
                yield failure_packet(detail)
            except Exception as exc:
                logger.error("Resumed work failed (error_type=%s)", type(exc).__name__)
                try:
                    current = store.get(run_id, conversation.id)
                    if owns_claim(current) and current["status"] in ACTIVE_STATES:
                        store.finish(run_id, "failed", reason="request_failed")
                except Exception as storage_error:
                    logger.warning("Could not finalize resumed work (error_type=%s)", type(storage_error).__name__)
                yield failure_packet({
                    "code": "request_failed", "message": "Saved work could not finish. Recorded usage is retained.",
                })
            finally:
                try:
                    current = runtime.work_run_store.get(run_id)
                    if owns_claim(current) and current["status"] in ACTIVE_STATES:
                        runtime.work_run_store.finish(run_id, "cancelled", reason="request_closed")
                except Exception as exc:
                    logger.error("Could not finalize resumed work (error_type=%s)", type(exc).__name__)
                finally:
                    operation.close()

        return ChatStreamingResponse(
            events(), operation=operation, media_type="text/event-stream",
            background=background_tasks,
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except (ContextChangedError, RecoveryError, AttachmentError) as exc:
        if operation is not None:
            operation.close()
        current = None
        if run is not None:
            try:
                current = runtime.work_run_store.get(run_id)
            except (WorkContextUnavailableError, sqlite3.Error, KeyError):
                current = None
        same_pause = current is not None and current["status"] == "paused" and all(
            current.get(key) == run.get(key) for key in (
                "execution_segment_id", "execution_revision", "checkpoint_revision",
            )
        )
        if isinstance(exc, WorkspaceEvidenceChanged):
            detail = exc.detail()
            if same_pause:
                detail["message"] += " The run is still paused. Discard it to start from the current Workspace."
            raise HTTPException(status_code=409, detail=detail) from None
        if approval is not None:
            raise HTTPException(status_code=getattr(exc, "status", getattr(exc, "status_code", 409)), detail={
                "code": getattr(exc, "code", None) or "approval_context_changed", "message": str(exc),
            }) from None
        if (same_pause and isinstance(exc, (ContextChangedError, AttachmentError))
                and (conversation.version != run["base_version"]
                     or payload.expected_conversation_version == conversation.version)):
            try:
                runtime.work_run_store.finish(run_id, "stopped", reason="resume_context_changed")
            except (WorkContextUnavailableError, sqlite3.Error):
                logger.warning("Could not stop paused work after context change (run_id=%s)", run_id)
        code = ("work_context_unavailable"
                if isinstance(exc, WorkContextUnavailableError) and current is None
                else "resume_context_changed")
        raise HTTPException(status_code=getattr(exc, "status", getattr(exc, "status_code", 409)), detail={
            "code": code, "message": str(exc),
        }) from None
    except BaseException:
        if operation is not None:
            operation.close()
        raise


@router.get("/api/conversations/{conversation_id}/work-runs")
async def work_history(conversation_id: str, before: int | None = None):
    """Return lightweight saved work, including unsuccessful and replaced attempts."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    try:
        page = runtime.work_run_store.history(
            conversation_id, before=before, messages=conversation.messages,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    adopted = {
        message.run_id for message in conversation.messages if message.run_id
    }
    for run in page["runs"]:
        run["adopted"] = run["id"] in adopted
        run["usage"] = runtime.work_run_store.usage(run["id"], runtime.call_usage_store)
    try:
        page["paused_run"] = paused_work_metadata(conversation)
        page["approval_run"] = approval_work_metadata(conversation)
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return page


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}")
async def work_activity(conversation_id: str, run_id: str, response: Response, offset: int = 0):
    """Return one bounded activity page, including display-safe write results."""
    headers = {"Cache-Control": "no-store"}
    runtime = current_runtime()
    run = require_work_run(conversation_id, run_id, error_headers=headers)
    conversation = runtime.conversation_manager.get(conversation_id)
    try:
        page = runtime.work_run_store.activity(run_id, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc), headers=headers) from exc
    for step in page["steps"]:
        if step["kind"] == "model":
            step["record"] = runtime.call_usage_store.get_record(step["call_id"])
    response.headers.update(headers)
    return {
        **page, "run": runtime.work_run_store.public_metadata(
            run, messages=conversation.messages,
        ),
        "usage": runtime.work_run_store.usage(run_id, runtime.call_usage_store),
    }


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/evidence")
async def work_evidence(
    conversation_id: str, run_id: str, response_id: str, call_id: str,
    segment_id: str | None = Query(default=None, min_length=1),
):
    """Open exact persisted evidence without reading current files or starting tools."""
    runtime = current_runtime()
    headers = {"Cache-Control": "no-store"}
    require_work_run(conversation_id, run_id, error_headers=headers)
    try:
        result = runtime.work_run_store.evidence(run_id, response_id, call_id, segment_id=segment_id)
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=404, detail=str(exc), headers=headers) from exc
    return JSONResponse(result, headers=headers)


def require_project_write_attempt(
    conversation_id: str, run_id: str, segment_id: str, response_id: str, call_id: str, headers: dict[str, str],
    *, undo_id: str | None = None,
) -> ProjectWriteAttempt:
    """Require the saved conversation and exact approved change that owns the attempt."""
    run = require_work_run(conversation_id, run_id, error_headers=headers)
    store = current_runtime().work_run_store
    attempt = store.write_attempt(run, segment_id, response_id, call_id)
    if attempt is not None and undo_id is not None:
        attempt = store.write_journal.find_undo(attempt.id, attempt_id=undo_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="Workspace write attempt not found.", headers=headers)
    return attempt


def project_write_workspace(conversation_id: str) -> WorkspaceService | None:
    """Resolve the saved conversation and its current Workspace access."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    return runtime.conversation_workspaces.for_conversation(conversation) if conversation is not None else None


def retry_released_checkpoints(conversation_id: str) -> None:
    """Recheck branch eligibility after a durable decision without changing its result on failure."""
    manager = current_runtime().conversation_manager
    owner = manager.get(conversation_id)
    if manager.checkpoint_references is not None:
        try:
            if owner is None:
                manager.checkpoint_references.reclaim_deleted(conversation_id)
            else:
                manager.checkpoint_references.reclaim(owner)
        except sqlite3.Error:
            logger.warning("File checkpoint reclamation deferred after a Workspace decision.")


def project_undo_edit_review(attempt: ProjectWriteAttempt) -> dict | None:
    """Resolve the sealed edit review for the original model write, when required."""
    if attempt.kind != "edit":
        return None
    return current_runtime().work_run_store.evidence(
        attempt.run_id, attempt.response_id, attempt.call_id, segment_id=attempt.segment_id,
    ).get("edit_review")


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/write-undo")
async def get_write_undo(
    conversation_id: str, run_id: str, request: Request,
    segment_id: Annotated[str, Query(min_length=1)], response_id: Annotated[str, Query(min_length=1)],
    call_id: Annotated[str, Query(min_length=1)],
):
    """Prepare an inverse review for the exact saved write without authorizing publication."""
    headers = {"Cache-Control": "no-store"}
    store = current_runtime().work_run_store
    try:
        attempt = require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers)
        edit_review = project_undo_edit_review(attempt)
        review = await until_disconnect(
            request, review_project_undo, store.write_journal, attempt,
            lambda: project_write_workspace(conversation_id), project_protected_paths(), edit_review=edit_review,
        )
        if require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers) != attempt:
            raise ProjectProposalError("project_undo_unavailable")
        if project_undo_edit_review(attempt) != edit_review:
            raise ProjectProposalError("project_undo_review_unavailable")
    except WorkContextUnavailableError:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": "project_undo_review_unavailable", "message": "The saved edit review could not be verified.",
        }) from None
    except (ProjectProposalError, ProjectReadError) as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": "The Workspace change could not be reviewed for undo.",
        }) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": "The undo review could not be verified. Try again.",
        }) from None
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from None
    return JSONResponse(review.public_result(), headers=headers)


@router.post("/api/conversations/{conversation_id}/work-runs/{run_id}/write-undo")
async def decide_write_undo(
    conversation_id: str, run_id: str, payload: ProjectWriteUndoRequest, request: Request,
    segment_id: Annotated[str, Query(min_length=1)], response_id: Annotated[str, Query(min_length=1)],
    call_id: Annotated[str, Query(min_length=1)],
):
    """Execute a fresh user-approved inverse once and return its durable local receipt."""
    headers = {"Cache-Control": "no-store"}
    runtime = current_runtime()
    journal = runtime.work_run_store.write_journal

    async def apply() -> ProjectWriteAttempt:
        """Serialize recovery and inverse decisions while retaining conversation ownership."""
        async with runtime.project_write_recovery_lock:
            source = require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers)
            previous = journal.find_undo(source.id, revision=payload.expected_revision)
            if previous is not None:
                return previous
            require_idle_conversation(conversation_id)
            require_resolved_work_wait(conversation_id)
            workspace = project_write_workspace(conversation_id)
            if workspace is None or workspace.root is None:
                raise ProjectProposalError("project_undo_target_changed")
            require_workspace_idle(workspace)
            operation = runtime.context_recovery.begin(conversation_id)
            try:
                operation.release_workspace = claim_workspace(workspace)
                protected = project_protected_paths()
                binding = runtime.conversation_workspaces.binding(workspace)
                edit_review = project_undo_edit_review(source)

                def check_authority() -> None:
                    """Recheck the exact owner, Workspace and historical review immediately before reservation."""
                    current = project_write_workspace(conversation_id)
                    if (operation.closed or current is None
                            or runtime.conversation_workspaces.binding(current) != binding):
                        raise ProjectProposalError("project_undo_target_changed")
                    if require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers) != source:
                        raise ProjectProposalError("project_undo_unavailable")
                    if project_undo_edit_review(source) != edit_review:
                        raise ProjectProposalError("project_undo_review_unavailable")

                review = await review_project_undo(
                    journal, source, lambda: project_write_workspace(conversation_id), protected, edit_review=edit_review,
                )
                if review.revision != payload.expected_revision:
                    raise ProjectProposalError("project_undo_review_changed")
                check_authority()
                return await publish_project_undo(journal, review, workspace, protected, check_authority=check_authority)
            finally:
                operation.close()

    try:
        result = await until_disconnect(request, apply)
        public_result = journal.public_undo_result(result)
        if result.kind == "restore" and result.status == "applied":
            retry_released_checkpoints(result.conversation_id)
    except WorkContextUnavailableError:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": "project_undo_review_unavailable", "message": "The saved edit review could not be verified.",
        }) from None
    except (ProjectProposalError, ProjectReadError, RecoveryError) as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": "The Workspace change could not be undone. Reload the saved review or result.",
        }) from None
    except sqlite3.Error:
        logger.warning("Could not confirm a Workspace undo outcome.")
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": "The undo outcome could not be confirmed. Check the saved result.",
        }) from None
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from None
    return JSONResponse({"result": public_result}, headers=headers)


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/write-undo/result")
async def get_write_undo_result(
    conversation_id: str, run_id: str,
    segment_id: Annotated[str, Query(min_length=1)], response_id: Annotated[str, Query(min_length=1)],
    call_id: Annotated[str, Query(min_length=1)],
    revision: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
):
    """Retrieve the latest linked result or the receipt for a specific approved review."""
    headers = {"Cache-Control": "no-store"}
    try:
        source = require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers)
        journal = current_runtime().work_run_store.write_journal
        result = journal.find_undo(source.id, revision=revision)
        public_result = journal.public_undo_result(result) if result is not None else None
    except ProjectProposalError as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": "The saved undo result could not be verified.",
        }) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": "The saved undo result could not be loaded. Try again.",
        }) from None
    if result is None:
        raise HTTPException(status_code=404, headers=headers, detail="Workspace undo result not found.")
    return JSONResponse({"result": public_result}, headers=headers)


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/write-recovery")
async def get_write_recovery(
    conversation_id: str, run_id: str, request: Request,
    segment_id: Annotated[str, Query(min_length=1)], response_id: Annotated[str, Query(min_length=1)],
    call_id: Annotated[str, Query(min_length=1)],
    undo_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
):
    """Review the current recovery choices without recording a decision."""
    headers = {"Cache-Control": "no-store"}
    try:
        attempt = require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers, undo_id=undo_id)
        review = await until_disconnect(
            request, review_project_write_recovery, current_runtime().work_run_store.write_journal,
            attempt, lambda: project_write_workspace(conversation_id), project_protected_paths(),
        )
        if require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers, undo_id=undo_id) != attempt:
            raise ProjectProposalError("project_write_recovery_changed")
    except (ProjectProposalError, ProjectReadError) as exc:
        raise HTTPException(status_code=409, detail={
            "code": exc.code, "message": "The Workspace write could not be reviewed. Reload its saved result.",
        }, headers=headers) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": "The recovery review could not be verified. Try again.",
        }) from None
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from None
    return JSONResponse(review.public_result(), headers=headers)


@router.post("/api/conversations/{conversation_id}/work-runs/{run_id}/write-recovery")
async def decide_write_recovery(
    conversation_id: str, run_id: str, payload: ProjectWriteRecoveryRequest,
    segment_id: Annotated[str, Query(min_length=1)], response_id: Annotated[str, Query(min_length=1)],
    call_id: Annotated[str, Query(min_length=1)],
    undo_id: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
):
    """Revalidate the reviewed state before acting on a saved Workspace write."""
    headers = {"Cache-Control": "no-store"}
    runtime = current_runtime()
    journal = runtime.work_run_store.write_journal

    def workspace_for() -> WorkspaceService | None:
        """Resolve only the conversation's current Workspace."""
        return project_write_workspace(conversation_id)

    try:
        async with runtime.project_write_recovery_lock:
            attempt = require_project_write_attempt(conversation_id, run_id, segment_id, response_id, call_id, headers, undo_id=undo_id)
            workspace = workspace_for()
            if workspace is not None:
                require_workspace_idle(workspace)
            operation = runtime.context_recovery.begin(conversation_id)
            try:
                if workspace is not None:
                    operation.release_workspace = claim_workspace(workspace)
                protected = project_protected_paths()
                review = await review_project_write_recovery(journal, attempt, workspace_for, protected)
                result = await decide_project_write_recovery(
                    journal, review, payload.action, payload.expected_revision, workspace_for, protected,
                )
                retry_released_checkpoints(result.conversation_id)
            finally:
                operation.close()
    except (ProjectProposalError, ProjectReadError, RecoveryError) as exc:
        raise HTTPException(status_code=409, detail={
            "code": exc.code, "message": "The recovery action could not be completed. Reload the review before trying again.",
        }, headers=headers) from None
    except sqlite3.Error:
        logger.warning("Could not confirm a Workspace write recovery outcome.")
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": "The recovery outcome could not be confirmed. Reload the review to check the saved result.",
        }) from None
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from None
    return JSONResponse({"result": result.public_undo_result() if result.undo_of is not None else result.public_result()}, headers=headers)


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/proposal")
async def work_proposal(
    conversation_id: str, run_id: str, request: Request,
    revision: Annotated[int | None, Query(ge=1, lt=2 ** 63)] = None,
):
    """Read one adopted proposal and return the exact review hunks for an explicit revision."""
    headers = {"Cache-Control": "no-store"}
    run = require_work_run(conversation_id, run_id, error_headers=headers)
    runtime = current_runtime()
    manager = runtime.conversation_manager
    store = runtime.work_run_store
    conversation = manager.get(conversation_id)
    try:
        saved = store.project_proposal(run, conversation.messages, revision=revision)
    except ProjectProposalError as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": "The saved proposal could not be verified.",
        }) from None
    if saved is None:
        raise HTTPException(status_code=404, headers=headers, detail="Saved proposal not found.")
    operation = saved["change_set"].operations[0]
    base = operation.base
    freshness, reason = "historical", "source_changed"
    if store.proposal_matches_branch(run, conversation.messages):
        workspace = runtime.conversation_workspaces.for_conversation(conversation)
        binding = runtime.conversation_workspaces.binding(workspace)
        freshness, reason = await until_disconnect(
            request, run_local, proposal_freshness, base, copy(workspace), project_protected_paths(),
        )
        if not manager.is_active(conversation):
            raise HTTPException(status_code=404, headers=headers, detail="Saved proposal not found.")
        require_work_run(conversation_id, run_id, error_headers=headers)
        if not store.proposal_matches_branch(run, conversation.messages):
            freshness, reason = "historical", "source_changed"
        elif binding != runtime.conversation_workspaces.binding(workspace):
            freshness, reason = "stale", "workspace_changed"
    diff = operation.diff
    return JSONResponse({
        "run_id": run_id, "revision": saved["revision"], "created_at": saved["created_at"],
        "review_sha256": saved["review_sha256"], "path": base.path,
        "workspace_name": Path(base.workspace[0]).name or "Workspace",
        "status": freshness, "reason": reason,
        "added_lines": diff["added_lines"], "removed_lines": diff["removed_lines"],
        **({"hunks": diff["hunks"]} if revision is not None else {}),
    }, headers=headers)


@router.get("/api/conversations/{conversation_id}/work-runs/{run_id}/change-review")
async def work_change_review(
    conversation_id: str, run_id: str,
    approval_revision: Annotated[int, Query(ge=1, lt=2 ** 63)],
    proposal_revision: Annotated[int, Query(ge=1, lt=2 ** 63)],
):
    """Return the exact pending file-change review without exercising approval authority."""
    headers = {"Cache-Control": "no-store"}
    run = require_work_run(conversation_id, run_id, error_headers=headers)
    runtime = current_runtime()
    store = runtime.work_run_store
    conversation = runtime.conversation_manager.get(conversation_id)
    try:
        group = store.pending_project_group_review(run, approval_revision=approval_revision, proposal_revision=proposal_revision)
        review = (group.reviews[0] if group is not None else store.pending_project_change_review(
            run, approval_revision=approval_revision, proposal_revision=proposal_revision,
        ))
    except ProjectProposalError as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": "The pending change review could not be verified.",
        }) from None
    except WorkContextUnavailableError:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": "proposal_data_unavailable", "message": "The pending change review could not be verified.",
        }) from None
    if review is None:
        raise HTTPException(status_code=404, headers=headers, detail="Pending change review not found.")
    base = review.proposal.base

    def check_review_context() -> None:
        """Verify the conversation branch and Workspace binding still match the saved review."""
        workspace = conversation.workspace
        message = store.message_link(run, conversation.messages)
        if (conversation.version != run["base_version"] or message["user_index"] is None
                or message["assistant_index"] is not None
                or (workspace.session_id, workspace.revision) != base.workspace[1:3]
                or not base.matches_saved_scope(workspace.root, workspace.read_options)):
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": "approval_context_changed", "message": "The conversation or Workspace changed since this review.",
            })

    check_review_context()
    # Offer reassessment only for a verified change in the current segment's metadata.
    # The decision still checks the full evidence, prior writes and exact approval pair.
    changed = False
    snapshot = run.get("snapshot")
    if isinstance(snapshot, dict) and workspace_edit_granted(snapshot):
        try:
            saved = store.segment_context(run_id, run["execution_segment_id"]) or {}
            fingerprint = saved.get("workspace_fingerprint")
            authority = saved.get("workspace_authority")
            if all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                   for value in (fingerprint, authority)):
                current = await run_local(
                    require_workspace_authority, copy(runtime.conversation_workspaces.for_conversation(conversation)),
                    project_protected_paths(), {"workspace_authority": authority, "workspace_fingerprint": fingerprint},
                )
                changed = not current.matches_manifest(fingerprint)
        except ContextChangedError:
            # An unavailable scan must not prevent reviewing or denying the saved request.
            pass
        if not runtime.conversation_manager.is_active(conversation):
            raise HTTPException(status_code=404, headers=headers, detail="Pending change review not found.")
        if require_work_run(conversation_id, run_id, error_headers=headers) != run:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": "approval_conflict", "message": "The pending approval changed. Reload the run.",
            })
        check_review_context()
    details = ({"operations": [{"operation": project_operation_kind(member.proposal), **project_review_fields(member.proposal)}
                               for member in group.reviews]}
               if group is not None else project_review_fields(review.proposal))
    return JSONResponse({
        "run_id": run_id, "revision": proposal_revision, "approval_revision": approval_revision,
        "approval_expires_at": run["approval_expires_at"], "created_at": review.created_at,
        "review_sha256": review.identity["sha256"],
        "workspace_name": Path(base.workspace[0]).name or "Workspace", "status": "waiting_approval",
        **details, **({"workspace_changed": True} if changed else {}),
    }, headers=headers)


def remove_saved_conversation(conversation_id: str, *, reviewed_revision: str | None = None) -> set[str] | None:
    """Delete the transcript and release its live references synchronously."""
    runtime = current_runtime()
    conversation = runtime.conversation_manager.get(conversation_id)
    if conversation is None:
        return None
    candidates = {
        source["attachment_id"] for message in conversation.messages
        for source in message.attachment_sources if source["source"] == "upload"
    }

    def check_reviewed_file() -> None:
        """Recheck the selected transcript inside the store's deletion guard."""
        if reviewed_revision is not None:
            path, expected = runtime.conversation_manager.saved_transcript(conversation_id)
            require_reviewed_transcript(path, expected, reviewed_revision)

    if not runtime.conversation_manager.delete(
        conversation_id, before_unlink=check_reviewed_file if reviewed_revision is not None else None,
    ):
        return None
    runtime.memory_service.background_updates.publish(conversation_id, "idle")
    runtime.conversation_workspaces.forget(conversation_id)
    runtime.context_recovery.forget_conversation(conversation_id)
    try:
        runtime.work_run_store.forget_conversation(conversation_id)
    except (sqlite3.Error, WorkContextUnavailableError):
        logger.exception("Could not release work checkpoints after deleting conversation: %s", conversation_id)
    return candidates


@router.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a conversation from memory and disk, reporting storage failures."""
    require_idle_conversation(conversation_id)
    try:
        candidates = remove_saved_conversation(conversation_id)
    except OSError:
        logger.exception("Could not delete conversation: %s", conversation_id)
        raise HTTPException(
            status_code=500, detail="Could not delete conversation from disk."
        )
    if candidates is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    await collect_attachments(candidates)
    return {"deleted": True}


def checked_rewind_scope(conversation_id: str, message_index: int, payload: RewindReviewRequest):
    """Bind review and execution to the same saved prompt and work history."""
    runtime = current_runtime()
    manager = runtime.conversation_manager
    conversation = manager.get(conversation_id)
    headers = {"Cache-Control": "no-store"}
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.", headers=headers)
    changed = HTTPException(status_code=409, headers=headers, detail={
        "code": "conversation_changed", "message": "The conversation changed. Reload it before reviewing.",
    })
    if (conversation.version != payload.expected_conversation_version
            or not 0 <= message_index < len(conversation.messages)
            or not manager.matches_saved_transcript(conversation)):
        raise changed
    message = conversation.messages[message_index]
    if (message.role != "user" or message.turn_id != payload.turn_id
            or message.created_at.isoformat() != payload.created_at
            or sha256(message.content.encode()).hexdigest() != payload.content_sha256):
        raise changed
    try:
        review = review_rewind(runtime.work_run_store, conversation, message_index)
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "rewind_review_unavailable", "message": "Could not verify the saved work history.",
        }) from None
    if not manager.matches_saved_transcript(conversation):
        raise changed
    return conversation, review


@router.post("/api/conversations/{conversation_id}/messages/{message_index}/rewind-review")
async def review_conversation_rewind(conversation_id: str, message_index: int, payload: RewindReviewRequest):
    """Review the inclusive suffix without reserving a rewind or opening Workspace files."""
    _, review = checked_rewind_scope(conversation_id, message_index, payload)
    return JSONResponse(review, headers={"Cache-Control": "no-store"})


@router.post("/api/conversations/{conversation_id}/messages/{message_index}/rewind-file-plan")
async def review_conversation_files(
    conversation_id: str, message_index: int, payload: ReviewedRewindRequest, request: Request,
):
    """Preview verified net file changes without acquiring a write reservation."""
    headers = {"Cache-Control": "no-store"}

    def verify():
        """Reject stale requests before reading files and before returning the preview."""
        _, scope = checked_rewind_scope(conversation_id, message_index, payload)
        if scope["revision"] != payload.expected_revision:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": "rewind_review_changed", "message": "Review the affected turns again.",
            })
        return scope

    scope = verify()
    try:
        plan = await until_disconnect(
            request, review_file_plan, current_runtime().work_run_store.write_journal, scope,
            lambda: project_write_workspace(conversation_id), project_protected_paths(),
        )
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **headers}
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "rewind_review_unavailable", "message": "Could not verify the saved work history.",
        }) from None
    verify()
    return JSONResponse(plan, headers=headers)


@router.post("/api/conversations/{conversation_id}/messages/{message_index}/rewind")
async def rewind_conversation(
    conversation_id: str, message_index: int, payload: ConversationRewindRequest, request: Request,
):
    """Restore the reviewed branch and optionally its verified Workspace files."""
    runtime = current_runtime()
    headers = {"Cache-Control": "no-store"}

    def verify():
        """Repeat all branch and activity checks after any asynchronous file checks."""
        conversation, review = checked_rewind_scope(conversation_id, message_index, payload)
        if review["revision"] != payload.expected_revision:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": "rewind_review_changed", "message": "Review the affected turns again.",
            })
        blocker = conversation_cleanup_blocker(conversation_id)
        if blocker:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": blocker, "message": "Resolve the pending conversation activity before undoing turns.",
            })
        return conversation

    if not payload.replace_draft:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": "draft_confirmation_required", "message": "Confirm replacement of the current draft.",
        })
    journal = runtime.work_run_store.write_journal
    identity = rewind_execution.fingerprint([conversation_id, str(payload.operation_id)])
    request_hash = rewind_execution.fingerprint([message_index, payload.model_dump(mode="json")])

    def progress():
        """Include verified outcomes when a failed request can still read its journal."""
        if payload.operation_id:
            try:
                return {"rewind": rewind_execution.receipt(journal, identity, request_hash)}
            except (sqlite3.Error, ProjectProposalError):
                pass
        return {}

    def existing_receipt():
        """Return an idempotent response when this exact rewind request already started."""
        if not payload.operation_id:
            return None
        previous = rewind_execution.receipt(journal, identity, request_hash)
        if not previous:
            return None
        return JSONResponse({"rewind": previous}, headers=headers,
                            status_code=200 if previous["state"] == "completed" else 409)

    if payload.operation_id:
        try:
            saved = existing_receipt()
        except sqlite3.Error:
            raise HTTPException(status_code=503, headers=headers, detail={
                "code": "rewind_unavailable", "message": "Could not read the saved rewind request.",
            }) from None
        except ProjectProposalError as exc:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": exc.code, "message": "The saved rewind request could not be verified.",
            }) from None
        if saved is not None:
            return saved
    conversation = verify()
    prompt = conversation.messages[message_index]
    sources = prompt.attachment_sources
    available, unavailable = [], []
    draft_id = str(uuid4())
    store = runtime.attachment_store
    leased = False
    committed = False
    try:
        if sources:
            attachments = copy(runtime.attachment_service)
            workspace = copy(resolve_workspace(conversation_id))
            attachments.workspace = workspace
            available, unavailable = await until_disconnect(request, run_local, attachments.draft_sources, sources)
            if (saved := existing_receipt()) is not None:
                return saved
            conversation = verify()
            if any(source["source"] == "workspace" for source in sources):
                require_workspace_revision(workspace.revision, workspace.session_id, resolve_workspace(conversation_id))
            uploads = [source["attachment_id"] for source in available if source["source"] == "upload"]
            if uploads:
                store.replace_draft(draft_id, uploads)
                leased = True

        def commit():
            """Save once and retain the draft lease if receipt settlement fails."""
            nonlocal committed
            committed = runtime.conversation_manager.rewind_to_prompt(
                conversation, message_index, payload.expected_conversation_version,
            )
            if committed:
                runtime.context_recovery.forget_conversation(conversation_id)
            return committed

        result = {}
        if payload.operation_id:
            async with runtime.project_write_recovery_lock:
                if (saved := existing_receipt()) is not None:
                    return saved
                conversation = verify()
                _, scope = checked_rewind_scope(conversation_id, message_index, payload)
                selected = project_write_workspace(conversation_id)
                if selected is None or selected.root is None:
                    raise ProjectProposalError("workspace_changed")
                require_workspace_idle(selected)
                binding = runtime.conversation_workspaces.binding(selected)
                operation = runtime.context_recovery.begin(conversation_id)
                try:
                    operation.release_workspace = claim_workspace(selected)

                    def check_authority(*, initial=False, final=False):
                        """Keep the original transcript and Workspace binding throughout publication."""
                        current = project_write_workspace(conversation_id)
                        if initial or final:
                            _, latest = checked_rewind_scope(conversation_id, message_index, payload)
                            if latest["reasons"] or (initial and latest != scope):
                                raise ProjectProposalError("rewind_review_changed")
                        if (operation.closed or current is None or runtime.conversation_workspaces.binding(current) != binding
                                or conversation.version != payload.expected_conversation_version
                                or not runtime.conversation_manager.matches_saved_transcript(conversation)):
                            raise ProjectProposalError("conversation_changed")

                    async def refresh_draft():
                        """Recheck attachments that file restoration may have removed or brought back."""
                        nonlocal available, unavailable
                        if sources:
                            available, unavailable = await run_local(attachments.draft_sources, sources)
                            if [item["attachment_id"] for item in available if item["source"] == "upload"] != uploads:
                                raise OSError("Draft uploads changed during file restoration.")

                    result["rewind"] = await rewind_execution.execute_rewind(
                        journal, scope, payload.expected_file_revision, identity, request_hash,
                        rewind_execution.prefix_hash(conversation, message_index, conversation.version + 1),
                        lambda: project_write_workspace(conversation_id), project_protected_paths(),
                        project_undo_edit_review, check_authority, refresh_draft, commit,
                    )
                finally:
                    operation.close()
        else:
            commit()
        if not committed:
            raise HTTPException(status_code=409, headers=headers, detail={
                "code": "conversation_changed", "message": "Reload the conversation and review it again.",
            })
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **headers}
        raise
    except (ProjectProposalError, ProjectReadError, WorkContextUnavailableError, RecoveryError) as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": getattr(exc, "code", "rewind_unavailable"),
            "message": "Could not complete file restoration. Check the recorded changes before continuing.",
            **progress(),
        }) from None
    except (OSError, sqlite3.Error, AttachmentError) as exc:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "rewind_unavailable", "message": "Could not save the restored conversation and draft.",
            **progress(),
        }) from exc
    finally:
        if leased and not committed:
            try:
                store.replace_draft(draft_id, [], close=True)
            except (OSError, sqlite3.Error, AttachmentError):
                logger.exception("Could not release temporary rewind draft for %s", conversation_id)
    return JSONResponse({
        **result, "conversation": conversation.to_dict(),
        "draft": {"draft_id": draft_id, "content": prompt.content, "attachment_sources": available,
                  "unavailable_indices": unavailable},
    }, headers=headers)


@router.patch("/api/conversations/{conversation_id}/messages/{message_index}")
async def edit_message(
    conversation_id: str, message_index: int, payload: EditMessageRequest
):
    """Edit a user message and return the truncated conversation branch."""
    runtime = current_runtime()
    require_idle_conversation(conversation_id)
    require_resolved_work_wait(conversation_id)
    if payload.expected_conversation_version is not None:
        current = runtime.conversation_manager.get(conversation_id)
        if current is not None and current.version != payload.expected_conversation_version:
            raise HTTPException(status_code=409, detail={
                "code": "conversation_changed",
                "message": "The conversation changed. Reload it before editing this message.",
            })
    try:
        conversation = runtime.conversation_manager.edit_user_message(
            conversation_id, message_index, payload.content
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conversation.to_dict()


async def until_disconnect(request, action, *args, **kwargs):
    """Cancel preparation on disconnect and join its local workers before returning."""
    if request is None:
        return await action(*args, **kwargs)
    result = None
    failure = None
    disconnected = False
    async with anyio.create_task_group() as tasks:
        async def watch_disconnect():
            """Observe the consumed request body until preparation hands off the connection."""
            nonlocal disconnected
            while True:
                event = await request.receive()
                if event["type"] == "http.disconnect":
                    disconnected = True
                    tasks.cancel_scope.cancel()
                    return

        tasks.start_soon(watch_disconnect)
        try:
            await anyio.lowlevel.checkpoint()
            result = await action(*args, **kwargs)
            await anyio.lowlevel.checkpoint()
        except Exception as exc:
            failure = exc
        finally:
            tasks.cancel_scope.cancel()
    if disconnected:
        if isinstance(result, StreamingResponse):
            await result.body_iterator.aclose()
        raise HTTPException(status_code=499, detail="Request cancelled.")
    if failure is not None:
        raise failure
    return result


def resolve_workspace(
    conversation_id: str | None = None, session_id: str | None = None,
) -> WorkspaceService:
    """Resolve explicit conversation or browser draft scope before interpreting paths."""
    runtime = current_runtime()
    if conversation_id is not None:
        conversation = runtime.conversation_manager.get(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        return runtime.conversation_workspaces.for_conversation(conversation)
    if session_id is None or session_id == runtime.workspace_service.session_id:
        return runtime.workspace_service
    draft = runtime.conversation_workspaces.draft(session_id)
    if draft is None:
        raise HTTPException(status_code=409, detail={
            "code": "workspace_draft_unavailable",
            "message": "This workspace draft expired. Open a new chat or reopen the saved conversation.",
        })
    if draft.conversation_id is not None:
        return resolve_workspace(draft.conversation_id)
    return draft.workspace


def require_workspace_root(
    root, revision: int | None = None, workspace: WorkspaceService | None = None,
) -> None:
    """Reject local results prepared for a workspace that is no longer selected."""
    if workspace is None:
        workspace = current_runtime().workspace_service
    if (
        workspace.root != root
        or (revision is not None and workspace.revision != revision)
    ):
        raise HTTPException(status_code=409, detail={
            "code": "attachment_workspace_changed",
            "message": "Workspace changed while preparing this request. Try again.",
        })


def require_workspace_revision(
    revision: int | None, session_id: str | None = None,
    workspace: WorkspaceService | None = None,
) -> None:
    """Reject stale browser references even after a folder is selected again."""
    if workspace is None:
        workspace = current_runtime().workspace_service
    require_workspace_root(workspace.root, revision, workspace)
    if session_id is not None and workspace.session_id != session_id:
        raise HTTPException(status_code=409, detail={
            "code": "attachment_workspace_changed",
            "message": "Workspace session changed. Refresh the Workspace and select project input again.",
        })


def require_selected_workspace(workspace: WorkspaceService) -> None:
    """Require an explicit folder before interpreting project-relative input."""
    if workspace.root is None:
        raise HTTPException(status_code=400, detail={
            "code": "workspace_not_selected",
            "message": "Choose a Workspace folder before using project files or folder structure.",
        })
    if not workspace.is_available():
        raise HTTPException(status_code=409, detail={
            "code": "workspace_unavailable",
            "message": "The saved Workspace folder is unavailable. Choose an existing folder or disconnect it in Workspace.",
        })


def claim_workspace(workspace: WorkspaceService):
    """Keep folder changes blocked until project work and its cleanup finish."""
    runtime = current_runtime()
    token = object()
    if workspace.root is not None:
        runtime.workspace_operations[token] = workspace.session_id

    def release() -> None:
        """Release an operation idempotently after streaming or local worker cleanup."""
        runtime.workspace_operations.pop(token, None)

    return release


def require_workspace_idle(workspace: WorkspaceService | None = None) -> None:
    """Leave the selected folder intact while a project request still owns it."""
    runtime = current_runtime()
    if workspace is None:
        workspace = runtime.workspace_service
    owner = runtime.conversation_workspaces.owner(workspace)
    if workspace.session_id in runtime.workspace_operations.values() or (
        owner is not None and runtime.context_recovery.is_busy(owner)
    ):
        raise HTTPException(status_code=409, detail={
            "code": "workspace_request_in_progress",
            "message": "A request is running. Stop it and wait for cleanup before changing this Workspace.",
        })


def resolve_requested_work_tools(requested: WorkToolChoices) -> ResolvedWorkTools:
    """Report unavailable or conflicting tool selections before using them."""
    try:
        return resolve_work_tools(requested)
    except WorkToolSelectionError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "invalid_work_tools", "message": str(exc),
        }) from exc


def effective_saved_work_tools(selection: WorkToolsSelection) -> list[dict]:
    """Allow an unavailable saved selection to be opened and replaced without granting tools."""
    try:
        return resolve_work_tools(selection.enabled).metadata()["effective"]
    except WorkToolSelectionError:
        return []


def workspace_payload(workspace: WorkspaceService, entries: list[dict] | None) -> dict:
    """Represent an unselected folder as null without a fallback path."""
    runtime = current_runtime()
    choice = runtime.conversation_workspaces.work_tools(workspace)
    payload = {
        "root": str(workspace.root) if workspace.root is not None else None,
        "revision": workspace.revision,
        "session_id": workspace.session_id,
        "entries": entries if entries is not None else [],
        "available": workspace.is_available(),
        "read_options": workspace.read_options.model_dump(),
        "work_tools": choice.model_dump(mode="json"),
        "effective_work_tools": effective_saved_work_tools(choice),
    }
    if entries is None:
        payload["entries_loaded"] = False
    owner = runtime.conversation_workspaces.owner(workspace)
    if owner is not None:
        conversation = runtime.conversation_manager.get(owner)
        if conversation is not None:
            payload["conversation_id"] = owner
            payload["conversation_version"] = conversation.version
    return payload


def work_tools_conflict(selection: WorkToolsSelection) -> HTTPException:
    """Return the current choice so a stale client can review it before retrying."""
    return HTTPException(status_code=409, detail={
        "code": "work_tools_changed",
        "message": "Work tools changed. Review the current selection and try again.",
        "work_tools": selection.model_dump(mode="json"),
        "effective_work_tools": effective_saved_work_tools(selection),
    })


async def check_edit_volume(root: Path) -> None:
    """Reject unsupported edit locations before saving a selection or starting paid work."""
    try:
        await run_local(require_edit_volume, root)
    except (OSError, ProjectProposalError) as exc:
        raise HTTPException(status_code=409, detail={
            "code": "project_write_platform_unsupported",
            "message": "Edit files requires an accessible folder on a fixed local NTFS drive on Windows. Choose another Workspace or use Explore project alone.",
        }) from exc


@router.put("/api/work-tools/selection")
async def update_work_tools_selection(payload: WorkToolsSelectionRequest):
    """Save a scoped choice without beginning any model or tool calls."""
    workspaces = current_runtime().conversation_workspaces
    workspace = resolve_workspace(payload.conversation_id, payload.workspace_session_id)
    require_workspace_revision(payload.workspace_revision, payload.workspace_session_id, workspace)
    current = workspaces.work_tools(workspace)
    if current.revision != payload.expected_revision:
        raise work_tools_conflict(current)
    active_tools = resolve_requested_work_tools(payload.enabled)
    if active_tools.uses_workspace:
        require_selected_workspace(workspace)
    if EDIT_PROJECT_FILES in active_tools.requested:
        await check_edit_volume(workspace.root)
        workspace = resolve_workspace(payload.conversation_id, payload.workspace_session_id)
        require_workspace_revision(payload.workspace_revision, payload.workspace_session_id, workspace)
        current = workspaces.work_tools(workspace)
        if current.revision != payload.expected_revision:
            raise work_tools_conflict(current)
    selection = current.with_enabled(payload.enabled)
    try:
        if not workspaces.set_work_tools(workspace, selection):
            raise HTTPException(status_code=400, detail="Work tools require a conversation or browser draft.")
    except OSError as exc:
        logger.error("Could not save Work tools (error_type=%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={
            "code": "work_tools_save_failed",
            "message": "Could not save the Work tools selection. Please try again.",
        }) from None
    result = selection.model_dump(mode="json")
    if payload.include_effective:
        result["effective"] = active_tools.metadata()["effective"]
    return result


@router.get("/api/chat/status")
async def chat_status(
    conversation_id: str | None = None, workspace_session_id: str | None = None,
):
    """Confirm disconnect cleanup and recover a draft's saved identity without filesystem work."""
    runtime = current_runtime()
    workspace = resolve_workspace(conversation_id, workspace_session_id)
    owner = runtime.conversation_workspaces.owner(workspace)
    if owner is not None:
        await runtime.context_recovery.wait_for_idle(owner)
    return {
        "conversation_id": owner,
        "in_progress": owner is not None and runtime.context_recovery.is_busy(owner),
    }


def build_workspace_structure(
    workspace: WorkspaceService, options: WorkspaceStructureRequest,
) -> str:
    """Build only the explicitly selected folder-structure context."""
    return workspace.project_context(
        relative_path=options.path, max_depth=options.max_depth,
        max_entries=options.max_entries,
        include_absolute_path=options.include_absolute_path,
        protected=project_protected_paths(),
    )


def project_protected_paths() -> list[Path]:
    """Use the same host runtime exclusions for automatic overview and explicit exploration."""
    return current_runtime().protected_paths()


def chat_uses_workspace(payload: ChatRequest, tools: ResolvedWorkTools) -> bool:
    """Distinguish explicit project input from a folder-independent chat request."""
    return bool(
        tools.uses_workspace or payload.workspace_file or payload.workspace_files
        or payload.attachment_files or payload.workspace_structure is not None
        or any(source.source == "workspace" for source in payload.attachment_sources or [])
    )


def selected_write_workspace(
    conversation_id: str | None, workspace_session_id: str, workspace_revision: int,
) -> WorkspaceService:
    """Resolve only the explicitly selected current Workspace for recovery and retention management."""
    workspace = resolve_workspace(conversation_id, workspace_session_id)
    require_workspace_revision(workspace_revision, workspace_session_id, workspace)
    require_selected_workspace(workspace)
    return workspace


def write_attempt_owner(source: ProjectWriteAttempt) -> dict | None:
    """Include a navigable historical owner only while its saved conversation and run exist."""
    runtime = current_runtime()
    if runtime.conversation_manager.get(source.conversation_id) is not None:
        try:
            runtime.work_run_store.get(source.run_id, source.conversation_id)
        except WorkContextUnavailableError:
            pass
        else:
            return {"conversation_id": source.conversation_id, "run_id": source.run_id}
    return None


def retained_original_payload(review: RetainedOriginalReview) -> dict:
    """Include the historical owner in the selected Workspace retention review."""
    return {**review.public_result(), "owner": write_attempt_owner(review.attempt)}


def write_attempt_owner_removed(attempt: ProjectWriteAttempt) -> bool:
    """Recognize an absent owner without treating an unreadable saved conversation as deleted."""
    runtime = current_runtime()
    manager = runtime.conversation_manager
    if manager.get(attempt.conversation_id) is None:
        return manager.transcript_absent(attempt.conversation_id)
    return not runtime.work_run_store.has_saved_run(attempt.run_id)


@contextmanager
def selected_write_errors(subject: str) -> Iterator[dict[str, str]]:
    """Use the same non-cacheable error contract for selected Workspace recovery and retention."""
    headers = {"Cache-Control": "no-store"}
    try:
        yield headers
    except (ProjectProposalError, ProjectReadError, RecoveryError) as exc:
        raise HTTPException(status_code=409, headers=headers, detail={
            "code": exc.code, "message": f"The {subject} could not be reviewed or changed. Reload the review.",
        }) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, headers=headers, detail={
            "code": "project_write_journal_unavailable", "message": f"The {subject} state could not be confirmed. Reload the review.",
        }) from None
    except HTTPException as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=headers) from None


@contextmanager
def claim_selected_write_workspace(workspace: WorkspaceService, *, require_resolved_wait: bool = False) -> Iterator[None]:
    """Hold a selected Workspace and its current conversation while a local write decision runs."""
    runtime = current_runtime()
    require_workspace_idle(workspace)
    owner = runtime.conversation_workspaces.owner(workspace)
    with ExitStack() as leases:
        if owner is None:
            leases.callback(claim_workspace(workspace))
        else:
            if require_resolved_wait:
                require_resolved_work_wait(owner)
            operation = runtime.context_recovery.begin(owner)
            leases.callback(operation.close)
            operation.release_workspace = claim_workspace(workspace)
        yield


@router.get("/api/workspace/write-recoveries")
async def get_workspace_write_recoveries(
    request: Request, workspace_session_id: Annotated[str, Query(min_length=1)],
    workspace_revision: Annotated[int, Query(ge=0)], conversation_id: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=50)] = 20,
    include_resolved: bool = False,
):
    """Discover unresolved writes for the selected physical Workspace across historical owners."""
    journal = current_runtime().work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Confirm the current selected Workspace on each review boundary."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    with selected_write_errors("Workspace write") as headers:
        attempts, next_offset, unverifiable = await until_disconnect(
            request, list_workspace_write_recoveries, journal, workspace_for, project_protected_paths(),
            offset=offset, limit=limit, include_resolved=include_resolved,
        )
        return JSONResponse({
            "items": [{
                "id": attempt.id,
                "result": attempt.public_undo_result() if attempt.undo_of is not None else attempt.public_result(),
                "owner": write_attempt_owner(attempt),
            } for attempt in attempts],
            "next_offset": next_offset, "unverifiable_records": unverifiable,
        }, headers=headers)


@router.get("/api/workspace/write-recoveries/{attempt_id}")
async def get_workspace_write_recovery(
    attempt_id: str, request: Request, workspace_session_id: Annotated[str, Query(min_length=1)],
    workspace_revision: Annotated[int, Query(ge=0)], conversation_id: str | None = None,
):
    """Review recovery under the current selection even after the original owner is removed."""
    journal = current_runtime().work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Resolve the explicitly selected Workspace rather than the historical owner."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    with selected_write_errors("Workspace write") as headers:
        review = await until_disconnect(
            request, review_workspace_write_recovery, journal, attempt_id, workspace_for, project_protected_paths(),
            owner_removed=write_attempt_owner_removed,
        )
        if review is None:
            raise HTTPException(status_code=404, detail="Workspace write not found.")
        return JSONResponse({"id": attempt_id, **review.public_result(), "owner": write_attempt_owner(review.attempt)}, headers=headers)


@router.post("/api/workspace/write-recoveries/{attempt_id}")
async def decide_workspace_write_recovery(
    attempt_id: str, payload: WorkspaceWriteRecoveryRequest, request: Request,
    workspace_session_id: Annotated[str, Query(min_length=1)], workspace_revision: Annotated[int, Query(ge=0)],
    conversation_id: str | None = None,
):
    """Execute the common reviewed recovery decision under the selected Workspace lease."""
    runtime = current_runtime()
    journal = runtime.work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Resolve the same live Workspace for verification and settlement."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    async def apply() -> dict | None:
        """Serialize the decision against startup recovery and other local write decisions."""
        async with runtime.project_write_recovery_lock:
            with claim_selected_write_workspace(workspace_for()):
                protected = project_protected_paths()
                review = await review_workspace_write_recovery(
                    journal, attempt_id, workspace_for, protected, owner_removed=write_attempt_owner_removed,
                )
                if review is None:
                    return None
                if payload.action == "forget":
                    if (payload.expected_revision != review.revision or "forget" not in review.actions
                            or not write_attempt_owner_removed(review.attempt)):
                        raise ProjectProposalError("project_write_recovery_changed")
                    count = journal.forget_resolved_family(review.attempt, review.resolved_family, allow_retained=False)
                    return {"id": attempt_id, "forgotten": count}
                result = await decide_project_write_recovery(journal, review, payload.action, payload.expected_revision, workspace_for, protected)
                retry_released_checkpoints(result.conversation_id)
                return {"id": attempt_id, "result": result.public_undo_result() if result.undo_of is not None else result.public_result()}

    with selected_write_errors("Workspace write") as headers:
        result = await until_disconnect(request, apply)
        if result is None:
            raise HTTPException(status_code=404, detail="Workspace write not found.")
        return JSONResponse(result, headers=headers)


@router.get("/api/workspace/retained-originals")
async def get_retained_originals(
    request: Request, workspace_session_id: Annotated[str, Query(min_length=1)],
    workspace_revision: Annotated[int, Query(ge=0)], conversation_id: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=50)] = 20,
    include_resolved: bool = False,
):
    """List verified retained originals for the selected Workspace, including orphaned receipts."""
    journal = current_runtime().work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Revalidate the caller's selected Workspace on every authority check."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    with selected_write_errors("retained original") as headers:
        reviews, next_offset, unverifiable = await until_disconnect(
            request, list_retained_originals, journal, workspace_for, project_protected_paths(),
            offset=offset, limit=limit, include_resolved=include_resolved,
        )
        return JSONResponse({
            "items": [retained_original_payload(review) for review in reviews],
            "next_offset": next_offset, "unverifiable_records": unverifiable,
        }, headers=headers)


@router.get("/api/workspace/retained-originals/{attempt_id}")
async def get_retained_original(
    attempt_id: str, request: Request, workspace_session_id: Annotated[str, Query(min_length=1)],
    workspace_revision: Annotated[int, Query(ge=0)], conversation_id: str | None = None,
):
    """Review an exact retained original without granting access from its historical owner."""
    journal = current_runtime().work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Resolve the explicitly authorized current Workspace."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    with selected_write_errors("retained original") as headers:
        review = await until_disconnect(
            request, review_retained_original, journal, attempt_id, workspace_for, project_protected_paths(),
            owner_removed=write_attempt_owner_removed,
        )
        if review is None:
            raise HTTPException(status_code=404, detail="Retained original not found.")
        return JSONResponse(retained_original_payload(review), headers=headers)


@router.post("/api/workspace/retained-originals/{attempt_id}")
async def decide_retained_original(
    attempt_id: str, payload: RetainedOriginalDecisionRequest, request: Request,
    workspace_session_id: Annotated[str, Query(min_length=1)], workspace_revision: Annotated[int, Query(ge=0)],
    conversation_id: str | None = None,
):
    """Execute the exact reviewed retention decision under the selected Workspace authority."""
    runtime = current_runtime()
    journal = runtime.work_run_store.write_journal

    def workspace_for() -> WorkspaceService:
        """Resolve the same live Workspace, including a browser draft without a conversation."""
        return selected_write_workspace(conversation_id, workspace_session_id, workspace_revision)

    def after_retention(review: RetainedOriginalReview) -> dict:
        """Retry a released branch when its retained original no longer holds the path."""
        if review.state in {"discarded", "restored", "original_missing"}:
            retry_released_checkpoints(review.attempt.conversation_id)
        return retained_original_payload(review)

    async def apply() -> dict | None:
        """Serialize decisions with inverse publication and recovery while holding local authority."""
        async with runtime.project_write_recovery_lock:
            with claim_selected_write_workspace(workspace_for(), require_resolved_wait=payload.action == "restore"):
                protected = project_protected_paths()
                if payload.action == "restore":
                    restored = await restore_retained_original(
                        journal, attempt_id, payload.expected_revision, workspace_for, protected,
                        owner_removed=write_attempt_owner_removed,
                    )
                    if restored is None:
                        return None
                    review, result = restored
                    return {**after_retention(review), "result": result.public_undo_result()}
                if payload.action == "discard":
                    review = await discard_retained_original(
                        journal, attempt_id, payload.expected_revision, workspace_for, protected,
                        owner_removed=write_attempt_owner_removed,
                    )
                else:
                    review = await review_retained_original(
                        journal, attempt_id, workspace_for, protected, owner_removed=write_attempt_owner_removed,
                    )
                    if review is None:
                        return None
                    if review.revision != payload.expected_revision or payload.action not in review.actions:
                        raise ProjectProposalError("project_retained_original_review_changed")
                    if payload.action == "forget":
                        if not write_attempt_owner_removed(review.attempt):
                            raise ProjectProposalError("project_retained_original_review_changed")
                        count = journal.forget_resolved_family(review.attempt, review.resolved_family)
                        return {"id": attempt_id, "forgotten": count}
                    review = await recheck_retained_restoration(
                        journal, review, workspace_for, protected, owner_removed=write_attempt_owner_removed,
                    )
                return after_retention(review) if review is not None else None

    with selected_write_errors("retained original") as headers:
        result = await until_disconnect(request, apply)
        if result is None:
            raise HTTPException(status_code=404, detail="Retained original not found.")
        return JSONResponse(result, headers=headers)


@router.get("/api/workspace")
async def workspace_tree(
    request: Request = None, include_entries: bool = True,
    conversation_id: str | None = None, workspace_session_id: str | None = None,
):
    """Return folder metadata and list files only when the caller requests them."""
    live_workspace = resolve_workspace(conversation_id, workspace_session_id)
    workspace = copy(live_workspace)
    try:
        entries = (
            await until_disconnect(request, run_local, workspace.tree, project_protected_paths())
            if include_entries and workspace.is_available() else None
        )
    except WorkspaceAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    require_workspace_root(workspace.root, workspace.revision, live_workspace)
    policy_status = await until_disconnect(
        request, run_local, describe_project_policy, workspace, project_protected_paths(),
    )
    require_workspace_root(workspace.root, workspace.revision, live_workspace)
    return {**workspace_payload(live_workspace, entries), "read_policy_status": policy_status}


@router.post("/api/workspace")
async def create_workspace_draft():
    """Create a separate folder-free browser draft without saving a blank chat."""
    runtime = current_runtime()
    return workspace_payload(runtime.conversation_workspaces.create_draft(), None)


@router.post("/api/workspace/path-check", status_code=204)
async def check_workspace_path(payload: WorkspacePathCheckRequest, request: Request):
    """Validate a host folder without listing files or publishing a selection."""
    try:
        await until_disconnect(request, run_local, WorkspaceService.resolve_root, payload.path)
    except WorkspaceAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/workspace/root")
async def update_workspace_root(
    payload: WorkspaceRootRequest, request: Request = None
):
    """Select or disconnect a folder once all project requests have finished."""
    runtime = current_runtime()
    live_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    require_workspace_revision(
        payload.workspace_revision, payload.workspace_session_id, live_workspace,
    )
    require_workspace_idle(live_workspace)
    owner = runtime.conversation_workspaces.owner(live_workspace)
    workspace = copy(live_workspace)
    previous_root = workspace.root
    previous_revision = workspace.revision

    def select_workspace():
        """Validate a candidate and optionally list it before publishing its root."""
        workspace.set_root(payload.path)
        if payload.read_options is not None:
            workspace.set_read_options(payload.read_options)
        entries = workspace.tree(project_protected_paths()) if payload.include_entries else None
        status = describe_project_policy(workspace, project_protected_paths())
        return entries, status

    try:
        entries, policy_status = await until_disconnect(request, run_local, select_workspace)
    except WorkspaceAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    current_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    if current_workspace is not live_workspace:
        raise HTTPException(status_code=409, detail={
            "code": "attachment_workspace_changed",
            "message": "This draft was saved while choosing a folder. Reopen the conversation and select its Workspace again.",
        })
    require_workspace_root(previous_root, previous_revision, live_workspace)
    require_workspace_idle(live_workspace)
    if owner is not None:
        conversation = runtime.conversation_manager.get(owner)
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        runtime.conversation_manager.set_workspace(
            conversation, runtime.conversation_workspaces.binding(workspace),
        )
    elif previous_revision != workspace.revision:
        tools = runtime.conversation_workspaces.work_tools(live_workspace)
        runtime.conversation_workspaces.set_work_tools(live_workspace, tools.with_enabled(()))
    live_workspace.root = workspace.root
    live_workspace.revision = workspace.revision
    live_workspace.read_options = workspace.read_options
    logger.info("Workspace root changed to %s", live_workspace.root)
    return {**workspace_payload(live_workspace, entries), "read_policy_status": policy_status}


@router.post("/api/workspace/structure")
async def preview_workspace_structure(
    payload: WorkspaceStructurePreviewRequest, request: Request = None,
):
    """Preview the exact selected structure locally without reading file bodies."""
    live_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    require_workspace_revision(
        payload.workspace_revision, payload.workspace_session_id, live_workspace,
    )
    workspace = copy(live_workspace)
    require_selected_workspace(workspace)
    release = claim_workspace(workspace)
    try:
        context = await until_disconnect(
            request, run_local, build_workspace_structure, workspace, payload,
        )
        require_workspace_root(workspace.root, workspace.revision, live_workspace)
        return {
            "context": context, "root": str(workspace.root),
            "revision": workspace.revision,
            "session_id": workspace.session_id,
        }
    except WorkspaceAccessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        release()


@router.post("/api/workspace/context")
async def preview_workspace_context(
    payload: WorkspaceContextPreviewRequest, request: Request = None,
):
    """Preview the same bounded overview used by chat without starting model or MCP work."""
    live_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    require_workspace_revision(
        payload.workspace_revision, payload.workspace_session_id, live_workspace,
    )
    workspace = copy(live_workspace)
    release = claim_workspace(workspace)
    try:
        context = await until_disconnect(
            request, run_local, build_project_overview,
            workspace, project_protected_paths(),
        )
        require_workspace_root(workspace.root, workspace.revision, live_workspace)
        return {
            "context": context, "revision": workspace.revision,
            "session_id": workspace.session_id,
        }
    finally:
        release()


@router.websocket("/api/workspace/picker/{token}")
async def workspace_picker(websocket: WebSocket, token: UUID):
    """Relay native folder selection without changing its tab-owned lifecycle."""
    runtime = current_runtime()
    await relay_native_picker(
        websocket, token, runtime.folder_picker_service, "folder",
        "Could not connect to folder picker. Enter the path manually.",
    )


@router.websocket("/api/attachments/picker/{token}")
async def attachment_picker(websocket: WebSocket, token: UUID):
    """Add host-selected attachment copies without accepting browser-supplied paths."""
    runtime = current_runtime()
    await relay_native_picker(
        websocket, token, runtime.attachment_picker_service, "file",
        "Could not connect to file picker. Try Choose files again.",
    )


@router.websocket("/api/storage/recovery/picker/{token}")
async def storage_recovery_picker(websocket: WebSocket, token: UUID):
    """Choose a local recovery folder without changing the current Workspace."""
    runtime = current_runtime()
    if (not is_loopback_connection(websocket)
            or runtime.maintenance is None or runtime.maintenance.pending is not None):
        await websocket.close(code=1008)
        return
    await relay_native_picker(
        websocket, token, runtime.folder_picker_service, "folder",
        "Could not connect to the folder picker. Enter the path manually.", workspace_scoped=False,
    )


async def relay_native_picker(
    websocket: WebSocket, token: UUID, service: FolderPickerService,
    label: str, connection_error: str, *, workspace_scoped: bool = True,
):
    """Relay same-origin picker sessions with optional Workspace directory context."""
    if not _websocket_origin_matches_host(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    session = None
    key = str(token) if workspace_scoped else f"storage-recovery:{token}"
    try:
        command = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if command.get("action") not in {"start", "resume"}:
            await websocket.close(code=1008)
            return
        initial_dir = ""
        if command["action"] == "start" and workspace_scoped:
            picker_workspace = resolve_workspace(
                command.get("conversation_id"), command.get("workspace_session_id"),
            )
            if picker_workspace.root is not None:
                initial_dir = str(picker_workspace.root)
        # A tab must still be able to cancel its owned picker after its conversation is removed.
        session = service.attach(
            key, initial_dir,
            start=command["action"] == "start",
        )
        if session is None:
            await websocket.send_json({"status": "missing"})
            return
        previous = None
        while True:
            current = dict(session.result)
            if current != previous:
                await websocket.send_json(current)
                previous = current
            try:
                command = await asyncio.wait_for(
                    websocket.receive_json(), timeout=1
                )
            except asyncio.TimeoutError:
                continue
            if command.get("action") == "cancel":
                try:
                    await service.cancel(session)
                except Exception:
                    logger.exception("Could not cancel %s picker", label)
                    await websocket.send_json(
                        {
                            "status": "cancel-error",
                            "detail": f"Could not close {label} picker. Try Cancel again.",
                        }
                    )
    except PickerReconnectingError:
        await websocket.send_json({"status": "reconnecting"})
    except WebSocketDisconnect:
        pass
    except (asyncio.TimeoutError, ValueError):
        await websocket.close(code=1008)
    except Exception:
        logger.exception("%s picker connection failed", label.capitalize())
        try:
            await websocket.send_json(
                {
                    "status": "error",
                    "detail": connection_error,
                }
            )
        except (RuntimeError, WebSocketDisconnect):
            pass
    finally:
        if session is not None:
            service.detach(key, session)
        try:
            await websocket.close()
        except (RuntimeError, WebSocketDisconnect):
            pass


@router.post("/api/read-file")
async def read_file(payload: ReadFileRequest, request: Request = None):
    """Read a workspace text file and translate access failures into HTTP errors."""
    live_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    require_workspace_revision(
        payload.workspace_revision, payload.workspace_session_id, live_workspace,
    )
    workspace = copy(live_workspace)
    require_selected_workspace(workspace)
    release = claim_workspace(workspace)
    try:
        content = await until_disconnect(
            request, run_local, workspace.read_text, payload.path,
            protected=project_protected_paths(),
            max_bytes=current_runtime().attachment_service.MAX_TEXT_BYTES,
        )
        require_workspace_root(workspace.root, workspace.revision, live_workspace)
        return {
            "path": payload.path,
            "content": content,
        }
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found.")
    except PermissionError:
        logger.warning(
            "Permission denied reading workspace file: %r", payload.path
        )
        raise HTTPException(status_code=403, detail="Permission denied.")
    except WorkspaceAccessError as exc:
        logger.warning("Workspace access rejected: %r", payload.path)
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected workspace read error")
        raise HTTPException(status_code=500, detail="Could not read file.")
    finally:
        release()


def application_settings_response() -> dict:
    """Return saved preferences, reset defaults, and separately enforced limits."""
    runtime = current_runtime()
    return {
        "settings": runtime.settings_service.current.to_dict(),
        "defaults": runtime.settings_service.defaults.to_dict(),
        "local_attachment_limits": {
            name: getattr(runtime.attachment_service, name)
            for name in vars(AttachmentService) if name.startswith("MAX_")
        },
        "provider_limits": {"enforcement": "provider"},
        "summary_policy": runtime.memory_service.summary_policy(),
        "applies_to": "new_requests",
    }


@router.get("/api/settings")
async def get_application_settings():
    """Expose application preferences for future Settings GUI integration."""
    return application_settings_response()


def _is_loopback_client(client) -> bool:
    """Return whether the direct peer address is a loopback IP."""
    if client is None or not client.host:
        return False
    host = client.host.strip("[]")
    if host in {"127.0.0.1", "::1"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or (
        isinstance(address, ipaddress.IPv6Address)
        and address.ipv4_mapped is not None
        and address.ipv4_mapped.is_loopback
    )


def is_loopback_connection(connection: HTTPConnection) -> bool:
    """Require both a loopback Host header and a direct loopback peer."""
    host = _parse_host_header(connection.headers.get("host", ""))
    return (
        host is not None
        and host[0] in LOOPBACK_HOSTS
        and connection.url.hostname in LOOPBACK_HOSTS
        and _is_loopback_client(connection.client)
    )


def is_loopback_http_request(request: Request) -> bool:
    """Require both the local host name and a connection from the local computer."""
    return is_loopback_connection(request)


def require_loopback(detail: str, *, header: tuple[str, str] | None = None):
    """Build a route dependency enforcing loopback access and an optional confirmation header."""
    def dependency(request: Request) -> None:
        """Reject non-loopback requests or requests missing the required confirmation header."""
        if not is_loopback_connection(request) or (
            header is not None and request.headers.get(header[0]) != header[1]
        ):
            raise HTTPException(status_code=403, detail=detail)

    return Depends(dependency)


@router.get("/api/settings/tokenizer")
async def get_application_tokenizer(request: Request):
    """Report local vocabulary availability without making a download request."""
    runtime = current_runtime()
    state = ("installing" if runtime.tokenizer_install_lock.locked()
             else await run_local(vocabulary_status, runtime.settings.tokenizer_path))
    can_install = is_loopback_http_request(request)
    payload = {"state": state, "can_install": can_install}
    if runtime.tokenizer_install_lock.locked():
        payload["state"] = "installing"
        payload["download"] = asdict(runtime.tokenizer_download or VocabularyDownloadProgress())
    elif state != "ready" and can_install and runtime.tokenizer_install_error:
        payload["installation_error"] = runtime.tokenizer_install_error
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/settings/tokenizer",
    dependencies=[require_loopback(
        "Download the vocabulary from local Helios Settings.",
        header=("x-helios-tokenizer", "install"),
    )],
)
async def install_application_tokenizer():
    """Download the official vocabulary once for concurrent local requests."""
    runtime = current_runtime()
    if runtime.tokenizer_remove_lock.locked():
        raise HTTPException(status_code=409, detail="Wait for vocabulary removal to finish before downloading.")
    if runtime.tokenizer_install_lock.locked():
        return JSONResponse({"state": "installing", "can_install": True,
                             "download": asdict(runtime.tokenizer_download or VocabularyDownloadProgress())},
                            status_code=202, headers={"Cache-Control": "no-store"})

    def record_progress(progress: VocabularyDownloadProgress) -> None:
        """Publish one immutable transfer snapshot from the installation worker."""
        runtime.tokenizer_download = progress

    def installation_failure(status: int, message: str) -> HTTPException:
        """Expose the same failure to both the installer and tabs following its progress."""
        runtime.tokenizer_install_error = message
        return HTTPException(status_code=status, detail=message)

    path = runtime.settings.tokenizer_path
    async with runtime.tokenizer_install_lock:
        runtime.tokenizer_install_error = None
        try:
            await run_local(install_vocabulary, path, report=record_progress)
            if await run_local(vocabulary_status, path) != "ready":
                raise installation_failure(500, "Could not load the installed vocabulary. Check file access and try again.")
        except VocabularyDownloadError as error:
            raise installation_failure(502, str(error)) from None
        except CacheWriteBusy:
            raise installation_failure(409, "Wait for the current vocabulary operation to finish.") from None
        except OSError:
            raise installation_failure(500, "Could not save the vocabulary. Check write access and try again.") from None
        finally:
            runtime.tokenizer_download = None
    return JSONResponse({"state": "ready", "can_install": True}, headers={"Cache-Control": "no-store"})


@router.get(
    "/api/storage/cache",
    dependencies=[require_loopback("Open Helios on its host computer to review cached files.")],
)
async def get_storage_cache(request: Request):
    """List known cache files and identify those available for removal."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    report = await until_disconnect(
        request, run_local, review_storage_cache, runtime.settings,
        tokenizer_busy=runtime.tokenizer_install_lock.locked() or runtime.tokenizer_remove_lock.locked(),
        checks_busy=runtime.storage_check_lock.locked() or (maintenance is not None and maintenance.pending is not None),
    )
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.get(
    "/api/storage/cache/tokenizer",
    dependencies=[require_loopback("Open Helios on its host computer to review the tokenizer cache.")],
)
async def get_tokenizer_cache():
    """Return the file size and revision for local vocabulary cleanup."""
    runtime = current_runtime()
    busy = runtime.tokenizer_install_lock.locked() or runtime.tokenizer_remove_lock.locked()
    payload = await run_local(review_tokenizer_cache, runtime.settings, busy=busy)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.delete(
    "/api/storage/cache/tokenizer",
    status_code=204,
    dependencies=[require_loopback(
        "Remove the vocabulary from local Helios Settings.",
        header=("x-helios-maintenance", "remove-tokenizer"),
    )],
)
async def remove_storage_tokenizer_cache(
    revision: str = Query(pattern=r"^[0-9a-f]{64}$"),
):
    """Remove only the tokenizer file the local user reviewed."""
    runtime = current_runtime()
    if runtime.tokenizer_install_lock.locked() or runtime.tokenizer_remove_lock.locked():
        raise HTTPException(status_code=409, detail={
            "code": "tokenizer_cache_busy", "message": "Wait for the current vocabulary operation to finish.",
        })
    async with runtime.tokenizer_remove_lock:
        try:
            removed = await run_local(remove_tokenizer_cache, runtime.settings, revision)
        except CacheWriteBusy:
            raise HTTPException(status_code=409, detail={
                "code": "tokenizer_cache_busy", "message": "Wait for the current vocabulary operation to finish.",
            }) from None
        except CacheEntryUnavailable:
            raise HTTPException(status_code=409, detail={
                "code": "tokenizer_cache_unavailable", "message": "The app-managed vocabulary file cannot be removed safely.",
            }) from None
        except OSError:
            raise HTTPException(
                status_code=500, detail="Could not remove the vocabulary. Check file access and try again.",
            ) from None
        if not removed:
            raise HTTPException(status_code=409, detail={
                "code": "tokenizer_cache_changed", "message": "The vocabulary changed. Refresh the cache information before removing it.",
            })
        runtime.tokenizer_install_error = None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.delete(
    "/api/storage/cache/staging/{scope}",
    status_code=204,
    dependencies=[require_loopback(
        "Remove cache staging files from local Helios.",
        header=("x-helios-maintenance", "remove-cache-staging"),
    )],
)
async def remove_storage_cache_staging(
    scope: CacheStagingScope, revision: str = Query(pattern=r"^[0-9a-f]{64}$"),
):
    """Remove only the reviewed staging files from one managed cache directory."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    if scope == "tokenizer":
        lock = runtime.tokenizer_remove_lock
        busy = runtime.tokenizer_install_lock.locked()
    else:
        lock = runtime.storage_check_lock
        busy = maintenance is not None and maintenance.pending is not None
    try:
        if lock.locked() or busy:
            raise CacheWriteBusy("Another cache operation is in progress.")
        async with lock:
            removed = await run_local(remove_cache_staging, runtime.settings, scope, revision)
    except CacheWriteBusy:
        raise HTTPException(status_code=409, detail={
            "code": "cache_staging_busy", "message": "Wait for the current cache operation to finish.",
        }) from None
    except CacheEntryUnavailable:
        raise HTTPException(status_code=409, detail={
            "code": "cache_staging_unavailable", "message": "The staging files cannot be removed safely.",
        }) from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not remove all reviewed staging files.") from None
    if not removed:
        raise HTTPException(status_code=409, detail={
            "code": "cache_staging_changed", "message": "The staging files changed. Refresh the cache information.",
        })
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get(
    "/api/storage/usage",
    dependencies=[require_loopback("Open Helios on its host computer to measure storage usage.")],
)
async def storage_usage(request: Request):
    """Measure configured storage without opening, writing, or cleaning files."""
    runtime = current_runtime()
    if runtime.storage_usage_lock.locked():
        return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"}, content={"detail": {
            "code": "storage_usage_in_progress", "message": "Storage usage is already being measured. Try again shortly.",
        }})
    async with runtime.storage_usage_lock:
        report = await until_disconnect(request, run_local, measure_storage_usage, runtime.settings)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/diagnostics",
    dependencies=[require_loopback("Run storage checks from local Helios Settings.")],
)
async def storage_diagnostics(request: Request):
    """Check the configured stores and save a separate copy of the resulting report."""
    runtime = current_runtime()
    if runtime.storage_check_lock.locked():
        return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"}, content={"detail": {
            "code": "storage_check_in_progress", "message": "A storage check is already running. Try again shortly.",
        }})
    async with runtime.storage_check_lock:
        report = await until_disconnect(
            request, run_local, inspect_live_storage,
            settings_path=runtime.settings.app_settings_path,
            profiles_path=runtime.settings.profiles_path,
            conversations_path=runtime.settings.conversations_root,
            databases=runtime.databases,
        )
        result = await run_local(save_basic_check, runtime.storage_root, report)
    return JSONResponse({**report, "id": result["id"], "finished_at": result["finished_at"],
                         "saved": result["saved"]}, headers={"Cache-Control": "no-store"})


@router.get("/api/storage/maintenance")
async def storage_maintenance_status(request: Request):
    """Return the maintenance capability and latest saved outcomes."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    root = runtime.storage_root
    basic = await run_local(load_check_result, result_path(root, scope="basic"), scope="basic")
    deep = (await run_local(maintenance.status) if maintenance is not None else
            await run_local(load_check_result, result_path(root), scope="deep"))
    recovery = {}
    if is_loopback_connection(request):
        for key, operation in (("recovery_preview", RECOVERY_PREVIEW), ("recovery_copy", RECOVERY_APPLY)):
            recovery[key] = (await run_local(maintenance.recovery_status, operation) if maintenance is not None else
                             await run_local(load_recovery_result, root, operation))
    return JSONResponse({
        "available": maintenance is not None,
        "job": deep,
        "basic": basic,
        **recovery,
    }, headers={"Cache-Control": "no-store"})


@router.delete(
    "/api/storage/diagnostics/results/{scope}",
    status_code=204,
    dependencies=[require_loopback(
        "Remove saved check results from local Helios.",
        header=("x-helios-maintenance", "remove-check-result"),
    )],
)
async def remove_saved_storage_check(
    scope: CheckScope, result_id: UUID | None = None,
    revision: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
):
    """Remove one previously reviewed diagnostic result from local Settings."""
    if (result_id is None) == (revision is None):
        raise HTTPException(status_code=422, detail="Supply a result ID or a reviewed damaged-file revision.")
    runtime = current_runtime()
    maintenance = runtime.maintenance
    if runtime.storage_check_lock.locked() or (maintenance is not None and maintenance.pending is not None):
        raise HTTPException(status_code=409, detail={
            "code": "storage_maintenance_in_progress", "message": "Wait for storage maintenance to finish before removing a result.",
        })
    async with runtime.storage_check_lock:
        try:
            if result_id is None:
                removed = await run_local(remove_damaged_check_cache, runtime.storage_root, scope, revision)
            else:
                removed = await run_local(remove_check_result, runtime.storage_root, scope, result_id)
        except CacheWriteBusy:
            raise HTTPException(status_code=409, detail={
                "code": "storage_maintenance_in_progress",
                "message": "Wait for storage maintenance to finish before removing a result.",
            }) from None
        except (OSError, RuntimeError):
            raise HTTPException(status_code=500, detail="Could not remove the saved check result.") from None
    if not removed:
        raise HTTPException(status_code=409, detail={
            "code": "storage_check_result_changed", "message": "The saved check result changed. Load the latest results before removing it.",
        })
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


def storage_backup_documents(*, remove: bool = False):
    """Select only the live app's validated registries while respecting pending maintenance."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    if remove and maintenance is not None and maintenance.pending is not None:
        raise HTTPException(status_code=409, detail={
            "code": "storage_maintenance_in_progress",
            "message": "Wait for storage maintenance to finish before removing backups.",
        })
    return {"settings": runtime.settings_service._document, "profiles": runtime.profile_service._document}


@router.get(
    "/api/storage/backups",
    dependencies=[require_loopback("Manage migration backups from local Helios.")],
)
async def get_migration_backups(request: Request):
    """List the size, protection, and revision of recognized migration backups."""
    documents = storage_backup_documents()
    report = await until_disconnect(request, run_local, inspect_migration_backups, documents)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/backups/remove",
    dependencies=[require_loopback(
        "Manage migration backups from local Helios.",
        header=("x-helios-maintenance", "remove-migration-backups"),
    )],
)
async def remove_storage_backups(payload: BackupRemovalRequest):
    """Remove only reviewed migration backups eligible at the time of deletion."""
    documents = storage_backup_documents(remove=True)
    report = await run_local(remove_migration_backups, documents, payload.items)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


def conversation_cleanup_blocker(conversation_id: str) -> str | None:
    """Read live request, Workspace, memory, and work protection without changing state."""
    runtime = current_runtime()
    if runtime.context_recovery.is_busy(conversation_id):
        return "request_in_progress"
    workspace = runtime.conversation_workspaces.saved.get(conversation_id)
    if workspace is not None and workspace.session_id in runtime.workspace_operations.values():
        return "workspace_in_use"
    if runtime.memory_service.is_background_running(conversation_id):
        return "memory_update_in_progress"
    try:
        status = runtime.work_run_store.unfinished_status(conversation_id)
    except (sqlite3.Error, WorkContextUnavailableError):
        return "work_status_unavailable"
    if status in DORMANT_STATES:
        return f"work_run_{status}"
    return "work_run_in_progress" if status is not None else None


@router.get(
    "/api/storage/conversations",
    dependencies=[require_loopback("Review saved conversations from local Helios.")],
)
async def review_storage_conversations(
    request: Request, updated_before: AwareDatetime,
    offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
):
    """List a metadata-only page of saved conversations older than the selected time."""
    manager = current_runtime().conversation_manager
    cutoff = cleanup_timestamp(updated_before)
    ordered = sorted(
        (updated_at, conversation.id, conversation.title)
        for conversation in manager.saved_conversations()
        if (updated_at := cleanup_timestamp(conversation.updated_at)) < cutoff
    )
    page = ordered[offset:offset + limit]
    sources = [manager.saved_transcript(identity) for _, identity, _ in page]
    files = await until_disconnect(request, run_local, review_transcripts, sources)
    items = []
    for (updated_at, identity, title), source, file in zip(page, sources, files, strict=True):
        item = {"id": identity, "title": title, "updated_at": updated_at.isoformat()}
        if file is None or manager.get(identity) is None or manager.saved_transcript(identity) != source:
            item.update(state="unavailable")
        elif (reason := conversation_cleanup_blocker(identity)) is not None:
            item.update(state="protected", reason=reason, size_bytes=file["size_bytes"])
        else:
            item.update(state="available", **file)
        items.append(item)
    next_offset = offset + len(items)
    return JSONResponse({
        "items": items, "total": len(ordered), "updated_before": cutoff.isoformat(),
        "next_offset": next_offset if next_offset < len(ordered) else None,
    }, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/conversations/remove",
    dependencies=[require_loopback(
        "Remove saved conversations from local Helios.",
        header=("x-helios-maintenance", "remove-conversations"),
    )],
)
async def remove_storage_conversations(payload: ConversationCleanupRequest):
    """Revalidate each selected idle conversation and use normal deletion to release its references."""
    runtime = current_runtime()
    if runtime.maintenance is not None and runtime.maintenance.pending is not None:
        raise HTTPException(status_code=409, detail={
            "code": "storage_maintenance_in_progress",
            "message": "Wait for storage maintenance to finish before removing conversations.",
        })
    cutoff = cleanup_timestamp(payload.updated_before)
    candidates = set()
    items = []
    for selection in payload.items:
        item = {"id": selection.id}
        items.append(item)
        conversation = runtime.conversation_manager.get(selection.id)
        if conversation is None:
            item.update(outcome="missing")
            continue
        if cleanup_timestamp(conversation.updated_at) >= cutoff:
            item.update(outcome="changed")
            continue
        if (reason := conversation_cleanup_blocker(conversation.id)) is not None:
            item.update(outcome="protected", reason=reason)
            continue
        # The check and the mutation run without a suspension on the owning event loop.
        try:
            released = remove_saved_conversation(conversation.id, reviewed_revision=selection.revision)
        except ConversationFileChanged:
            item.update(outcome="changed")
            continue
        except ConversationFileUnavailable:
            item.update(outcome="unavailable")
            continue
        except OSError:
            logger.exception("Could not remove conversation: %s", conversation.id)
            item.update(outcome="failed")
            continue
        if released is None:
            item.update(outcome="missing")
        else:
            candidates.update(released)
            item.update(outcome="removed")
    if candidates:
        await collect_attachments(candidates)
    return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})


@router.get(
    "/api/storage/attachments",
    dependencies=[require_loopback("Review attachment copies from local Helios.")],
)
async def review_storage_attachments(
    request: Request, offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
):
    """List managed attachment copies and their eligibility for removal."""
    store = current_runtime().attachment_store
    report = await attachment_storage_work(request, store.review_cleanup, offset, limit)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/attachments/remove",
    dependencies=[require_loopback(
        "Remove attachment copies from local Helios.",
        header=("x-helios-maintenance", "remove-attachment-copies"),
    )],
)
async def remove_storage_attachments(request: Request, payload: AttachmentCleanupRequest):
    """Remove only reviewed copies that are still unreferenced and eligible."""
    runtime = current_runtime()
    if runtime.maintenance is not None and runtime.maintenance.pending is not None:
        raise HTTPException(status_code=409, detail={
            "code": "storage_maintenance_in_progress",
            "message": "Wait for storage maintenance to finish before removing attachment copies.",
        })
    selected = [(str(item.attachment_id), item.revision) for item in payload.items]
    report = await attachment_storage_work(request, runtime.attachment_store.remove_reviewed_copies, selected)
    for item in report["items"]:
        if item["outcome"] in {"removed", "pending_removal"}:
            runtime.context_recovery.invalidate_attachment(item["attachment_id"])
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/maintenance",
    dependencies=[require_loopback(
        "Start the deep check from local Helios Settings.",
        header=("x-helios-maintenance", "deep-check"),
    )],
)
async def start_storage_maintenance():
    """Accept one fixed offline check from the local Settings interface."""
    maintenance = current_runtime().maintenance
    if maintenance is None:
        raise HTTPException(status_code=409, detail="Deep checks require the Helios managed launcher.")
    try:
        job = maintenance.queue_check()
    except MaintenanceBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not schedule the deep check. Try again.") from None
    return JSONResponse(job, status_code=202, headers={"Cache-Control": "no-store"})


@router.get(
    "/api/storage/recovery/preview",
    dependencies=[require_loopback("View the recovery preview from local Helios.")],
)
async def storage_recovery_preview_status():
    """Return the latest saved attachment preview or its current ticket."""
    return await storage_recovery_status(RECOVERY_PREVIEW)


@router.get(
    "/api/storage/recovery/apply",
    dependencies=[require_loopback("View the recovery copy from local Helios.")],
)
async def storage_recovery_copy_status():
    """Return the latest verified copy outcome or its current ticket."""
    return await storage_recovery_status(RECOVERY_APPLY)


async def storage_recovery_status(operation: RecoveryOperation):
    """Expose one recovery operation's result and managed capability."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    job = (await run_local(maintenance.recovery_status, operation) if maintenance is not None else
           await run_local(load_recovery_result, runtime.storage_root, operation))
    return JSONResponse({"available": maintenance is not None, "job": job},
                        headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/recovery/preview",
    dependencies=[require_loopback(
        "Start the recovery preview from local Helios.",
        header=("x-helios-maintenance", RECOVERY_PREVIEW),
    )],
)
async def start_storage_recovery_preview(request: Request, payload: RecoveryPreviewRequest):
    """Schedule a read-only attachment recovery preview on the managed launcher."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    if maintenance is None:
        raise HTTPException(status_code=409, detail="Recovery previews require the Helios managed launcher.")
    try:
        backup = await until_disconnect(
            request, run_local, resolve_recovery_backup, runtime.storage_root, payload.backup_path,
        )
        job = maintenance.queue_recovery_preview(backup)
    except StorageRecoveryError as error:
        raise HTTPException(status_code=400, detail={"code": error.code, "message": str(error)}) from None
    except MaintenanceBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not schedule the recovery preview. Try again.") from None
    return JSONResponse(job, status_code=202, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/recovery/preview/backup",
    status_code=204,
    dependencies=[require_loopback(
        "Check the backup folder from local Helios.",
        header=("x-helios-maintenance", "recovery-preview-backup"),
    )],
)
async def check_storage_recovery_backup(request: Request, payload: RecoverySelectionRequest):
    """Check whether a selected folder matches the saved preview without scheduling maintenance."""
    runtime = current_runtime()
    if runtime.maintenance is None or runtime.maintenance.pending is not None:
        raise HTTPException(status_code=409, detail="Attachment recovery is unavailable.")
    try:
        await until_disconnect(
            request, run_local, resolve_preview_backup, runtime.storage_root, payload.preview_id, payload.backup_path,
        )
    except StorageRecoveryError as error:
        status = 400 if error.code == "invalid_backup_dir" else 409
        raise HTTPException(status_code=status, detail={"code": error.code, "message": str(error)}) from None
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post(
    "/api/storage/recovery/apply",
    dependencies=[require_loopback(
        "Confirm the recovery copy from local Helios.",
        header=("x-helios-maintenance", RECOVERY_APPLY),
    )],
)
async def start_storage_recovery_copy(request: Request, payload: RecoveryCopyRequest):
    """Queue a reviewed repair that publishes a separate copy under offline ownership."""
    runtime = current_runtime()
    maintenance = runtime.maintenance
    if maintenance is None:
        raise HTTPException(status_code=409, detail="Recovery copies require the Helios managed launcher.")
    try:
        parameters = await until_disconnect(
            request, run_local, prepare_recovery_copy, runtime.storage_root,
            payload.preview_id, payload.backup_path, payload.output_dir,
        )
        job = maintenance.queue_recovery_copy(parameters)
    except StorageRecoveryError as error:
        status = 400 if error.code in {"invalid_backup_dir", "invalid_output_dir"} else 409
        raise HTTPException(status_code=status, detail={"code": error.code, "message": str(error)}) from None
    except MaintenanceBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except OSError:
        raise HTTPException(status_code=500, detail="Could not schedule the recovery copy. Try again.") from None
    return JSONResponse(job, status_code=202, headers={"Cache-Control": "no-store"})


@router.put("/api/settings")
async def update_application_settings(payload: UpdateSettingsRequest):
    """Persist an update before publishing a new immutable request policy."""
    runtime = current_runtime()
    try:
        candidate = runtime.settings_service.prepare_update(
            payload.model_dump(exclude_unset=True)
        )
        new_budget = ContextBudget(
            candidate.context_token_budget, candidate.context_output_reserve,
            candidate.max_summary_calls,
            reserve_output=False,
        )
        new_attachments = AttachmentService(
            runtime.workspace_service, limits=candidate.attachment_limits(), store=runtime.attachment_store,
            protected=runtime.protected_paths,
        )
        new_ai = runtime.ai_service.with_output_limit(candidate.context_output_reserve)
        new_memory = runtime.memory_service.with_settings(
            new_ai, new_budget,
            candidate.summary_trigger_tokens, candidate.keep_recent_tokens,
            memory_generation_enabled=candidate.memory_generation_enabled,
            memory_use_saved_summaries=candidate.memory_use_saved_summaries,
            memory_background_enabled=candidate.memory_background_enabled,
        )
        changed = {
            name for name, value in candidate.to_dict().items()
            if value != getattr(runtime.settings_service.current, name)
        }
        runtime.settings_service.save(candidate)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "settings_invalid", "message": str(exc),
        }) from exc
    except SettingsStorageError as exc:
        logger.exception("Could not save application settings")
        conflict = exc.reason in {"conflict", "locked"}
        raise HTTPException(status_code=409 if conflict else 500, detail={
            "code": (
                "settings_storage_conflict" if conflict else "settings_save_failed"
            ),
            "message": str(exc),
        }) from exc
    # No await separates disk publication from the event-loop policy swap.
    new_memory.invalidate_policy(
        preserve_generation=changed <= {"memory_background_enabled"},
        preserve_use=changed <= {"memory_generation_enabled", "memory_background_enabled"},
    )
    runtime.attachment_service, runtime.ai_service, runtime.context_budget, runtime.memory_service = (
        new_attachments, new_ai, new_budget, new_memory,
    )
    return application_settings_response()


def validate_selection_entries(
    paths: list[str], limits: AttachmentService
) -> None:
    """Bound raw path aliases using the resource policy captured for a request."""
    if len(paths) > max(200, limits.MAX_FILES * 4):
        raise HTTPException(status_code=422, detail={
            "code": "attachment_selection_too_large",
            "message": "Too many file selection entries.",
        })


def resolve_context_policy(
    profile_id: str | None = None,
    mode: str | None = None,
    input_budget: int | None = None,
    *,
    budget: ContextBudget | None = None,
    default_mode: str | None = None,
    input_budget_mode: str | None = None,
    app_settings: AppSettings | None = None,
    profile_data: ConnectionProfile | None = None,
) -> ContextPolicy:
    """Resolve defaults and optional profile settings without contacting the provider."""
    runtime = current_runtime()
    profile = profile_data or (
        runtime.profile_service.get_profile(profile_id)
        if profile_id else runtime.profile_service.get_active_profile()
    )
    if profile_id and profile is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    current = app_settings or runtime.settings_service.current
    try:
        return ContextPolicy.resolve(
            profile or ConnectionProfile(), budget or runtime.context_budget,
            default_mode or current.context_preflight_mode,
            mode, input_budget, input_budget_mode=input_budget_mode,
            default_input_budget_mode=current.context_input_budget_mode,
            default_input_budget=current.context_input_budget,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def estimate_resume_context(run: dict, conversation, workspace, profile: ConnectionProfile, request: Request | None):
    """Size the saved continuation without claiming it or running pending tools."""
    runtime = current_runtime()
    store = runtime.work_run_store
    run_id = run["id"]
    try:
        saved = require_resume_authority(run, conversation, workspace)
        active_tools = saved_work_tools(run)
        memory_used = saved.get("memory_used") or PromptBuilder.has_memory_context(
            saved["instructions"], saved["input_messages"],
        )
        segment = store.current_segment(run_id)
        base = store.segment_context(run_id, segment["id"])
        if not base:
            raise WorkContextUnavailableError("The current model's saved input is unavailable.")
        switching = segment["profile"]["id"] != profile.id

        def selected_policy() -> ContextPolicy:
            """Check memory permission and the input policy for the selected continuation model."""
            if memory_used and not runtime.memory_service.capture_policy(profile.id).policy["use_saved_summaries"]:
                raise ContextChangedError("The selected model does not allow the memory used by this checkpoint.")
            return (resolve_context_policy(profile.id, profile_data=profile) if switching
                    else ContextPolicy(**segment["context_policy"]))

        policy = selected_policy()
        snapshot = copy(workspace)
        preparation = await until_disconnect(
            request, run_local, require_resume_local_inputs, snapshot, base,
            resume_observations(store, run_id, base), purpose=resume_workspace_action(run),
            strict_reads=project_reads_require_approval(run),
        )
        refresh = preparation if isinstance(preparation, WorkspaceRefresh) else None
        pending_tools = False
        if switching or refresh:
            material, inputs, _ = portable_resume_inputs(store, run, base, refresh)
            instructions = material["instructions"]
        else:
            replay = store.paused_context(run_id, conversation.id)
            instructions, inputs = base["instructions"], [*base["input_messages"], *replay]
            pending_tools = bool(store.pending_tools(run_id))
        tokens = await until_disconnect(
            request, run_local, ContextBudget.estimate,
            instructions + active_tools.instructions + RESUMED_INSTRUCTIONS, inputs,
            tools=active_tools.functions, visual_tokens=base.get("visual_tokens", 0),
        )
        current = store.get(run_id, conversation.id)
        if current != run or runtime.profile_service.get_profile(profile.id) != profile or selected_policy() != policy:
            raise ContextChangedError("The paused checkpoint or model changed. Refresh the estimate.")
        require_resume_authority(current, conversation, workspace, saved)
    except WorkspaceEvidenceChanged as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ContextChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AttachmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {
        "scope": "resume", "pending_tool_results": pending_tools,
        **({"workspace_refreshed": True} if refresh else {}),
        "estimated_input_tokens": tokens,
        "declared_model_input_limit": reply_input_capacity(profile, policy.max_output_tokens),
    }


@router.post("/api/context/estimate")
async def estimate_saved_context(payload: ContextEstimateRequest, request: Request = None):
    """Estimate the draft or paused input without starting chat, tools, or a summary."""
    runtime = current_runtime()
    live_workspace = resolve_workspace(payload.conversation_id, payload.workspace_session_id)
    require_workspace_revision(payload.workspace_revision, payload.workspace_session_id, live_workspace)
    conversation_id = runtime.conversation_workspaces.owner(live_workspace)
    conversation = runtime.conversation_manager.get(conversation_id) if conversation_id is not None else None
    profile = runtime.profile_service.get_profile(payload.profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    try:
        paused = runtime.work_run_store.paused_run(conversation.id) if conversation else None
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if payload.paused_run_id is not None and (not paused or paused["id"] != payload.paused_run_id):
        raise HTTPException(status_code=409, detail="The paused checkpoint changed. Reopen the conversation.")
    if paused:
        if not profile.is_configured:
            raise HTTPException(status_code=409, detail="Choose a model with a configured connection to preview Resume.")
        return await estimate_resume_context(paused, conversation, live_workspace, profile, request)

    workspace = copy(live_workspace)
    history = conversation.messages if conversation else []
    version = conversation.version if conversation else None
    choice = runtime.conversation_workspaces.work_tools(live_workspace)
    active_tools = resolve_requested_work_tools(choice.enabled)
    tools = active_tools.functions or None
    suffix = active_tools.instructions
    if active_tools.uses_workspace:
        require_selected_workspace(live_workspace)

    policy = resolve_context_policy(payload.profile_id, profile_data=profile)
    budget, memory = runtime.context_budget, runtime.memory_service
    use_summary = memory.capture_policy(payload.profile_id).policy["use_saved_summaries"]
    summary = conversation.memory_summary if conversation and use_summary else ""
    start = conversation.summarized_message_count if summary.strip() else 0
    if not 0 < start <= len(history):
        start = 0
    limits = [value for value in (
        policy.input_budget if policy.mode != "off" else None,
        policy.declared_model_input_limit,
    ) if value is not None]
    attachments = copy(runtime.attachment_service)
    attachments.workspace = workspace
    sources = payload.attachment_sources
    validate_selection_entries(sources, attachments)
    if any(source.source == "workspace" for source in sources):
        require_selected_workspace(workspace)
    protected = project_protected_paths()
    prepare_attachments = runtime.attachment_preview_cache.prepare

    def estimate_inputs(builder: PromptBuilder) -> int:
        """Assemble current files first, then admit saved copies to the remaining budget."""
        draft_attachments = prepare_attachments(attachments, sources)
        instructions, inputs = builder.build(
            history, payload.prompt.strip(), build_project_overview(workspace, protected),
            summary, start, attachment_content=draft_attachments.content,
        )
        slots = builder.attachment_history_slots(history[start:], inputs)
        if slots:
            replay = replay_history_attachments(
                instructions, inputs, slots, attachments, draft_attachments,
                min(limits, default=budget.input_limit), tools=tools, instructions_suffix=suffix,
                preview_prepare=prepare_attachments,
            )
            instructions, inputs = replay.instructions, replay.inputs
        return budget.estimate(
            instructions + suffix, inputs, tools=tools, visual_tokens=draft_attachments.visual_tokens,
        )

    async def estimate() -> int:
        """Load retained observations on the thread that owns the SQLite connection."""
        builder = PromptBuilder(runtime.work_run_store, conversation_id, reply_tools=tools)
        return await run_local(estimate_inputs, builder.with_loaded_observations(history[start:]))

    try:
        tokens = await until_disconnect(request, estimate)
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=409, detail="Saved work context is unavailable.") from exc
    except AttachmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    require_workspace_revision(payload.workspace_revision, payload.workspace_session_id, live_workspace)
    try:
        paused_changed = (
            conversation is not None and runtime.work_run_store.paused_run(conversation.id) is not None
        )
    except WorkContextUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if (
        resolve_workspace(payload.conversation_id, payload.workspace_session_id) is not live_workspace
        or runtime.conversation_workspaces.work_tools(live_workspace) != choice
        or (conversation is not None and conversation.version != version)
        or paused_changed
        or runtime.profile_service.get_profile(payload.profile_id) != profile
        or runtime.memory_service is not memory
    ):
        raise HTTPException(status_code=409, detail="The saved context changed. Refresh the estimate.")
    return {
        "scope": "draft",
        "estimated_input_tokens": tokens,
        "declared_model_input_limit": policy.declared_model_input_limit,
    }


def context_policy_response(profile: ConnectionProfile | None) -> dict:
    """Describe the effective policy and its sources against saved app settings."""
    runtime = current_runtime()
    candidate = profile or ConnectionProfile()
    current = runtime.settings_service.current
    policy = resolve_context_policy(app_settings=current, profile_data=candidate)
    output_source = "provider_default"
    if policy.max_output_tokens is not None:
        if policy.max_output_tokens == candidate.output_token_limit:
            output_source = (
                "app_and_profile" if policy.max_output_tokens == current.context_output_reserve
                else "profile"
            )
        else:
            output_source = "app"
    return {
        **estimation_metadata(
            enabled=policy.mode != "off" and policy.input_budget is not None,
        ),
        "mode": policy.mode, "input_budget": policy.input_budget,
        "input_check_source": "profile" if candidate.context_preflight_mode else "app",
        "input_budget_source": policy.input_budget_source,
        "input_budget_inherited": candidate.context_input_budget_mode == "inherit",
        "app_input_budget_mode": current.context_input_budget_mode,
        "legacy_input_policy": policy.legacy_input_policy,
        "declared_model_input_limit": policy.declared_model_input_limit,
        "max_output_tokens": policy.max_output_tokens,
        "output_limit_source": output_source,
        "declared_model_max_output_tokens": policy.declared_model_max_output_tokens,
        "summary_policy": runtime.memory_service.describe_summary_policy(profile),
        "local_attachment_limits": {
            name: getattr(runtime.attachment_service, name)
            for name in vars(AttachmentService) if name.startswith("MAX_")
        },
    }


def context_policy_profile(profile_id: str | None) -> ConnectionProfile | None:
    """Look up an explicitly named profile without substituting the default."""
    runtime = current_runtime()
    if not profile_id:
        return runtime.profile_service.get_active_profile()
    profile = runtime.profile_service.get_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found.")
    return profile


@router.get("/api/context-policy")
async def context_policy_settings(profile_id: str | None = None):
    """Expose the selected profile's saved policy and local resource limits."""
    return context_policy_response(context_policy_profile(profile_id))


@router.post("/api/context-policy/preview")
async def preview_context_policy(payload: ProfileContextPreviewRequest):
    """Resolve a draft profile without saving settings or accessing a provider."""
    base = context_policy_profile(payload.profile_id) if payload.profile_id else None
    try:
        changes = normalize_profile_context_settings(
            payload.model_dump(exclude={"profile_id"}, exclude_unset=True)
        )
        candidate = replace(base or ConnectionProfile(), **changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return context_policy_response(candidate)


async def attachment_error_response(_: Request, exc: AttachmentError):
    """Return source errors without exposing original bytes or internal paths."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail()})


async def attachment_storage_work(request, action, *args):
    """Run storage access off the event loop and sanitize operating-system failures."""
    try:
        return await until_disconnect(request, run_local, action, *args)
    except AttachmentError:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        raise AttachmentError(
            "attachment_storage_unavailable", "Attachment storage could not be accessed. Check local storage and try again.", "", 500,
        ) from None


@router.post("/api/attachments/uploads", status_code=201)
async def upload_attachment(
    request: Request, filename: str = Query(min_length=1, max_length=255),
):
    """Receive bounded raw bytes and publish only a fully validated reusable original."""
    runtime = current_runtime()
    service = copy(runtime.attachment_service)
    upload = runtime.attachment_store.stage(
        filename, min(service.MAX_FILE_BYTES, service.MAX_TOTAL_BYTES),
    )
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdecimal():
            raise HTTPException(status_code=400, detail="Invalid Content-Length.")
        if int(length) > upload.max_bytes:
            raise AttachmentError(
                "attachment_too_large", f"Upload exceeds the local read limit of {upload.max_bytes} bytes.", filename, 413,
            )
    accepted = False
    try:
        await run_local(upload.open)
        async for chunk in request.stream():
            for offset in range(0, len(chunk), 65536):
                await run_local(upload.write, chunk[offset:offset + 65536])
        await run_local(upload.seal)
        metadata = await until_disconnect(request, run_local, service.validate_upload, upload)
        stored = await until_disconnect(request, run_local, upload.publish)
        accepted = True
        return {**stored, "inspection": metadata}
    except ClientDisconnect:
        raise HTTPException(status_code=499, detail="Upload cancelled.") from None
    except (OSError, sqlite3.Error):
        raise AttachmentError(
            "attachment_storage_unavailable", "The upload could not be stored. Check local storage and select the file again.", filename, 500,
        ) from None
    finally:
        with anyio.CancelScope(shield=True):
            await run_local(upload.abort, discard=not accepted)


@router.get("/api/attachments/uploads")
async def list_uploaded_attachments(request: Request = None):
    """List retained originals for reuse without loading their contents."""
    runtime = current_runtime()
    return {"uploads": await attachment_storage_work(request, runtime.attachment_store.list)}


@router.put("/api/attachments/drafts/{draft_id}")
async def retain_attachment_draft(
    draft_id: UUID, payload: AttachmentDraftRequest, request: Request = None,
):
    """Renew, release, or close a tab's draft and persist accepted closes on disconnect."""
    runtime = current_runtime()
    await attachment_storage_work(
        None if payload.close else request, runtime.attachment_store.replace_draft, str(draft_id),
        [str(identity) for identity in payload.attachment_ids],
        [str(identity) for identity in payload.released_attachment_ids],
        payload.close,
    )
    return {"retained": True}


@router.get("/api/attachments/uploads/{attachment_id}")
async def get_uploaded_attachment(attachment_id: UUID, request: Request = None):
    """Return one live upload's metadata using an opaque identifier."""
    runtime = current_runtime()
    return await attachment_storage_work(request, runtime.attachment_store.get, str(attachment_id))


@router.delete("/api/attachments/uploads/{attachment_id}")
async def delete_uploaded_attachment(attachment_id: UUID, request: Request = None):
    """Delete an unreferenced copy; conversations, drafts, and requests retain theirs."""
    runtime = current_runtime()
    await attachment_storage_work(request, runtime.attachment_store.delete, str(attachment_id))
    runtime.context_recovery.invalidate_attachment(str(attachment_id))
    return {"deleted": True}


@router.post("/api/attachments/inspect")
async def inspect_attachments(
    payload: AttachmentSelectionRequest, request: Request = None
):
    """Validate local attachments without provider calls or returning binary contents."""
    runtime = current_runtime()
    request_attachments = copy(runtime.attachment_service)
    live_workspace = resolve_workspace(
        payload.conversation_id, payload.workspace_session_id,
    )
    request_attachments.workspace = copy(live_workspace)
    request_budget = runtime.context_budget
    request_settings = runtime.settings_service.current
    sources = [
        WorkspaceAttachment(source="workspace", path=path) for path in payload.paths
    ] + payload.attachment_sources
    workspace_bound = any(source.source == "workspace" for source in sources)
    if workspace_bound:
        require_workspace_revision(
            payload.workspace_revision, payload.workspace_session_id, live_workspace,
        )
        require_selected_workspace(request_attachments.workspace)
    validate_selection_entries(sources, request_attachments)
    release = claim_workspace(request_attachments.workspace) if workspace_bound else None
    try:
        prepared = await until_disconnect(
            request, run_local,
            request_attachments.prepare_sources if payload.attachment_sources else request_attachments.prepare,
            sources if payload.attachment_sources else payload.paths,
        )
    except AttachmentError as exc:
        detail = exc.detail()
        if exc.source_index is not None:
            detail["source_index"] = exc.source_index
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    finally:
        if release is not None:
            release()
    if workspace_bound:
        require_workspace_root(
            request_attachments.workspace.root, request_attachments.workspace.revision,
            live_workspace,
        )
    policy = resolve_context_policy(
        payload.profile_id, payload.context_preflight_mode,
        payload.context_input_budget,
        budget=request_budget, app_settings=request_settings,
        input_budget_mode=payload.context_input_budget_mode,
    )
    assessment = policy.assess(
        "", [{"role": "user", "content": prepared.content}],
        visual_tokens=prepared.visual_tokens,
    )
    return {
        "files": prepared.metadata,
        "estimated_context_tokens": assessment["estimated_input_tokens"],
        "context_input_limit": policy.input_budget,
        "context_policy": assessment,
        "estimate_scope": "attachments_only; chat also includes the question, workspace, and history",
        "model_support": "validated_by_provider_on_chat",
    }


def chat_preparation_error(exc: Exception) -> HTTPException:
    """Preserve public preparation errors for both HTTP and streaming clients."""
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, RecoveryError):
        return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc)})
    if isinstance(exc, AttachmentError):
        return HTTPException(status_code=exc.status_code, detail=exc.detail())
    if isinstance(exc, ConnectionConfigurationError):
        return HTTPException(status_code=400, detail={
            "code": "connection_not_configured", "category": "configuration",
            "message": str(exc),
        })
    logger.error("Chat preparation failed (error_type=%s)", type(exc).__name__)
    return HTTPException(
        status_code=500,
        detail=ProviderFailure("request_failed").detail(phase="preparation"),
    )


@router.post("/api/chat")
async def chat(payload: ChatRequest, request: Request = None):
    """Claim one conversation and honor explicit, one-use recovery authorization."""
    runtime = current_runtime()
    operation = None
    requested_profile_id = payload.profile_id
    stream_preparation = payload.stream_preparation
    try:
        operation_id = str(payload.operation_id) if payload.operation_id else None
        ticket = (
            runtime.context_recovery.get(str(payload.recovery_id))
            if payload.recovery_id else None
        )
        if ticket is not None:
            data = ticket.data
            conversation = data["conversation"]
            if (
                not runtime.conversation_manager.is_active(conversation)
                or conversation.messages is not data["messages"]
                or conversation.version != data["version"]
                or not data["memory"].policy_is_current(data["summary_policy"])
            ):
                raise RecoveryError("The conversation or connection policy changed after this failure. Review the current input and send a new request.")
            live_workspace = runtime.conversation_workspaces.for_conversation(conversation)
            if data.get("workspace_root") is not None:
                require_workspace_root(
                    data["workspace_root"], data["workspace_revision"],
                    live_workspace,
                )
            payload = ChatRequest(
                prompt=data["prompt"], conversation_id=conversation.id,
                profile_id=data["profile_id"],
                report_input_context=payload.report_input_context,
                regenerate_message_index=data["user_index"],
                expected_conversation_version=data["version"],
                attachment_sources=data.get("attachment_sources"),
            )
            active_tools = resolve_work_tools(())
        else:
            live_workspace = resolve_workspace(
                payload.conversation_id, payload.workspace_session_id,
            )
            active_tools = resolve_requested_work_tools(payload.requested_work_tools)
            if payload.workspace_change_policy == "refresh_and_replan" and not any(
                tool["name"] in PROJECT_CHANGE_FUNCTIONS for tool in active_tools.functions
            ):
                raise HTTPException(status_code=422, detail="Automatic replanning requires file changes to be enabled.")
            if (
                payload.conversation_id is not None
                or payload.workspace_session_id is not None
                or chat_uses_workspace(payload, active_tools)
            ):
                require_workspace_revision(
                    payload.workspace_revision, payload.workspace_session_id, live_workspace,
                )
            if chat_uses_workspace(payload, active_tools):
                require_selected_workspace(live_workspace)
            if payload.expected_work_tools_revision is not None:
                tools = runtime.conversation_workspaces.work_tools(live_workspace)
                if (tools.revision != payload.expected_work_tools_revision
                        or set(active_tools.requested) != set(tools.enabled)):
                    raise work_tools_conflict(tools)
            conversation = (
                runtime.conversation_manager.get(payload.conversation_id or "")
                if payload.conversation_id is not None or payload.regenerate_message_index is not None
                else None
            )
            draft = runtime.conversation_workspaces.draft(live_workspace.session_id)
            if (
                conversation is None and payload.conversation_id is None
                and draft is not None and draft.conversation_id is not None
            ):
                conversation = runtime.conversation_manager.get(draft.conversation_id)
            if conversation is None and (
                payload.conversation_id is not None
                or payload.regenerate_message_index is not None
                or (draft is not None and draft.conversation_id is not None)
            ):
                raise HTTPException(status_code=404, detail="Conversation not found.")
            if conversation is not None:
                request_profile_id = resolve_conversation_profile(
                    conversation, payload.profile_id,
                    payload.expected_profile_revision,
                )
            else:
                if payload.expected_profile_revision not in {None, 0}:
                    raise HTTPException(status_code=409, detail={
                        "code": "conversation_profile_changed",
                        "message": "A new conversation has no saved model revision. Review the selected model and try again.",
                    })
                request_profile_id = runtime.ai_service.resolve_profile_id(payload.profile_id)
                conversation = runtime.conversation_workspaces.adopt(
                    live_workspace, profile_id=request_profile_id,
                )
            payload = payload.model_copy(update={"profile_id": request_profile_id})
            live_workspace = runtime.conversation_workspaces.for_conversation(conversation)
            index = payload.regenerate_message_index
            if (
                index is not None and index < len(conversation.messages)
                and payload.attachment_sources is None
                and conversation.messages[index].attachment_sources
            ):
                payload = payload.model_copy(update={
                    "attachment_sources": ATTACHMENT_SOURCES.validate_python(
                        conversation.messages[index].attachment_sources,
                    ),
                })
                if any(
                    source.source == "workspace" and (
                        source.workspace_revision is None or source.workspace_session_id is None
                    ) for source in payload.attachment_sources
                ):
                    raise HTTPException(status_code=409, detail={
                        "code": "attachment_workspace_changed",
                        "message": "Saved Workspace attachments have no connection identity. Select the files again or remove them before regenerating.",
                    })
            if chat_uses_workspace(payload, active_tools):
                require_workspace_revision(
                    payload.workspace_revision, payload.workspace_session_id, live_workspace,
                )
                require_selected_workspace(live_workspace)
        require_resolved_work_wait(conversation.id)
        operation = runtime.context_recovery.begin(
            conversation.id, ticket=ticket,
            operation_id=operation_id,
        )
        if ticket is None and requested_profile_id is not None:
            try:
                runtime.conversation_manager.set_profile(
                    conversation, request_profile_id,
                    expected_revision=payload.expected_profile_revision,
                )
            except OSError as exc:
                logger.error("Could not save request profile selection (error_type=%s)", type(exc).__name__)
                raise HTTPException(status_code=500, detail={
                    "code": "conversation_profile_save_failed",
                    "message": "Could not save this conversation's model selection. No request was sent.",
                }) from None
        workspace_bound = (
            data.get("workspace_bound", data.get("workspace_root") is not None)
            if ticket is not None else (
                chat_uses_workspace(payload, active_tools) or live_workspace.root is not None
            )
        )
        if workspace_bound:
            operation.release_workspace = claim_workspace(live_workspace)
        upload_ids = [
            str(source.attachment_id) for source in payload.attachment_sources or []
            if source.source == "upload"
        ]
        operation.release_attachments = runtime.attachment_store.claim(upload_ids)
        if ticket is not None and upload_ids:
            await until_disconnect(
                request, run_local, runtime.attachment_store.validate_originals, upload_ids,
            )
        if stream_preparation:
            async def prepare_with_progress(progress: MemoryPreparation):
                """Prepare the claimed turn under the streaming disconnect watcher."""
                return await prepare_chat(
                    payload, conversation, operation, active_tools, progress=progress,
                )

            return ChatPreparationResponse(prepare_with_progress, operation=operation)
        return await until_disconnect(
            request, prepare_chat, payload, conversation, operation, active_tools,
        )
    except HTTPException:
        if operation is not None:
            operation.close()
        raise
    except Exception as exc:
        if operation is not None:
            operation.close()
        raise chat_preparation_error(exc) from None
    except BaseException:
        if operation is not None:
            operation.close()
        raise


async def prepare_chat(
    payload: ChatRequest, conversation, operation, active_tools: ResolvedWorkTools, *,
    progress: MemoryPreparation | None = None,
):
    """Prepare a versioned conversation turn and return its server-sent response stream."""
    runtime = current_runtime()
    ticket = operation.ticket
    data = ticket.data if ticket is not None else None
    request_ai = data["ai"] if data else runtime.ai_service
    request_memory = data["memory"] if data else runtime.memory_service
    request_attachments = copy(runtime.attachment_service)
    live_workspace = runtime.conversation_workspaces.for_conversation(conversation)
    request_workspace = copy(live_workspace)
    workspace_bound = (
        data.get("workspace_bound", data.get("workspace_root") is not None)
        if data else (
            chat_uses_workspace(payload, active_tools) or request_workspace.root is not None
        )
    )
    request_attachments.workspace = request_workspace
    request_budget = runtime.context_budget
    request_settings = runtime.settings_service.current
    resume_workspace = None
    resume_selected_fingerprint = None
    resume_selected_files = (
        payload.workspace_files + payload.attachment_files
        + ([payload.workspace_file] if payload.workspace_file else [])
        + [source.path for source in payload.attachment_sources or [] if source.source == "workspace"]
    )
    if active_tools.uses_workspace:
        editing = EDIT_PROJECT_FILES in active_tools.requested
        if editing:
            await check_edit_volume(request_workspace.root)
        try:
            await run_local(validate_project_policy, request_workspace, project_protected_paths())
        except ProjectReadError as exc:
            raise HTTPException(status_code=400, detail={
                "code": exc.code,
                "message": "Workspace exclusion rules could not be verified. Open Workspace to review the custom rules and selected exclusions before using Work tools.",
            }) from None
        try:
            resume_workspace = await run_local(
                workspace_checkpoint, request_workspace, project_protected_paths(),
            )
            resume_selected_fingerprint = await run_local(
                selected_files_fingerprint, request_workspace, resume_selected_files,
                protected=project_protected_paths(),
                max_total_bytes=request_attachments.MAX_TOTAL_BYTES,
            )
        except ContextChangedError:
            resume_workspace = None
            logger.info("Pause is unavailable because the Workspace checkpoint could not be verified.")
        if editing and resume_workspace is None:
            raise HTTPException(status_code=409, detail={
                "code": "edit_approval_unavailable",
                "message": "Helios could not verify the Workspace for file changes. Check the folder or turn off Edit files.",
            })
        if payload.project_read_approval == "ask" and resume_workspace is None:
            raise HTTPException(status_code=409, detail={
                "code": "approval_unavailable",
                "message": "The Workspace could not be verified for read approval. Review the Workspace and try again.",
            })
    validate_selection_entries(
        payload.workspace_files + payload.attachment_files + (payload.attachment_sources or [])
        + ([payload.workspace_file] if payload.workspace_file else []),
        request_attachments,
    )
    profile_id = request_ai.resolve_profile_id(payload.profile_id)
    pinned_profile = (
        data["profile"] if data else runtime.profile_service.get_profile(profile_id)
    )
    pinned_profile = replace(pinned_profile) if pinned_profile is not None else None
    request_memory_policy = (
        data["summary_policy"] if data else request_memory.capture_policy(profile_id)
    )
    recovery_policy = (
        request_memory_policy if data
        else request_memory.capture_policy(profile_id, one_shot=True)
    )
    background_tasks = BackgroundTasks()
    if payload.regenerate_message_index is None:
        history_end = len(conversation.messages)
        user_prompt = payload.prompt
    else:
        if not conversation:
            raise HTTPException(
                status_code=404, detail="Conversation not found."
            )
        if (
            payload.expected_conversation_version is not None
            and payload.expected_conversation_version != conversation.version
        ):
            raise HTTPException(
                status_code=409,
                detail="Conversation changed. Reload and retry regeneration.",
            )
        if payload.regenerate_message_index >= len(conversation.messages):
            raise HTTPException(status_code=400, detail="Message not found.")
        source_message = conversation.messages[
            payload.regenerate_message_index
        ]
        if source_message.role != "user":
            raise HTTPException(
                status_code=400,
                detail="Only a user message can be regenerated.",
            )
        history_end = payload.regenerate_message_index
        user_prompt = source_message.content
    request_messages = conversation.messages
    overview_hash = None
    if data:
        workspace_context, attachments = data["workspace_context"], data["attachments"]
    else:
        workspace_root = request_workspace.root
        selected_files = list(payload.workspace_files)
        if payload.workspace_file:
            selected_files.append(payload.workspace_file)

        def prepare_local_inputs():
            """Pin the automatic overview and explicitly selected files to one request root."""
            workspace_context = build_project_overview(
                request_workspace, project_protected_paths(),
            )
            overview_hash = sha256(workspace_context.encode("utf-8")).hexdigest()
            if payload.workspace_structure is not None:
                workspace_context += "\n\n" + build_workspace_structure(
                    request_workspace, payload.workspace_structure,
                )
            if payload.attachment_sources is None:
                attachments = request_attachments.prepare(payload.attachment_files)
            else:
                attachments = request_attachments.prepare_sources([
                    WorkspaceAttachment(source="workspace", path=path)
                    for path in payload.attachment_files
                ] + payload.attachment_sources)
            attached_paths = {
                request_workspace._resolve(item["path"])
                for item in attachments.metadata if item["source"] == "workspace"
            }
            workspace_context += request_workspace.selected_context(
                selected_files, exclude_paths=attached_paths,
                protected=project_protected_paths(),
                max_file_bytes=min(
                    request_attachments.MAX_FILE_BYTES,
                    request_attachments.MAX_TEXT_BYTES,
                ),
                max_total_bytes=max(
                    0, request_attachments.MAX_TOTAL_BYTES - sum(
                        item["size_bytes"] for item in attachments.metadata
                    ),
                ),
                max_files=max(0, request_attachments.MAX_FILES - sum(
                    item["source"] == "upload" for item in attachments.metadata
                )),
            )
            check_local_cancelled()
            return workspace_context, attachments, overview_hash

        try:
            workspace_context, attachments, overview_hash = (
                await run_local(prepare_local_inputs) if workspace_bound or payload.attachment_sources
                else ("", PreparedAttachments(), None)
            )
        except AttachmentError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail()
            ) from exc
        except WorkspaceAccessError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if workspace_bound:
            require_workspace_root(workspace_root, request_workspace.revision, live_workspace)
    saved_attachment_sources = (
        data.get("attachment_sources") if data else (
            [item["reference"] for item in attachments.metadata]
            if payload.attachment_sources is not None else None
        )
    )
    if (
        not runtime.conversation_manager.is_active(conversation)
        or conversation.messages is not request_messages
    ):
        raise HTTPException(status_code=409, detail="Conversation changed while preparing input. Please retry.")
    if data:
        policy = data["context_policy"]
    else:
        policy = resolve_context_policy(
            profile_id, payload.context_preflight_mode, payload.context_input_budget,
            budget=request_budget, app_settings=request_settings,
            input_budget_mode=payload.context_input_budget_mode,
            profile_data=pinned_profile,
        )
    attachment_options = (
        {
            "attachment_content": attachments.content,
            "visual_tokens": attachments.visual_tokens,
        }
        if attachments.content else {}
    )
    exploration_tools = active_tools.functions or None
    reply_progress = progress or MemoryPreparation(lambda: None)
    replay = None
    try:
        builder = PromptBuilder(runtime.work_run_store, conversation.id, reply_tools=exploration_tools)
        history = [replace(message) for message in request_messages[:history_end]]
        original_context = builder.build(
            history,
            user_prompt, workspace_context,
            attachment_content=attachments.content or None,
        )
        if data:
            instructions, input_messages = await request_memory.prepare_recovery(
                conversation, user_prompt, workspace_context, profile_id,
                history_end=history_end, summary_policy=request_memory_policy,
                input_limit=policy.input_budget if policy.mode == "block" else None,
                progress=reply_progress,
                **attachment_options,
            )
        else:
            instructions, input_messages = await request_memory.prepare_context(
                conversation,
                user_prompt,
                workspace_context,
                profile_id,
                history_end=history_end,
                persist_memory=payload.regenerate_message_index is None,
                summary_policy=request_memory_policy,
                preflight_mode=policy.mode if policy.input_budget is not None else "off",
                input_limit=policy.input_budget,
                progress=reply_progress,
                **({
                    "reply_tools": exploration_tools,
                    "reply_instructions_suffix": active_tools.instructions,
                } if exploration_tools else {}),
                **attachment_options,
            )
        prepared_with_memory = (instructions, input_messages) != original_context
        if reply_progress.history_start is not None:
            slots = builder.attachment_history_slots(
                history[reply_progress.history_start:], input_messages,
            )
            if slots:
                limits = [
                    value for value in (
                        policy.input_budget if policy.mode != "off" else None,
                        policy.declared_model_input_limit,
                        request_memory_policy.policy.get("capacity_input_limit") if data else None,
                    ) if value is not None
                ]
                replay = await run_local(
                    replay_history_attachments, instructions, input_messages, slots,
                    request_attachments, attachments, min(limits, default=request_budget.input_limit),
                    tools=exploration_tools,
                    instructions_suffix=active_tools.instructions,
                )
                instructions, input_messages = replay.instructions, replay.inputs
                if not prepared_with_memory:
                    original_context = instructions, input_messages
    except ContextBudgetExceeded as exc:
        raise HTTPException(
            status_code=413,
            detail={
                "code": (
                    "context_recovery_unavailable" if data
                    else "context_preflight_blocked"
                ),
                "message": str(exc),
                "mode": policy.mode,
                "input_budget": policy.input_budget,
                "declared_model_input_limit": policy.declared_model_input_limit,
                **estimation_metadata(enabled=policy.mode != "off"),
            },
        ) from exc
    except ContextChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryPolicyChangedError:
        raise HTTPException(status_code=409, detail={
            "code": "context_recovery_unavailable",
            "message": "Connection or memory policy changed. The recovery request was stopped.",
        }) from None
    except ProviderFailure as exc:
        raise HTTPException(
            status_code=exc.http_status if exc.http_status and exc.http_status >= 400 else 502,
            detail=exc.detail(phase="summary"),
        ) from None
    except SummaryUnavailableError as exc:
        raise HTTPException(status_code=503, detail={
            "code": "context_recovery_unavailable", "message": str(exc),
        }) from None
    except Exception:
        if not data:
            raise
        logger.warning("One-time recovery summary failed; no reply was submitted.")
        raise HTTPException(status_code=503, detail={
            "code": "context_recovery_unavailable",
            "message": "The one-time summary failed. No reply call was started; any summary usage remains recorded.",
        }) from None

    using_original_context = False

    def active_replay():
        """Preserve the initially admitted suffix unless its memory selection is revoked."""
        return None if using_original_context and prepared_with_memory else replay

    def assess_inputs(instructions, messages) -> dict:
        """Count enabled exploration definitions without changing ordinary chat estimates."""
        return policy.assess(
            instructions + active_tools.instructions, messages,
            visual_tokens=attachments.visual_tokens, tools=exploration_tools,
        )

    context_assessment = assess_inputs(instructions, input_messages)

    def current_inputs() -> tuple[str, list[dict]]:
        """Bypass revoked memory immediately before submitting an unsent reply."""
        nonlocal context_assessment, using_original_context
        if (
            not runtime.conversation_manager.is_active(conversation)
            or conversation.messages is not turn_messages
        ):
            raise ContextChangedError("Conversation changed before the request was sent. Please retry.")
        if (
            not using_original_context
            and not request_memory.memory_use_is_current(request_memory_policy)
        ):
            if data:
                raise ContextChangedError("The recovery permission changed before submission. No further request was sent.")
            using_original_context = True
            context_assessment = assess_inputs(*original_context)
        if context_assessment["blocked"]:
            raise ContextBudgetExceeded("Original history exceeds the selected input budget after memory was stopped.")
        return original_context if using_original_context else (instructions, input_messages)

    if pinned_profile is not None and isinstance(request_ai, AIService):
        request_ai = request_ai.with_profile(pinned_profile, prepare_reply=current_inputs)
        if payload.report_input_context:
            request_ai = request_ai.with_reply_input_report(attachments.visual_tokens)
    await anyio.lowlevel.checkpoint()
    if not runtime.conversation_manager.is_active(conversation) or conversation.messages is not request_messages:
        raise HTTPException(status_code=409, detail="Conversation changed while preparing input. Please retry.")
    if payload.regenerate_message_index is None:
        user_message = runtime.conversation_manager.add_message(
            conversation, "user", user_prompt, attachment_sources=saved_attachment_sources,
            client_message_id=str(payload.client_message_id) if payload.client_message_id else None,
        )
    elif exploration_tools:
        user_message = runtime.conversation_manager.ensure_work_turn(conversation, payload.regenerate_message_index)
    else:
        user_message = conversation.messages[payload.regenerate_message_index]
    turn_messages = conversation.messages
    turn_version = conversation.version

    async def events():
        """Stream reply events, save a completed reply, and schedule memory compaction."""
        answer = ""
        usage_data = None
        usage_call_id = None
        profile_data = None
        completed = False
        final_delta = None
        reported_assessment = None
        reported_memory_source = None
        reported_history_attachments = None
        run_id = None
        memory_submitted = False
        reasoning_summaries = {}

        def exploration_authority() -> None:
            """Stop stale authority and prevent using responses derived from revoked memory."""
            if (not runtime.conversation_manager.is_active(conversation)
                    or conversation.messages is not turn_messages
                    or conversation.version != turn_version):
                raise ContextChangedError("Conversation changed during exploration. Start a new request.")
            if (live_workspace.root != request_workspace.root
                    or live_workspace.revision != request_workspace.revision
                    or live_workspace.session_id != request_workspace.session_id):
                raise ContextChangedError("Workspace changed during exploration. Start a new request.")
            if ((memory_submitted or (run_id is not None and runtime.work_run_store.pause_requested(run_id)))
                    and not request_memory.memory_use_is_current(request_memory_policy)):
                raise ContextChangedError("Conversation memory permission changed during exploration. Start a new request.")

        def exploration_input() -> tuple[str, list[dict]]:
            """Allow original-history fallback only before summarized input is submitted."""
            nonlocal memory_submitted
            selected = current_inputs()
            memory_submitted = memory_submitted or selected != original_context
            return selected

        def exploration_assessment(assessment: dict) -> None:
            """Publish the actual per-call estimate to existing policy events and errors."""
            nonlocal context_assessment
            context_assessment = assessment

        def authorize_refresh_input(saved: dict) -> bool:
            """Pin any memory used by the refreshed input before preparing it."""
            nonlocal memory_submitted
            if not saved.get("memory_used"):
                return True
            if using_original_context or not request_memory.memory_use_is_current(request_memory_policy):
                return False
            memory_submitted = True
            return True

        def failure_packet(error: dict, *, stopped: bool | None = None) -> str:
            """Attach independent run accounting to an exploration failure without new calls."""
            if run_id is not None:
                if stopped is None:
                    stopped = error.get("code") in {
                        "authority_changed", "conversation_changed", "context_recovery_unavailable",
                        "context_preflight_blocked", "resume_evidence_changed",
                    }
                status = "stopped" if stopped else "failed"
                recorded = stop_run(status, error.get("code", "request_failed"))
                if recorded:
                    try:
                        runtime.work_run_store.record_failure(run_id, error)
                    except Exception as exc:
                        logger.warning("Could not retain work feedback (error_type=%s)", type(exc).__name__)
                try:
                    run_status = runtime.work_run_store.get(run_id)["status"] if recorded else "unavailable"
                    run_usage = runtime.work_run_store.usage(run_id, runtime.call_usage_store)
                except Exception:
                    run_status, run_usage = "unavailable", None
                error = {**error, "run_id": run_id,
                         "run_status": run_status, "run_usage": run_usage}
            return f"data: {json.dumps(error)}\n\n"

        def stop_run(status: str, reason: str) -> bool:
            """Release request ownership even if terminal run storage is unavailable."""
            try:
                if runtime.work_run_store.get(run_id)["status"] in ACTIVE_STATES:
                    runtime.work_run_store.finish(run_id, status, reason=reason)
                return True
            except Exception as exc:
                logger.error("Could not finalize work run (error_type=%s)", type(exc).__name__)
                return False

        def policy_events():
            """Report the final estimate again if memory revocation changed the actual input."""
            nonlocal reported_assessment, reported_memory_source, reported_history_attachments
            if using_original_context and reported_memory_source in {"saved_summary", "new_summary"}:
                reported_memory_source = "original_history"
                yield 'data: {"type":"memory_preparation","phase":"ready","source":"original_history"}\n\n'
            selected = active_replay()
            if selected is not None:
                counts = (len(selected.references), selected.limited, selected.unavailable)
                if counts != reported_history_attachments:
                    reported_history_attachments = counts
                    notice = {
                        "type": "history_attachments", "included": counts[0],
                        "limited": counts[1], "unavailable": counts[2],
                    }
                    yield f"data: {json.dumps(notice)}\n\n"
            if reported_assessment == context_assessment:
                return
            changed = reported_assessment is not None
            reported_assessment = dict(context_assessment)
            if (
                changed or attachments.metadata or (selected and selected.references) or context_assessment["warning"]
                or payload.context_preflight_mode is not None
                or payload.context_input_budget is not None
                or payload.context_input_budget_mode is not None
            ):
                event = {"type": "context_policy", **context_assessment}
                yield f"data: {json.dumps(event)}\n\n"
            if context_assessment["warning"]:
                warning = {
                    "type": "context_warning", "code": "context_estimate_exceeded",
                    "message": "The estimated input exceeds the selected input budget. The estimate is approximate; this request is allowed in warning mode.",
                }
                yield f"data: {json.dumps(warning)}\n\n"

        try:
            outgoing_instructions, outgoing_messages = current_inputs()
            if exploration_tools:
                selected = active_replay()
                replayed_sources = selected.references if selected else []
                source_user_index = (
                    payload.regenerate_message_index
                    if payload.regenerate_message_index is not None
                    else len(turn_messages) - 1
                )
                run_id = runtime.work_run_store.create(
                    conversation.id, turn_version,
                    kind="regeneration" if payload.regenerate_message_index is not None else "explore",
                    user_index=payload.regenerate_message_index,
                    snapshot={
                        "source_message": {
                            "turn_id": user_message.turn_id,
                            "user_index": source_user_index,
                            "created_at": user_message.created_at.isoformat(),
                            "content_sha256": sha256(
                                user_message.content.encode("utf-8")
                            ).hexdigest(),
                        },
                        "workspace": {
                            "root": str(request_workspace.root),
                            "revision": request_workspace.revision,
                            "session_id": request_workspace.session_id,
                        },
                        "profile": work_profile_snapshot(pinned_profile),
                        "context_policy": asdict(policy),
                        "memory_policy": request_memory_policy.policy,
                        "tools": exploration_tools,
                        "work_tool_scope": active_tools.metadata(),
                        "project_read_approval": payload.project_read_approval,
                        "workspace_change_policy": payload.workspace_change_policy,
                        "resource_limits": asdict(ProjectReadLimits()),
                        "goals": (payload.exploration_limits or ExplorationLimits()).model_dump(),
                        **({"resume_context": {
                            "version": 1,
                            "instructions": outgoing_instructions,
                            "input_messages": outgoing_messages,
                            "memory_used": (outgoing_instructions, outgoing_messages) != original_context,
                            "visual_tokens": attachments.visual_tokens,
                            "attachment_sources": (saved_attachment_sources or []) + replayed_sources,
                            "message_attachment_sources": saved_attachment_sources,
                            "workspace_fingerprint": resume_workspace.manifest,
                            "workspace_authority": resume_workspace.authority,
                            "workspace_overview_sha256": overview_hash if payload.workspace_structure is None else None,
                            "selected_files": resume_selected_files,
                            "selected_files_fingerprint": resume_selected_fingerprint,
                            "selected_files_max_bytes": request_attachments.MAX_TOTAL_BYTES,
                            "connection_fingerprint_version": CONNECTION_FINGERPRINT_VERSION,
                            "connection_fingerprint": connection_fingerprint(
                                pinned_profile, request_memory_policy,
                                context=work_resume_configuration(request_settings, selected_tools=active_tools),
                            ),
                        }} if resume_workspace else {}),
                    },
                )
            start_event = {
                "type": "start", "conversation_id": conversation.id,
                "user_created_at": user_message.created_at.isoformat(),
            }
            if progress is not None and history_end:
                if (outgoing_instructions, outgoing_messages) == original_context:
                    reported_memory_source = "original_history"
                else:
                    reported_memory_source = "new_summary" if progress.selected_new_summary else "saved_summary"
                start_event["memory_source"] = reported_memory_source
            if run_id is not None:
                started_run = runtime.work_run_store.get(run_id)
                start_event["work_tool_scope"] = active_tools.metadata()
                start_event["run_id"] = run_id
                start_event["work_control_id"] = started_run["work_control_id"]
                start_event["user_index"] = source_user_index
                start_event["pause_available"] = bool(resume_workspace)
                start_event["active_elapsed_seconds"] = runtime.work_run_store.active_elapsed(run_id)
                start_event["run"] = runtime.work_run_store.public_metadata(
                    started_run, messages=conversation.messages,
                )
            yield f"data: {json.dumps(start_event)}\n\n"
            if attachments.metadata:
                metadata_event = {
                    "type": "attachments", "files": attachments.metadata,
                }
                yield f"data: {json.dumps(metadata_event)}\n\n"
            for notice in policy_events():
                yield notice
            outgoing_instructions, outgoing_messages = current_inputs()
            if progress is not None:
                for notice in policy_events():
                    yield notice
            if run_id is not None:
                recheck, refresh_live = (work_workspace_checks(
                    runtime.work_run_store, run_id, live_workspace, verified=resume_workspace,
                    refresh_allowed=authorize_refresh_input,
                ) if resume_workspace else (None, None))
                explorer = ProjectExplorer(
                    request_ai, runtime.work_run_store, run_id, live_workspace,
                    prepare_input=exploration_input,
                    check_authority=exploration_authority, policy=policy,
                    tools=exploration_tools, instructions=active_tools.instructions,
                    visual_tokens=attachments.visual_tokens,
                    limits=payload.exploration_limits,
                    protected=project_protected_paths(),
                    on_assessment=exploration_assessment,
                    recheck_evidence=recheck,
                    refresh_evidence=refresh_live,
                )
                source = explorer.stream(profile_id)
            else:
                source = request_ai.stream(
                    outgoing_instructions, outgoing_messages,
                    profile_id=profile_id, conversation_id=conversation.id,
                    call_kind=("regeneration" if payload.regenerate_message_index is not None else "chat"),
                )
            async with aclosing(source) as reply_stream:
                async for event in reply_stream:
                    if event["type"] == "done":
                        completed = True
                        continue
                    if run_id is not None and event["type"] == "delta":
                        final_delta = {**event, "segment_id": explorer.segment_id}
                        continue
                    if run_id is not None and event["type"] == "work_output" and "delta" in event:
                        # A model's text is only classified as a tool update or final answer at completion.
                        continue
                    for notice in policy_events():
                        yield notice
                    if event["type"] == "delta":
                        answer += event["text"]
                    elif event["type"] == "reasoning_summary":
                        reasoning_summaries[event["call_id"]] = event["parts"]
                    elif event["type"] == "usage":
                        usage_data = event.get("usage")
                        profile_data = event.get("profile")
                        usage_call_id = event.get("call_id")
                    at_boundary = event["type"] in {"paused", "approval_required"}
                    if at_boundary:
                        close_work_boundary(operation, conversation, event)
                    if run_id is not None:
                        event["segment_id"] = explorer.segment_id
                    yield f"data: {json.dumps(event)}\n\n"
                    if at_boundary:
                        return

            if not completed:
                raise RuntimeError("Response stream ended before completion.")
            if data and (
                conversation.version != data["version"]
                or not request_memory.policy_is_current(request_memory_policy)
            ):
                raise ContextChangedError("The recovery request became stale during generation. Its response was not saved; recorded API usage is retained.")
            msg_kwargs = {}
            if reasoning_summaries:
                msg_kwargs["reasoning_summary"] = [
                    part for parts in reasoning_summaries.values() for part in parts
                ]
            if usage_call_id is not None:
                msg_kwargs["usage_call_id"] = usage_call_id
            if profile_data:
                msg_kwargs["profile_id"] = profile_data.get("id")
                msg_kwargs["profile_name"] = profile_data.get("name")
                msg_kwargs["deployment"] = profile_data.get("deployment")
            if usage_data:
                msg_kwargs["input_tokens"] = usage_data.get("input_tokens")
                msg_kwargs["output_tokens"] = usage_data.get("output_tokens")
                msg_kwargs["total_tokens"] = usage_data.get("total_tokens")
                msg_kwargs["response_time_ms"] = usage_data.get(
                    "response_time_ms"
                )
                msg_kwargs["estimated_cost"] = usage_data.get("estimated_cost")
                msg_kwargs["is_long_context"] = bool(
                    usage_data.get("is_long_context", False)
                )
                for name in (
                    "uncached_input_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "reasoning_tokens",
                    "usage_status",
                    "cost_status",
                    "provider_usage",
                ):
                    msg_kwargs[name] = usage_data.get(name)

            if run_id is not None:
                if final_delta is None:
                    raise RuntimeError("Explore ended without a verified final answer.")
                exploration_authority()
                saved_message = runtime.conversation_manager.adopt_run_reply(
                    conversation, run_id, runtime.work_run_store,
                    expected_messages=turn_messages,
                    user_attachment_sources=saved_attachment_sources,
                )
                yield f"data: {json.dumps(final_delta)}\n\n"
            elif payload.regenerate_message_index is None:
                if conversation.messages is not turn_messages:
                    raise ContextChangedError(
                        "Conversation changed during generation. Please retry."
                    )
                saved_message = runtime.conversation_manager.add_message(
                    conversation, "assistant", answer, **msg_kwargs
                )
            else:
                saved_message = runtime.conversation_manager.replace_reply(
                    conversation,
                    payload.regenerate_message_index,
                    answer,
                    expected_messages=turn_messages,
                    user_attachment_sources=saved_attachment_sources,
                    **msg_kwargs,
                )
            if not data:
                background_tasks.add_task(
                    request_memory.compact_if_needed,
                    conversation,
                    profile_id=profile_id,
                    summary_policy=request_memory_policy,
                )
            done_event = {
                "type": "done", "created_at": saved_message.created_at.isoformat(),
            }
            if run_id is not None:
                done_event["run_id"] = run_id
                done_event["response_metadata"] = response_display_metadata(
                    run_id, conversation.id,
                )
            yield f"data: {json.dumps(done_event)}\n\n"
        except ConversationUnavailableError:
            logger.info(
                "Discarded response for an unavailable conversation: %s",
                conversation.id,
            )
        except ContextBudgetExceeded as exc:
            for notice in policy_events():
                yield notice
            error = {
                "type": "error", "code": "context_preflight_blocked",
                "category": "preflight",
                "message": str(exc), "input_budget": policy.input_budget,
                **estimation_metadata(enabled=policy.mode != "off"),
            }
            yield failure_packet(error)
        except ContextWindowExceeded as exc:
            for notice in policy_events():
                yield notice
            error = {"type": "error", **exc.detail()}
            if not data and not exploration_tools:
                offer = {"available": False}
                try:
                    if (
                        conversation.messages is not turn_messages
                        or not runtime.conversation_manager.is_active(conversation)
                        or not request_memory.policy_is_current(recovery_policy)
                    ):
                        raise ContextChangedError("The conversation or policy changed after this request.")
                    request_memory.recovery_plan(
                        request_messages[:history_end], user_prompt,
                        workspace_context, recovery_policy,
                        input_limit=(
                            policy.input_budget if policy.mode == "block" else None
                        ),
                        **attachment_options,
                        conversation_id=conversation.id,
                    )
                    user_index = (
                        payload.regenerate_message_index
                        if payload.regenerate_message_index is not None
                        else len(turn_messages) - 1
                    )
                    recovery_id = runtime.context_recovery.issue({
                        "conversation": conversation, "messages": turn_messages,
                        "version": conversation.version, "user_index": user_index,
                        "prompt": user_prompt, "profile_id": profile_id,
                        "profile": pinned_profile, "ai": request_ai,
                        "memory": request_memory, "summary_policy": recovery_policy,
                        "workspace_context": workspace_context,
                        "attachments": attachments, "context_policy": policy,
                        "attachment_sources": saved_attachment_sources,
                        "workspace_root": request_workspace.root if workspace_bound else None,
                        "workspace_revision": request_workspace.revision,
                        "workspace_bound": workspace_bound,
                    })
                    if recovery_id is None:
                        raise SummaryUnavailableError("This failed request is too large for the temporary recovery cache. Reduce the selected input or choose another deployment.")
                    offer = {
                        "available": True, "id": recovery_id,
                        "profile_name": (
                            pinned_profile.name if pinned_profile
                            else "Selected connection"
                        ),
                        "summary_call_limit": request_budget.max_summary_calls,
                        "expires_in_seconds": runtime.context_recovery.ttl,
                        "replaces_following": user_index + 1 < len(turn_messages),
                        "user_index": user_index,
                    }
                except (
                    ContextBudgetExceeded, SummaryUnavailableError,
                    ContextChangedError,
                ) as exc:
                    offer["reason"] = str(exc)
                error["recovery"] = offer
            if exploration_tools:
                error["recovery"] = {
                    "available": False,
                    "reason": "Request stopped. Review the input and prepare a new request; this attempt is not automatically resumed.",
                }
            yield failure_packet(error)
        except ProviderAttachmentError as exc:
            for notice in policy_events():
                yield notice
            error = {
                "type": "error", **exc.detail(),
                "paths": [item["path"] for item in attachments.metadata],
            }
            yield failure_packet(error)
        except ProviderFailure as exc:
            for notice in policy_events():
                yield notice
            error = {"type": "error", **exc.detail()}
            yield failure_packet(error)
        except ExplorationError as exc:
            yield failure_packet({"type": "error", "code": exc.code, "message": str(exc)}, stopped=exc.stopped)
        except WorkspaceEvidenceChanged as exc:
            yield failure_packet({"type": "error", **exc.detail()}, stopped=True)
        except ContextChangedError as exc:
            error = {
                "type": "error", "message": str(exc),
                "code": getattr(exc, "code", None) or (
                    "context_recovery_unavailable" if data else "conversation_changed"
                ),
            }
            yield failure_packet(error)
        except Exception as exc:
            for notice in policy_events():
                yield notice
            logger.error("Chat stream failed (error_type=%s)", type(exc).__name__)
            error = {"type": "error", **ProviderFailure("request_failed").detail()}
            yield failure_packet(error)
        finally:
            if run_id is not None:
                stop_run("cancelled", "request_closed")

    async def operation_events():
        """Release the request slot before background work and close nested provider streams."""
        try:
            async with aclosing(events()) as source:
                async for packet in source:
                    yield packet
        finally:
            operation.close()

    return ChatStreamingResponse(
        operation_events(), operation=operation,
        media_type="text/event-stream",
        background=background_tasks,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class ChatStreamingResponse(StreamingResponse):
    """Close the reply generator deterministically when an ASGI client disconnects."""

    def __init__(self, *args, operation=None, **kwargs):
        """Retain request ownership even if a client disconnects before iteration begins."""
        super().__init__(*args, **kwargs)
        self.operation = operation

    async def __call__(self, scope, receive, send) -> None:
        """Watch silent calls for disconnect and shield final generator cleanup."""
        try:
            version = tuple(map(
                int, scope.get("asgi", {}).get("spec_version", "2.0").split("."),
            ))
            if version < (2, 4):
                await super().__call__(scope, receive, send)
            else:
                failure = None
                # ASGI 2.4 send errors alone cannot interrupt a silent provider or tool await.
                async with anyio.create_task_group() as group:
                    async def watch_disconnect():
                        """Cancel inference promptly without waiting for another output frame."""
                        await self.listen_for_disconnect(receive)
                        group.cancel_scope.cancel()

                    group.start_soon(watch_disconnect)
                    try:
                        await self.stream_response(send)
                    except OSError:
                        failure = ClientDisconnect()
                    except Exception as exc:
                        failure = exc
                    finally:
                        group.cancel_scope.cancel()
                if failure is not None:
                    raise failure
                if self.background is not None:
                    await self.background()
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    if self.operation is not None:
                        self.operation.close()


class ChatPreparationResponse(ChatStreamingResponse):
    """Send foreground preparation events while keeping one owner for the request."""

    def __init__(
        self,
        prepare: Callable[[MemoryPreparation], Awaitable[ChatStreamingResponse]],
        *, operation,
    ) -> None:
        """Keep the operation until preparation and the reply stream are closed."""
        super().__init__(
            (), operation=operation, media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self.prepare = prepare

    async def stream_response(self, send: Send) -> None:
        """Report the first summary submission, then forward the prepared reply stream."""
        await send({
            "type": "http.response.start", "status": self.status_code,
            "headers": self.raw_headers,
        })

        async def send_packet(packet: str) -> None:
            """Write one server-sent event without ending the response."""
            await send({
                "type": "http.response.body", "body": packet.encode(self.charset),
                "more_body": True,
            })

        sender, receiver = anyio.create_memory_object_stream[None](1)
        summary_started = False
        preparation_failure = None
        send_failure = None

        def summary_submitted() -> None:
            """Publish once at the submission boundary without yielding control."""
            nonlocal summary_started
            if not summary_started:
                sender.send_nowait(None)
                summary_started = True

        async with anyio.create_task_group() as tasks:
            async def report_summary() -> None:
                """Report a silent Provider call while the preparation task awaits it."""
                nonlocal send_failure
                with receiver:
                    async for _ in receiver:
                        try:
                            await send_packet('data: {"type":"memory_preparation","phase":"summary_started"}\n\n')
                        except OSError as exc:
                            send_failure = exc
                            tasks.cancel_scope.cancel()

            tasks.start_soon(report_summary)
            with sender:
                try:
                    await anyio.lowlevel.checkpoint()
                    prepared = await self.prepare(MemoryPreparation(summary_submitted))
                    self.body_iterator = prepared.body_iterator
                    self.background = prepared.background
                except Exception as exc:
                    preparation_failure = chat_preparation_error(exc)

        if send_failure is not None:
            raise send_failure
        if preparation_failure is not None:
            self.operation.close()
            error = {
                "type": "error", "detail": preparation_failure.detail,
                "preparation_status": preparation_failure.status_code,
            }
            await send_packet(f"data: {json.dumps(error)}\n\n")
        else:
            async for packet in self.body_iterator:
                await send_packet(packet)
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def create_app(settings: Settings, *, maintenance: MaintenanceSession | None = None) -> FastAPI:
    """Configure an independent app whose stores open only during ASGI startup."""
    application = FastAPI(
        title="Helios BYOK AI Assistant", version="0.6.0-alpha", lifespan=lifespan,
    )
    application.state.settings = settings
    application.state.storage_maintenance = maintenance
    application.add_middleware(RuntimeMiddleware)
    application.add_middleware(LocalSecurityMiddleware)
    application.add_exception_handler(ProfileStorageError, profile_storage_failure)
    application.add_exception_handler(RequestValidationError, validation_error_response)
    application.add_exception_handler(AttachmentError, attachment_error_response)
    application.include_router(router)
    # Serve WOFF2 consistently when the host does not register its MIME type.
    mimetypes.add_type("font/woff2", ".woff2")
    application.mount("/static", StaticFiles(directory=settings.static_root), name="static")
    return application


app = create_app(default_settings)
