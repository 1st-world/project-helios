Language: ***English*** | [한국어](api.ko-kr.md)

[README](../../README.md) · [Usage](usage.md) · [Architecture and storage](architecture.md) · ***API***

# API reference

Selected backend contracts for Helios `0.6.0-alpha`. Start the local server using [README](../../README.md) and open FastAPI's interactive OpenAPI page (`http://127.0.0.1:8000/docs`, `/docs`) to browse HTTP route schemas; this document adds lifecycle, authority, concurrency, and conflict rules. The default server has no authentication or per-user separation.

## API support

| Item | Current implementation |
| --- | --- |
| Generation API | `<resource-or-project-base>/openai/v1/responses` for replies, regenerations, and memory summaries. |
| Authentication | Resource API key. Microsoft Entra ID authentication is not implemented yet. |
| Client | The OpenAI Python SDK configured with a Foundry endpoint. Requests use the deployment name as `model`. |
| Models and inputs | A deployment must support this API and the input formats and instructions sent to it. |
| Other APIs | Chat Completions, Anthropic Messages, and automatic API switching are not provided. |

Microsoft Foundry includes models from providers other than OpenAI. Helios does not infer a model's provider, capacity, or supported features from its name, and compatibility has not been verified across every Foundry model and input combination.

Microsoft's [v1 API and model support guide](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle#model-support) distinguishes Responses support from other v1 APIs. Check the [Microsoft Responses guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses) for your resource and deployment's API support and input requirements. Model-specific Provider limits are not applied as universal app limits.

## Endpoint handling

A profile Endpoint is a resource root or Foundry project API base. Use an `https://` URL with no embedded credentials, query, or fragment, and a non-empty API key made of printable ASCII. Saved profiles that fail local validation remain editable and appear as unconfigured, and validation errors on profile writes omit submitted values.

Provider requests use direct HTTPS connections to checked addresses, bypassing environment proxy settings. A request is rejected if any resolved address is loopback, link-local, unspecified, or multicast. TLS verifies the configured hostname, and the client treats redirect responses as errors.

The Provider client trims surrounding whitespace and trailing `/` characters, retains an existing `/openai/v1` suffix, and otherwise appends `/openai/v1/`. The OpenAI SDK calls `responses` beneath that base and preserves the `/api/projects/<project-name>` prefix for project endpoints.

For a project endpoint:

```text
Endpoint: https://your-resource.services.ai.azure.com/api/projects/your-project
SDK base: https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/
POST:     https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/responses
```

Microsoft's [Foundry REST reference](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/aiproject) documents the project endpoint and its `{endpoint}/openai/v1/responses` route. Project endpoints should not be classified as management-only URLs. Enter an API base rather than an individual `/responses` URL or a query-bearing operation URL; authentication, model, and input support still depend on the deployment.

## Conversations, models, and chat

Standard health and CRUD routes (`GET /api/health`, `/api/profiles/*`, `GET` / `POST /api/conversations`, `PATCH` / `DELETE /api/conversations/{conversation_id}`, and `PATCH /api/conversations/{conversation_id}/messages/{message_index}`) expose their request and response schemas on the running server's `/docs` endpoint. The sections below specify selection state, streaming options, and conflict guards.

### Conversation rewind review

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind-review` reviews the selected user message and all later turns. Send `expected_conversation_version`, `turn_id` (null for a legacy prompt without an ID), the exact saved `created_at`, and `content_sha256` (lowercase SHA-256 of the unmodified UTF-8 text). A missing conversation returns HTTP `404`. A stale transcript or mismatched prompt returns HTTP `409` (`conversation_changed`). An unavailable work database returns HTTP `503` (`rewind_review_unavailable`).

The non-cacheable response includes the conversation `version`, `user_index`, inclusive `turn_count`, a review `revision`, and associated `runs`. Each run reports its status, answer adoption, and ordered writes. Each write lists relative paths and an `effect` of `applied`, `reverted`, `unchanged`, or `unknown`.

`file_state` is `changes` for outstanding applied writes and `none` when no such writes remain. Incomplete evidence sets `file_state` to `unknown`. The `reasons` list distinguishes damaged or missing records (`unverified_history`), missing turn identity (`unverified_turn`), and uncertain write or inverse outcomes, including conflicts (`unresolved_write`). In that case `paths` can be incomplete. Review reads saved history only. It neither verifies current Workspace files nor reserves or performs a rewind.

### File reversal plan

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind-file-plan` takes the review request fields plus the scope `revision` as `expected_revision`. A changed conversation or prompt returns HTTP `409` (`conversation_changed`). A review revision mismatch before or after inspection returns HTTP `409` (`rewind_review_changed`). If the server detects a disconnect during inspection, it cancels the work and returns HTTP `499`. These responses are non-cacheable.

- With `state: ready`, `changes` describes the net differences from the current files back to their first checkpoints. Each entry includes `path`, `restore_path`, `operation` (`create`, `edit`, or `delete`), line changes and endings in `hunks`, counts in `added_lines` and `removed_lines`, and BOM flags in `current_bom` and `restore_bom`. A rename appears as differences at both paths.
- `state: none` means no net changes remain. With `state: blocked`, `reasons` explains why the server withheld the entire plan. Both states return an empty `changes` array.
- A `revision` produced by file inspection identifies the file plan. Use the original scope revision for conversation-only rewind.

The preview covers verified Helios file changes only. Commands and external effects are outside its scope. It reserves and changes no files.

