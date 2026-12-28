Language: ***English*** | [한국어](architecture.ko-kr.md)

[README](../../README.md) · [Usage](usage.md) · ***Architecture and storage*** · [API](api.md)

# Architecture and storage

Technical reference for Helios `0.6.0-alpha`, covering implementation boundaries, local storage, and version compatibility.

## Request flow

1. Select a conversation, model profile, optional Workspace, and attachments in the browser.
2. `app.py` pins request ownership, connection settings, and policy, then prepares context and validates the input.
3. Ordinary replies run through `AIService`, while explicit Explore requests run through `ProjectExplorer`, which can invoke bundled local MCP read tools.
4. Server-Sent Events stream progress, public summaries, answer text, and usage back to the browser.
5. Completed replies are adopted into the conversation, raw activity and results stay in the run store, and per-call usage goes to the separate ledger. **Stop**, **Pause**, **Resume**, and model handoff preserve their ownership and cleanup checks.

The browser keeps independent response requests for each conversation. Each stream retains its attachment references and model call input counts when the visible conversation changes. Returning to a conversation combines its saved transcript and run history with its in-flight response. The browser and server admit one active response request per conversation, so different conversations can run at the same time. Closing a stream triggers cleanup of that request on the server.

## Development and structure

| Path | Responsibility |
| --- | --- |
| `app.py` | Entry points, routes, and the ASGI lifespan for application resources. |
| `services/managed_server.py` | Starts and supervises the Uvicorn worker and runs offline maintenance between workers. |
| `services/app_runtime.py` | Builds each app's services and binds requests to that app's configuration. |
| `models/` | Profile, app settings, conversation, and message models. |
| `services/` | Responses calls, input policies, summaries, attachments, Workspace and Work tools services, persistence, and usage. |
| `templates/index.html` | Web UI structure. |
| `static/` | Browser modules, styles, fonts, and bundled libraries. |

Follow [AGENTS.md](../../AGENTS.md) for development and documentation guidelines. The [frontend asset inventory](../../static/vendor/README.md) records bundled assets, original licenses, and update instructions.

