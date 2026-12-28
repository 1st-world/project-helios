Language: ***English*** | [한국어](usage.ko-kr.md)

[README](../../README.md) · ***Usage*** · [Architecture and storage](architecture.md) · [API](api.md)

# Detailed usage guide

Detailed user-facing behavior for Helios `0.6.0-alpha`. Start with [README](../../README.md) for installation and initial setup.

## Connections and models

Create profiles under **Settings → Connections → New profile** with a descriptive **Profile name**, the actual **Deployment name** (not the catalog name), the **Foundry endpoint**, and an **API key**. The first profile becomes the new-chat default, which you can change later with **Set as default** (marked by the **Default** badge).

For **Foundry endpoint**, enter the resource or Foundry project API base (bases ending in `/openai/v1/` are accepted) rather than an individual `/responses` operation URL, an Azure Portal page, or a Resource Manager URL. See [Endpoint handling](api.md#endpoint-handling) for URL rules, and [profiles.example.json](../../profiles.example.json) for example profile fields. Saving a profile stores credentials locally, while actual API compatibility and permissions are checked on request. Basic chat does not require capacity, pricing, or memory configuration.

- **Per-conversation selection**: New drafts capture the active default when opened, and later default changes leave existing conversations and already selected drafts unchanged.
- **Saving and conflicts**: Sending waits for a pending model selection save. After a failed save or a change from another tab, Helios rechecks the active choice and keeps your draft without auto-sending. Choose **Reload selection** in **Conversation model** if Helios cannot verify the selection.
- **Deleted profiles**: Missing selections appear as **Unavailable model** and are never silently replaced with another profile. Attachment checks also use the conversation's selected model and settings.

## Chat, responses, and context

### During response generation

After you select **Send**, a status indicator tracks preparation, waiting for the model, receiving text, and finalization with elapsed time until completion. Preparation can be stopped without creating duplicate sends, and cancelling before submission restores the question draft without overwriting other drafts.

- **Memory summary preparation**: When a separate summary call starts, the indicator shows **Generating memory summary · Additional model call**, which may incur charges. Once earlier messages are evaluated, **Waiting for model** adds **Using conversation memory** or **Using original history**. Stopping before the reply starts restores the question and keeps any reported usage.
- **Stopping and controls**: During generation, the composer's **Send** button becomes **Stop** in the same position, and **Work tools** runs add **Pause after current step** to its left. In ordinary responses, stopped output stays visible as an explicitly incomplete result until you reopen the conversation or send another question, and is excluded from saved history. Cancelled regeneration keeps the previous answer. Cancellation never subtracts reported usage or costs, and calls without reported usage remain unknown rather than `0`.
- **Concurrent conversations**: After sending a message, you can switch to another conversation or start a new one while the first response continues. Return to a conversation to see its progress or use **Stop** or **Pause after current step** for that response.

### Undo to a message

Select **Undo to this point** on a message you sent to open the **Undo to this point** dialog, which counts the selected turn and all later turns. Selecting **Undo** removes those turns and replaces your draft with the selected message and its available attachments while keeping recorded usage and costs. Check any skipped attachments before sending.

For a saved question, **Undo to this point** in an error notice opens the same confirmation dialog. For an unsaved question, **Review draft** returns focus to the composer.

Workspace files stay unchanged by default. To restore them too, expand each file to review the proposed changes and enable **Revert file changes**. When there are no verified file changes to revert or Helios cannot verify the entire plan, the option stays disabled. Commands and external changes are outside its scope.

Helios restores files before removing turns, so the conversation stays intact if a file step fails. Check the results for files already restored before trying again.

### Reasoning summary

For a supported deployment, choose **On** under **Settings → Connections → profile → Context & memory → Input & output → Reasoning summary** to request public reasoning summaries (**Off** by default). Support is not inferred from deployment names or reasoning-token counts, unsupported requests follow normal error handling without stripping the option to retry, and this setting does not apply to separate conversation-memory summary calls.

When a public summary arrives, **Reasoning summary** opens by default above the answer with status, elapsed time, and the disclosure toggle in one header, then folds once when the final answer begins. Manual collapses during generation and re-expansions afterward are respected, **Copy content** copies only the answer, long records scroll internally, saved records start collapsed, and ordinary replies without a summary show no empty section. When **Explore project** calls tools, public summaries appear inside **Work process** rather than a separate section.

### Context usage

Open **Context usage** next to **Conversation model** to view the estimated input for your next message, including your draft, selected attachments, applicable history or saved memory, reusable copies and tool observations, the Workspace overview, app instructions, and enabled tool definitions. The estimate refreshes about 1.5 seconds after you stop typing or immediately when opening the popover, though preparing a request after **Send** (such as generating a memory summary) can change the final input.

**Declared maximum input** yields an input percentage ceiling on its own, while **Declared context window** requires an effective **Output limit** or **Declared maximum output** to yield an input limit (when both apply, the smaller ceiling is used). With only a context window configured, the popover displays the token count only, while **Input budget** and **Input check** govern preflight checks. During generation, the ring tracks each model call (including Work tools follow-ups) and updates to the Provider-reported input count when available, while **Conversation usage** displays totals across calls. While paused, the ring estimates resume input for the selected model. See the [Context usage estimate API](api.md#context-usage-estimate-api) for the calculation.

## Input, output, and memory settings

**Settings → Context & attachments** defines app-wide defaults, while **Connections → profile → Context & memory** defines profile settings. Profiles can override the app's **Input budget** and **Input check** mode, whereas **Output limit** uses the smaller explicit app or profile cap. **Saved effective policy** shows what currently applies, and **Draft effective policy** previews edits against the last saved app settings.

Each request pins its connection, model, pricing, and policy at start. Changing the active default, editing or deleting another profile, renaming a profile, or saving identical values does not revoke in-flight memory or paused work, whereas editing request settings or deleting the pinned profile revokes only that profile's authorization. Revoked authorizations cannot be restored by reverting edits.

### Input and output

| Setting | Fresh-install default | Meaning |
| --- | --- | --- |
| **Input budget** | **No input limit** | No local input token budget is set. |
| **Input check** | **Warn** | Estimates above an active budget show a warning while allowing the request to proceed. |
| **Output limit** | **Provider default** | No explicit app or profile output token cap is sent. |
| **Conversation memory** | **Off** | Original conversation history is sent without automatic summaries. |
| **Deployment information** | **Unknown** | Model capacity is not inferred or looked up automatically. |

**Custom budget** sets an estimated input token allowance: **Warn** permits requests above the allowance, **Block** rejects them locally, and **Off** skips input budget checks while still applying output limits, attachment checks, and memory rules. Output limits apply to both replies and summaries (including reasoning tokens) and are separate from **Declared maximum output**, which records capacity information only.

Policies imported from older versions can appear as **Previous policy** under **Input budget** until you save a current budget selection.

### Conversation memory

Conversation memory optionally summarizes older turns and uses the summary in later requests in place of part of the original history. Original messages remain saved, while summary generation makes **additional paid API calls**.

1. Enter verified capacity under the profile's **Deployment information** in **Declared maximum input** or **Declared context window**.
2. When declaring a context window, ensure **Summary output headroom**, an effective **Output limit**, or **Declared maximum output** is available (checked in that order).
3. Set **Conversation memory** to **On**, confirm generation readiness in **Draft effective policy**, and save. Missing capacity blocks new automatic summaries while still allowing permitted saved memory.

If both maximum input and context window minus headroom are available, memory planning uses the smaller value. With only a maximum input configured, memory plans from that value and marks shared input/output capacity as unverified. **Summary output headroom** affects memory planning only.

Configure app-wide summary behavior under **Settings → Context & attachments → Memory summaries**:

| Setting | Default | Meaning |
| --- | --- | --- |
| **Use saved summaries** | **On** | Sends permitted saved memory with recent turns; **Off** sends original history while preserving saved summaries and preferences. |
| **Generate summaries** | **On** | Allows automatic summary generation; **Off** keeps existing saved summaries usable. |
| **Background checks** | **On** | Checks whether to summarize after completed replies when both options above are **On**; **Off** allows foreground generation only. |

Turning **Use saved summaries** **Off** disables the dependent generation and background controls without altering their saved values, and turning **Generate summaries** **Off** disables background checks. Generation and background toggles do not revoke already prepared memory input, whereas turning **Use saved summaries** **Off** rebuilds unsubmitted requests with original history and stops memory-dependent tool runs before further actions. Summaries whose generation permission is revoked before adoption are discarded while their incurred usage remains recorded. Explicit one-time recovery grants only that single retry without enabling background checks.

When a background check starts a summary call, **Updating conversation memory** appears above the composer while you can continue typing or sending messages, followed briefly by **Memory updated** on success (or a non-update notice on failure). Call status and usage appear in **Settings → Usage & costs → Call history**.

| **Summary tuning** setting | Default | Meaning |
| --- | --- | --- |
| **Summary work budget** | 262,144 tokens | Estimated input allowance per summary call, bounded by declared deployment capacity. |
| **Summary trigger** | **Automatic** | Triggers at 90% of declared input allowance (custom triggers are capped at that allowance). |
| **Recent history target** | 65,536 tokens | Target amount of recent original text to retain (kept at complete-turn boundaries and includes retained Work tools observations). |
| **Summary call limit** | 8 | Maximum API calls permitted per summary operation. |

Automatic summaries are adopted only if they reduce the assembled input; candidates that do not shrink input are discarded while incurred usage remains recorded. For tuning details and heuristic planning ratios, see [Memory summary planning](architecture.md#memory-summary-planning).

### Token estimation

Local estimation uses a verified `o200k_base` vocabulary when installed, or falls back to **Script-aware estimate** so text is not systematically undercounted relative to `o200k_base`. When replaying tool calls and results, tool names, arguments, result text, and framing overhead are counted. Framing and image or PDF counts are approximate and can differ from Provider billing.

On the computer running Helios, open **Settings → Context & attachments → Token estimation** and choose **Download vocabulary** (or **Repair vocabulary** if verification fails) to download and verify the public vocabulary file over the network without making model API calls, or run the terminal command for your OS:

**Windows**

```powershell
.\.venv\Scripts\python.exe -m services.token_estimator --download
```

**Linux or macOS**

```sh
./.venv/bin/python -m services.token_estimator --download
```

Helios downloads the vocabulary only on request, and once installed it remains available offline. **Saved effective policy** shows which estimation method applies to a profile.

### Errors and retries

Helios never automatically trims input, switches APIs, or retries after a Provider rejection. Error notices link to relevant settings and retain known usage for failed, incomplete, and cancelled calls (unreported usage is never treated as `$0`).

When **Summarize once & retry…** appears after a context-limit rejection, check the scope and cost notice before confirming it. That summary applies only to that retry, never enables automatic memory, and leaves your existing reply intact if regeneration fails.

## Workspace and attachments

New chats start with no Workspace selected, and the first sent message saves the conversation's folder selection across restarts. Use **Workspace** to connect or disconnect a folder on the computer running Helios: **Browse** opens the native folder dialog (becoming **Stop** while open), or you can enter an absolute path directly, then choose **Apply**. **Apply** affects only the current conversation. While a response is running, use the composer's **Stop** button and wait for completion before changing or disconnecting the folder.

No default Workspace folder is created automatically. If a saved folder moves, is deleted, or becomes inaccessible, **Workspace** shows **Unavailable** until you select another folder or disconnect it.

- **Project context overview**: Connecting a folder checks its path and ignore-policy status without creating files. Messages automatically include a small top-level overview (up to 32 direct entries and 8 KiB), inspectable under **Workspace → Preview context**, which refreshes on new messages and regenerations without recursing into subfolders or sending file bodies. Disconnecting stops future inclusion without erasing prior history or memory.
- **Automatic reading exclusions**: Under **Workspace → Automatic reading**, **Exclude hidden paths** filters dot files, dot folders, and Windows hidden or system paths. It starts **Off** and saves per conversation. Git metadata, links, and Helios runtime data always stay protected.
- **Custom exclusions**: Add a UTF-8 `.heliosignore` at the Workspace root. It accepts case-sensitive `.gitignore`-style patterns, and `!` can re-include paths once their parent folders are accessible.

Use **Attach → Add files** to select files through the native picker on the computer running Helios (starting in the connected Workspace when available). **Selected files** displays filenames and metadata, and **Attach files** runs local checks before applying them, surfacing per-file warnings or errors inline (**Attach anyway** proceeds past non-blocking warnings). During native selection, **Add files** becomes **Stop**. **Cancel**, the close button, backdrop clicks, or `Escape` prompt before discarding unapplied changes, while failed or cancelled selections preserve your previous attachments.

Attachments belong to each sent message once saved (remaining in the composer if sending fails early). While a message remains in un-summarized history, Helios can restore its UTF-8 text or Office content from local copies within input and file limits, prioritizing the current question and newer turns. Messages covered by conversation memory retain only summarized facts, so use **Use in next message** to explicitly re-send an earlier attachment copy (including images or PDFs) in your next message, or select the original again with **Add files**. Unreferenced copies can be removed in **Storage cleanup**, while older legacy Workspace-path attachments become **Unavailable** if their original connection is missing or changed.

### Supported attachment formats

| Format | Content sent to the model |
| --- | --- |
| UTF-8 text | Text read from the file (UTF-8 BOM supported). |
| PNG, JPEG, WebP, static GIF | Original image input after local checks (animated images are unsupported). |
| PDF | Original PDF input after local structure and page checks (local text extraction is not required). |
| DOCX | Ordered body text with heading levels, nested lists, and table cell positions; headers and footers are labeled separately. |
| XLSX | Stored cells by sheet and address, including formulas and saved values or errors. |
| PPTX | Slide text and tables (including grouped shapes), speaker notes, picture alt text, and saved chart data. |

Office extraction reads text and stored data; attach a PDF or image to send visual layout. Encrypted documents and unsupported binary formats are rejected, and actual image or PDF support depends on the deployment. Attachment checks count missing or error formula values in XLSX files and flag unavailable or unsupported chart data in PPTX files.

### Local file limits

Adjust these defaults under **Settings → Context & attachments → Attachment resource limits**. **File selection** governs count and original bytes, whereas **Local processing** governs reading and extraction independently of model capacity. Runtime or decoder limits may be lower, and oversized files return an error rather than being silently truncated. Cancellation is cooperative, so an in-flight filesystem or parser step may not stop immediately.

| Item | Default |
| --- | --- |
| **Attachments per selection** | 50 |
| **Original bytes per file** | 49,999,999 bytes |
| **Original bytes per selection** | 49,999,999 bytes |
| **Text bytes per file** | 4,194,304 bytes (4 MiB) |
| **Expanded bytes per Office file** | 134,217,728 bytes (128 MiB) |
| **ZIP entries per Office file** | 10,000 |
| **Decoded pixels per image** | 50,000,000 pixels |
| **Inspected pages per PDF** | 1,024 pages |
| **Stored cells per XLSX** | 100,000 (stored cells only, skipping empty gaps) |

## Work tools

### Explore project and Edit files

Connect a Workspace and enable **Tools → Explore project** to allow read-only exploration for that conversation. The switch stays active across replies and restarts until you turn it off, change or disconnect the Workspace folder, or change **Automatic reading** options (new chats start with **Tools** off). Regeneration uses the active selection.

Enable **Tools → Edit files** to let the model select UTF-8 text files to edit, create, delete, or rename within existing folders on a fixed local NTFS drive on Windows. The same conversation and reset rules apply. **Explore project** stays on while editing is enabled and returns to your previous choice when you turn editing off. Review each change or group before approving it. Approval writes directly to the Workspace.

Helios can retain complete original files and their security metadata locally in `data/work_runs.sqlite3`. Protect this database and its backups as you would the project files. Undoing turns without reverting files preserves both the current Workspace files and the retained originals. Regenerating a reply can release saved copies from the previous branch while leaving Workspace files unchanged. Deleting a conversation can also free saved copies. Helios keeps records needed for recovery and any deleted files still available for restoration.

- **Asking efficiently**: Include the Workspace-relative path when reading a specific file, or give a filename (or partial terms, such as `script` or `scrp` under `static/`) to search allowed folders. Subsequent turns can cite saved observations, or re-enable **Explore project** (or attach the file) to read current contents.
- **Tools → Settings**: **Apply** sets defaults for new runs across chats until you reload the page. Resumed runs keep their original settings. All fields in **Run limits & targets** are optional. The model call limit includes the final answer call. Helios checks active time and cost targets between steps. Memory summaries have separate limits and accounting.
- **Read approval**: **Automatic** is the default. With **Ask before each read**, the run waits at each eligible folder listing, search, or file read. Review the action and its scope next to **Work process**. **Approve read** authorizes that action once. **Deny read** skips it and the remaining actions in the same model response, then continues if the earlier evidence is still valid. **Discard run** ends the attempt. The pending decision survives reloads and the composer stays locked until the wait ends. If the target changes before dispatch, review the updated decision before approving again. The waiting time is excluded from active time.
- **On Workspace changes**: When earlier results become outdated, **Refresh evidence** (the default) rechecks affected sources and continues. **Pause for review** waits for you to resume. **Ask before each read** requires this pause. Resume then refreshes only the overview and each new read requires approval. With **Edit files**, a conflict that prevents an approved change from starting also pauses work. Choose **Refresh and replan** to let the model reconsider verified unexecuted changes within the same refresh limit. New proposals require fresh approval.
- **Automatic refresh limit**: Set a positive whole number of automatic refreshes per run (default 1). If another refresh is needed after the limit, work pauses and **Work process** shows the count and limit. **Resume** refreshes once without using or resetting the automatic allowance. Automatic refreshes and manual resumes can both lead to additional paid model calls.
- **Stop**: Ends further work while keeping incurred usage and saved records.

### Pause, resume, and model handoff

Select **Pause after current step** to stop after the in-flight model call or tool step finishes (**Pause requested** continues accumulating work and usage until that boundary, or completes normally if the final answer arrives first). Once **Paused**, Helios releases connections and the Workspace. Saved pauses survive restarts for up to 24 hours and never restart paid work automatically. While paused:

- **Locked controls and Resume**: Sending, undoing, regenerating, attachments, **Tools**, and Workspace context stay locked in that conversation while other chats remain usable. The composer's primary button becomes **Resume** (opening a confirmation dialog before paid work resumes, or disabled if the run cannot be resumed). Use **Discard run** to abandon the checkpoint and unlock the composer while preserving your draft.
- **Automatic evidence check on Resume**: Before resuming, Helios verifies the conversation branch, connection, memory permission, Workspace, and attachments. If Workspace changes invalidated saved results, Helios can refresh the overview and reread affected scopes in a new segment of the same run (or keep the run paused if a safe refresh is not possible). Evidence is rechecked before model calls and before saving the final answer.
- **Model handoff**: You can choose a different model in **Conversation model** while paused without clearing the checkpoint. **Resume** then opens the **Continue with a different model?** dialog (with **Change model & resume** to confirm) showing the current and target models, target host, shared context, and cumulative usage. The new model receives the original request, completed model messages, and saved tool results with prior reasoning excluded, reconsiders unexecuted tool requests, and applies the target profile's memory policy, input budget, output limit, and pricing. If the initial switch fails, the original paused checkpoint remains intact while attempted calls may still incur costs.

### Work process and results

Runs with actual tool activity show **Work process** above the model answer or **App work result**:

- **Live progress and timeline**: When tools are selected, progress begins as ordinary status (staying as **Reasoning summary** alone if no tool is called), then promotes to **Work process** on the first tool call. During long calls, the header shows live counts (files checked for filename searches; bytes processed for text searches and file reads) until completion. Expanding **Work process** pages through model calls (with public summaries, visible updates, per-call usage, and per-call **Details**) and tool steps.
- **Saved result inspection**: **Open saved result** shows the file or folder, requested and returned ranges, and whether EOF or more results remain. Continuous reads in the same revision merge cleanly, search views separate matches from snippet starts, and long lists scroll inside keyboard-accessible regions. **Result details** shows exact revisions, line/column/byte positions, and omissions, while **Original result (JSON)** preserves the stored payload without rereading current files or fetching extra results.
- **Saved proposals**: When a run has a published Workspace proposal, **Review proposal** opens its saved revision. The diff shows the original and proposed line numbers, additions and removals, and the line ending on each row. Hover over the file path for the full path, or over the saved time for its time zone. Opening the read-only review checks whether the target and conversation still match. Changed or unavailable targets and historical proposals retain the saved diff for reference.
- **File change review**: Open **Review changes** next to **Work process** to check the operations and paths in execution order. Creations, edits, and deletions show the changed lines or identify an empty file. Renames show both paths. Closing the dialog leaves the decision pending.
- **Approval and results**: **Approve changes** covers the entire list. Helios applies verified changes to the Workspace in order. If work stops midway, earlier changes remain. **Deny changes** skips the list and any remaining actions in the same model response. Expand each file action under **Work process** to check its actual outcome. **Open saved result** shows the original review when retained. If a group was discarded or expired before a decision, **No decision recorded** identifies its read-only review.
- **Workspace changes**: If Helios detects a Workspace change when you open the review, **Reassess changes** lets you ask the model to reconsider. Confirming skips the entire proposal and remaining actions in that response. Additional charges may apply. Earlier writes remain in place and new proposals need fresh approval. Reopen the review to check for changes made while it was open.
- **Non-adopted runs and App work result**: Unadopted runs and failed regenerations appear independently with verified original questions, while older unlinked records move under **Other runs**. Attempts without a final answer show **App work result** (never stored as an assistant message or replayed to the model), distinguishing call limits, time or cost targets, missing cost records, input checks, cancellation (**Stopping** until cleanup finishes), app interruption, local tool startup/timeout errors, and Provider errors. Follow-up actions include **Review limits & targets** and **Prepare new request**, which copies a verified question into the composer with **Explore project** enabled without auto-sending.
- **Footers and history retention**: Completed tool-assisted answers and **App work result** rows use the shared response footer showing call counts, combined tokens, active run time (excluding paused time), estimated cost, and **Details** (missing usage stays unknown rather than `0`, governed by the usage display settings). Reopening a conversation restores its runs and pages; deleting a conversation hides its UI/API activity while preserving original run storage and the separate usage ledger.

### Recovering a Workspace write

An approved Workspace edit can be interrupted before Helios can confirm what was written. For example, the app may close after moving the original, or another program may create a file at the same path before Helios places the replacement. Helios rechecks unfinished writes at startup.

When the result is still pending or requires recovery, expand the affected file action in **Work process** and select **Review recovery**. The available actions depend on what Helios can verify.

- **Recheck write** checks the files again and updates the recorded outcome.
- **Restore original** returns the verified original when its path is vacant. If another file occupies the path, both files are kept.
- **Lift write restriction** keeps the current state and allows future writes. Check every listed path, including both paths of a rename. Helios keeps retained originals and removes a verified temporary creation file when indicated.

To reverse confirmed edits from a saved turn, see [Undo to a message](#undo-to-a-message).

## Storage

### Storage usage

View local file sizes under **Settings → Storage → Storage usage**, measured the first time you open the Storage tab after opening **Settings** (choose **Refresh** to re-measure while keeping prior numbers visible). Category bars show shares of the measured total; partial measurements count only verified files, and **Not measured** categories have no share. Measurements cover app-managed files rather than estimating reclaimable disk space; see [Storage usage](architecture.md#storage-usage) for exact categories.

### Storage cleanup

Under **Settings → Storage → Storage usage → Review cleanup**, select **Cache**, **Settings & profile backups**, **Older conversations** (before the chosen date in the **App timezone**), or **Attachment copies**. You can select up to 100 items across pages and confirm with **Remove selected** (refreshing or changing filters clears selections, and protected items explain why). Deleting attachment copies keeps original files, while deleting conversations removes saved memory summaries and keeps recorded usage.

### Storage diagnostics

Choose a check under **Settings → Storage → Storage diagnostics**:

- **Run basic check**: Inspects settings, profiles, conversations, and individual databases while Helios is open; select **Stop check** to cancel it.
- **Run deep check**: Requires starting Helios with `python app.py`. After confirmation, Helios finishes active requests, shuts down briefly to verify attachment contents and cross-store links, and restarts automatically while your browser tab watches for results.

**Basic check** and **Deep check** show their status and timestamp in **App timezone**. Expand rows with findings to inspect problems, deferred checks, and affected paths; saved reports survive refreshes and restarts.

### Attachment recovery

When diagnostics find missing or damaged attachment copies (under `python app.py`), select **Attachment recovery** in **Storage diagnostics**:

1. Use **Browse** or enter the absolute path to a Helios backup folder on the server computer, then select **Preview recovery** (**Use saved preview** resumes an existing reusable preview for the same folder).
2. Review **Recovery preview** and expand **Attachment details** to inspect verified and unresolved copies (**Back** changes backup folders, and **Start a new preview** re-runs verification if needed).
3. Choose an existing **Output folder** outside both the active storage and backup trees, select **Create recovery copy**, and confirm **Create copy**. Helios restarts to apply repairs into a separate copy, reopens with active storage, and displays the copy path and **Verification details**.

You can close the dialog while jobs run and reopen progress or results via **View recovery progress** and **View recovery result**. If Helios cannot start, use [standalone diagnostics](architecture.md#standalone-diagnostics) and [offline attachment recovery](architecture.md#offline-attachment-recovery).

## Usage and costs

Open **Settings → Usage & costs** to inspect recorded tokens, timing, and estimated costs. Use **Per-response usage** and **Conversation usage footer** (both **On** by default) to control chat-view displays. Under **Recorded usage**, filter by **Scope** (**This conversation** or **All conversations**), **Call type** (**All calls**, **Chat**, **Regeneration**, **Memory summaries**, or **Legacy replies**), and **Period** (**All recorded**, **Today**, **Last 7 days**, or **Custom range**), then inspect **Token breakdown**, **Usage and coverage details**, **Daily totals**, and **Call history**. Usage counts reflect Provider-reported tokens (distinguishing missing usage from `0`), and reasoning tokens are not added to output a second time.

Configure rates under **Settings → Connections → profile → Token pricing** in USD per 1M tokens for standard, cache read/write, and long-context tiers alongside **Threshold breakpoint** (default `272,000` tokens). Leaving a standard rate blank marks it unknown (`0` means free), while leaving a long-context rate blank falls back to its standard rate; partial or invalid pricing is flagged inline. Costs are local estimates from call-time prices and reported usage, not Azure invoices or account credits, and the separate usage ledger survives conversation deletion.

## Appearance and regional settings

Open **Settings → General → Appearance & regional settings** to customize the browser interface:

- **Interface font**: Switch between **Default (Pretendard)**, **System font**, and an **Installed font** on your computer (code blocks keep their monospace font).
- **Text size**: Scale interface and message text among **Small (90%)**, **Default (100%)**, **Large (110%)**, and **Larger (125%)**.
- **App timezone**: Choose **Browser timezone** or a specific timezone for timestamps, daily usage totals, and date filters.

**Theme** (**Dark**) and **Interface language** (**English**) are currently fixed.