### Conversation-only rewind

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind` takes the review request fields plus `expected_revision` from the review and `replace_draft` set to `true`. Confirm draft replacement before submitting. The server removes the selected prompt and all later messages, leaving Workspace files unchanged. It makes no Provider request.

The non-cacheable response contains the updated `conversation` and an unsent `draft` with `content`, verified `attachment_sources`, and zero-based `unavailable_indices` in the original selection. Use the new `draft_id` to renew the upload selection. Replace the previous draft only after success.

HTTP `409` covers missing consent (`draft_confirmation_required`), a changed scope (`rewind_review_changed`), a stale conversation, a Workspace change during attachment checks (`attachment_workspace_changed`), or conflicting activity, including paused work and pending approvals.

A missing or damaged upload is omitted from the draft and listed in `unavailable_indices`. A storage failure during draft preparation or transcript saving returns HTTP `503` (`rewind_unavailable`). If the server detects a disconnect during attachment checks, it cancels the rewind (HTTP `499`). Both failures leave the conversation intact.

### Rewind with file restoration

To restore files with the conversation, add both fields to the same `rewind` request. Set `expected_file_revision` to the `revision` of a `ready` file plan and `operation_id` to a new UUID. Keep the original scope revision in `expected_revision`. Supplying only one of the two extra fields returns HTTP `422`. A changed plan returns HTTP `409` (`rewind_file_plan_changed`).

The first success includes the conversation, draft, and a `rewind` receipt. Its `steps` list records each inverse by `id`, `operation`, `paths`, and `status` in execution order. A single net difference can require several steps. A failed step or transcript save leaves the conversation intact. Earlier file changes can remain on disk. Check the receipt before reviewing any remaining changes.

Repeat the same request to retrieve the receipt without repeating file operations or replacing the draft. The server returns only `rewind` with HTTP `200` for `completed` or HTTP `409` for `running`, `saving`, or `interrupted`. Reusing a recorded ID with a different request in the same conversation returns HTTP `409` (`rewind_key_reused`).

### Conversation model selection

Conversation JSON stores the next response's `profile_id` and an independent `profile_revision`, while credentials and connection settings remain in the shared profile registry. A new conversation captures the active profile at creation, and later active-profile changes do not retarget it. Saving a model choice leaves the transcript `version`, memory, Workspace, messages, and conversation recency unchanged.

Conversation list and detail responses plus `GET /api/conversations/{conversation_id}/profile` return `profile_id`, `profile_revision`, and `profile_available`. Send `{"profile_id":"<profile ID>","expected_profile_revision":0}` to `PATCH /api/conversations/{conversation_id}/profile`: a changed selection advances its revision, an identical selection retains it, stale revisions return HTTP `409` (`conversation_profile_changed`), missing profiles return HTTP `404`, and failed persistence preserves the previous choice.

For an existing conversation, omitting `profile_id` from `POST /api/chat` uses its saved choice. An explicit profile saves for that request and future responses without changing other conversations or the global active profile, and optional `expected_profile_revision` rejects stale sends before they use an unseen model or overwrite another tab's newer choice. A new conversation saves its explicit initial profile (which retries of an adopted draft keep after preparation failure), while sends rejected because the conversation is busy or dormant do not change the selection.

Older conversations without selection fields initialize once, during list, detail, or selection reads or requests, from the last identifiable response profile (consulting saved run metadata for tool responses, or using the current active profile if none matches). A recorded deleted profile retains its ID with `profile_available: false`, and missing or unavailable selections reject sends with HTTP `409` (`conversation_profile_unavailable`) instead of substituting another model.

The API can update the next-response choice during active or paused work without changing already started requests or one-time recovery receipts. Continuation keeps the current execution segment's model by default unless an explicit model handoff targets another profile; selection is rechecked before and after handoff confirmation so changed profile settings block continuation until confirmed again.

### Chat turns and streaming options

`POST /api/chat` starts a new turn or a branch regeneration when `regenerate_message_index` is supplied (together with optional `expected_conversation_version` to reject concurrent branch edits). Supplying `recovery_id` and `operation_id` together requests a verified one-time context recovery retry, and optional `context_preflight_mode`, `context_input_budget`, and `context_input_budget_mode` override context preflight behavior for that request.

A saved user message can include a server-issued `turn_id` UUID. Editing the message replaces it. Regenerating the answer preserves it. Older messages may omit it. This identifier is independent of the caller's `client_message_id`.

When `POST /api/chat` opens an SSE stream, events include `start`, `context_policy`, `context_warning` (when warning triggers), `history_attachments` (when older copies are restored), `memory_preparation` (with `stream_preparation: true`), `call_context` (with `report_input_context: true`), `delta`, `reasoning_summary`, `work_progress`, `work_output`, `work_usage`, `usage`, `paused`, `done`, and `error`.

## Context usage estimate API

### Preview draft or resumed input

`POST /api/context/estimate` requires `profile_id`, `workspace_revision`, and `workspace_session_id`. Include `conversation_id` for a saved conversation; for a draft, `prompt` and `attachment_sources` are optional (drafts also evaluate saved `work_tools`). The response returns `estimated_input_tokens`, `declared_model_input_limit`, and `scope` (`draft` or `resume`). Previewing can use applicable saved memory, requires no Provider call, and returns HTTP `404` when `profile_id` does not exist.

A paused conversation uses the saved checkpoint and the requested profile (`paused_run_id` can require a particular checkpoint). The preview checks the same Workspace evidence and explicit inputs as Resume, returning HTTP `409` on conflicts such as a stale checkpoint ID or unverified evidence while leaving the checkpoint intact.

A same-model preview includes saved model outputs and completed tool results from the current execution segment, where `pending_tool_results: true` indicates pending tools can add input before the next model call. A model switch estimates the first handoff call and returns `pending_tool_results: false`.

### Calculate the display limit

`declared_model_input_limit` supplies the denominator for **Context usage**. The server takes the smaller of these limits when both are available:

- `model_max_input_tokens` supplies the declared input limit.
- `model_context_window` supplies `max(0, context window − output headroom)` when headroom is known.

Output headroom is the smallest available value among `context_output_reserve`, `output_token_limit`, and `declared_model_max_output_tokens`. For same-model resumption, the saved effective output cap supplies the value compared against `declared_model_max_output_tokens`.

The server returns the one available limit or `null` when neither is available (a context window alone yields `null`). A limit of `0` means there is no room for input. Settings and preflight use the same declared ceiling, admission follows the selected input budget (including any preserved legacy limit), and memory planning uses its own headroom policy.

### Read live input estimates

Set `report_input_context: true` on `POST /api/chat` or `POST /api/work-runs/{run_id}/resume` for live estimates of reply calls. A `call_context` event carries `call_id`, `estimated_input_tokens` (`null` if estimation failed), and `declared_model_input_limit` for the submitted input, matching reported `usage.input_tokens` from `usage` or `work_usage` by `call_id`. Each Work tools follow-up has its own call ID and estimate. This option controls reporting only.

## Memory policy API

Set `stream_preparation: true` on `POST /api/chat` to receive preparation events on the reply stream. A foreground summary submission emits `memory_preparation` with `phase: "summary_started"`. With earlier messages, `start.memory_source` identifies the selected input as `original_history`, `saved_summary`, or `new_summary`, and a later fallback to original history emits `memory_preparation` with `phase: "ready"` and the updated `source`. Preparation errors after the stream opens use an `error` event with `preparation_status` and the usual `detail`, while requests omitting this option receive preparation failures as HTTP errors.

The same-origin WebSocket at `WS /api/conversations/{conversation_id}/memory/updates` sends the current `phase` on connection and on changes: `updating` begins with the first background summary call, `updated` means the summary was saved, and `not_updated` means a started attempt ended without saving. Terminal phases expire to `idle` after 4.5 seconds.

`GET /api/context-policy` describes the saved effective policy for an optional `profile_id`, and `POST /api/context-policy/preview` accepts the same context and memory fields as profile updates (omitted fields retain their values from `profile_id` or use new-profile defaults). Both responses use saved app settings, include input/output limit sources and memory generation readiness, and leave settings unchanged.

`GET /api/settings` returns configured app preferences and defaults, and `PUT /api/settings` accepts strict booleans `memory_generation_enabled`, `memory_use_saved_summaries`, and `memory_background_enabled` (`null` restores the corresponding default). These preferences do not enable a profile's **Conversation memory** permission, and original-history mode retains saved summaries without generating unused summaries.

- **Granular policy flags (`summary_policy.state`)**: Effective `use_saved_summaries`, `generation_enabled`, and `background_enabled` are independent booleans (saved-memory use does not require new-generation capacity). Background-only changes revoke background jobs without revoking foreground generation, generation-only changes stop new summaries without revoking already prepared saved-memory input, and saved-use changes revoke unsubmitted memory input and subsequent tool actions. Other app and pinned-profile changes keep existing guards, and saving must succeed before publishing new policy.
- **Legacy `summary_trigger_tokens: 0` compatibility**: Updating `summary_trigger_tokens` to `0` without the new controls disables generation and saved-summary use, while changing it from `0` to an automatic or positive value without the new controls restores their prior enabled state. With explicit controls, saved-summary use can remain enabled while `0` pauses generation, whereas explicitly enabling generation switches a saved `0` trigger to Automatic when omitted. Migrating `0` sets generation and saved-summary use to Off without issuing new calls.
- **Authority retention**: Prepared work retains its input across generation or background changes, while memory-using resumes and handoffs require saved-memory permission from the current app policy and involved profiles. One-time context recovery explicitly grants only that retry and never schedules automatic background compaction.

## Token estimation vocabulary API

`GET /api/settings/tokenizer` returns `state` (`ready`, `missing`, `invalid`, or `installing`) and `can_install`, checking the local file without network access. Install with `POST /api/settings/tokenizer` (empty body) from loopback using `localhost`, `127.0.0.1`, or `::1` and `X-Helios-Tokenizer: install`; Helios downloads the configured public file, verifies it before replacing the local copy, and uses it for new requests.

HTTP `200` returns `state: "ready"`, and if a download is already active, HTTP `202` returns `state: "installing"`. HTTP `403` indicates an invalid host, peer, or header, HTTP `409` indicates an active cache write lock or removal, HTTP `502` indicates a failed or unverifiable download, and HTTP `500` indicates a local save or load failure. While `installing`, `download` includes `phase` (`downloading` or `verifying`), `received_bytes`, and `total_bytes` (`null` when `Content-Length` is absent). After a failed installation, status includes `installation_error` until the next install attempt, removal, or restart.

Without the local vocabulary, input and memory policies report `estimation_method: "script_aware_heuristic_with_approximate_framing"`, using `o200k_base` as the text-count reference with `estimate_is_exact: false` and `estimate_is_model_specific: false`. For vocabulary removal, see [Remove the tokenizer vocabulary](#remove-the-tokenizer-vocabulary).

## Recorded usage API

`GET /api/usage` and `GET /api/usage/calls` read the local call ledger. Both accept optional `conversation_id`, `kind` (`chat`, `regeneration`, `summary`, or `legacy_reply`), `start_date`, and `end_date` filters (invalid timezone or range filters return HTTP `400`). Date filters are inclusive and convert call start times to the requested IANA `timezone` (default `UTC`), excluding calls with unknown start times when either date is supplied.

### Read usage totals

`GET /api/usage` returns `totals`, local-date buckets in `by_date`, and an opaque `revision` for the selected conversation or whole ledger. Unknown usage, missing costs, and incomplete historical coverage have separate fields. Cost estimates use recorded prices and reported usage.

### Read call history

`GET /api/usage/calls` returns newest-first `calls` and the filtered `total` from one read snapshot (`limit` defaults to `100`, range `1`–`200`; `offset` defaults to `0`). An offset past the end returns an empty list with the filtered total.

Memory summary calls record the submitted input estimate in `input_context.estimated_input_tokens` and the Provider count in `usage.input_tokens` when reported, using the same format for foreground, background, and one-time recovery summaries with a distinct ID per chunk and retry (if local counting fails, the summary call proceeds with `null`). `input_context.declared_model_input_limit` follows the [Context usage formula](#calculate-the-display-limit), while `memory_output_headroom` applies only to summary planning, so a summary call may record a `null` declared input limit even with a context window configured.

### Subscribe to usage changes

The same-origin WebSocket at `WS /api/usage/changes` accepts the `revision` from `GET /api/usage` and the same `conversation_id` if used. The server sends the current revision on connection if stale, then sends `{"revision":"…"}` when usage changes so callers can refetch totals.

### Read summary-call totals

`GET /api/usage/summaries` reads the separate summary-call store, optionally filtered by `conversation_id`. To inspect totals that include summary calls alongside other call types without double-counting, use `GET /api/usage` alone.

## Workspace API

### Scope and folder selection

Create a folder-free draft with `POST /api/workspace`, or read state with `GET /api/workspace` (`conversation_id` for a saved conversation or `workspace_session_id` for a draft; `include_entries=false` skips listing). The response includes `read_policy_status` alongside `session_id` and `revision`, which callers pass as `workspace_session_id` and `workspace_revision` on folder changes, previews, chat, and [Workspace attachment inspections](#select-and-inspect-files) (along with `conversation_id` for saved conversations). The first chat request with the draft's identity saves its Workspace binding, while legacy requests without identifiers use a separate temporary Workspace. `GET /api/conversations/{conversation_id}` also includes `workspace_available`.

Check a folder path before applying it with `POST /api/workspace/path-check` and `{"path":"<absolute folder path>"}` (HTTP `204` if valid, HTTP `400` on error). Native selection uses a same-origin `WS /api/workspace/picker/{token}` connection with a client-generated UUID (`start` with optional `conversation_id` or `workspace_session_id`, `resume` with the same token, and `cancel`), returning `status: "selected"` and `path`.

Send the scope fields and absolute `path` (or `"path": null` to disconnect) to `PUT /api/workspace/root` after active Workspace work finishes. Supply `read_options.ignore_hidden` to update hidden-path filtering. `read_policy_status.custom` reports the root `.heliosignore` state.

### Preview context and files

Pass the current Workspace scope fields to these local preview APIs, which run without model calls or MCP processes:

| Request | Result |
| --- | --- |
| `POST /api/workspace/context` | Returns `context`, `revision`, and `session_id` for the bounded overview of direct children. |
| `POST /api/workspace/structure` | Returns `context`, `root`, `revision`, and `session_id` filtered by `path`, `max_depth`, `max_entries`, and `include_absolute_path`. |
| `POST /api/read-file` | Returns `path` and UTF-8 `content` for a `/` relative path, enforcing Workspace exclusions, protected paths, and `attachment_max_text_bytes`. |

File previews return HTTP `400` for excluded or protected paths, invalid UTF-8, or oversized files, HTTP `403` on filesystem permission errors, and HTTP `404` when missing. Chat automatically includes the bounded overview when a Workspace is connected, and `POST /api/chat`'s `workspace_structure` adds an explicitly selected structure (`workspace_structure: null` still keeps the automatic overview).

## Independent attachment API

### Select and inspect files

Native UI selection uses `WS /api/attachments/picker/{token}` (starting from the current conversation or Workspace draft), entering the existing validation and storage path without reading arbitrary browser-supplied server paths.

Backend callers can upload raw bytes directly with `POST /api/attachments/uploads?filename=notes.txt`, receiving HTTP `201` with an app-issued UUID, `reference`, and `inspection` metadata (using the display basename only, enforcing existing resource limits, returning HTTP `413` (`attachment_too_large`) when over the byte limit, and cleaning up failed or cancelled uploads). Pass returned references in `attachment_sources` to `POST /api/attachments/inspect` or `POST /api/chat`:

```json
{"attachment_sources":[{"source":"upload","attachment_id":"<app-issued UUID>"}]}
```

A Workspace reference is `{"source":"workspace","path":"notes.txt"}` (inspection also returns its Workspace revision and session ID, failing with HTTP `409` (`attachment_workspace_changed`) if scope changes). Legacy inspection `paths` and chat `attachment_files`, `workspace_file`, and `workspace_files` remain supported when a Workspace is selected. File-specific inspection errors can include zero-based `detail.source_index` (`paths` indexed before `attachment_sources`).

### Manage uploaded copies

`GET /api/attachments/uploads` lists retained copies and availability, and `GET /api/attachments/uploads/{attachment_id}` returns metadata for an available copy.

Keep draft selections alive within 24 hours via `PUT /api/attachments/drafts/{draft_id}` with `{"attachment_ids":["<upload UUID>"]}` (`[]` releases that draft's references, and optional `released_attachment_ids` releases removed copies whose initial registration never reached the server while protecting other owners). New unclaimed uploads receive a 24-hour grace period before cleanup, while draft responses confirm persisted releases before asynchronous deletion. Send `{"attachment_ids":[],"close":true}` to close a draft idempotently; for 24 hours afterward, updates to that draft ID return HTTP `409` (`attachment_draft_closed`).

`DELETE /api/attachments/uploads/{attachment_id}` deletes only unreferenced copies, returning HTTP `409` if referenced by a conversation, draft, running request, or retry receipt, while reads of missing or deleted IDs return HTTP `410`.

### Use attachments in chat

Chat saves explicit references on the user message. Regeneration restores the target message's references when `attachment_sources` is omitted or clears them on success when `[]` is passed atomically with the replacement reply (legacy path fields keep using the current request selection, and one-time recovery retains the failed request's copies while discarding the receipt if any copy is deleted). Image/PDF bytes and extracted text are never copied into conversation JSON.

After selecting memory, reply preparation can restore older uploaded text attachments into their original user inputs (skipping summarized messages, native media, and legacy Workspace references, prioritizing current-turn selections, and placing duplicate older IDs once on their newest retained turn). The `history_attachments` event reports `included`, `limited`, and `unavailable` counts without modifying saved references. `GET /api/conversations/{conversation_id}` returns `attachment_files` keyed by upload ID (`filename`, `size_bytes`, `available`; the first two may be `null` if unreadable). New `POST /api/chat` turns can include a caller UUID as `client_message_id` to identify saved turns after stream loss without deduplicating submissions.

### Office extraction

`POST /api/attachments/inspect` returns file warnings in `files[].warnings`, using the same extraction logic as chat for new Office attachments and restored history copies:

- **DOCX**: Preserves body order, heading levels, normalized nested lists, `R2C3`-style cell labels (merged cells appear once), and labeled headers/footers.
- **XLSX**: Preserves sheet names and addresses, formula expressions with `saved_value` or `saved_error` (`null` when missing; empty string preserved), array/data-table anchors, and counts of missing values and saved errors.
- **PPTX**: Groups picture alt text, classic chart series (keeping zero-based indices and separate X, Y, and bubble-size values), and speaker notes by slide, flagging missing or unsupported chart data.

## Work tools and runs API

After selecting a folder via the [Workspace API](#workspace-api), send the current Workspace scope with `work_tools: ["explore_project"]` for read-only access or `work_tools: ["edit_project_files"]` for reads and approval-based changes to `POST /api/chat`.

### Conversation tool selection

Workspace and conversation responses expose `work_tools` (`enabled` array and independent `revision`) and `effective_work_tools` (entries with `id`, `scope`, and `required_by`), starting empty for new drafts and legacy conversations. Save selections with `PUT /api/work-tools/selection` (`workspace_revision`, `workspace_session_id`, `enabled`, `expected_revision`, `conversation_id` for saved chats, and optional `include_effective: true` to receive `effective` in the response). Both tools require an available Workspace. Save both IDs to retain an independent Explore selection when editing is turned off. Saving does not alter transcript `version` or recency, and changing the folder or **Automatic reading** options clears saved choices.

On `POST /api/chat`, supply `work_tools` and `expected_work_tools_revision` (omitting the expected revision applies `work_tools` only to that request; legacy `explore_project` boolean still works if consistent). Stale selections return HTTP `409` (`work_tools_changed`) with current `detail.work_tools` and `detail.effective_work_tools`, and unresolvable selections return HTTP `422` (`invalid_work_tools`) on save, draft estimate, or send. Order does not matter, duplicates are rejected, and unavailable saved choices expose an empty `effective_work_tools` array so they can be replaced. Accepted runs include `work_tool_scope` (contract version, requested IDs, effective tools) in `start`.

```json
{"prompt":"Explain how this project loads settings.","work_tools":["explore_project"],"workspace_revision":1,"workspace_session_id":"<current session>","exploration_limits":null}
```

### Run progress, usage, and cancellation

SSE `start` and `done` events carry `run_id`, `work_progress` carries phases and tool call IDs, `work_usage` reports individual calls, and `run_usage` reports a separate aggregate. Final `done` events and tool-assisted answers in `GET /api/conversations/{conversation_id}` include display-only `response_metadata` computed from run and usage stores without duplicating totals back into Message fields or the usage ledger. Errors also expose run references and known totals (`unknown` when storage is unavailable). Connections, prices, policies, and scope pin at start; conversation edits/deletion, Workspace changes, or revocation of memory already used stop further steps (revoking memory before first submission can rebuild original history). For ledger totals across all calls, see the [Recorded usage API](#recorded-usage-api).

Long searches and reads can emit `work_progress` with `phase: "tool_progress"` carrying `run_id`, `segment_id`, `response_id`, `call_id`, and `progress` (`processed` positive count and `unit`: `files` for filename searches or `bytes` for text searches and reads; stream-only, without totals). The additive `failure` field in run history and activity APIs exposes only sanitized error metadata (`code`, category, phase, response state, HTTP status, request ID, and retry-after). When a local MCP session failure ends a run, the SSE `error` code becomes the run's `reason`:

| Reason code | Cause |
| --- | --- |
| `mcp_startup_failed` | Local tool server failed to initialize or disconnected before discovery. |
| `mcp_startup_timeout` | Local tool server timed out during startup. |
| `mcp_tool_timeout` | Local tool call exceeded its timeout. |
| `mcp_tool_contract_changed` | Tool discovery mismatch against expected contract. |
| `mcp_server_exited` | Local tool server exited unexpectedly after readiness. |
| `project_tool_unavailable` | Other local tool session failure. |

Cancellation or disconnect stops work while holding the Workspace lease until local tool cleanup completes. Regeneration creates a new run and replaces the branch only on a successful final answer and attachment update; failure and cancellation preserve the old branch. Failed terminal-state writes release ownership and mark saved state `unavailable`, and startup recovers unfinished runs as `interrupted`. Exploration context errors do not issue one-time summary receipts, and un-adopted `completed` runs left by a failed transcript write are never automatically adopted.

### Pause, resume, and stop

| Endpoint | Request requirements | Behavior |
| --- | --- | --- |
| `POST /api/work-runs/{run_id}/pause` | `conversation_id`, `work_control_id` | Requests pause at a safe boundary (`paused` after cleanup, or `done` if finished first). Returns HTTP `409` (`pause_unavailable`) if no safe checkpoint exists. |
| `POST /api/work-runs/{run_id}/resume` | `conversation_id`, `expected_conversation_version`, `expected_checkpoint_revision`, `expected_execution_revision` | Resumes the same `run_id` over SSE after claiming the displayed checkpoint and conversation request slot. Returns HTTP `409` if the checkpoint changed or is no longer paused. |
| `POST /api/work-runs/{run_id}/stop` | `conversation_id` and a stream ID or saved boundary as described below | Persists `cancelled` (`user_stopped`) on the matching active or dormant run. Completed results are preserved. |

For a stream, send the `work_control_id` returned in its Work SSE `start` event. The ID stays valid through automatic evidence refresh. Stop can also use it if that stream has just saved a pause or approval. Each claimed Resume or approval continuation issues a new ID. To discard a saved pause or approval, send `expected_conversation_version` and `expected_execution_revision`, plus `expected_checkpoint_revision` for a pause or `expected_approval_revision` for an approval. A stale Pause or Stop returns HTTP `409` (`work_control_changed`).

New sends, regeneration, and message edits in a conversation with a dormant run return HTTP `409` (`work_run_paused` or `work_run_waiting_approval`) while preserving the checkpoint. Conversation and work history responses expose paused runs as `paused_run` and pending read approvals as `approval_run`, independently of pagination.

While a conversation request is preparing, streaming, or cleaning up, message edits and conversation deletion in that conversation return HTTP `409` (`conversation_request_in_progress`). A message edit can also provide `expected_conversation_version`. It returns HTTP `409` (`conversation_changed`) if the saved branch changed before the edit.

If unfinished work cannot be verified, the conversation response keeps the transcript available, sets `work_context_unavailable: true`, and suppresses `paused_run` and `approval_run`. The restriction also applies when private continuation input remains under a terminal status. Requests that change the branch or continue saved work return HTTP `409` (`work_context_unavailable`) while the saved work needs recovery.

- **Authority and scoped evidence checks**: Pause validates authority and explicit Workspace files before saving (failing with `authority_changed`). Before resuming, the server verifies folder identity and ignore rules alongside bounded metadata, checks explicit Workspace files and uploads by SHA-256, and rechecks saved observations within original scopes (legacy checkpoints without scoped ranges still require full manifest match). During initial or resumed Explore with a checkpoint, the server also rechecks before each model call and before adopting a final answer.
- **Workspace changes**: `POST /api/chat` accepts `workspace_change_policy` for either Workspace tool. `refresh_evidence` (default) refreshes stale evidence when reads are automatic. `pause_for_review` pauses instead. Both pause if an approved change cannot start. `refresh_and_replan` also allows automatic replanning of verified unexecuted changes and requires `edit_project_files` (otherwise HTTP `422`). Reads requiring approval are never replayed automatically. Run metadata includes the selected policy.
- **Refresh policy**: `POST /api/chat` accepts a positive integer `exploration_limits.automatic_refresh_limit` for either Workspace tool. Run metadata reports `goals.automatic_refresh_limit` (default `1`) and `automatic_refresh_count`. Only committed automatic refreshes count. Resume, explicit reassessment, and model handoff neither consume nor reset the allowance.
- **Refreshed input**: A new `refresh` segment replaces stale evidence with the current overview and, for automatic reads, first pages of previously observed scopes. Superseded output, reasoning, results, and cursors are excluded. Estimates and Resume `start` report `workspace_refreshed: true`. During active work, `work_progress` reports `phase: "workspace_refreshed"` and the updated `automatic_refresh_count`.
- **Refresh checkpoints**: At a safe boundary the stream emits `paused` with `run.pause_reason` set to `workspace_changed` when review is required or `refresh_limit` when another automatic refresh would exceed the allowance. Preview, Resume and model handoff rebuild input even if the original files reappear. A superseded final answer is never adopted.
- **Evidence conflicts and authority errors**: Inconclusive checks (including `inaccessible_entry` / `inaccessible_file` omissions) or unavailable saved input (`evidence_issue: "saved_input_unavailable"`) return HTTP `409` (`resume_evidence_changed`) while preserving the checkpoint. Refreshed inputs exceeding an active blocking budget return HTTP `413` (`resume_refresh_input_blocked`) with `detail.assessment` and preserve the checkpoint. Verified authority mismatches (such as changed ignore rules) return HTTP `409` (`resume_context_changed`) and stop the paused run.

### Read approvals

`POST /api/chat` accepts `project_read_approval: "ask"` with either Workspace tool selected. The policy applies to the new run. The default `"automatic"` runs eligible reads immediately. If the server cannot verify a Workspace checkpoint, it reports `approval_unavailable` as HTTP `409` before streaming or as an SSE error during streamed preparation.

For an eligible read that needs approval, the SSE response ends with `approval_required` after releasing the Workspace lease and closing any local tool session. The event includes `run_id`, `segment_id`, and the same run data returned as `approval_run` by the conversation and work history APIs. This data includes the pending approval revision, `approval_expires_at`, and an `action` with the registered function name and its arguments.

`POST /api/work-runs/{run_id}/approval` accepts `conversation_id`, `expected_conversation_version`, `expected_approval_revision`, and `decision` set to `"approve"` or `"deny"`. It opens a new SSE stream for the same run and segment. Approval claims the reviewed read once. Denial preserves completed results and records `approval_denied` for the current call and `skipped_after_denial` for later calls in the same response. The server checks local evidence after recording denial. If it is stale, the stream stops with `resume_evidence_changed` without calling the Provider. Otherwise, another approval can end the stream with `approval_required`.

Run metadata includes `has_approval_activity` once a read approval has been requested. Work activity exposes `approval_outcome` as `"approval_denied"` or `"skipped_after_denial"` for the affected steps.

A stale, consumed, or expired decision reports `approval_conflict` as HTTP `409` before streaming or as an SSE error if the pending state changes before the stream claims it. If the Workspace metadata changed and existing evidence can still be verified, the approve request returns HTTP `409` (`approval_action_changed`) with an updated `detail.approval_run` and the original deadline. A later change detected before the tool runs emits an SSE `approval_action_changed` error.

The following preflight errors preserve the `waiting_approval` state and its deadline if the same approval is still pending.

| Response | Cause |
| --- | --- |
| HTTP `409` (`approval_context_changed`) | The conversation, Workspace authority, or explicitly selected Workspace files changed. This also covers an unavailable or changed model connection or a memory policy that no longer allows the saved input. |
| HTTP `409` (`resume_evidence_changed`) | Earlier Workspace evidence changed or could not be verified. |
| HTTP `410` (`attachment_source_missing` or `attachment_source_damaged`) | A required upload original is missing or damaged. |

If an exploration limit prevents dispatch of the pending read, the stream emits an `error` with the relevant limit code and `run_status: "stopped"`. The conversation becomes available for a new turn. Strict read approval returns `cursor_expired` for cursor-based calls and requires a fresh query or explicit line range. With strict reads, a changed manifest prevents replay of prior queries for verification. A manual **Resume** or its estimate can rebuild the overview without repeating reads. Subsequent reads require new approval.

### Execution segments and model handoff

Work storage pins profiles, policies, and Provider identifiers to execution segments (`segment_id`), tying checkpoints to an increasing pause revision and advancing an ownership revision on each execution claim. To hand off a paused run to another model, first save the target profile via `PATCH /api/conversations/{conversation_id}/profile`, then call `POST /api/work-runs/{run_id}/resume` with `conversation_id`, `expected_conversation_version`, `target_profile_id`, `expected_profile_revision`, `expected_checkpoint_revision`, and `expected_execution_revision`.

- **Portable handoff preparation**: Builds input from the original request, completed public messages, normalized original tool results and reference ranges, and unexecuted requests while excluding all reasoning (including embedded prior work) without rewriting source records or making model/tool calls. Unsupported references or missing results fail preparation (`409` (`handoff_input_unavailable`)).
- **Admission, conflicts, and atomic commit**: Applies the target profile's connection, memory permission, input budget, and output limit (stale selection/checkpoint revisions return HTTP `409` (`handoff_conflict`), unconfigured targets return HTTP `409` (`handoff_target_unavailable`), disallowed memory returns HTTP `409` (`handoff_memory_policy`), blocked input returns HTTP `413` (`handoff_input_blocked`), and mid-handoff policy/target changes emit SSE `handoff_target_changed`). The switch commits atomically on the target's first usable output and authorized tool requests while reconsidering unexecuted source tools; failures before commit preserve the source checkpoint and expiry while retaining attempted calls, costs, and active time.
- **Connection fingerprinting and cleanup**: Connection validation compares request settings rather than display names so renaming a profile keeps valid checkpoints resumable while runs retain their start-time name. Completion, expiry, and deletion release private inputs and extra attachment leases across segments while retaining activity and usage.

### Request cleanup status

`GET /api/chat/status?conversation_id=<conversation_id>` waits up to 10 seconds for request cleanup and returns `conversation_id` and `in_progress` (query `workspace_session_id=<session_id>` before a new chat's `start` event to locate its adopted conversation). It waits on the cleanup event without polling, Provider calls, MCP work, or folder listing; `in_progress: true` after timeout retains ownership. This endpoint does not cancel or resume work.

### Saved activity and evidence

`GET /api/conversations/{conversation_id}/work-runs` returns the newest 20 runs and `next_before` (`before` pages older runs), and `GET /api/conversations/{conversation_id}/work-runs/{run_id}?offset=0` returns metadata, totals, 30 ordered steps, and `next_offset` without raw model output. Both include verified `message_link.user_index` and `assistant_index` (`null` when unmatched). `GET /api/conversations/{conversation_id}/work-runs/{run_id}/evidence?response_id=...&call_id=...` (include `&segment_id=...` when overlapping IDs exist across segments; ambiguous queries are rejected) returns one original tool result. All three verify conversation ownership without Provider or MCP calls.

An approved file change with a matching write journal entry includes `steps[].write_result` on the activity page. The result includes `status` (`pending`, `applied`, `unchanged`, `conflicted`, or `needs_recovery`), the Workspace-relative `path`, `approval_revision`, `proposal_revision`, `checked_at`, a content-free `reason` when available, and `recovery_required`. `checked_at` is `null` until a result is recorded. The result survives Stop and reflects later recovery checks, independently of the overall run status. If the saved result cannot be verified, `write_result` contains only `status: "unavailable"`. The activity response uses `Cache-Control: no-store`.

A file change with a linked local undo also includes its latest `undo_result`, using the result format described in [Workspace undo](#workspace-undo). The original `write_result` continues to represent the model-requested write.

Creation, deletion, and rename results also include `operation` (`create`, `delete`, or `rename`). Rename includes `destination`.

A file-change step that retains its review sets `edit_review_available: true`. Its evidence response adds an `edit_review` with the saved path, timestamp, decision, revisions, line counts, and hunks. Additional operations include the same fields as [pending reviews](#pending-file-change-review). The review is bound to the exact decided call and remains available when the current file or registered tool definitions change. Historical scope-based reviews validate the recorded grant, original request, and sealed review. Continuations still validate the executable tool contract. Evidence responses use `Cache-Control: no-store`.

Change groups expose `approval_group` on member activity steps and their saved `edit_review`. The object contains `approval_revision`, 1-based `member_index`, `member_count`, and `decision` (`approve`, `deny`, `reassess`, or `null` before a decision or after closure without one). Activity also includes `started`, which records that the member received a dispatch claim. The separate `write_result`, when available, records its actual native outcome. Group members retain their individual `call_id` and share one proposal revision and review checksum. When the user pauses a partially applied group, the remaining calls in that response receive `skipped_after_group_pause` as their tool error and activity outcome.

### Explore project tools

Explore turns register `helios_project_list_files`, `helios_project_search_filename`, `helios_project_search_text`, and `helios_project_read_file`. Multiple function calls execute serially in order, replaying model messages, function calls, encrypted reasoning state, and `call_id`-linked results within the segment while separating intermediate text from the final answer. `helios_project_read_file` returns `file_required` for directories. `helios_project_search_filename` supports `match` (`exact` or Unicode/case-folded `contains`) and up to 7 `alternatives`.

Partial results have `complete: false` and may contain no items. Automatic reads return a `next_cursor` valid within the current session. With `project_read_approval: "ask"`, Helios sends `next_cursor: null` to the model because the next approved read starts a new session.

Tool arguments are limited to `16 KiB` of serialized UTF-8 JSON; oversized inputs return `mcp_argument_limit` under the original `call_id` so the model can retry within run limits. Input estimates and Block mode include function definitions, exploration instructions, and accumulated results without summarizing open runs or retrying rejections. Exploration requests send `store: false` and request `reasoning.encrypted_content` (stopping on compatibility errors if returned reasoning lacks reusable encrypted state; check the [OpenAI function calling guide](https://developers.openai.com/api/docs/guides/function-calling) alongside deployment testing). All three `exploration_limits` fields default to `null` (`max_model_calls`, `elapsed_time_target_seconds`, `cost_goal_usd`), excluding separate memory-summary limits and accounting.

### Workspace proposals

Adopted proposals expose `proposal_revision` in run metadata, and run reads can recover interrupted publication when the review record and adopted reply are intact. `GET /api/conversations/{conversation_id}/work-runs/{run_id}/proposal` returns `run_id`, `revision`, `created_at`, `review_sha256`, `path`, `workspace_name`, `status`, `reason`, `added_lines`, and `removed_lines`. Supply `?revision=N` to include `hunks` with 1-based `old_start_line` and `new_start_line`, `old_line_count`, `new_line_count`, and ordered rows (`kind`: `context`, `removed`, or `added`; `text` without line endings; `ending`: `lf`, `crlf`, `cr`, or `none`; treat `text` as data).

`status` is `ready` when the branch and target match, `stale` on target or authority conflict, `unavailable` when local verification fails, or `historical` when the reply left the active branch (the sealed diff stays identical). Drafts and unknown revisions return HTTP `404`, and damaged review records return HTTP `409` (`proposal_data_unavailable`). HTTP `200`, `404`, and `409` responses use `Cache-Control: no-store`. This endpoint does not modify Workspace files or call models. Model proposal generation and Apply are future work.

### Pending file-change review

`edit_project_files` includes Explore within the run’s Workspace and supports edits, creation, deletion, and renames. Earlier scoped edit-only runs retain their saved functions. The pinned single-file `edit_project_file` grant remains internal.

Selection and chat check for a fixed local NTFS volume on Windows (HTTP `409`, `project_write_platform_unsupported` if unavailable). Chat also requires a verifiable Workspace checkpoint (`edit_approval_unavailable`). Individual targets are checked during execution.

A successful read can include `edit_base_ref` in native model replay. If the page includes a UTF-8 BOM, `edit_content_start: 3` identifies the first editable byte. The scoped grant also returns `edit_base_error.code` when readable content cannot establish an edit base, including `project_edit_unsupported_format` for recognized non-text formats. These fields remain private to native replay and do not modify the recorded read result.

`helios_project_edit_file` accepts the reference as `base_ref` and an ordered list of exact replacements. The scope-based grant resolves the target from a prior completed read in the same run and segment. Each confirmed write retires earlier edit references for its file. Other verified targets remain available, and a new verified read can establish another base for the modified file. An unknown, mismatched, retired, or changed base returns `proposal_base_mismatch` as a tool result and follows Workspace evidence policy at the next model boundary. Unsupported writer or metadata requirements also return tool errors before requesting edit approval.

The expanded scoped grant exposes `helios_project_create_file` (`path`, `content`), `helios_project_delete_file` (`base_ref`), and `helios_project_rename_file` (`base_ref`, `destination`). Creation and rename require a vacant exact Workspace-relative path within an existing directory. Creation accepts exact UTF-8 text, including empty content. Deletion and rename require a prior verified read. In the scoped model flow, consecutive independent changes in one response can share one approval. Calls outside the verified group remain in their original order.

For a pending file change, `pending_change_review` appears in the current `approval_run` returned by the conversation and work history APIs. It is also included in the matching paged history item and activity's `run` object. It provides `approval_revision`, `proposal_revision`, and `approval_expires_at`. The edit metadata omits raw call arguments. `GET /api/conversations/{conversation_id}/work-runs/{run_id}/change-review` requires both revision numbers as query parameters and verifies the exact pending call, saved review checksum, source message, and Workspace binding.

For scope-based changes the response adds `workspace_changed: true` only when the current segment’s Workspace manifest differs under verified authority. Absence can also mean the scan was unavailable. This advisory check neither calls the model nor authorizes changes. Reassessment verifies the conditions again.

The response returns `run_id`, the proposal `revision`, `approval_revision`, `approval_expires_at`, `created_at`, `review_sha256`, `path`, `workspace_name`, `status: "waiting_approval"`, line counts, and `hunks` in the same format as a saved proposal. Creation, deletion, and rename also include `operation` and `byte_count`. Creation and deletion include `has_bom`. Rename includes `destination` and an empty diff. Ordinary edit reviews keep their existing response fields. The HTTP `200`, `404`, and `409` responses use `Cache-Control: no-store`. Approval decisions and current file verification belong to the write flow.

For a change group, `pending_change_review` adds `member_count`. The review response includes the same common identity, approval and Workspace fields, plus an ordered `operations` array containing each path, explicit `operation` (`edit`, `create`, `delete`, or `rename`), line counts, hunks, and applicable operation-specific fields. The member reviews share the returned `revision` and `review_sha256`.

An unknown owner or unavailable pending file change returns HTTP `404`. HTTP `409` can report `approval_conflict` for stale revisions, `approval_context_changed` for a changed conversation or Workspace binding, `approval_action_changed` for a mismatched call or review, or `proposal_revision_changed` or `proposal_data_unavailable` for missing or damaged review data.

To decide a pending file change or group, send `expected_proposal_revision` along with the fields of the [approval request](#read-approvals) to `POST /api/work-runs/{run_id}/approval`. A stale or already consumed decision returns `approval_conflict`. Approval verifies the exact bases and review before dispatching the write. An explicitly selected Workspace input cannot also be a change target (`project_write_selected_input`), including either endpoint of a rename. A failed preflight returns HTTP `409` and keeps the approval pending. This includes any pending reservation (`project_write_target_busy`) or unresolved recovery restriction (`project_write_recovery_required`) on an approved entry. The stream checks reservations again and repeats the group preflight before the first publication. Denial records a denied result for each reviewed member and skips later unreviewed calls in the same response without starting a write.

The approval stream can report `project_checkpoint_unavailable` when checkpoint storage fails before publication. The affected change is not applied. Earlier changes in the group remain in place.

Send the same revision pair with `decision: "reassess"` to reconsider a scope-based change or group. Earlier changes in the same run must match their journal receipts and recorded results. Read approvals do not support this decision. An unchanged Workspace manifest returns HTTP `409` (`approval_not_stale`). If the saved input cannot be loaded or rebuilt, the server returns HTTP `409` (`resume_evidence_changed`) with `evidence_issue: "saved_input_unavailable"`. An oversized refreshed input returns HTTP `413` (`resume_refresh_input_blocked`). A failed preflight leaves the review pending.

An accepted request sets `workspace_refreshed: true` on the `start` event. The reviewed changes and remaining calls in that response receive `superseded` status without execution. Reassessment can incur additional Provider charges. Any new change requires separate approval.

The approval stream sends `work_progress` with `phase: "tool_completed"` and `write_result` for each recorded write. If a target conflict prevents a write after `phase: "tool"`, the same call receives `tool_completed` with `failed: true` and `approval_outcome: "skipped_after_workspace_change"` once Helios verifies that the write never started. This event has no `write_result` and precedes the pause or refresh. Confirmed changes remain in the [activity API](#saved-activity-and-evidence).

If the Workspace changes after approval but before a write reservation, Helios verifies that the remaining calls have not run and records `skipped_after_workspace_change` for them. By default the stream emits `paused` with `run.pause_reason` set to `workspace_changed_before_write` before the first change or `workspace_changed_after_write` between group members. Resume or an allowed automatic replan distinguishes applied changes from skipped ones. New changes require new approval.

If other paths change during a verified write, Helios rechecks the remaining evidence and approvals. Work continues without using an automatic refresh if both remain valid. Stale evidence follows the refresh policy. Retiring an unused approval triggers a pause or authorized replanning.

If Helios cannot verify the Workspace immediately after publication, the run stops and reports `evidence_issue: "workspace_changed_after_write"` in the SSE error and saved `run.failure`. An unapplied group member or a write requiring recovery also blocks further dispatch and the next model call.

### Workspace write recovery

Write recovery resolves an interrupted or unverified write attempt. It can verify the recorded outcome, restore an original that was parked during an interrupted replacement, or release the restriction on future writes after the user reviews the current state.

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-recovery` reviews one saved write attempt. Both methods require `segment_id`, `response_id`, and `call_id` as query parameters. An optional `undo_id` selects the exact directly linked local inverse of that write. The response includes the recorded `result`, available `actions`, an opaque review `revision`, nullable `current_file_bytes`, and `observed_reason`. For a rename or restoration eligible for acknowledgement, `entries` describes every reviewed relative path, `kind` (`vacant`, `file`, or `directory`), nullable `size_bytes`, and whether `content_verified` is true. A restoration also reports `original_custody` (`missing` or `present`). Presence only confirms that the private entry was observed. The preview leaves the attempt and files unchanged. An active writer or a resolved attempt has no available recovery actions.

