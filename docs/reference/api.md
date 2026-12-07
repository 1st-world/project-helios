Language: ***English*** | [한국어](api.ko-kr.md)

[README](../../README.md) · [Usage](usage.md) · [Architecture and storage](architecture.md) · ***API***

# API reference

Selected backend contracts for Helios `0.6.0-alpha`. Start the local server using the README. Request bodies and current route schemas are available at `/docs`; this document adds lifecycle and authority rules. The default server has no authentication or per-user separation.

## API support

| Item | Current implementation |
| --- | --- |
| Generation API | `<resource-or-project-base>/openai/v1/responses` for replies, regenerations, and memory summaries. |
| Authentication | Resource API key. Microsoft Entra ID authentication is not implemented yet. |
| Client | The OpenAI Python SDK configured with a Foundry endpoint. Requests use the deployment name as `model`. |
| Models and inputs | A deployment must support this API and the input formats and instructions sent to it. |
| Other APIs | Chat Completions, Anthropic Messages, and automatic API switching are not provided. |

Microsoft Foundry includes models from providers other than OpenAI. Helios does not infer a model's provider, capacity, or supported features from its name. Compatibility depends on the request contract above. Actual compatibility has not been verified across every Foundry model and input combination.

Microsoft's [v1 API and model support guide](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle#model-support) distinguishes Responses support from other v1 APIs. Check the [Microsoft Responses guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses) for your resource and deployment's API support and input requirements. Model-specific provider limits are not applied as universal app limits.

## Endpoint handling

A profile Endpoint is a resource root or Foundry project API base. Use an `https://` URL with no embedded credentials, query, or fragment, and a non-empty API key made of printable ASCII. Saved profiles that fail local validation remain editable and appear as unconfigured. Validation errors on profile writes omit submitted values.

Provider requests use direct HTTPS connections to checked addresses, bypassing environment proxy settings. A request is rejected if any resolved address is loopback, link-local, unspecified, or multicast. TLS verifies the configured hostname. The client treats redirect responses as errors.

[AIService](../../services/ai_service.py) trims surrounding whitespace and trailing `/` characters, retains an existing `/openai/v1` suffix, and otherwise appends `/openai/v1/`. The OpenAI SDK calls `responses` beneath that base and preserves the `/api/projects/<project-name>` prefix for project endpoints.

For a project endpoint:

```text
Endpoint: https://your-resource.services.ai.azure.com/api/projects/your-project
SDK base: https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/
POST:     https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/responses
```

Microsoft's [Foundry REST reference](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/aiproject) documents the project endpoint and its `{endpoint}/openai/v1/responses` route. Project endpoints should not be classified as management-only URLs. Enter an API base rather than an individual `/responses` URL or a query-bearing operation URL; authentication, model, and input support still depend on the deployment.

## Storage diagnostics API

### Measure local storage usage