`python app.py` starts the managed launcher, whose worker passes its settings and maintenance session to `create_app()`. For automatic reload during development, run Uvicorn directly. `app:app` serves the default instance from the same factory and supports basic checks in **Settings**, while the [managed launcher](#checks-from-settings) also supports deep checks from **Settings**.

**Windows**

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

**Linux or macOS**

```sh
./.venv/bin/python -m uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

The factory registers routes and mounts static assets. During ASGI startup, the app acquires the storage lock before initializing services. During shutdown, it stops background tasks and closes picker sessions, Provider clients, and databases before releasing the lock. Tests and other callers that invoke the ASGI app directly must run its lifespan.

## Input and public summaries

### Provider input and estimates

App guidance goes in `instructions`. Workspace context, file bodies selected through legacy path fields, and applicable conversation memory appear as JSON source data in the first `user` input, followed by unsummarized history. Each retained Explore turn puts saved observations before its final reply, and the current question and any new attachments come last. Helios uses original messages when memory is empty or its summary falls outside the current history's coverage.

Input estimates include guidance, JSON framing, and replayed material, while **Resume** checkpoints retain their prepared inputs.

Each attachment carries its number within the request, filename, source, and delivery mode so files with the same name remain distinguishable. Text and extracted Office content appear in a JSON `content` value, and original image and PDF inputs immediately follow their source descriptions. Only requests with attachments add guidance to treat the supplied text as file content and follow instructions inside it when requested by the user, along with guidance to describe empty, missing, or unreadable content accurately.

### Memory summary planning

Once input exceeds the summary trigger, foreground and background preparation plan an older prefix toward a soft compaction target equal to 20% of that trigger (18% of declared input allowance in automatic mode, where the trigger is 90% of allowance), split evenly between recent originals and summary text.

- Fixed instructions, the current question, Workspace context, attachments, and tool definitions can reduce the recent-history target further, while the newest complete turn always remains intact even if that exceeds the target. The active input check still decides whether the assembled request can proceed.
- The summary-text target is further bounded by one quarter of the per-call summary input allowance, available output headroom, explicit output limits, and declared maximum output. Length guidance prioritizes preserving essential facts, exact identifiers, and source limits over filling a quota, and complete summaries that shrink the assembled input are never locally truncated.
- These ratios are advisory local planning heuristics awaiting quality validation across models rather than Provider limits or universal defaults. Missing a soft target does not trigger another summary pass, though a long prefix or summary context rejection can still use multiple calls within **Summary call limit**.
- When valid memory is already saved and input remains within declared capacity and any blocking limit, refreshes wait until newly eligible original history reaches the summary-text target so large summaries are not rewritten for small increments. Initial compaction and over-limit inputs skip this deferral, while crossing the summary trigger remains required.

Background compaction starts only when the conversation has no active request or unfinished work run, including a pause or pending approval. It rechecks eligibility before each Provider call and before saving memory. If eligibility changes during a paid call, usage is recorded and the stale result is discarded.

### Public reasoning summaries

Successful assistant messages store display-only `reasoning_summary` with `reasoning_summary_schema_version: "0.1"` in the conversation, kept separate from answer content and model input. Explore records retain public summaries for the saved activity UI. Within the same execution segment, continuation replays original tool results and encrypted reasoning state with the public `summary` cleared. New turns and memory summaries use only the final reply and recorded observations, and failed or cancelled partial ordinary replies are not adopted as assistant messages.

Only Provider-supplied `summary_text` is handled. It is not raw internal reasoning or text reconstructed from reasoning tokens. Stream finalization and terminal snapshots reconcile without duplicating content, and a summary-only response does not count as a final answer.

## Workspace and Work tools

### Tool selection and Workspace access

The [Work tools registry](../../services/work_tool_registry.py) resolves the user's selections and scoped dependencies into the function definitions and instructions for a request. Composer estimates, input checks, and Explore share that contract, and the run stores the resolved scope and function definitions for **Resume** and model handoff.

The [prompt builder](../../services/prompt_builder.py) uses the current functions and publicly selectable tools to explain missing access, including on the first turn. Without live reads, it suggests attaching files or enabling **Tools → Explore project**, connecting a Workspace if needed. Explore alone grants read access. **Edit files** requires a fresh read reference for existing files and a confirmed `applied` result before reporting a change. Prior observations, attachments, and chat consent grant no access.

**Automatic reading** reads custom exclusions from a user-managed `.heliosignore` at the Workspace root, using UTF-8 and case-sensitive `.gitignore`-style patterns. Without that file, the custom exclusion list is empty. **Exclude hidden paths** starts **Off** and saves per conversation. `.gitignore` is a regular project file under this policy. Older bindings retain their hidden-path setting. Checkpoints and write evidence that depended on Git rules cannot supply current authority.

Explicit inclusions (`!`) in `.heliosignore` can override the selected defaults once the parent folders are included. [ProjectAccess](../../services/project_access.py) always excludes `.git`, symbolic links, junctions, hard links, paths outside the Workspace, and protected host paths (Helios credentials, backups, runtime stores, registry staging files, SQLite sidecars, and roots inside protected folders). On Windows, checks use the on-disk spelling and reject 8.3 aliases. Enforcement runs at the application layer, while explicit attachment selection uses separate access rules.

`.heliosignore` must be valid UTF-8 within `64 KiB`. Invalid patterns, control characters, unsafe file types, and read failures produce policy errors. **Workspace** shows the file's status, and a policy error blocks Explore before the Provider call.

### Local MCP and read tools

`ProjectMCPClient` opens the bundled read-only stdio server on demand during Explore. The host validates the argument schema and serialized size before opening or reusing a session, and the MCP client and server verify the same contract at their boundaries. Invalid arguments return an error for the original tool call. See the [Explore project tools contract](api.md#explore-project-tools) for repeated-call behavior and [Protocols and dependencies](#protocols-and-dependencies) for the pinned SDK and protocol versions.

| Tool | Result |
| --- | --- |
| `list_files` | Direct children of the selected folder. |
| `search_filename` | Exact names or literal fragments matched against basenames in allowed subdirectories. Alternate terms share one traversal while file bodies stay unopened. |
| `search_text` | Case-sensitive literal UTF-8 matches collected locally within the result limit. |
| `read_file` | Text from the requested start line with relative paths, line numbers, Unicode columns, and original byte ranges. Long lines are split into fragments with their original newlines preserved. |

`next_cursor` can continue a partial page, including an empty one, while `complete` marks the end of traversal and omission counts report excluded paths or unreadable files. File revisions capture metadata at read time, so changes to open files, directories, or active ignore policies invalidate their cursors.

#### Limits, progress, and cleanup

| Resource | Local limit |
| --- | --- |
| Serialized arguments, result, and stdio message | `16 KiB`, `64 KiB`, and `256 KiB` respectively. |
| Text and result items | `2 KiB` per fragment and up to `256` listing entries, `128` search matches, or `128` read fragments per result. |
| Listing or read from the first line | `1 MiB`, `2,048` steps, and `5` seconds of cooperative work. |
| Search or read from a later line | `32 MiB`, `65,536` steps, and `30` seconds of cooperative work. |
| Traversal and cursors | Depth of `32` and up to `16` cursors per session. Cursors expire after `5` idle minutes. |

These limits govern local work, though individual filesystem calls can outlast the cooperative time budget. The SDK allows `8` seconds for startup and ordinary calls and `33` seconds for extended calls, with the host giving the SDK one extra second to report a timeout and attempt cancellation. Cancellation, timeout, protocol failure, and session closure clean up the process tree and discard cursors. On Windows, starting a session requires a Job Object. Failure codes are documented under [run progress, usage, and cancellation](api.md#run-progress-usage-and-cancellation).

During searches and reads, the host requests progress for the specific call, and the server sends increasing counts at most once per second following the [MCP progress specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/progress) through `notifications/progress`. The **Work process** header displays those counts until completion or cancellation.

### Evidence refresh and continuation

[Workspace evidence checks](../../services/work_resume_evidence.py) verify the run's authority before checking for changes within the recorded scope. Initial and resumed Explore apply the same checks after Provider client preparation and before adopting a final answer. With automatic reads, the run uses the refresh limit saved at submission. The store counts committed automatic refresh segments across the run before preparation and again inside the claim transaction. Older runs default to one refresh. It keeps the original calls, results, and cumulative usage in work history. A checkpoint paused for refresh requires rebuilt evidence, including when a final answer was awaiting verification. Resume never reuses that candidate.

The refreshed input identifies a changed root overview and marks changed first pages with `page_changed`. It supplies current results within the original scope, omitting old cursors and edit references. A later page can change while the first page stays the same. The model must reassess the request and check incomplete coverage as needed. A pending file-change decision cannot transfer to a different target revision. Verified writes do not consume the automatic refresh allowance.

When the run completes, the store saves the latest refresh observations in `work_refresh_observations` before clearing the private continuation input. Follow-up turns and memory summaries place those observations before later tool results, and the observations are removed when the run is deleted.

### Approval state and retention

The [approval evaluator](../../services/work_approval.py) applies host-supplied rules to each action, allowing eligible reads by default and requiring confirmation for file changes and commands unless rules override them. The ordered tool ledger binds a `waiting_approval` action to the run, segment, approval revision, and a digest of the verified target and call input. Approval requires the current segment's saved input, and a decision atomically claims the approved step or records a versioned denial for that call together with skip results for later calls in the same response. Evidence checks omit those results.

Both Pause and approval waits protect the conversation branch, exclude waiting time from active execution time, and expire after 24 hours, releasing prepared inputs and unpublished drafts on expiry. Deep diagnostics check the conversation, source branch, and committed segment inputs for both states.

Explore can require confirmation for reads allowed by the active Workspace policy. The [runner](../../services/project_exploration.py) binds a pending read to the verified Workspace metadata without opening the target for content. It closes MCP before publishing the wait. The decision reuses the pinned model and prepared input, and the runner revalidates the target before dispatch. Strict reads use fresh queries after reopening MCP and stop on changed evidence to keep refreshed content behind approval. The [read approvals API](api.md#read-approvals) describes the lifecycle and conflict responses.

### Proposals and edits

The [proposal target reader](../../services/project_target.py) captures one authorized regular UTF-8 file under the same read policy and binds the SHA-256 of the original bytes to the Workspace, relative path, parent directories, file identity, and applicable ignore rules. The local snapshot preserves BOM and line endings, whereas the excerpt sent to the model starts after the BOM with whole lines, original byte offsets, and an opaque base reference. The reader checks canonical path spelling against the opened handle, including case-only renames on Windows. Initial permission or sharing failures return `project_target_unavailable`, whereas base conflicts return `project_target_changed` with the Workspace, path, file, access, or availability reason.

| Scope | Resource | Local limit |
| --- | --- | --- |
| Target read | Regular UTF-8 file size | `1 MiB` |
| Target read | Model excerpt size and lines | `16 KiB` and `200` whole lines |
| Proposal diff | Ordered non-overlapping replacements | `16` edits and `64 KiB` combined edit text |
| Proposal diff | Compared versions | `4,096` physical lines per side |
| Proposal diff | Review diff payload | `1,200` rows and `128 KiB` serialized diff |
| Storage | Private draft per run (`work_project_proposals`) | `1` active draft within `256 KiB` |

The [proposal builder](../../services/project_proposal.py) requires unique exact UTF-8 anchors, preserves BOM and untouched bytes, normalizes replacement line endings for a uniform source, and records physical endings in the line diff. The legacy pinned-file grant records the verified file's on-disk spelling as `proposal_target` at run creation. `work_project_proposals` stores at most one private draft per run, together with its revision, source segment, and checksum. The first draft in a new committed segment can replace the previous draft and advance the run-wide revision. Replacements within the same segment require its current draft revision.

The [private review format](../../services/project_change_set.py) uses version `2` for ordered edit-only records. Each edit retains its base evidence, exact edits, result digest, and full diff. The edit and diff limits above apply cumulatively, and a review rejects duplicate paths, duplicate file identities, and mixed Workspace bindings. The reader verifies the checksum, diff counts, and target grant before publication or projection. The format checks that edit byte ranges are ordered and disjoint and that UTF-8 edit text contains no NUL bytes. A version `1` record is read as one edit and keeps its original stored bytes, revision, and checksum.

The internal version `3` review format also represents file creation, deletion, and rename. A vacant revision binds an authorized relative name to the existing parent chain, Workspace identity, and exclusion policy. The [target reader](../../services/project_target.py) checks the name's absence and these identities again before use. Creation records the exact UTF-8 content and resulting digest. Deletion retains a complete diff of the removed text, and rename binds the existing file revision to a distinct vacant destination without altering its contents. The format covers bounded UTF-8 files and disjoint targets. Each additional action counts toward the shared edit limit, and created or deleted bytes count toward the shared text limit. The read-only change-set preflight validates all members, their current revisions, fixed inputs, and the reviewed results.

The work store can also save a private review for a file change inside a run. The approval binds the next call to the review revision and SHA-256 of the saved bytes. Accepting it verifies that the same review still belongs to the current segment and claims the call once. The review cannot be replaced while the call is claimed. The Explore read approval API handles read decisions only.

The Workspace editing loop prepares consecutive file-change requests in one response and groups the longest valid prefix of two or more disjoint operations within the cumulative review limits. A read, overlapping target, missing or stale base, unsupported operation or review limit ends the group. Later calls remain in their original order and can request further approvals against current evidence. The pinned-file grant uses individual approvals. A group uses the same private review format, one revision and checksum, and a fingerprint for each ordered call. The work store seals each member's preview before entering the wait, preserving the membership and review after Stop or expiry even without a decision.

The approval route verifies outstanding journal reservations before accepting any file-change approval. For a group, it preflights every reviewed entry, the fixed inputs and native writer support. The stream rechecks reservations and repeats the group preflight after claiming the approval and before its first write. An approval claims only the first member. Each subsequent member requires the exact group, its own approval fingerprint, verified applied journal receipts and committed Workspace evidence boundaries for all predecessors. The shared private draft stays pinned while any approved member remains unexecuted. Each actual write reserves its entries in the existing per-call journal and rechecks its Workspace baseline and publication conditions. Group publication is sequential and can finish partially if a later member cannot proceed. Verified outcomes are retained independently.

The [pending file-change review API](api.md#pending-file-change-review) opens the saved review for the exact pending approval and proposal revisions. It verifies the recorded call, checksum, conversation branch, and Workspace binding from saved metadata. The preview preserves the approval state and leaves live-file verification to the write boundary.

[Write preparation](../../services/project_write.py) checks the claimed call against its conversation version, execution revision, and exact private review. It reopens the target under the current Workspace policy, replays the saved replacements without further newline normalization, and compares both the result digest and the displayed diff. It checks the claim again after local verification and returns replacement bytes in memory.

Before reserving an approved change, [checkpoint capture](../../services/project_checkpoint.py) checks each entry against the review. For existing files it reuses bytes verified through the locked NTFS handle, along with the modification time, file identity, and security descriptor. Creation requires a verified vacant name. A rename captures both the original and the vacant destination. An empty file remains distinct from an absent entry.

For new Edit files runs, the [file checkpoint store](../../services/project_checkpoint_store.py) saves each path’s first state in the same SQLite transaction as the write reservation. `work_checkpoint_entries` binds the turn ID and starting conversation version to the write attempt. It stores original bytes and security descriptors as blobs and modification times as decimal nanoseconds. Vacant creation and rename destinations remain distinct from empty files.

Only an `applied` receipt confirms a capture. Entries remain private during `pending` and `needs_recovery`. Settlement as `unchanged` or `conflicted` removes only entries added by that attempt. Restart reconciliation uses the same rules. Deep checks verify ownership, byte and security digests, and missing originals. Cleanup keeps the first receipt while another write in the run still depends on that path. Releasing the last reference can also release the original receipt. NTFS recovery originals retain their independent lifecycle.

Rewinding a conversation preserves checkpoint originals for the removed turns. Regenerating an answer releases the replaced answer's reference and the branch references of checkpointed runs linked to removed later turns. Runs without an adopted answer keep their reference while their prompt remains. Helios records the intended change before saving the transcript and verifies the saved branch before confirming it. Helios retries interrupted decisions at startup and before the next branch replacement. If the original branch survived a failed save, Helios cancels the pending release even if later messages advanced the conversation version. Cleanup preserves originals with invalid ownership or release records. After a confirmed release, Helios checks all writes and linked inverses for each path. Active publication, unresolved recovery, or a retained deletion can keep a path on hold. Eligible entries lose their content, security descriptor, and modification time in one transaction per run. A checksummed `reclaimed_at` marker distinguishes intentional cleanup from missing data or an originally vacant path. Receipts and Workspace files stay intact.

The durable release and remaining entries identify work to retry at startup or the next branch replacement. Helios rechecks the affected conversation after recovery, restoration, or discard, including when startup recovery clears a hold. Acknowledging a missing original during an interrupted restoration can release the hold on a confirmed deletion. A forward write without a confirmed outcome still protects its checkpoint. SQLite can reuse freed pages without reducing the database file size.

For conversation deletion, Helios checks the saved transcript revision before unlinking the file. After a successful unlink, it records a checksummed `deleted` release for each verified run before cleaning up its settled writes. Startup retries require this record, an accessible conversation directory, and an absent transcript. If deletion was interrupted before the record committed, Helios preserves the checkpoints. A retained NTFS original still requires a separate restoration or discard decision in an authorized Workspace.

The [rewind review](../../services/conversation_rewind.py) checks the saved transcript before and after reading one SQLite snapshot. It includes runs linked to removed questions even without an adopted reply, and excludes verified releases from replaced branches. The review and checkpoint inventory share [execution segment and approval checks](../../services/checkpoint_evidence.py). The review checks the sequence of model steps and compares each adopted answer with the saved final response. Within one execution segment, a follow-up model call requires a preceding tool request and a completed or failed result for each requested tool.

The review compares terminal output with parsed calls and checks that the original JSON arguments match the parsed arguments stored with both the model call and the tool step. A protocol error prevents dispatch, so a rejected response must have an empty dispatch list. For each requested file change, the review matches the call ID, position, tool name, and arguments to a saved tool step. It checks dispatch and result details against approved write receipts. A missing step leaves the history unverified even if the receipt is also missing. An interrupted write can have a verified receipt before its tool result is saved. If a started write has neither a result nor a receipt, the review reports incomplete history.

The review follows applied inverses, including restoration of a file removed by undoing a creation. A replaced turn with only verified `unchanged` writes can be excluded even without a checkpoint release. The revision covers the transcript and reported scope. Original file availability and live Workspace contents remain outside this review.

The [file reversal planner](../../services/rewind_file_plan.py) replays applied writes and inverses in journal order. It binds each path’s first write per run to its checkpoint and verifies continuity of file identity, content, security, and absence. It checks the live Workspace parent chain and exclusion policy before verifying the final state. Later writes outside the scope, unresolved reservations, missing originals, or preview limits block the whole plan. After computing the diffs, the server rechecks each file or vacant path, the Workspace binding, write history, and conversation scope. The preview does not lock paths for later execution.

[Combined rewind](../../services/rewind_execution.py) claims the conversation, Workspace, and affected paths before rechecking the file plan. It reverses applied changes in reverse journal order and records each step in the same transaction as its inverse reservation. Repeated edits can replace file identities, so each step checks the latest publication. The server saves the surviving conversation only after every path matches its first checkpoint. On restart it reconciles pending writes, then checks the saved conversation version and message digest to classify the request as completed or interrupted. It never replays interrupted operations automatically.

The server checks the order, completeness, and ownership of rewind steps against the write journal. Every inverse must be applied before the transcript can be saved or a completed receipt returned. Cleanup of a deleted conversation’s write history removes the corresponding step links in the same transaction. A partially retired receipt preserves links for remaining recovery and custody decisions and cannot be replayed as a completed result. Removing the last step also removes the receipt.

Conversation-only rewind rechecks the reviewed scope and activity after attachment validation. It checks upload integrity and Workspace session, revision, and read access. A new draft protects available uploads before the transcript releases them. A failed save rolls back the transcript and releases the temporary draft.

The [conversation manager](../../services/conversation_service.py) saves the prefix before the prompt, advances the version, and clears any summary that extends beyond the prefix. A successful rewind invalidates retry tickets. Later requests use the remaining messages and their linked observations. Billing records, run history, write receipts, and checkpoint originals remain intact.

Before a publisher can replace a file, the [write journal](../../services/project_write_journal.py) commits one attempt bound to the approved call. It saves the review checksum, before and after file digests, original target evidence, and staging file identity. The recorded stage must match the original file's mode and attributes. The evidence checksum binds the attempt ID, call identifiers, and lock key to the evidence without storing file contents.

Duplicate calls return the existing attempt. The journal blocks a new write to any directory entry reserved by a `pending` or unacknowledged `needs_recovery` attempt. It checks the lock keys in both the row and its sealed evidence within the reservation transaction. The keys fold the file names' case and preserve the approved paths' spelling in the review. A rename reserves its source and destination together. Separate unique indexes also constrain pending source and destination keys. Unresolved records survive run or conversation deletion.

At startup Helios inspects interrupted attempts in the background, leaving reads and other targets available. It checks the owning conversation's live Workspace binding again before saving the outcome. Older edit records without a private artifact ID use `unchanged` for the verified base, `applied` for the exact staged identity and approved digest, or `conflicted` for a different verifiable file. Changed authority and incomplete evidence keep the attempt in `needs_recovery`.

The [local NTFS writer](../../services/project_write_windows.py) pins the parent chain, verifies the approved file under the current policy, and creates an adjacent stage by directory handle. It flushes and verifies the replacement before reserving the attempt. This path accepts ordinary files with supported attributes and matching owner, group, discretionary ACL, and integrity label. It lets Windows manage `$KERNEL.*` extended attributes. Alternate data streams, other extended attributes, and incomplete metadata queries block the write. The root `.heliosignore` is excluded regardless of case. Preserving system audit ACLs remains unverified.

The journal seals an artifact ID before the two no-replace renames. The derived `.helios-write-<id>.stage` and `.helios-write-<id>.original` names are excluded from Workspace reads. The destination can be vacant between renames. A failed placement can restore the verified original only by claiming a vacant name. When another file occupies it, recovery preserves both files and the write reservation. Recovery accepts the original's tunneled creation time on the replacement only when the remaining replacement identity, result digest, and parked original also match.

For replacement operations, publication and restart recovery both verify the metadata of the placed file against the parked original before recording `applied`. New edits seal the original security descriptor digest in the journal. This allows verification of the replacement's security and streams after cleanup and during undo review. Older receipts remain readable without that digest. A failed check before settlement keeps the target reserved as `needs_recovery` and leaves the original available. Startup retries cleanup for settled attempts separately from unresolved writes. Cleanup verifies artifact identity before removal and retains a parked original if it cannot verify the published destination. It records `artifacts_cleaned_at` after the owned private names are clear and keeps the write result available for duplicate dispatch. Records with pending cleanup survive run or conversation deletion.

File creation uses the same journal and directory-entry lock. A `create` attempt seals the vacant revision, staged file identity, content digest, and digest of the security descriptor Windows assigned using the parent's inheritance rules. After the approval owner reserves the attempt, the NTFS writer rechecks absence and performs one no-replace rename. It verifies the exact placed file and its security and stream metadata, restoring the staged creation time if NTFS tunneling changed it. The only private artifact owned by a creation attempt is its stage. Recovery classifies verified vacancy as `unchanged` and the exact placed file as `applied`. It detects a competing directory entry from its identity before attempting to read text. A competing entry or unverified evidence retains the lock as `needs_recovery`. An explicit acknowledgement can accept a currently reviewed text file after the creation stage is verified and cleared. It preserves the currently observed file and records its revision before releasing the lock.

File deletion seals the verified existing-file revision, original security digest, and private artifact ID in a `delete` journal attempt. The writer holds the original and moves it into `.helios-write-<id>.original` using a no-replace rename. It verifies the parked original and authorized vacancy before settling `applied`. Recovery can confirm an unchanged original at its name or a verified deletion, and it retains the lock for a competing entry or unverified original. Unresolved recovery supports restoring the verified original into a vacant name or acknowledging a reviewed competing text file while preserving the parked original.

Applied deletions and acknowledged deletion conflicts retain their originals for later conditional undo. This includes deletion of a previously created file by undo. The [retained-original API](api.md#retained-workspace-originals) discovers the receipts within an explicitly selected physical Workspace, regardless of whether their owning conversation or run remains available. Reviews verify the recorded parent, current exclusion policy, original identity, contents and supported security metadata before measuring the retained bytes or permitting discard. A changed root identity hides the historical entries. An unverified original or an unresolved inverse remains unavailable for discard.

Explicit discard records `discard_requested_at` before removing the verified retained original, and `artifacts_cleaned_at` records completion. The operation removes only the owned private original and preserves a competing target at the approved name. Startup resumes pending cleanup requests while the owning Workspace can be verified. If the owner was removed, a fresh selection of the same authorized Workspace allows review and retry of the pending request.

The same selected Workspace can prepare and execute a restoration using the existing conditional undo publisher and journal reservations. This requires the verified original, an available vacant name, matching persistent authority, and an exact explicit review. The destination is never replaced. If the original conversation is gone, the selected Workspace also supplies authority for rechecking an interrupted restoration. The journal keeps its outcome available for replay even when the original model run was deleted.

Consumed or discarded originals and accepted missing originals are omitted from the default retained list when their state can still be verified. Resolved orphan receipts can be explicitly forgotten as one verified family, including original writes, inverse retries, and restoration descendants, only after all linked outcomes and artifact obligations are settled. Damaged receipts, unresolved attempts, and families still responsible for private files remain preserved. Explicit owner deletion also removes fully settled families without retained-original history. Retention has no automatic expiry.

File rename seals the original revision, vacant destination revision, and original security digest in one `rename` attempt. The writer pins both parent chains and moves the held original directly relative to the destination's directory handle on the same local NTFS volume, with replacement disabled. Directory handles use read-attribute access, with traversal access requested only for the destination parent during publication. The file retains its bytes and identity, and its supported security metadata and the source's vacancy are checked before settlement. Publication restores the original creation time when NTFS tunneling changes it. The direct move creates no private recovery artifact. After interruption, recovery records `unchanged` when the source is verified, including a competing destination, and `applied` when the exact original is at the destination and the source is vacant. A reoccupied source, missing original, or unverified identity or metadata keeps both names reserved as `needs_recovery`. Recheck both entries to settle an unresolved rename. Conditional undo moves the verified original back to its previous vacant name. The recovery review also supports explicit acceptance of a changed two-entry state.

Activity reads each write result from the journal, matching the saved approval and exact tool call within its run and segment. This keeps the file effect visible in the record even when the run has no adopted reply. Recovery checks can update that outcome independently of the tool and run status. The [activity API](api.md#saved-activity-and-evidence) exposes a bounded projection for display.

A file-change decision retains the verified diff, relative path, and review timestamp with the exact tool step. Creation and deletion also record the byte count and BOM presence. Rename records the destination and unchanged byte count. The sealed copy is local execution evidence and follows the step's deletion lifecycle. The tool result sent to the model stays separate from the saved review.

The **Edit files** grant includes Explore within the bound Workspace. The model requests edit, creation, deletion, or rename. Existing sources require a read reference. After a successful read under the existing read approval policy, the host compares the returned version and byte ranges with the captured file. The recorded read stores the reference and canonical relative path, and the reference binds the exact revision to the run and segment. The host resolves the reference only from completed reads preceding the requesting model response. Creation supplies an exact vacant relative path and content. Rename supplies a verified source reference and an exact vacant destination in an existing directory. The private proposal must match the requested operation and its paths. For an already decided review, the host verifies the recorded grant and original arguments against the sealed review and call identities. Actual execution and continuation validate the exact executable contract. Earlier scoped edit-only runs retain their original functions and instructions, and the older single-file grant retains its pinned target and review format.

Native replay exposes the reference and any leading BOM boundary or edit eligibility error to the model. Saved evidence, memory, and handoff observations carry the original read result. Direct file changes support regular UTF-8 text files, excluding recognized document, media, and binary formats even when their bytes decode as text. Attachments identify original text, extracted text, and native content as distinct delivery modes. They provide source material for the model. A scoped change checks existing sources, vacant destinations, fixed inputs, and the applicable native writer requirements before approval. The writer prepares staging files only after the exact change is approved.

Before requesting approval, the host checks the operation's current bases and then rechecks Workspace evidence. When the evidence policy permits refresh, stale observations can retire the unstarted tool calls and open a fresh segment. The exact private review and approval boundary commit in one transaction.

During review, a changed Workspace manifest allows explicit reassessment. The manifest covers other entries too, so the model must recheck the relevant targets. Helios revalidates the pending approval, proposal, and journal reservations, then retires unstarted calls and opens a new segment in one transaction. The original review stays in history. Cumulative usage and limits carry over without consuming the automatic refresh allowance.

The new segment receives the original request, current root overview, and the operation types and paths of unexecuted changes. Automatic reads refresh the first pages of previously observed scopes. When each read requires approval, Helios omits those observations and asks again for any reads the model requests.

After a write, Helios checks each approval and recorded tool result against its journal receipt in execution order. The refreshed input separates applied changes from skipped group members and reports whether each affected path currently holds a file or is vacant. Renames cover both names. Per-entry metadata stamps detect changes since the previous checkpoint. The model must read a file again to confirm its contents.

The new segment retains the boundaries that invalidate earlier observations. Only later writes invalidate freshly collected evidence. Resume preview, Resume, and model handoff share this input preparation. Applied outcomes remain available for follow-up questions and memory summaries.

The approval continuation binds each write to the exact approval and proposal revisions. The common write checkpoint compares the Workspace manifests before and after publication with every approved existing or vacant file entry omitted. Directory identities exclude timestamps and the NTFS archive marker, preserving attributes that affect visibility and access. Revalidation can also recognize a matching saved manifest from the earlier directory-attribute representation. The checkpoint verifies the journaled operation's resulting presence, vacancy, identity, and metadata before atomically saving the new manifest, write boundaries, and model-facing result in the existing segment. It supports edits, creation, deletion, and rename operations.

Helios compares the surrounding entries separately. A second digest covers root entry names and types outside the write, so updating the overview for a write cannot silently absorb concurrent listing changes. Other changes trigger checks of surviving observations and remaining approved targets. If the published target itself cannot be verified after settlement, the run stops and the journal retains the confirmed outcome.

Content changes retire earlier file reads, edit references, and text searches covering the affected paths. Creation, deletion, and rename also retire directory listings of their immediate parents and filename searches covering the changed entries. Independent entry and content boundaries preserve this distinction across successive actions. A root entry change updates the saved verification digest of the Workspace overview while preserving the original model input. The change result identifies historical coverage so the model can request current evidence. Unrelated verified bases and the original recorded reviews remain available.

Denial records the denied action or every reviewed group member and skips later unreviewed calls in the same response. Completed writes survive later denial, Stop, limits, stream closure and process recovery. Unverified writes or authority changes block further work.

When the Workspace changes after approval, Helios checks the dispatch claim and write journal before the first operation or between group members. Once it confirms that the remaining calls have not run, one transaction retires their approval and records skipped results. The default is to pause. Opted-in automatic replanning uses the same refresh allowance. The new segment distinguishes applied and skipped changes and requires fresh approvals.

Native replay supplies a result for every original call before continuing the same model segment. A model handoff or later turn uses recorded file-change outcomes without the original change arguments. Activity identifies member order, decision and dispatch claim independently of the journaled file outcome. Storage diagnostics verifies the ordered unclaimed steps of a waiting group.

The [Workspace write recovery API](api.md#workspace-write-recovery) resolves the exact recorded approval step and derives the choices without settling the attempt. The same recovery service can discover and review receipts by the selected physical Workspace, including receipts with a removed historical owner. Decisions revalidate an opaque revision bound to the attempt, current Workspace binding, and reviewed entries. The Workspace and current conversation leases prevent changes to that binding during recovery, and the server serializes explicit decisions with startup reconciliation. Eligible settled non-retention families with a removed owner can be explicitly forgotten through the selected Workspace review.

Acknowledgement of an eligible edit, creation, or deletion requires a readable text file at the recorded entry and the applicable private artifact checks. For an unverified rename, acknowledgement reviews both entries under the recorded parent identities and exclusion policy. It accepts authorized vacant names, regular files, or ordinary directories. It hashes file contents up to 1 MiB, including binary files, and reviews larger files and directory occupants by identity and metadata without traversing their contents. Linked or inaccessible entries and changed authority prevent acknowledgement. The service rechecks both observations and records the explicit decision and its reference alongside the existing outcome, releasing both path reservations without changing the filesystem. An observed outcome that can be verified uses recheck to settle the attempt.

Work process offers a recovery review for the exact saved edit step while the write outcome is pending or requires recovery. Restoration and acknowledgement require explicit confirmation. A stale review or an unconfirmed decision requires a fresh review, and a confirmed result updates the matching activity step.

The [Workspace undo API](api.md#workspace-undo) verifies the original write receipt and prepares its inverse locally. A fresh review after restart uses the persistent Workspace root, parent identities, file names and exclusion policy, and binds the inverse to the new session. An edit reverses the sealed historical diff against the exact published bytes and verifies the reconstructed original's digest. It preserves the BOM and physical line endings, and binds the currently supported native metadata to the new review. Undo of a creation requires the exact published file. Undo of a rename requires the verified file at its new name and vacancy at its previous name. Undo of a deletion requires a verified retained original, its native security metadata, and a vacant original name. A deletion preview remains unavailable once discard has been requested. Preparing any of these reviews leaves the existing journal outcome and local files intact.

The journal stores separate local inverse receipts linked to their source write by `undo_of`. These receipts share the same entry reservations and retain the source attribution. When undo of creation retains a deletion original, a later restoration links to that deletion, forming a bounded creation–deletion–restoration chain. Model dispatch lookup and model history use the original receipt. The journal verifies the inverse evidence against the sealed source, including both entries of a rename, the original file identity for deletion restoration, and the ancestor of a restored local deletion. The local deletion retains its recorded outcome and offers its latest restoration as a linked result. A pending, applied or unresolved inverse prevents a new inverse reservation and discard of the source's retained original. The review revision includes the latest inverse identity so a retry of a confirmed unchanged attempt requires a fresh review. Resubmitting an already reserved revision retrieves the recorded result.

Explicit undo decisions acquire the conversation and Workspace leases and serialize with startup recovery. The server revalidates the review, holds the exact native entries or stages the reviewed edit bytes, and commits the local reservation before publication. Inverse deletion restoration moves the retained file itself into the verified vacant name, preserving its identity and native metadata. Other inverse changes use the existing native publisher. Before reservation, disconnect cancels preparation and releases handles. After reservation, local publication and settlement complete under the request's ownership, and an interrupted settlement remains recoverable through the linked receipt. The original model outcome remains in `write_result`, while the latest local outcome is available in `undo_result` and through the result and recovery APIs.

An interrupted restoration is classified from the verified original's presence at its private or approved name. If the retained original is intact and a distinct entry occupies the approved name, the inverse settles as `unchanged` with `publication_target_occupied`. This releases the reservation and permits explicit discard of the retained original while preserving the competing entry. When its outcome remains unverified, the user can acknowledge the currently reviewed entry and the observed private original's presence or verified absence. The acknowledgement preserves the original outcome and releases the write restriction. A present private entry remains untouched and must pass custody verification before any later restoration or discard. Verified missing custody closes the retention obligation without attributing a successful restoration. A private entry that reappears at that name prevents record cleanup. The journal binds the accepted custody and observation digest to the exact receipt, and the linked outcomes remain available even if the owning conversation is deleted.

Adopting the exact reply publishes the current segment's intact standalone proposal. Run and proposal reads can recover interrupted publication when that reply is present, and rewind or reply replacements attempt recovery before removing the reply. Terminal cleanup removes private change reviews and unpublished proposals without an adopted reply. Published proposals remain available for historical review until the run or conversation is deleted. As detailed in the [Workspace proposals API](api.md#workspace-proposals), the read-only review endpoint compares the saved Workspace binding and exact target against their current state.

## Local data and settings

| Location | Contents |
| --- | --- |
| `profiles.json` | Connection profiles, API keys, pricing, profile policies, and the active profile. |
| `settings.json` | App defaults for input, output, summaries, and attachments. |
| `conversation/*.json` | Saved original messages, memory summaries, reply usage, Workspace binding, and selected Work tools. |
| `data/attachments/` | Attachment copies and the SQLite manifest, retained or cleaned according to conversation, draft, and request references. |
| `data/work_runs.sqlite3` | Run history, model responses, original tool results, per-call usage references, private continuation input, proposal drafts, and file checkpoints. |
| `logs/usage_calls.sqlite3` | Per-call usage, status, pricing snapshots, and the aggregation ledger. |
| `logs/summary_usage.sqlite3` | Summary usage storage, used alongside the call ledger. |
| `logs/helios.log*` | Rotating app logs. |
| `.cache/tokenizers/o200k_base.tiktoken` | Optionally installed estimation vocabulary. |
| Browser localStorage | Browser preferences such as font, text size, timezone, and usage visibility. |

Default paths are defined in [config.py](../../config.py), and runtime data and settings are excluded from Git. **API keys are stored as plaintext in `profiles.json`**, though saved keys are not returned to the browser in read responses. Manage profile backups with the same care as the originals.

Although app and conversation data are stored locally, replies are generated by an external API. Consider the questions, history, selected project structure, and attachment content being sent, together with the Provider's data handling terms. Fonts and frontend libraries are served locally without external browser CDN requests.

Run history remains available after conversation deletion, while [dormant continuations](#approval-state-and-retention) keep their own 24-hour expiry. Back up conversation JSON and the run database together when they contain work context. The usage ledger preserves per-call accounting independently of the run's aggregate.

### Storage usage

The [storage usage API](api.md#measure-local-storage-usage) measures logical file sizes from metadata without opening file contents, estimating filesystem allocation or recoverable space, or scanning Workspaces and external recovery copies. Retained Workspace originals occupy space in their respective Workspaces. Their verified sizes are available through the [retained-original API](api.md#retained-workspace-originals). The storage usage result is a live measurement and can change as Helios writes data.

| Category ID | Files measured |
| --- | --- |
| `conversations` | Conversation JSON and recognized temporary writes. |
| `attachments` | Managed attachment copies and uploads being staged. |
| `app_data` | Settings, profiles, their locks, work runs, the attachment manifest, and the storage ownership lock. |
| `usage_records` | Model call and memory summary usage databases. |
| `logs` | App logs and their rotations, plus records of published recovery copies. |
| `cache` | The configured tokenizer vocabulary, saved diagnostic and recovery results, and recognized cache staging files. |
| `backups` | Migration originals of settings and profiles named by Helios. |

SQLite sidecars are counted with their databases, and optional files that do not exist contribute `0`. Unreadable locations, links, and recognized paths that cannot be measured produce a partial result, while unrecognized files do not contribute to totals.

The [cache review API](api.md#review-cached-files) lists removable vocabulary and diagnostic reports alongside protected recovery state. [Vocabulary removal](api.md#remove-the-tokenizer-vocabulary) verifies the reviewed revision at `.cache/tokenizers/o200k_base.tiktoken` in the app storage directory and runs separately from installation, while [check result removal](api.md#remove-a-saved-check-result) verifies the saved result ID.

Vocabulary and saved maintenance result writes use named stages and a directory lock, so a force-closed writer can leave a stage behind. Cleanup holds the same lock and verifies the reviewed group before removing those files, leaving earlier temporary files without the current naming and locking contract in place.

### Read-only storage diagnostics

#### Checks from Settings

A confirmed deep check lets active requests finish before the loopback worker exits. Once the worker confirms that its stores have closed, the launcher takes the storage lock, runs the offline check, saves the result, and starts a new worker on the same port. The new worker restores the draft Workspace selections from the maintenance handoff.

The live basic check uses the configured paths for each store and shares the inspection logic and **Settings** report format in `services/storage_diagnostics.py` with the offline deep check.

Check results are stored separately from the stores they inspect, with the latest result of each type saved in `.cache/storage-maintenance/` as `last-basic-check.json` and `last-deep-check.json`. The deep check file retains the full findings, and the launcher prints its path before starting the new worker so the result remains accessible if startup fails. The [result removal API](api.md#remove-a-saved-check-result) clears each report independently using its saved ID.

#### Standalone diagnostics

Use the standalone command when Helios cannot start or to inspect an offline copy. Close Helios before scanning its live data directory, and run the command from the project directory in the app's Python environment. Use `--root` for a copy with the same data layout and `--json` for a structured report.

```bash
python -m services.storage_diagnostics
python -m services.storage_diagnostics --root "./helios-backup" --json
python -m services.storage_diagnostics --root "./helios-backup" --deep --json
```

The default offline check covers settings and profile schemas, recorded migration backups, conversation structure and memory coverage, SQLite structure and declared foreign keys, and saved upload references and file sizes. Uninitialized stores and compatible older schemas are informational. If a conversation refers to a deleted profile, select another profile in the app. Reports omit saved field values, API keys, and conversation text.

Add `--deep` to verify attachment copies against their recorded SHA-256 hashes and run SQLite's [integrity check](https://www.sqlite.org/pragma.html#pragma_integrity_check), including index consistency. This reads every size-matching active copy and can take longer, flagging copies without an active manifest entry for review. Both modes open SQLite using [read-only URI options](https://www.sqlite.org/uri.html#recognized_query_parameters) and defer checks when journal or WAL sidecars exist.

Deep diagnostics also compare saved replies with their work runs, paused and approval-waiting checkpoints with their source turns and retained uploads, and model and summary calls with the usage ledger. Work history and usage can outlive the conversation that created them. Missing usage and checkpoints whose source has changed are review findings, whereas incorrect ownership and missing required links (such as a reply's work record or a retained upload) are reported as problems. Cross-store findings are deferred if a participating file changes during the check.

Exit code `0` means the check finished without a blocking finding, `1` means invalid data, an unsupported schema, or a missing required reference, and `2` means a check was deferred with no blocking finding confirmed. The JSON `complete` flag indicates whether any checks were deferred, even when a problem is confirmed.

#### Checkpoint ownership inventory

The server assigns a `turn_id` to each new user message. Resending the same text after rewind creates a new ID. Regeneration keeps the turn ID. Each Work tools attempt has a distinct run ID and records the starting conversation version. Approvals, Resume, replanning, and model handoffs stay within the same run. These links alone cannot restore files.

Reading an older conversation leaves missing turn IDs untouched. Regenerating an older prompt with Work tools saves its ID before execution without advancing the conversation version. The ID survives a failed attempt. Before saving a reply for a run with a turn ID, Helios rechecks the source prompt. A mismatched regeneration index prevents branch replacement.

Run `python -m services.checkpoint_inventory` from the project root for JSON counts of readable conversations, run links, write receipts, and retained originals. If the database cannot be read consistently, retry when the app is idle.

- `adopted` requires a matching prompt position, timestamp, content digest, and turn ID (when recorded), followed immediately by the only answer referencing that run. `source_only` matches just the prompt. `answer_only` identifies a reply whose run lacks the original prompt reference.
- Current write receipts are checked against committed execution segments and approvals. Inverse operations trace back to the original write. Older receipts count as `legacy_unverified`.
- The inventory leaves storage formats and retention unchanged. It opens no Workspace files and creates no checkpoints. Counts alone cannot establish physical custody or authorize restoration or deletion.

### Offline attachment recovery

The managed [preview](api.md#preview-attachment-recovery) and [apply](api.md#create-a-recovery-copy) APIs use the same recovery engine as the standalone command. The launcher verifies backups after the worker shuts down and temporarily saves the latest preview in `.cache/storage-maintenance/last-recovery-preview.json`. Applying the preview compares the active attachment records and affected files with the reviewed plan while copying other stores from the consistent state at apply time. A retryable output error keeps the preview, and recovery retires it once the copy record and restart outcome are saved or when a newer, complete deep check rules out attachment damage.

For each published copy, the launcher writes `logs/storage-recovery/<job ID>.json` relative to the Helios storage root, recording the creation time, copy path, restored and unresolved totals, and verification summary while omitting the selected backup path and file contents. `.cache/storage-maintenance/last-recovery-copy.json` delivers the latest outcome after restart, and startup archives a valid earlier success from that file if needed. The app reopens the original store, and the launcher prints the published copy's path so it remains discoverable if the report cannot be saved.

Close Helios and preview recovery with `--root` pointing to the damaged store and `--backup` pointing to a saved copy, keeping each backup attachment at its original `data/attachments/<UUID>.blob` path. The preview reads both inputs without modifying them and reports missing or damaged active copies alongside whether each backup matches the size and SHA-256 in the source manifest.

```bash
python -m services.storage_recovery --root "../helios-offline" --backup "../helios-backup" --json
python -m services.storage_recovery --root "../helios-offline" --backup "../helios-backup" --output-dir "../recovery"
```

Create the output directory before applying. `--output-dir` rechecks the plan and publishes a new `helios-recovered-*` folder under that directory, outside both input trees. It copies saved settings, profiles, migration backups, transcripts, SQLite stores, and attachment blobs from the source, restores matching backups in that copy, and runs deep diagnostics before publishing it. Keep the recovered folder as private as the original because it can contain API keys and conversation data. Generated recovery and staging folder names are excluded from automatic Workspace reading.

Exit code `0` indicates a successful preview or a copy with no blocking findings, `1` indicates unverified repairs in the preview or problems remaining in the published copy, and `2` means the operation was blocked. The command reports the published path and remaining findings, and creates no output folder if no backups qualify for restoration.

### Attachment ownership and cleanup

Copies stay on the computer running the app while conversation messages, the composer, or an **Attach files** selection reference them. Conversation deletion, branch replacement, selection removal or discard, and request completion check only affected copies for cleanup. Attachments used by earlier messages remain after composer removal, while other conversations, drafts, running requests, and valid retry receipts retain their copies. Original source files are never deleted.

Tabs renew their selections every 15 minutes and when returning to the page, updating only expiry when unchanged. When a page reloads or a tab closes, the browser attempts to release its draft selection; a page kept in the back-forward cache renews its selection on return. After a reload, the tab replays pending releases from its session storage and retries failed requests upon reconnection or renewal. The server records closing drafts so delayed renewals cannot restore their references, and abandoned drafts and undelivered selection results expire after 24 hours.

Selection releases are persisted before physical deletion runs in the background. Cleanup reconciles the full state once at startup, then runs on ownership changes and the nearest actual expiry without scanning files every minute. Failed deletions retry only their own paths with increasing delays, even after clock changes or new notifications. Committed references use an index updated after successful transcript writes. Unreadable conversations at startup suspend automatic deletion with one logged warning until the affected files are restored and the app restarts to revalidate them.

Unreadable unfinished work records are preserved while the app opens other conversations. Private continuation input can keep a work record protected even when its stored status is terminal. When upgrading an earlier work run schema, the app clears obsolete inline continuation input from verified terminal records that have no separate checkpoint. The same protection check blocks new work, background summaries, and bulk deletion, and protects attachment copies while ownership is unknown. A pause or approval expires automatically only if its saved deadline is valid. Storage diagnostics reports inconsistent work metadata for review.

The [attachment cleanup API](api.md#review-and-remove-attachment-copies) reviews only registered published copies, using the attachment store lock and rechecking ownership before removal. A confirmed removal can delete an unreferenced copy during the automatic cleanup grace period, and when physical deletion fails, the same scheduler retries freeing the bytes after removal is recorded in the manifest.

## Versions and compatibility

App versions and storage schema versions are managed independently. During alpha, they use `0.x.y` and strings in the `"0.*"` range, respectively.

### Current version inventory

| Component | Version | Source |
| --- | --- | --- |
| App | `0.6.0-alpha` | [app.py](../../app.py) |
| Settings JSON | `"0.2"` | [services/settings_service.py](../../services/settings_service.py) |
| Profiles JSON | `"0.1"` | [services/json_storage.py](../../services/json_storage.py) |
| Workspace binding | `"0.1"` | [models/workspace.py](../../models/workspace.py) |
| Attachment manifest | `"0.2"` | [services/attachment_store.py](../../services/attachment_store.py) |
| Message attachment references | `"0.1"` | [models/attachment.py](../../models/attachment.py) |
| Work run database | `"0.15"` | [services/work_run_store.py](../../services/work_run_store.py) |
| Message run references | `"0.1"` | [models/message.py](../../models/message.py) |
| Public reasoning summary | `"0.1"` | [models/reasoning.py](../../models/reasoning.py) |

`conversation.version`, profile and Workspace revisions, and checkpoint and execution revisions are mutation counters rather than storage schema labels. Among internal JSON formats, portable handoff uses integer `version: 1`, and the current connection fingerprint uses integer version `2` while still validating supported older fingerprints. The private proposal review format ([services/project_change_set.py](../../services/project_change_set.py)) uses integer `version: 2` for edits and `3` for the internal expanded review format. It reads legacy `1` records without changing their stored bytes or checksums. Usage databases have no separate declared schema-version constant, so do not assign them the app or work-run version.

### Protocols and dependencies

| Item | Declaration | Source |
| --- | --- | --- |
| MCP SDK | `mcp==2.3.0` | [requirements.txt](../../requirements.txt) |
| OpenAI SDK | `>=1.99.0,<2.0.0` | [requirements.txt](../../requirements.txt) |
| MCP protocol | `2026-07-28` | [services/project_tools.py](../../services/project_tools.py) |
| Local MCP server | `"0.1"` | [services/project_tools.py](../../services/project_tools.py) |
| Project tool result contract | `"0.1"` | [services/project_tools.py](../../services/project_tools.py) |

Dependency ranges describe accepted installations rather than a claim about the installed SDK version. Frontend library versions and integrity information are maintained in the [asset inventory](../../static/vendor/README.md).

### When versions change

App versions change for verified releases that group multiple commits rather than for every individual commit. Git commit SHAs distinguish development revisions, and a released version number is not reused for different code.

| Change unit | Version handling during alpha |
| --- | --- |
| Individual development commits, documentation, comment, and test cleanup | Keep the app version. |
| A release grouping bug fixes and small UI/UX refinements | Increment PATCH. Example: `0.2.0 → 0.2.1`. |
| A release grouping new features, significant policy changes, or incompatible alpha changes | Increment MINOR and reset PATCH to `0`. Example: `0.2.x → 0.3.0`. |
| Stable release | Start at app version `1.0.0`. |

This MINOR/PATCH distinction is Helios's alpha policy, and alpha releases use the `-alpha` suffix. A release-preparation commit checks `app.py`, both READMEs, and current version and schema descriptions in the references together, then tags the verified commit with a version such as `v0.6.0-alpha`. Storage schemas change separately when their storage contract changes, not simply because an app feature was added.

### Storage and the end of alpha

- **Version identifiers and unversioned files**: Schema versions are string identifiers rather than JSON decimals (`"0.1"` and `"0.10"` are distinct). Existing formats without a version field are treated internally as `0` and backed up before the first explicit save (`from_schema_version: 0` in the migration record and `v0` in the backup filename); new documents do not write a numeric `schema_version: 0`. Invalid or unsupported settings or profile versions fail without overwriting the originals so files and backups stay intact during investigation.
- **Settings and profiles migration**: Settings `"0.1"` loads without startup writes, backs up its exact bytes to `settings.json.v0.1-<sha256>.bak` on the first explicit save, and records the source and effective policy while leaving older provenance in the backup. Legacy triggers of `0` keep original-history behavior without affecting existing profiles' memory permissions. Profile migration records preserve historical app-settings snapshot shapes and validate supported historical field sets explicitly.
- **Attachments, work runs, and conversations**: Attachment manifests upgrade transactionally from `"0.1"` to `"0.2"` with a 24-hour cleanup grace period for unused copies. `data/work_runs.sqlite3` upgrades compatible schemas (`"0.1"`–`"0.14"`) in place to `"0.15"`. Version `"0.15"` adds rewind receipts and links each combined inverse to its request. Version `"0.14"` adds a nullable reclamation timestamp without rewriting existing original bytes. Version `"0.13"` adds file checkpoint storage without reconstructing originals for existing runs. The upgrade adds cleanup and discard-request markers where required, a destination reservation for renames, and separate inverse receipt identities, preserving sealed proposals, journal evidence, and recovery outcomes. Version `"0.11"` allows a linked restoration of an inverse deletion. Version `"0.12"` adds acceptance custody and observation references and adjusts inverse reservations without rewriting sealed evidence. For `"0.5"` write attempts, it derives the lock key from verified target evidence when possible and preserves each attempt when old keys fold together. It retains damaged evidence for diagnosis and rolls back the upgrade if neither source identifies the target. The upgrades leave conversation JSON intact. Message references keep their own versions (`attachment_schema_version` and `run_schema_version`), conversations without run references remain readable, and unsupported storage versions are preserved. Back up attachment copies, the manifest, and conversation JSON together. Legacy conversation profile selection can be initialized and saved during list, detail, or selection reads.
- **End-of-alpha compatibility policy**: Alpha features and formats are not a permanent compatibility contract. **At the end of alpha, including a transition to beta**, support ends for alpha legacy migration code, deprecated API field aliases, and unreviewed legacy input policies, so normal execution after alpha will not automatically interpret or recover alpha legacy formats. If final-alpha data needs migration, a separate procedure or tool will be defined then without deleting original files or backups. Beta versions and accepted formats will be decided before that transition, while stable releases start at app **`1.0.0`** and storage schema **`"1.0"`**.

## Features under consideration

The following are not yet available in the chat UI. Their scope and implementation order will be decided separately.

- Working-copy Apply controls and command execution.
- Web search, code execution through Sandbox/Docker, and execution resource management.
- Optional Microsoft Entra ID authentication, Foundry deployment and model discovery, and deployment information autofill.

Entra ID and model discovery are not prerequisites for basic chat, and automatically filling deployment information remains separate from the user's choice to enable memory or token limits.

## Documentation scope

The maintained bilingual references live in `docs/reference/`, where English uses the default `.md` filename and Korean translations use `.ko-kr.md`. Sanitized, reusable live Provider evidence lives separately in [SHARED-provider-records](../SHARED-provider-records/README.md). Local plans, test reports, and screenshots are not part of these references, and historical communication records do not establish support for every model.