`POST` to the same route with `action` and `expected_revision`. `recheck` inspects and records the outcome. `restore` requires a verified parked original and a vacant destination. `acknowledge` releases eligible write restrictions after verifying the reviewed state. For renames it rechecks both entries, and for restorations it rechecks the approved entry and private original's presence or verified absence. These two acknowledgement operations change only the journal. The response returns the updated `result`, which preserves the original outcome. An accepted restoration reports `acknowledged_custody`.

Recovery can also use an explicitly selected Workspace independently of the original conversation, including nested restoration attempts and records whose owner was removed.

| Method and path | Purpose |
| --- | --- |
| `GET /api/workspace/write-recoveries` | Page interrupted writes in the selected physical Workspace. |
| `GET /api/workspace/write-recoveries/{attempt_id}` | Review the exact receipt with the same recovery contract. |
| `POST /api/workspace/write-recoveries/{attempt_id}` | Submit the reviewed decision or explicitly forget eligible resolved records. |

The selected Workspace routes require `workspace_session_id`, `workspace_revision`, and optional `conversation_id`. The list accepts `offset`, `limit` (default `20`, maximum `50`), and `include_resolved` (default `false`). It returns `items` with each receipt `id`, `result`, and nullable `owner`, plus `next_offset` and `unverifiable_records`. The detailed review uses the common fields and adds `id` and `owner`. A local inverse's `result` includes its `id`, `undo_of`, and approved review `revision` in list, review, and decision responses. The review may also offer `forget` when the historical owner is gone and an entire non-retention receipt family is settled. The decision also releases settled checkpoint records that only the removed family still needed. It returns `id` and the total number of removed receipts in `forgotten`. No files are changed. Retained-original families use their [retention review](#retained-workspace-originals) for cleanup.