`GET /api/storage/usage` measures the [managed storage files](architecture.md#storage-usage) on the computer running Helios. It accepts `localhost` and `127.0.0.1`; other hosts receive HTTP `403`. A second measurement requested while one is running receives HTTP `409` with `detail.code: "storage_usage_in_progress"`.

The response includes the UTC `measured_at` timestamp, `total_bytes`, `complete`, and `categories`. Each category has an `id`, measured `bytes`, counted `files`, and a `skipped` count. A skipped entry can be a file or an entire location that could not be measured. When `complete` is false, totals cover only the files counted. The endpoint returns aggregates without file paths, and does not save a report.

### Review cached files

`GET /api/storage/cache` returns `items` for `tokenizer`, `basic`, `deep`, `recovery-preview`, `recovery-copy`, `tokenizer-staging`, and `maintenance-staging`. It requires a loopback peer and a `localhost` or `127.0.0.1` host. Each item has an `id`, a `state`, and `size_bytes` when its file size can be verified. States are `available`, `damaged`, `empty`, `busy`, `unavailable`, and `protected`. Published recovery files are protected while stored and support the recovery workflow across restarts.

An available tokenizer entry includes its `revision` for [vocabulary removal](#remove-the-tokenizer-vocabulary). An available check entry includes `finished_at` and a `result_id`. A readable, damaged basic or deep report includes a `revision` for [check result removal](#remove-a-saved-check-result). Files that cannot be reviewed safely return `unavailable`.

Available staging items include a `revision` and a `files` count. Send `DELETE /api/storage/cache/staging/{scope}?revision=<revision>` with `scope` set to `tokenizer` or `maintenance` and `X-Helios-Maintenance: remove-cache-staging` from the same local host. HTTP `204` indicates that the reviewed group was removed or was already absent. HTTP `409` indicates a busy writer, changed files, or unavailable staging. HTTP `500` indicates a removal failure. Refresh to review any files left after a partial failure. Only recognized Helios stages participate, and the writer's directory lock must be available.

### Review and remove migration backups

`GET /api/storage/backups` lists Helios-named settings and profile migration backups next to their live registries. Each item contains `registry` (`settings` or `profiles`), `name`, `size_bytes`, UTC `modified_at`, `protected`, and an opaque `revision`. `incomplete` lists registries whose backups could not all be inspected. The list uses file metadata.

Send `POST /api/storage/backups/remove` with `X-Helios-Maintenance: remove-migration-backups` and `{"items":[{"registry":"settings","name":"<reviewed name>","revision":"<reviewed revision>"}]}`. A request accepts up to 100 distinct backups. Both endpoints require loopback and `localhost` or `127.0.0.1` as the host. Access failures return HTTP `403`, and pending managed maintenance returns HTTP `409` for removal.

Each selected item returns an `outcome` of `removed`, `missing`, `changed`, `protected`, `unavailable`, or `failed`. Helios rechecks file revisions and registry references under the registry save lock. Backups needed by a live registry or its pending migration are protected. The operation covers only the recognized files beside the live registries.

### Review and remove older conversations

`GET /api/storage/conversations?updated_before=<timestamp>` lists saved conversations last updated strictly before the supplied timezone-aware timestamp, oldest first. Optional `offset` starts at `0` and `limit` defaults to `50` with a maximum of `100`. The response repeats the cutoff in UTC and returns `total`, `next_offset`, and `items`. Each item has an `id`, `title`, `updated_at`, and a `state` of `available`, `protected`, or `unavailable`. Available items also have `size_bytes` and a `revision`. Protected items give a `reason` when a request, Workspace operation, memory update, unfinished work run, or unverified work status prevents removal.

Send `POST /api/storage/conversations/remove` with `X-Helios-Maintenance: remove-conversations` and a body such as `{"updated_before":"2026-01-01T00:00:00Z","items":[{"id":"<conversation ID>","revision":"<reviewed revision>"}]}`. Both routes require a loopback peer and a `localhost` or `127.0.0.1` host. A batch accepts up to 100 distinct conversations, and pending managed maintenance returns HTTP `409`.

Each selection returns an `outcome` of `removed`, `missing`, `changed`, `protected`, `unavailable`, or `failed`. Helios verifies the cutoff, live activity, and transcript revision at removal. The reported size counts the transcript file. Removal uses the standard conversation deletion flow, releases attachment references, and retains recorded usage and work history.

### Review and remove attachment copies

`GET /api/storage/attachments` reviews files present in the managed attachment store and registered in its manifest. The response contains `items`, `total`, and `next_offset`. Use `offset` (default `0`) and `limit` (default `50`, maximum `100`) to page through copies in order of creation, oldest first. Items report their `attachment_id`, display filename, `created_at`, and `state`. The logical file size appears as `size_bytes` when it can be verified. Available items include a `revision`; protected or unavailable items give a `reason`. The review includes files still waiting for physical removal with `pending_removal: true`.

Send `POST /api/storage/attachments/remove` with `X-Helios-Maintenance: remove-attachment-copies` and `{"items":[{"attachment_id":"<upload UUID>","revision":"<reviewed revision>"}]}`. Both routes require a loopback peer and a `localhost` or `127.0.0.1` host. Select up to 100 distinct copies. Removal rechecks storage, file identity, and live owners. A confirmed selection can remove an unreferenced copy during its upload grace period. For each selection, the response reports `removed`, `missing`, `changed`, `protected`, `unavailable`, `failed`, or `pending_removal`. The last outcome means the manifest recorded removal and the existing scheduler will retry freeing the bytes.

An unavailable or unsupported manifest returns `attachment_storage_unavailable`. Pending managed maintenance rejects removal with HTTP `409`.

### Run a basic check

Send `POST /api/storage/diagnostics` with an empty body to check the configured settings, profiles, transcripts, and individual SQLite databases. It reads the inspected stores without changing them and saves the resulting report separately. Databases with journal sidecars or WAL mode are deferred. A second basic check requested while one is running receives HTTP `409` with `detail.code: "storage_check_in_progress"`.

The response includes the report, `id`, `finished_at`, and `saved`. If saving fails, `saved` is false and the response still contains the new report.

### Schedule a deep check

Send `POST /api/storage/maintenance` to `localhost` or `127.0.0.1` with the `X-Helios-Maintenance: deep-check` header. The managed server returns HTTP `202` with an `id` and `status: "pending"` before shutting down. The endpoint returns HTTP `403` if the host or header requirement fails, and HTTP `409` if the launcher is unavailable or a job is already pending. The check endpoints use the server's configured storage paths.

### Read saved results

`GET /api/storage/maintenance` returns `available` for managed deep-check support, `basic` for the latest saved basic check, and `job` for a pending deep check or the latest saved deep result. A saved outcome includes `id`, `status`, and `finished_at`, plus a `report` when completed or a `message` when failed. Loopback requests also return `recovery_preview` and `recovery_copy` with the corresponding recovery outcomes. Fields for missing or invalid outcomes are `null`.

Both report types include `scope` (`basic` or `deep`), `complete`, and a `summary` with `problems`, `review`, and `deferred` counts. Each finding has `path`, `status`, `code`, and `message`. Paths are relative, and `omitted_findings` counts attention items beyond the first 50 returned. New reports include `has_attachment_recovery_candidates`, which considers all findings, including omitted rows. Older reports may omit this field. `complete` is false if any check was deferred. See [standalone diagnostics](architecture.md#standalone-diagnostics) for the offline check scope.

### Remove a saved check result

Send `DELETE /api/storage/diagnostics/results/{scope}?result_id=<UUID>` with `scope` set to `basic` or `deep` and the `id` from the saved result. The request must come from loopback, use `localhost` or `127.0.0.1` as its host, and include `X-Helios-Maintenance: remove-check-result`. The endpoint returns HTTP `403` for requests that fail these checks.

For an entry marked `damaged` in cache review, send `revision=<revision>` as the sole query parameter. Helios checks that the same readable file is still damaged.

HTTP `204` means the specified result was removed or its file was already absent. HTTP `409` means the saved result has changed or cannot be validated (`storage_check_result_changed`), or that a check, removal, or managed maintenance job is in progress (`storage_maintenance_in_progress`). A file that cannot be removed safely returns HTTP `500`. The endpoint only removes the selected diagnostic report file. No restart is required.

### Preview attachment recovery

Send `POST /api/storage/recovery/preview` to `localhost` or `127.0.0.1` with the `X-Helios-Maintenance: recovery-preview` header and a JSON body containing `backup_path`. Use the absolute path of an existing backup folder on the server, separate from the active storage folder. The managed launcher returns an `id` with `status: "pending"` and HTTP `202`. It verifies the backup after a clean shutdown and restarts on the same port. A deep check and a recovery preview share one offline job slot. The response is HTTP `400` for an invalid folder, `403` for a failed host or header requirement, and `409` if the launcher is unavailable or an offline job is already pending.

`GET /api/storage/recovery/preview` returns `available` and `job`. A pending job contains its `id` and `status`. A finished job also includes `finished_at` and either a `report` or a failure `code` and `message`. Completed previews include `can_apply`, which requires at least one verified repair and confirmation data. Previews saved before apply support can still be read. The report includes `verified` and `unresolved` totals, up to 50 attachment rows, and `omitted_attachments`. Rows show the relative blob `path`, the source `problem`, the `backup` status, and `size_bytes` from the manifest. `job` is `null` when there is no valid preview.

To check whether the selected folder belongs to a saved preview, send `POST /api/storage/recovery/preview/backup` on loopback with `X-Helios-Maintenance: recovery-preview-backup` and the saved `preview_id` and selected `backup_path`. A match returns HTTP `204`. This check requires the managed launcher and leaves maintenance unscheduled.

The saved preview is working state. After a successful copy is recorded, or a newer, complete deep check rules out attachment damage, the retired preview is no longer available for lookup or apply.

### Create a recovery copy

After reviewing the preview, send `POST /api/storage/recovery/apply` on loopback with the `X-Helios-Maintenance: recovery-apply` header. The JSON body requires the latest completed `preview_id`, the same `backup_path`, and an absolute `output_dir` pointing to an existing directory outside the source and backup trees. An accepted request returns HTTP `202` with a new job ID. A rejected request returns HTTP `400` for an invalid directory, `403` for a failed host or header requirement, or `409` for unavailable managed launch, a busy job slot, a missing or incompatible preview, a different backup selection, no verified repairs, or an existing recovery folder for that preview and output location.

After shutdown, the launcher rechecks the reviewed attachment inputs and the selected output directory. If the plan has changed, run a new preview. A successful apply publishes a verified `helios-recovered-<preview UUID without hyphens>` folder and restarts the app with its current storage. `GET /api/storage/recovery/apply` on loopback uses the same status envelope as preview. The completed report contains `preview_id`, the published `output` path, `restored` and `unresolved` attachment counts, and `diagnostics` in the deep check format. See [offline attachment recovery](architecture.md#offline-attachment-recovery) for the storage copy details.

The Storage panel uses `/api/storage/recovery/picker/{token}` for native folder selection. Connect over a same-origin WebSocket on loopback with a tab-generated UUID. Send `{"action":"start"}` to open the picker or `{"action":"cancel"}` to stop it. The selected `path` comes from the host picker and leaves the Workspace selection unchanged.

## Conversation model selection API

Conversation JSON stores the next response's `profile_id` and an independent `profile_revision`. Credentials and connection settings remain in the shared profile registry. A new conversation captures the active profile at creation; later active-profile changes do not retarget it. Saving a model choice leaves the transcript `version`, memory, Workspace, messages and conversation recency unchanged.

Conversation list/detail responses and `GET /api/conversations/{id}/profile` return `profile_id`, `profile_revision` and `profile_available`. Send `{"profile_id":"<profile ID>","expected_profile_revision":0}` to `PATCH /api/conversations/{id}/profile`. A changed selection advances its revision; an identical selection retains it. Stale revisions return `409 conversation_profile_changed`, and missing profiles return `404`. Failed persistence preserves the previous choice.

For an existing conversation, omitting `profile_id` from `POST /api/chat` uses its saved choice. An explicit profile is saved for that request and future responses without changing other conversations or the global active profile. Optional `expected_profile_revision` rejects stale sends before they use an unseen model or overwrite another tab's newer choice. A new conversation saves its explicit initial profile, and retries of an adopted draft keep that choice after preparation failure. Sends rejected because the conversation is busy or paused do not change the selection.

Older conversations without selection fields initialize once, during list/detail/selection reads or requests, from the last identifiable response profile. Tool responses consult their saved run metadata. If no response identifies a profile, the current active profile becomes the stored initial choice. A recorded deleted profile retains its ID with `profile_available: false`. Missing or unavailable selections reject sends with `409 conversation_profile_unavailable` instead of automatically substituting another model.

The API can update the next-response choice during active or paused work. Already started requests and one-use recovery keep their prepared profile without overwriting a newer choice. Resume keeps the current execution segment's model by default; only an explicit model-switch request uses another profile. Composer saves the conversation's choice, while the Connections default initializes new chats. The Composer can save a model choice while paused without starting work. Resume confirmation identifies the current and target models, the target host, shared context and cumulative costs. Selection is reread before and after confirmation; changed profile settings require fresh consent. Cancel keeps both the new selection and the original paused checkpoint. Connections can still change the new-chat default.

## Context usage estimate API

### Preview draft or resumed input

`POST /api/context/estimate` requires `profile_id`, `workspace_revision`, and `workspace_session_id`. Include `conversation_id` for a saved conversation. For a draft, `prompt` and `attachment_sources` are optional. The response returns `estimated_input_tokens`, `declared_model_input_limit`, and `scope` (`draft` or `resume`). Previewing can use applicable saved memory and requires no Provider call.

A paused conversation uses the saved checkpoint and the requested profile. Send `paused_run_id` to require a particular checkpoint. The preview checks the same Workspace evidence and explicit inputs as Resume. HTTP `409` indicates a conflict, such as a stale checkpoint ID or evidence that cannot be confirmed. A preview leaves the checkpoint intact.

A same-model preview includes saved model outputs and completed tool results from the current execution segment. `pending_tool_results: true` means pending tools can add input before the next model call. A model switch estimates the first handoff call and returns `pending_tool_results: false`.

### Calculate the display limit

`declared_model_input_limit` supplies the denominator for **Context usage**. The server takes the smaller of these limits when both are available.

- `model_max_input_tokens` supplies the declared input limit.
- `model_context_window` supplies `max(0, context window − output headroom)` when headroom is known.

Output headroom is the smallest available value among `context_output_reserve`, `output_token_limit`, and `declared_model_max_output_tokens`. For same-model resumption, the saved effective output cap supplies the value to compare with `declared_model_max_output_tokens`.

The server returns the one available limit or `null` when neither is available. A context window alone yields `null`. A limit of zero means there is no room for input. Settings and preflight use the same declared ceiling. Admission follows the selected input budget, including any preserved legacy limit. Memory planning uses its own headroom policy.

### Read live input estimates

Set `report_input_context: true` on `POST /api/chat` or `POST /api/work-runs/{run_id}/resume` for live estimates of reply calls. A `call_context` event carries `call_id`, `estimated_input_tokens` (`null` if estimation failed), and `declared_model_input_limit` for the submitted input. Match reported `usage.input_tokens` from `usage` or `work_usage` with the same `call_id`. Each Work tools follow-up has its own call ID and estimate. This option controls reporting only.

## Token estimation vocabulary API

`GET /api/settings/tokenizer` returns `state` (`ready`, `missing`, `invalid`, or `installing`) and `can_install`. It checks the local file without accessing the network. Install with `POST /api/settings/tokenizer` from loopback using `localhost` or `127.0.0.1` and `X-Helios-Tokenizer: install`. The request has no body. Helios downloads the configured public file, verifies it before replacing the local copy, and uses it for new requests.

HTTP `200` returns `state: "ready"`. If a download is already in progress in the app, HTTP `202` returns `state: "installing"`. Read the status again to see the outcome. HTTP `403` indicates an invalid host, peer, or header. HTTP `409` means another cache operation holds the write lock or removal is in progress. HTTP `502` indicates a failed or unverifiable download. HTTP `500` indicates a local save or load failure.

While the state is `installing`, the response includes `download` with `phase` (`downloading` or `verifying`), `received_bytes`, and `total_bytes`. The total comes from the upstream `Content-Length` and is `null` when unavailable.

After a failed installation, local status requests include `installation_error` while the vocabulary is still unavailable. The server clears the message on the next install attempt, successful removal, or restart.

Input policy and memory policy report the fallback as `estimation_method: "script_aware_heuristic_with_approximate_framing"` when they estimate without the local vocabulary. The fallback uses `o200k_base` as its reference for text counts. Its `estimate_is_exact` and `estimate_is_model_specific` flags are both `false`.

### Remove the tokenizer vocabulary

Send `GET /api/storage/cache/tokenizer` from loopback using `localhost` or `127.0.0.1`. The response has a `state` of `available`, `empty`, `busy`, or `unavailable`. An available entry includes `size_bytes` and an opaque `revision`. The check uses file metadata and can list a damaged copy for removal. Custom paths outside the managed tokenizer slot and unsafe filesystem entries are unavailable.

Send `DELETE /api/storage/cache/tokenizer?revision=<revision>` with `X-Helios-Maintenance: remove-tokenizer` from the same local host. HTTP `204` indicates that the reviewed file was removed or was already absent. HTTP `409` returns `tokenizer_cache_changed`, `tokenizer_cache_busy`, or `tokenizer_cache_unavailable` when the revision changed, a vocabulary operation is active, or the file cannot be handled safely. HTTP `403` indicates an invalid host, peer, or header. HTTP `500` indicates that deleting the file failed. Subsequent requests use the fallback until the vocabulary is downloaded again. Requests that have already used an encoder keep it through completion.

## Memory policy API

Set `stream_preparation: true` on `POST /api/chat` to receive preparation events on the reply stream. A foreground summary submission emits `memory_preparation` with `phase: "summary_started"`. With earlier messages, `start.memory_source` identifies the selected input as `original_history`, `saved_summary`, or `new_summary`. A later fallback to original history emits `memory_preparation` with `phase: "ready"` and the updated `source`. Preparation errors after the stream opens use an `error` event with `preparation_status` and the usual `detail`. Requests that omit the option receive preparation failures as HTTP errors.

The same-origin WebSocket at `/api/conversations/{conversation_id}/memory/updates` sends the current `phase` on connection and on changes. `updating` begins with the first background summary call. `updated` means the summary was saved, and `not_updated` means a started attempt ended without saving. Terminal phases expire to `idle` after 4.5 seconds.

`GET /api/context-policy` describes the saved effective policy for the optional `profile_id`. `POST /api/context-policy/preview` accepts the same context and memory fields as profile updates. Omitted fields retain their values from the supplied `profile_id` or use new-profile defaults when no ID is supplied. Both responses use saved app settings and include input/output limit sources and memory generation readiness. Previewing leaves settings unchanged.

`GET /api/settings` returns the configured app preferences and defaults. `PUT /api/settings` accepts strict booleans `memory_generation_enabled`, `memory_use_saved_summaries`, and `memory_background_enabled`; `null` restores the corresponding default. These preferences do not enable a profile's Conversation memory permission. Original-history mode retains saved summaries and the other preferences without automatically generating unused summaries.

`summary_policy.state` reports generation-planning readiness. Effective `use_saved_summaries`, `generation_enabled` and `background_enabled` are separate booleans: saved-memory use does not require new-generation capacity information. Background-only changes revoke background jobs without revoking foreground generation; generation-only changes stop new summary work without revoking already prepared saved-memory input. Saved-use changes revoke unsubmitted memory input and subsequent tool-run actions. Other app and pinned-profile policy changes retain existing guards. Saving must succeed before publishing new policy.

For compatibility, updating `summary_trigger_tokens` to `0` without the new controls disables generation and saved-summary use. Changing the trigger from `0` to an automatic or positive threshold without the new controls restores their previous enabled behavior. With explicit controls, saved-summary use can be enabled while a trigger of `0` pauses generation. Explicitly enabling generation switches a saved trigger of `0` to Automatic when the update omits the trigger. Migrating `0` sets generation and saved-summary use to Off without issuing new calls.

Prepared work retains its input across generation/background changes; memory-using resumes and model handoffs require saved-memory permission from the current app policy and involved profiles. One-time context recovery explicitly grants only that retry and cannot schedule automatic background compaction.

## Recorded usage API

`GET /api/usage` and `GET /api/usage/calls` read the local call ledger. Both accept optional `conversation_id`, `kind`, `start_date`, and `end_date` filters. Date filters include both endpoints and use the call start time in the requested IANA `timezone` (default `UTC`). Calls with unknown start times are excluded when either date is supplied.

### Read usage totals

`GET /api/usage` returns `totals`, local-date buckets in `by_date`, and an opaque `revision` for the selected conversation or whole ledger. Unknown usage, missing costs, and incomplete historical coverage have separate fields. Cost estimates use recorded prices and reported usage.

### Read call history

`GET /api/usage/calls` returns newest-first `calls` and the filtered `total` from one read snapshot. `limit` defaults to `100` and accepts values from `1` to `200`. `offset` defaults to `0`. An offset past the end returns an empty list with the filtered total.

New memory summary attempts record the submitted input estimate as `input_context.estimated_input_tokens`. The same call record holds the Provider count in `usage.input_tokens` when it is reported. Foreground, background and one-time recovery summaries use this format, with a distinct ID for each chunk and retry. If local counting fails, the summary call proceeds and the estimate is recorded as `null`.

The call record's `input_context.declared_model_input_limit` uses the [same model declaration formula as Context usage](#calculate-the-display-limit). `memory_output_headroom` applies only to summary planning. A context window and summary planning headroom can therefore support a summary call with a `null` declared input limit in its call record.

### Subscribe to usage changes

The same-origin WebSocket at `/api/usage/changes` accepts the `revision` from `GET /api/usage` and the same `conversation_id` if used. The server sends the current revision on connection if the supplied value is stale. It sends `{"revision":"…"}` over the same connection when usage changes. Fetch the totals again on receipt.

### Read summary-call totals

`GET /api/usage/summaries` reads the separate summary-call store, optionally filtered by `conversation_id`. For totals that include summary calls with other call types, use `GET /api/usage` alone to avoid double-counting.

## Workspace API

### Scope and folder selection

Create a folder-free draft with `POST /api/workspace`. For a saved conversation, fetch its current state with `GET /api/workspace?conversation_id=<id>`. Set `include_entries=false` to skip the folder listing. Use the response's `session_id` and `revision` as `workspace_session_id` and `workspace_revision` on folder changes, previews, chat, and [Workspace attachment inspections](#select-and-inspect-files). Include `conversation_id` for saved conversations. The first chat request with the draft's identity saves its Workspace binding to the conversation. Legacy requests without identifiers use a separate temporary Workspace.

To check a folder before applying it, send `{"path":"<absolute folder path>"}` to `POST /api/workspace/path-check`. It returns HTTP `204` for a valid folder or HTTP `400` with a folder error.

The native picker uses a same-origin `WS /api/workspace/picker/{token}` connection with a client-generated UUID. Send `{"action":"start"}` to open the picker on the host. Include `conversation_id` or `workspace_session_id` to start in the current Workspace folder. To reconnect, send `{"action":"resume"}` with the same token in the URL. Send `{"action":"cancel"}` to stop the picker. A successful selection returns `status: "selected"` and the chosen `path`.

Send the scope fields and the absolute `path` to `PUT /api/workspace/root` to apply a folder. Send `"path": null` to disconnect it. You can also pass `read_options` to update the Workspace exclusions. Wait for active Workspace work to finish before changing the selection.

### Preview context and files

Pass the current Workspace scope fields to these local preview APIs. They run without model calls or MCP processes.

| Request | Result |
| --- | --- |
| `POST /api/workspace/context` | Returns `context`, `revision`, and `session_id` for the bounded overview of the Workspace's direct children. |
| `POST /api/workspace/structure` | Returns `context`, `root`, `revision`, and `session_id` for the requested structure. Use `path`, `max_depth`, `max_entries`, and `include_absolute_path` to select its scope and detail. |
| `POST /api/read-file` | Returns `path` and UTF-8 `content` for a relative `path` using `/` separators. It applies the Workspace exclusions, protected-path rules, and current `attachment_max_text_bytes` limit. |

A file preview returns HTTP `400` for an excluded or protected path, invalid UTF-8, or a file over the limit. It returns HTTP `403` on filesystem permission denial and HTTP `404` if the file is missing.

Chat includes the bounded overview automatically when a Workspace is connected. In `POST /api/chat`, `workspace_structure` adds an explicitly selected structure using the same options as the structure preview. Sending `workspace_structure: null` still includes the automatic overview.

## Project exploration API

Select a folder through the [Workspace API](#workspace-api) and send `work_tools: ["explore_project"]` to `POST /api/chat` to enable read-only exploration.

### Conversation tool selection

Workspace responses and conversation detail include `work_tools` with an `enabled` array and an independent `revision`. New drafts and older conversations with no saved choice start with an empty array. Save the choice using `PUT /api/work-tools/selection` with `workspace_revision`, `workspace_session_id`, `enabled` and `expected_revision`. Include `conversation_id` for a saved conversation. The only supported tool ID is `explore_project`, which requires an available Workspace. The response is the updated `work_tools` object. Saving it leaves the transcript version and conversation recency intact. A draft choice is saved with its first conversation. Changing the folder or its **Automatic reading** options clears the saved choice.

Workspace responses and conversation detail include a separate `effective_work_tools` array. Each entry contains the tool `id`, its granted `scope`, and `required_by` with any selecting parent tool IDs. Set `include_effective: true` in the selection update to receive this array as `effective` alongside `enabled` and `revision`.

For browser sends, pass the explicit `work_tools` array and the current `expected_work_tools_revision` to `POST /api/chat`. A stale selection on save or send returns `409 work_tools_changed` with the current explicit choice and effective tools in `detail.work_tools` and `detail.effective_work_tools`. Without the expected revision, `work_tools` applies only to that request. The legacy `explore_project` boolean still works. If both forms are supplied, they must agree. A request with neither choice uses ordinary chat.

Tool selections are unordered and reject duplicate IDs. A selection the registry cannot resolve returns `422 invalid_work_tools` when saving, estimating a draft, or sending. An unavailable saved selection remains visible with an empty `effective_work_tools` array so it can be replaced.

The server validates the Workspace and resolves the selection before starting a run. The `start` event for an accepted tool run includes its `work_tool_scope`, which carries the contract version, requested IDs, and effective tools. Resume and model handoff use the saved run authority.

The following example uses that one-request API. Use the folder-selection response's actual `revision` and `session_id`.

```json
{"prompt":"Explain how this project loads settings.","work_tools":["explore_project"],"workspace_revision":1,"workspace_session_id":"<current session>","exploration_limits":null}
```

### Tool protocol and input policy

Explore turns register `helios_project_list_files`, `helios_project_search_filename`, `helios_project_search_text`, and `helios_project_read_file`. Multiple function calls execute serially in their original order. Within the same execution segment, subsequent calls replay model messages, function calls, encrypted reasoning state, and original results linked by `call_id`. Public reasoning summaries stay in the activity view, and intermediate response text stays separate from the final answer.

`helios_project_search_filename` returns matching file paths in the optional `path` scope, including its subdirectories. `helios_project_search_text` collects matches from file contents, and `helios_project_read_file` seeks locally to the requested start line. Reading a directory with `helios_project_read_file` returns `file_required`. Successful results include returned items, processed bytes, and omission counts. When a work or result limit interrupts the operation, `complete` is `false` and `next_cursor` can continue in the same tool session. A partial result can contain zero items.

For filename search, `match` defaults to `exact`, which compares names with case sensitivity. In `contains` mode, `filename` is a literal fragment and comparison uses Unicode normalization and case folding. Supply up to seven additional terms in `alternatives`. A path appears once if its basename matches any of the terms in the chosen mode. Reuse the same conditions to continue with a cursor.

Tool arguments are limited to 16 KiB of serialized UTF-8 JSON. If the arguments exceed the limit, the tool result reports `mcp_argument_limit` under the original `call_id`. The model can submit a smaller call within the remaining run limits.

New turns and memory summaries use the saved final answer and historical tool observations. The observations identify the original Workspace by folder name and include the completion time, source paths, ranges, coverage, and recorded errors. New Workspace tool reads require Explore project to be enabled for the current turn.

Input estimates and explicit Block mode include function definitions, exploration instructions, and accumulated results. Open runs are not summarized, and input rejection or Provider failure does not trigger automatic shrinking or retries. Exploration requests use `store: false` and request `reasoning.encrypted_content`. A returned reasoning item without reusable encrypted state stops with a compatibility error. Actual Foundry Deployment support requires separate verification; not every combination has been tested. The [OpenAI function calling documentation](https://developers.openai.com/api/docs/guides/function-calling) describes the function contract and does not establish Foundry support.

All three `exploration_limits` fields default to `null`. `max_model_calls` limits exploration response calls; `elapsed_time_target_seconds` and `cost_goal_usd` set active-time and known estimated-cost goals checked between actions. Time and cost goals are not hard deadlines for in-flight API calls or billing caps. A cost-goal run with incomplete cost information stops before another call. Initial and background conversation-memory summaries retain their existing consent, policies, and separate accounting and are outside these exploration response-call goals. Tool resources and model capacity are separate.

### Progress and accounting

SSE `start` and final `done` events include `run_id`; `work_progress` identifies phases and tool calls. `work_usage` reports individual calls and `run_usage` reports a separate aggregate. Final `done` events and tool-assisted answers in `GET /api/conversations/{id}` include display-only `response_metadata` derived from existing run and usage stores. These response-wide totals are neither persisted as single-call Message fields nor written back into the usage ledger. Errors also provide run references and known totals; unavailable storage remains unknown. Connections, prices, policies, and read scope are pinned at startup. Conversation edits/deletion, Workspace changes, and revocation of memory already used by the run stop further execution and adoption. Revocation before the first submission can rebuild original history; a run that already used the summary does not continue by substituting original history.

Long searches and reads can emit `work_progress` events with `phase: "tool_progress"` for an active `run_id`, `segment_id`, `response_id`, and `call_id`. The `progress` object contains `processed`, a positive count that increases within the call, and `unit` (`files` for filename searches or `bytes` for text searches and file reads). Each continuation is a separate call. Live counts omit the total and appear only in the stream. The model receives the original tool result.

The additive `failure` field in run history and activity APIs stores and returns only allowed error codes, categories, phases, response states, HTTP status, request ID, and retry-after. Raw error messages, response bodies, and credentials are excluded. Optional diagnostic storage failure does not alter terminal handling or lease release. Older runs without this field use their retained state and reason for display.

When a local tool session failure ends a run, the SSE error `code` is saved as the run's `reason`. `mcp_startup_failed` covers startup failures such as a disconnect before tool discovery completes or a failure to obtain a Windows Job Object. `mcp_startup_timeout` and `mcp_tool_timeout` distinguish startup and call timeouts. `mcp_tool_contract_changed` identifies a tool contract mismatch, and `mcp_server_exited` identifies an unexpected disconnect after the session is ready. Other local tool session failures use `project_tool_unavailable`.

For ledger-wide totals and call history, see the [recorded usage API](#recorded-usage-api).

### Cancellation and saved state

Request cancellation or disconnect stops work, holding the Workspace lease until MCP cleanup finishes. Regeneration creates a new run; only a successful final answer and attachment references replace the old branch. Failure and cancellation preserve it. If even terminal-state storage fails, ownership is released and the saved state is reported as unavailable; restart recovers unfinished runs as interrupted. Exploration context failures do not issue one-time summary receipts that resume incomplete runs. Review input and start a new exploration. A failed final conversation JSON write can leave a completed run without an adopted reply; it is not automatically adopted or replayed.

### Pause and resume

`POST /api/work-runs/{run_id}/pause` accepts `{ "conversation_id": "..." }` to request a safe step boundary. After cleanup, the stream ends with `paused`; final answers end with `done`. `/resume` additionally requires `expected_conversation_version` and streams the same run through SSE. `/stop` persists explicit cancellation for active or paused runs without replacing completed results. A conversation request slot and atomic checkpoint claim prevent duplicate continuations. `/api/chat` and message edits in a paused conversation return `409 work_run_paused` while preserving the checkpoint. Conversation and work-history responses include `paused_run` independently of history pagination.

Private resume input is retained in a separate `work_runs.sqlite3` table without copying connection credentials. Resume verifies the folder identity and ignore rules separately from the bounded metadata manifest. Explicit Workspace files and upload originals are verified with SHA-256. Checkpoints written before scoped evidence verification still require a matching manifest.

Pause saves the step boundary after checking authority and explicitly selected Workspace files. If either check fails while saving the checkpoint, the stream and stopped run report `authority_changed`. When the manifest changes, Resume rechecks the saved overview and completed tool observations within their original scope. If the observations still hold, the existing segment can continue. If they have changed, Resume can prepare a current overview and replay the first page of previously observed read scopes in a new `refresh` segment. The same rules apply when changing models. The continuation retains the original question, prepared attachments, limits and cumulative usage. It receives refreshed observations with their coverage markers. Earlier model output, reasoning, tool results and cursors from the replaced execution scope stay out of the refreshed input.

The preview returns `workspace_refreshed: true` when its estimate uses refreshed evidence. The resume `start` event includes the same field when claiming a refreshed segment. Only a confirmed difference triggers refresh. A read failure, unstable scan, or exhausted recheck limit can leave evidence unverified. If verification is inconclusive or a safe refresh cannot be prepared, preview and Resume return `409 resume_evidence_changed` and preserve the checkpoint without making a Provider call. If refreshed input exceeds an active blocking budget, Resume returns `413 resume_refresh_input_blocked` with `detail.assessment` and preserves the checkpoint. The first usable response commits the new segment. An uncommitted refresh or handoff restores the source checkpoint on a recoverable failure.

An access omission in the rechecked or refreshed overview or tool results prevents coverage verification. Omission counts such as `inaccessible_entry` and `inaccessible_file` do not identify the excluded paths. For checkpoints that record Workspace authority, an unavailable root or unreadable active ignore policy also preserves the pause. A successfully verified authority mismatch, including a change to active ignore rules, returns `409 resume_context_changed` from Resume and stops the paused run.

During initial or resumed Explore with a saved Workspace checkpoint, the server rechecks before each model call and before adopting a final answer. Partial pages are checked within their captured coverage, including recorded continuation pages. A confirmed change can open one automatic `refresh` segment per run. The server sends a `work_progress` event with `phase: "workspace_refreshed"`, the new segment and execution revision, and the current execution segments. The refresh carries the current overview and first pages of previously observed read scopes. The new call uses the pinned model and input policy and counts against the existing cumulative call, time, and cost limits. Original steps and usage stay in the run record. A superseded final candidate stays out of the reply and follow-up history.

An inconclusive check, an unavailable saved input, or another change after the automatic refresh reports `resume_evidence_changed`. The stream and saved work can include `evidence_issue` set to `saved_input_unavailable` or `refresh_limit`. Work process uses this value to show consistent feedback after reload. Raw error messages stay out of saved failure metadata.

A pending model handoff or Resume refresh preserves its source checkpoint if evidence fails before the new segment commits. Runs without a verifiable checkpoint at startup cannot use automatic refresh. Changes that preserve source file metadata and edits after a check may escape detection. Old cursors return `cursor_expired` in the new MCP session. On completion the latest committed refresh observations are retained without cursors alongside later tool observations for follow-up turns and memory summaries.

Resume streams progress, reasoning summaries when supported, and usage as they arrive. It sends model text for an intermediate tool step once the step is classified. The final answer is sent only after verification and adoption.

### Execution segments and model handoff

Work storage format `0.3` binds profiles and policies to execution segments, scopes Provider identifiers to each segment, and retains switched segments' prepared input in a separate private table. Existing `0.1` and `0.2` data migrate while preserving original snapshots, content and usage links. Checkpoints bind the segment to an increasing pause revision, and every execution claim advances its ownership revision so an older request cannot submit into or terminate a newer execution. Earlier checkpoints remain resumable. Conversation message run references retain format `0.1`.

A model-handoff projection distinguishes prepared input, completed public messages, original tool results and reference ranges, and unexecuted requests. It excludes all reasoning and normalizes Provider-specific references, including earlier work embedded in prepared input, without rewriting saved source records. Unsupported references and missing results reject preparation rather than silently dropping content. Projection creates no model calls, tool execution, automatic summaries or checkpoint claims.

To continue with another model, first save that profile as the conversation's selection, then pass `target_profile_id`, `expected_profile_revision`, `expected_checkpoint_revision`, and `expected_execution_revision` together to `/resume`. The selection API supplies the profile revision; paused-run metadata supplies the checkpoint and execution revisions. Existing `conversation_id` and `expected_conversation_version` are also required. The target's connection, memory permission, input and output policies apply, with tools, handoff history and attachments included in admission. If the saved input used memory that the target does not allow, preparation rejects the switch while preserving the source boundary. Warning mode reports warnings; only explicit Block rejects estimated input. Later next-response selection changes do not retarget an accepted execution.

The switch commits atomically only after the target's first usable output and authorized tool requests are saved. Unexecuted source tools do not run before the target decides what to do. Preparation failures and interruptions before usable target output preserve the source pause and its original expiry; attempted calls, costs and active time remain cumulative. Neither model is automatically called or retried. Explicit Stop and source authority revocation discard both the candidate and source checkpoint. Completed target work is never rolled back to an earlier boundary. Final metadata identifies the actual final model and execution segments. Work process keeps its chronological step list across model changes. Expanding Model call shows the actual model, call start time and usage through the same footer component as ordinary responses; Details expands token facts. Totals include failed attempts. Saved-result links include the segment so overlapping Provider identifiers still open the correct evidence.

Activity `segment_id` distinguishes saved results across execution segments. If response or tool identifiers overlap, query `/evidence?response_id=...&call_id=...&segment_id=...`; ambiguous references never select a segment implicitly. Completion, expiry and deletion release every segment's private input and extra attachment ownership while retaining original records and usage.

Connection validation compares actual request settings while excluding the display name. Renaming a profile preserves valid checkpoints, and the run and its resumed calls keep the name recorded at the start. Older connection fingerprints remain verifiable using their recorded original name while retaining credential, model, pricing and permission checks.

### Request cleanup status

`GET /api/chat/status?conversation_id=<id>` waits up to 10 seconds for the conversation's current request cleanup and returns `conversation_id` and `in_progress`. Before a new chat's start event, query with `workspace_session_id=<id>` to recover the draft's adopted conversation. It waits on the cleanup event without repeated polling, Provider calls, MCP execution, or folder listing. A request still marked `in_progress: true` retains ownership after the timeout. This endpoint does not cancel or resume work.

### Saved activity and evidence

`GET /api/conversations/{id}/work-runs` returns the newest 20 runs and `next_before`; pass `before` for older pages. `GET /api/conversations/{id}/work-runs/{run_id}?offset=0` returns run metadata, totals, 30 ordered steps, and `next_offset`, without raw model output. Both responses include verified current transcript indices in each run's `message_link.user_index` and `assistant_index`, with `null` for unmatched positions. New runs internally capture the question index, creation time, and content checksum to prevent incorrect links after edits or branch replacement. Its `/evidence?response_id=...&call_id=...` endpoint returns one original saved tool result. All queries require the existing owning conversation, do not resolve arbitrary file paths or cross-conversation runs, and make no Provider requests or MCP calls.

## Workspace proposal API

Adopted proposals expose `proposal_revision` in Work run metadata. The run list and detail can recover interrupted publication after checking the review record and the adopted reply. `GET /api/conversations/{id}/work-runs/{run_id}/proposal` returns the sealed revision, relative `path`, `workspace_name`, `review_sha256`, status, and added and removed line counts. Pass `?revision=N` to include the full `hunks` of that exact revision. Each hunk includes its 1-based `old_start_line` and `new_start_line`, `old_line_count` and `new_line_count`, and ordered rows. Rows carry `kind` (`context`, `removed`, `added`), `text` without the line ending, and `ending` (`lf`, `crlf`, `cr`, `none`). Treat row text as data.

`ready` means the original branch and captured target passed the review check. `stale` reports a target or authority conflict, `unavailable` reports a failed local check, and `historical` reports that the originating reply is no longer on the active branch. The frozen diff remains the same in each state. Drafts and unknown revisions return `404`. A damaged review record returns `409 proposal_data_unavailable`. The endpoint does not modify Workspace files or make model calls. Proposal creation by the model and Apply are future work.

## Independent attachment API

### Select and inspect files

Native UI selection uses `WS /api/attachments/picker/{token}`. Browser-supplied absolute paths are not read. Only files chosen through the app-managed native picker enter the existing validation and storage path, which returns ID references. The current conversation or Workspace draft determines the initial folder.

The backend API shares the preparation path used by the browser Attach dialog. Send original bytes as the body of `POST /api/attachments/uploads?filename=notes.txt` to receive an app-issued UUID and `reference`. The filename is a display basename; the API does not accept server paths or directories. Receiving and validation share existing attachment resource limits, with cleanup after failed or cancelled uploads.

Pass the returned reference in `attachment_sources` to `POST /api/attachments/inspect` or `POST /api/chat`.

```json
{"attachment_sources":[{"source":"upload","attachment_id":"<app-issued UUID>"}]}
```

A Workspace reference is `{"source":"workspace","path":"notes.txt"}`; inspection also returns its Workspace revision and session ID. Both sources share file count, total byte, and format processing policies. Legacy inspection `paths` and chat `attachment_files`, `workspace_file`, and `workspace_files` remain supported and require a selected Workspace.

A file-specific inspection error can include `detail.source_index`. It is the zero-based position in the inspected selection, with legacy `paths` before `attachment_sources`.

### Manage uploaded copies

`GET /api/attachments/uploads` lists retained copies and their availability. `GET /api/attachments/uploads/{id}` returns metadata for an available copy.

API clients retain draft selections with `PUT /api/attachments/drafts/{UUID}` and `{"attachment_ids":["<upload UUID>"]}`, renewing within 24 hours. An empty list releases that draft's references. Optional `released_attachment_ids` also releases removed copies whose initial registration never reached the server, while protecting other owners' references and the retained selection. New unclaimed uploads receive a 24-hour grace period before automatic cleanup. Released copies are cleaned in the background when no longer used. A draft response confirms the persisted release. Physical file deletion runs separately.

To end a draft, send `{"attachment_ids":[],"close":true}`. Include `released_attachment_ids` if needed. Closing is safe to retry. For 24 hours after closing, updates to the same draft ID return `409 attachment_draft_closed`. Use a new UUID for a new draft.

`DELETE /api/attachments/uploads/{id}` explicitly deletes only unreferenced copies. If a conversation, draft, running request, or valid retry receipt retains a copy, deletion returns `409`. Reading a deleted or missing ID returns `410`. The UI does not expose a reusable-file library.

### Use attachments in chat

Chat saves references explicitly selected for the current user message. Regeneration restores the target message's references when `attachment_sources` is omitted; an explicit `[]` clears that message's attachments on success. Changed references are saved atomically with a successful replacement reply. Legacy path fields continue using the current request selection for regeneration. One-time recovery retains the failed request's current attachments, and discards the receipt if one of those copies is deleted. Image/PDF bytes and extracted bodies are not copied into conversation JSON.

Reply preparation can restore older uploaded text attachments into their original user inputs after selecting conversation memory. It skips summarized messages, native media, and legacy Workspace references. Explicitly selected upload IDs take priority; repeated older IDs appear once, on their newest retained message. The `history_attachments` stream event reports `included`, `limited`, and `unavailable` counts for older copies. These copies do not change the new message's saved references.

`GET /api/conversations/{id}` returns `attachment_files`, keyed by the upload IDs referenced in that transcript. Each entry contains `filename`, `size_bytes`, and `available`. The first two may be null if metadata cannot be read. Availability is a local metadata check. Inspection and sending still validate the copy contents.

A new `POST /api/chat` turn may include a caller-generated UUID as `client_message_id`. The saved user message returns that ID in conversation detail so a caller can identify the committed turn after losing the stream. This ID does not deduplicate submissions.

### Office extraction

`POST /api/attachments/inspect` returns file-level warnings in `files[].warnings`. Chat uses the same text extraction for new Office attachments and copies restored from conversation history.

DOCX extraction preserves body order, heading levels, and nested lists. List markers are normalized and may differ from Word's numbering. Table cells carry row and column labels such as `R2C3`. Merged content appears once. Saved headers and footers are labeled by variant and section.

XLSX extraction preserves sheet names and cell addresses. Formula records include the expression when available and either `saved_value` or `saved_error`. A missing value is `null` and a saved empty string remains empty. Array and data-table formula anchors include their type and range. Inspection counts missing values and saved errors.

PPTX extraction groups picture alt text, chart data, and speaker notes by slide. It reads saved series from classic charts and keeps their zero-based point indices across gaps. Saved X, Y, and bubble-size values appear separately. Inspection flags missing or unsupported saved chart data.