A missing or unrelated attempt returns HTTP `404`. A changed review or unavailable action returns HTTP `409`. If a journal failure prevents loading the review or confirming a recovery outcome, the server returns HTTP `503` with `project_write_journal_unavailable`. Reload the recovery review to check the saved state before retrying a decision. The routes use `Cache-Control: no-store` for successful responses and these errors. These operations involve no Provider calls.

### Workspace undo

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-undo` prepares a read-only inverse review for a saved write. It requires the original `segment_id`, `response_id`, and `call_id`. The response includes an opaque `revision`, the original `source` outcome, and the inverse `operation`, `path`, `hunks`, `added_lines`, and `removed_lines`. Rename reviews include `destination` and `byte_count`. Creation and deletion reviews include `byte_count` and `has_bom`. When `restores_retained_original` is true, the creation preview represents the exact retained deletion original and its metadata.

The review requires verified current entries, an eligible settled source, and no unresolved write reservation on either affected name. An applied or unresolved inverse of the source also prevents review. Edit reviews require the original sealed diff. A retained deletion must have no recorded discard request.

`POST` to the same route with `expected_revision` explicitly approves the displayed inverse. The server requires an idle conversation with no unresolved Pause or approval, revalidates the exact review, and reserves a separate local write before applying it. Repeating an already reserved review revision returns its recorded outcome without another write. A fresh review after a confirmed unchanged attempt has a new revision, even if the reviewed file contents are identical.

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-undo/result` returns the latest linked `result`, or the exact result selected by an optional `revision` query parameter. Both result routes use the original step's identity parameters. The result includes the standard write outcome, the local attempt `id`, `undo_of` (the original write ID), and the approved review `revision`. Its `operation` is `edit`, `delete`, `rename`, or `restore`, where `restore` moves the retained original itself. Use the local `id` as `undo_id` in the [write recovery API](#workspace-write-recovery).

When undo deletes a previously created file and that retained original is later restored, the local deletion result includes `restoration_result` in the same format. The deletion result retains its original outcome. The [retained-original API](#retained-workspace-originals) reviews, restores, and rechecks that original by its own receipt ID.

A missing owned attempt or result returns HTTP `404`. Unavailable historical evidence, a changed review or a busy conversation returns HTTP `409`. An unconfirmed journal operation returns HTTP `503` with `project_write_journal_unavailable`. A disconnected decision is cancelled before reservation, or finishes locally after reservation so its result can be retrieved. The undo endpoints use `Cache-Control: no-store` in successful responses and these errors. Undo involves no Provider calls.

### Retained Workspace originals

These routes require the explicitly selected Workspace through `workspace_session_id` and `workspace_revision`, with optional `conversation_id`. They use the selected physical root to discover deletion originals, including those whose original conversation or run has been removed. The saved root spelling and identity must match the current selection.

| Method and path | Purpose |
| --- | --- |
| `GET /api/workspace/retained-originals` | Page the retained originals in the selected Workspace. |
| `GET /api/workspace/retained-originals/{attempt_id}` | Review the exact original and available actions. |
| `POST /api/workspace/retained-originals/{attempt_id}` | Submit the reviewed `action` and `expected_revision`. |

The list returns `items`, `next_offset`, and `unverifiable_records` for the page. It accepts `offset` (default `0`), `limit` (default `20`, maximum `50`), and `include_resolved` (default `false`). Pagination advances through candidate receipts, so filtered or unauthorized entries can make a page shorter. Damaged receipts are counted without exposing their paths.

Each review includes the receipt `id`, relative `path`, `state`, verified logical `size_bytes` (or `null`), `reason`, available `actions`, and opaque `revision`. It records the write and discard timestamps, original `write_status`, and `undo_of` for a deletion caused by undo. The nullable `owner` identifies the saved conversation and run when both remain available. Verified originals are `retained`, or `discard_pending` after an explicit discard request. `busy`, `recovery_required`, and `unavailable` restrict available actions. Completed `restored` or `discarded` originals and accepted `original_missing` custody remain readable by exact ID and are omitted from the default retained list when their state can still be verified.

Open the individual review before deciding. It adds the exact nullable `restore_review`, `restore_unavailable_reason`, and available restoration, recheck, and record cleanup actions. `restoration_result` describes the latest linked restoration when one exists. For an unresolved restoration, use its `id` in the selected [write recovery API](#workspace-write-recovery) to review and acknowledge the current state. A private original accepted as present remains subject to custody verification before any later restoration or discard. The list omits the detailed restoration preview.

| Action | Required revision | Effect |
| --- | --- | --- |
| `discard` | `revision` | Records the explicit request before removing the verified original. The current target is preserved. A pending cleanup can be retried even if the verified original was already removed. |
| `restore` | `restore_review.revision` | Restores the verified original to its vacant name using the current Workspace. Returns the refreshed review and the exact local `result`. Repeating an already reserved revision retrieves that result. |
| `recheck` | `revision` | Records the observed outcome of an interrupted restoration without moving files. Available under matching current Workspace authority. |
| `forget` | `revision` | Removes an entirely settled family of linked receipts when the original owner has been removed and all artifact obligations are resolved. Returns `id` and `forgotten` (the total number of removed receipts, including any released checkpoint records). No files are changed. |

Except for `forget`, decisions return the refreshed review. A competing target prevents restoration and remains untouched. Resolved receipts remain available until explicitly forgotten through an eligible review. An unreadable owner does not qualify as removed. The routes return HTTP `404` for a missing or unrelated original, `409` for changed authority or unavailable decisions, and `503` with `project_write_journal_unavailable` for journal failures. Successful responses and these errors use `Cache-Control: no-store`. These operations involve no Provider calls.

## Storage maintenance and diagnostics API

Access rules and shared removal behavior apply across these routes unless noted otherwise:

| Access level | Requirement (HTTP `403` for denied requests, restricted fields omitted) | Routes |
| --- | --- | --- |
| **Local loopback** | Loopback peer and `localhost`, `127.0.0.1`, or `::1` host (plus same-origin check on WebSockets) | `GET /api/storage/usage`, `/api/storage/cache*`, `/api/storage/backups*`, `/api/storage/conversations*`, `/api/storage/attachments*`, `POST /api/storage/diagnostics`, `DELETE /api/storage/diagnostics/results/{scope}`, `POST /api/storage/maintenance`, `GET /api/storage/maintenance` (`recovery_*` fields), `/api/storage/recovery/preview*`, `/api/storage/recovery/apply`, `WS /api/storage/recovery/picker/{token}` |
| **Default** | One allowed `Host` header, no loopback peer requirement | `GET /api/storage/maintenance` (base fields) |

- **Maintenance headers and job conflicts**: Delete, schedule, and verification routes require the `X-Helios-Maintenance` header value noted below (HTTP `403` otherwise), and cleanup or removal routes return HTTP `409` when managed maintenance is pending.
- **Batch removal contract**: `POST /api/storage/backups/remove`, `POST /api/storage/conversations/remove`, and `POST /api/storage/attachments/remove` accept up to 100 distinct items per request and return per-item `outcome` values (`removed`, `missing`, `changed`, `protected`, `unavailable`, or `failed`; attachment copies also include `pending_removal`).

### Measure local storage usage

`GET /api/storage/usage` measures [managed storage files](architecture.md#storage-usage) on the host running Helios. Concurrent requests return HTTP `409` (`storage_usage_in_progress`). It returns UTC `measured_at`, `total_bytes`, `complete`, and `categories` (`id`, `bytes`, `files`, `skipped`) without file paths or saved reports (`complete: false` sums counted files only).

### Review cached files

`GET /api/storage/cache` returns `items` for `tokenizer`, `basic`, `deep`, `recovery-preview`, `recovery-copy`, `tokenizer-staging`, and `maintenance-staging` with `id`, `state` (`available`, `damaged`, `empty`, `busy`, `unavailable`, or `protected`), and optional `size_bytes`. Available tokenizer entries include `revision` for deletion, available checks include `finished_at` and `result_id`, and readable damaged reports include `revision`.

Available staging items include `revision` and `files`. Send `DELETE /api/storage/cache/staging/{scope}?revision=<revision>` (`scope`: `tokenizer` or `maintenance`) with `X-Helios-Maintenance: remove-cache-staging`: HTTP `204` confirms removal or absence, HTTP `409` (`cache_staging_busy`, `cache_staging_changed`, or `cache_staging_unavailable`) reports conflicts, and HTTP `500` indicates deletion failure.

### Remove the tokenizer vocabulary

`GET /api/storage/cache/tokenizer` returns `state` (`available`, `empty`, `busy`, or `unavailable`) plus `size_bytes` and `revision` when available. `DELETE /api/storage/cache/tokenizer?revision=<revision>` with `X-Helios-Maintenance: remove-tokenizer` returns HTTP `204` on removal or absence, HTTP `409` (`tokenizer_cache_changed`, `tokenizer_cache_busy`, or `tokenizer_cache_unavailable`) on conflict, and HTTP `500` on deletion failure. Later requests use the fallback until reinstalled, while active encoders finish their request.

### Review and remove migration backups

`GET /api/storage/backups` returns `registry` (`settings` or `profiles`), `name`, `size_bytes`, UTC `modified_at`, `protected`, and `revision` alongside `incomplete`. `POST /api/storage/backups/remove` (`X-Helios-Maintenance: remove-migration-backups`) accepts `{registry, name, revision}` items under the batch removal contract.

### Review and remove older conversations

`GET /api/storage/conversations?updated_before=<timestamp>` lists conversations last updated strictly before a timezone-aware cutoff (oldest first; `offset` default `0`, `limit` default `50`, max `100`), returning UTC `updated_before`, `total`, `next_offset`, and `items` (`id`, `title`, `updated_at`, `state`: `available`, `protected`, or `unavailable`; `size_bytes` on both `available` and `protected`; `revision` on `available`; `reason` on `protected`).

`POST /api/storage/conversations/remove` (`X-Helios-Maintenance: remove-conversations`, `updated_before`, `{id, revision}` items) follows the batch removal contract and clears attachment references while preserving usage and work history.

### Review and remove attachment copies

`GET /api/storage/attachments` (`offset` default `0`, `limit` default `50`, max `100`, oldest first) returns `items`, `total`, and `next_offset` for registered manifest copies (`attachment_id`, display filename, `created_at`, `state`, `size_bytes`, `revision` when available, `reason` when protected or unavailable, and `pending_removal: true` when awaiting deletion).

`POST /api/storage/attachments/remove` (`X-Helios-Maintenance: remove-attachment-copies`, `{attachment_id, revision}` items) follows the batch removal contract. An unreadable or unsupported manifest returns `attachment_storage_unavailable`.

### Run a basic check

Send `POST /api/storage/diagnostics` with an empty body to inspect settings, profiles, transcripts, and SQLite stores read-only and save the report (`complete: false` if journal or WAL sidecars defer checks). Concurrent checks return HTTP `409` (`storage_check_in_progress`). The response returns the report fields (`scope`, `complete`, `summary`, `findings`, `omitted_findings`, `has_attachment_recovery_candidates`) at the top level alongside `id`, `finished_at`, and `saved`. If saving fails, `saved` is `false` while the response still includes the new check result.

### Schedule a deep check

Send `POST /api/storage/maintenance` with `X-Helios-Maintenance: deep-check`. The managed launcher returns HTTP `202` with `id` and `status: "pending"` before shutting down to inspect storage, returning HTTP `409` if the launcher is unavailable or a job is pending.

### Read saved results

`GET /api/storage/maintenance` returns `available`, `basic`, and `job` (`id`, `status`, `finished_at`, plus `report` or `message`; `null` when absent), plus `recovery_preview` and `recovery_copy` when the request satisfies the **Local loopback** rule. Both reports include `scope` (`basic` or `deep`), `complete`, `summary` (`problems`, `review`, `deferred`), up to 50 `findings` (`path`, `status`, `code`, `message`), `omitted_findings`, and `has_attachment_recovery_candidates`. See [standalone diagnostics](architecture.md#standalone-diagnostics) for offline check scope.

### Remove a saved check result

Send `DELETE /api/storage/diagnostics/results/{scope}` (`basic` or `deep`) with `X-Helios-Maintenance: remove-check-result` and either `result_id=<UUID>` or `revision=<64-hex>` (for `damaged` cache entries). Supplying both or neither returns HTTP `422`. HTTP `204` confirms removal or absence, HTTP `409` (`storage_check_result_changed` or `storage_maintenance_in_progress`) indicates conflicts, and HTTP `500` indicates removal failure.

### Preview attachment recovery

`POST /api/storage/recovery/preview` (`X-Helios-Maintenance: recovery-preview`, JSON `backup_path`) queues an offline backup preview (HTTP `202`, sharing the single offline job slot with deep checks; HTTP `400` on invalid folder, HTTP `409` if unavailable or busy). `GET /api/storage/recovery/preview` returns `available` and `job` (`verified`, `unresolved`, up to 50 attachment rows with `path`, `problem`, `backup`, and `size_bytes`, `omitted_attachments`, and `can_apply`). `POST /api/storage/recovery/preview/backup` (`X-Helios-Maintenance: recovery-preview-backup`, `preview_id`, `backup_path`) returns HTTP `204` when the folder matches an active preview without scheduling maintenance. Retired previews after apply or a clean deep check are unavailable.

### Create a recovery copy

`POST /api/storage/recovery/apply` (`X-Helios-Maintenance: recovery-apply`, JSON `preview_id`, `backup_path`, `output_dir`) queues verified copy creation (HTTP `202`; HTTP `400` on invalid directory, HTTP `409` if unavailable, busy, stale, mismatched, or output already exists) and publishes `helios-recovered-<preview UUID without hyphens>` before restarting on the active store. `GET /api/storage/recovery/apply` returns the same status envelope with `preview_id`, `output`, `restored`, `unresolved`, and `diagnostics`. See [offline attachment recovery](architecture.md#offline-attachment-recovery) for storage copy scope.

Native folder selection uses `WS /api/storage/recovery/picker/{token}` (closing with `1008` if access fails, the managed launcher is unavailable, or a job is pending). Send `start`, `resume`, or `cancel` to receive selected `path` without altering Workspace.
