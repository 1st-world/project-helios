Language: ***English*** | [한국어](usage.ko-kr.md)

[README](../../README.md) · ***Usage*** · [Architecture and storage](architecture.md) · [API](api.md)

# Detailed usage guide

Detailed behavior for Helios `0.6.0-alpha`. Start with the root README for installation and basic workflows.

## Your first connection

1. Open **Settings → Connections → New profile**.
2. Enter a descriptive **Profile name**, the actual **Deployment name**, the **Foundry endpoint**, and an **API key**.
3. Select **Save changes**. The first profile becomes the default for new chats. Use **Set as default** in the list to change it; the **Default** badge identifies it.
4. Choose the profile for this conversation's next response in the composer's **Conversation model**, then send a message. Basic chat does not require model capacity, pricing, or memory configuration.

Model selections are saved per conversation and restored when reopened. A new chat captures the default when its draft opens; later default changes leave existing conversations and already selected drafts unchanged. Editing a profile in Settings is separate from choosing the new-chat default.

Sending while a model selection is saving waits for confirmation. After a failed save or a change from another tab, Helios checks the current selection and keeps the question draft without resending it. If Helios cannot verify the selection, choose **Reload selection** in **Conversation model**. Deleted selections show **Unavailable model** without automatically substituting another profile. Attachment checks also use this conversation's selected model and settings.

Enter the resource or Foundry project API base used to call the Deployment. Project endpoints containing `/api/projects/<project-name>` are supported, including bases with `/openai/v1/` already appended. Use the API base rather than an individual `/responses` operation URL, an Azure Portal page, or an Azure Resource Manager management URL.

```text
https://your-resource.cognitiveservices.azure.com/
https://your-resource.services.ai.azure.com/openai/v1/
https://your-resource.services.ai.azure.com/api/projects/your-project
```

The project path is retained. The app appends `/openai/v1/` when needed, then calls `responses` beneath that base. See [Endpoint handling](api.md#endpoint-handling) for URL construction and official references.

**Deployment name means the name deployed in your resource, not the model's catalog name.** Saving a profile stores connection information locally. Actual API compatibility and permissions are checked when a request is sent.

[profiles.example.json](../../profiles.example.json) illustrates the storage format. Its model names, deployment names, and prices are examples; enter the information and rates for your actual deployment. You can create new connections in the UI.

## During response generation

After you select **Send**, a compact indicator shows the current phase and elapsed time. It distinguishes preparation, waiting for the model, receiving text, and finalization, and remains visible until completion. Preparation can be stopped, and duplicate sends are blocked. Cancelling preparation before submission restores the original question without overwriting another draft. **Stop** requests cancellation; exploration confirms its saved terminal state before showing the cancelled result.

When preparing a reply starts a separate summary call, the indicator shows **Generating memory summary · Additional model call**. This call may incur charges. When earlier messages are available, **Waiting for model** shows **Using conversation memory** for a saved or newly generated summary, or **Using original history** when the request uses the original messages. Stopping during memory preparation restores the question if the reply has yet to start and retains any reported usage.

Stopping while waiting for Workspace or attachment preparation immediately cancels the pending send; shared preparation continues independently. After submission, the UI confirms request cleanup and reloads the saved conversation before enabling input. Confirmation waits up to 10 seconds; a timeout or connection failure is disclosed while server-side duplicate-request protection remains active. If a new chat is stopped before its start event, the app recovers the saved conversation through the Workspace draft and restores the question. An answer saved before cancellation takes precedence.

For an ordinary response, received text and public summaries remain available as explicitly incomplete output in the current view. This temporary output is removed when reopening the conversation or sending the next question, and is excluded from saved answers and follow-up input. Cancelled regeneration preserves the previous answer. Cancellation does not subtract reported usage or costs; calls without final usage remain unknown rather than zero. The rightmost **Send** button becomes **Stop** in the same position during generation. Stop ends the request. Work tools runs also offer **Pause after current step** to its left.

Selecting Work tools first shows ordinary response progress and public summaries. A reply that finishes without a tool call keeps only Reasoning summary, with no empty section when no public summary exists. The first actual tool call promotes the view to Work process for listing, search, and read operations. **Work process** combines public summaries, model updates, and tool steps in call order. It opens by default during generation and folds once when the final answer begins; you can reopen it afterward. Progress reflects observed app events rather than estimated completion, remaining time, or private model reasoning. Elapsed time includes waiting for this request and can differ from saved response/run duration or billable time.

## Reasoning summary

For a supported deployment, choose **On** under **Settings → Connections → profile → Context & memory → Input & output → Reasoning summary** to request public reasoning summaries. Both new and existing profiles default to **Off**. Support is not inferred from deployment names or reasoning-token counts. On requests `summary: "auto"` from the provider; unsupported requests follow existing error handling without an automatic retry that removes the option. This setting does not apply to separate conversation-memory summary calls.

When a public summary arrives, **Reasoning summary** opens by default above the answer and shows its streamed content. The status, elapsed time, and disclosure share one header. It folds once when the final answer starts. A manual collapse during generation is respected, and reopening after the final-answer transition is also preserved. When a tool is actually called, Explore project combines each call’s public summaries, visible model output, tool steps, saved-result actions, and per-call usage inside **Work process** in call order. Before tool-call classification is complete, exploration model output appears in the progress record; confirmed final output moves into the answer area without duplication. Copy content includes only the answer. Long records scroll internally, and saved records start collapsed. Ordinary replies without a summary have no empty section.

## Context usage

Open **Context usage** next to **Conversation model** to see the estimated input for your next message. The estimate includes your draft and selected attachments, applicable history and saved memory, eligible attachment copies and tool observations, the Workspace overview, app instructions, and enabled tool definitions. It refreshes about 1.5 seconds after you stop typing; opening the popover requests an immediate refresh. Preparing the request after **Send** can change the input, for example by generating a memory summary.

**Declared maximum input** supplies a limit for the percentage on its own. **Declared context window** needs an applicable **Output limit** or **Declared maximum output** to yield an input limit. If both methods yield a limit, the ring uses the smaller one. With only a context window configured, the popover shows a token count. **Input budget** and **Input check** govern preflight. See the [Context usage estimate API](api.md#context-usage-estimate-api) for the calculation.

During generation, the ring shows the estimate for each model call, including Work tools follow-ups. It updates to the Provider's reported input count when available for that call. After the reply, it estimates the next message. **Conversation usage** shows totals across calls.

While paused, the ring estimates the input for resume with the selected model. The same model uses completed tool results, and pending results can add to the next call. Selecting another model shows the estimate for its handoff input.

## Input, output, and memory settings

**Settings → Context & attachments** contains app-wide settings. **Connections → profile → Context & memory** contains profile settings. A profile can replace the app's input budget and Input check mode. For output, the smaller explicit app or profile limit applies. Saved changes apply to new requests.

**Saved effective policy** shows the current profile policy. When you edit its context settings or start a new profile, **Draft effective policy** shows what would apply using the last saved app settings. The card identifies the source of the input budget, Input check, and output limit.

Each request pins its selected connection, model, pricing and policy at the start. Changing the active selection, adding/editing/deleting another profile, renaming a profile, or saving identical values does not revoke that request's memory summary or resumed work. Changes to the pinned profile's actual request settings, or its deletion, revoke only that profile's authorization. Restoring values or turning memory back on does not revive previously revoked work. Shared app policy changes retain validation that revokes existing requests across profiles.

### Input and output

| Setting | Fresh-install default | Meaning |
| --- | --- | --- |
| Input budget | No input limit | No local input token budget is set. |
| Input check | Warn | When an input budget applies, estimates above the selected limit produce a warning and the request continues. |
| Output limit | Provider default | `max_output_tokens` is omitted. |
| Conversation memory | Off | Original conversation history is used without automatic summaries. |
| Deployment information | Unknown | Model capacity is not inferred or looked up automatically. |

**Custom budget** sets an estimated input token allowance. **Warn** allows requests above the allowance, **Block** rejects them locally, and **Off** skips input budget checks. Explicit output limits, attachment checks, and memory settings still apply when Input check is Off.

An output limit applies to replies and summaries, including reasoning tokens. **Declared maximum output** records capacity information and is separate from a user output limit. Entering deployment information alone does not activate a chat input budget or output limit.

Policies imported from older versions may show **Previous policy** under **Input budget**. The previous rules apply until you select and save a current budget policy. If a profile inherits the previous app policy, review the app's **Input budget** or choose a policy for that profile.

### Conversation memory

Memory optionally summarizes older conversation text and uses the summary in later requests in place of some original text. This makes **additional paid API calls**. Saved original messages remain intact.

1. Enter verified capacity in **Declared maximum input** or **Declared context window** under the profile's **Deployment information**.
2. If you declare a context window size, make sure **Summary output headroom**, an effective **Output limit**, or **Declared maximum output** is available.
3. Select **Conversation memory → On**, check generation readiness in **Draft effective policy**, and save. Missing capacity information prevents new automatic summaries. Permitted saved memory can still be used.

Memory planning uses the first available headroom value in the order listed above. If you enter a context window, headroom is required even when you also enter a maximum input. Memory uses the smaller of the maximum input and the window minus headroom when both are available. With only a maximum input, memory plans from that value and shows shared input/output capacity as unverified. **Summary output headroom** applies only to memory planning.

Choose app-wide behavior under **Settings → Context & attachments → Memory summaries**.

| Setting | Default | Meaning |
| --- | --- | --- |
| Use saved summaries | On | Use permitted saved memory with recent messages. Off sends original history and preserves saved memory and other settings. |
| Generate summaries | On | Allow new automatic summaries. Off keeps permitted saved summaries available. |
| Background checks | On | Check after completed replies when generation and saved-summary use are active. Off leaves foreground generation available. |

Turning Use saved summaries Off disables the dependent generation and background switches without changing their choices. Turning Generate summaries Off disables background checks. Numeric limits remain editable for future use and explicitly requested one-time summaries. The app loads a saved trigger of `0` as-is. Explicitly turning Generate summaries On switches it to Automatic. Numeric edits alone do not enable generation or saved-summary use.

Profile-level Conversation memory permission remains required. Generation and background switches do not revoke already prepared saved-memory input. Disabling saved-summary use rebuilds unsubmitted requests with originals and stops tool runs that already submitted memory before further actions. Already charged summary results are discarded if their generation permission is revoked before adoption; their usage remains recorded. Explicit one-time recovery retains its separate, request-bound grant and never enables automatic background checks.

When a background check starts a summary call, **Updating conversation memory** appears above the composer for that conversation. You can keep typing and sending messages. **Memory updated** appears briefly after Helios saves the summary. If the result cannot be saved or used, the notice indicates that the memory was not updated. Call status and reported usage are available under **Usage & costs → Call history**.

**Summary tuning** section contains the thresholds and limits for summary generation. The table lists their initial values.

| Setting | Default | Meaning |
| --- | --- | --- |
| Summary work budget | 262,144 tokens | Estimated input budget per summary call, also bounded by declared deployment capacity. |
| Summary trigger | Automatic | Uses 90% of the declared input allowance. A custom trigger is bounded by that allowance while Settings retains its saved value. Use Generate summaries to pause new summaries. Settings can still read a saved trigger of `0`. |
| Recent history target | 65,536 tokens | Preferred amount of recent original text to retain, bounded by half the post-summary input target. Complete turns are preserved, so this target can be exceeded. |
| Summary call limit | 8 | Maximum API calls allowed in one summary operation. |

Once input exceeds the trigger, foreground and background preparation plan one older prefix using a soft input target of 20% of that trigger: 18% of the declared input allowance in automatic mode. Half of this target is allocated to recent originals and half to summary text. Fixed instructions, the current question, Workspace, attachments and tool definitions can reduce the recent-history target further. The newest complete turn remains intact even when this makes the target unattainable. The selected input check still decides whether the resulting request can proceed.

The summary-text target is also bounded by one quarter of the per-call summary input allowance, available output headroom, explicit output limits and declared maximum output. Length guidance prefers the shortest summary that preserves required information, exact identifiers and source limits. The token budget is not a quota to fill; a longer summary is allowed when required to avoid information loss. Complete beneficial summaries are not locally truncated. These ratios are Helios planning heuristics awaiting real-model quality validation, not Provider limits or universal defaults. **Saved effective policy** shows deployment-specific targets; the existing API output cap is unchanged.

Missing a soft target does not start another summary pass. A planned prefix can still require multiple calls to transport long history or recover from a summary context-limit rejection, within Summary call limit. When valid memory is already saved and input still fits the declared allowance and any blocking input limit, a refresh waits until newly eligible original history reaches the summary-text target. This prevents rewriting large memory for a small new prefix. Initial compaction and requests exceeding those input limits do not wait for that amount of new history; crossing the summary trigger remains required.

Recent-history size includes retained observations from completed Work tools runs. Automatic summary candidates are adopted only when they reduce the assembled input; candidates that keep or increase its size are discarded. Calls already made remain in usage totals.

### Token estimation

Local estimation uses a verified `o200k_base` vocabulary when available. Otherwise, **Script-aware estimate** aims to avoid undercounting text relative to that vocabulary. It starts with the UTF-8 byte count and reduces it only for verified merges, such as those in groups of ASCII digits and some Hangul syllables. When replaying text tool calls and results, Helios counts the tool names, arguments, and result text with an allowance for request framing. Request framing and image/PDF counts are approximate. Estimates can differ from the Provider's actual token and billing usage.

On the computer running Helios, open **Settings → Context & attachments → Token estimation**. Select **Download vocabulary** if the file is missing or **Repair vocabulary** if verification failed. Helios shows how much it has received and the total when the source provides it, then verifies the download before installation. New requests use the vocabulary immediately, and it remains available offline. The download makes no model API calls.

To install the vocabulary from a terminal, use the following command for your operating system.

**Windows**

```powershell
.\.venv\Scripts\python.exe -m services.token_estimator --download
```

**Linux or macOS**

```sh
./.venv/bin/python -m services.token_estimator --download
```

The app downloads the vocabulary only on request. The profile's **Saved effective policy** shows which method it uses for its input estimate.

### Errors and retries

Helios does not automatically reduce input, switch APIs, or retry after a provider rejection. Error notices offer ways to review the question, attachments, connection, and usage. Known usage is retained for failed, incomplete, and cancelled calls. A request with unreported usage cannot be assumed to have cost $0.

When "Summarize once & retry…" is available after a context-limit rejection, review the call scope and cost notice before explicitly starting it. The summary applies only to that retry and does not enable automatic memory. An unsuccessful regeneration does not replace the existing reply or following conversation branch.

## Workspace and attachments

New chats start with **no Workspace selected**. You can chat without a folder. The first message saves the folder selection with its conversation. Reopening a saved conversation restores its own Workspace connection, including after restart. Older conversations without connection metadata remain folder-free.

Use **Workspace** to select or disconnect a folder on the computer running the app. **Browse** beside the **Workspace folder** heading opens a Tk folder dialog and becomes **Stop** during selection. Stop cancels only folder selection, preserving the draft path and open modal. If the native picker is unavailable, enter an absolute path manually. **Apply** saves changes only to the current conversation; other conversations' folders are unaffected. While a chat response is running, use the composer's **Stop** and wait for cleanup before changing or disconnecting its folder.

No default Workspace folder is created automatically. A saved folder that was moved, deleted, or cannot be accessed is shown as **Unavailable**. Choose an existing folder or disconnect it in Workspace. Plain chat without project input remains available.

Connecting a folder checks its path and exclusion-policy status without creating files. Preparing a message in a connected conversation automatically includes a small overview of the project name and top-level files and folders. There is no separate structure-sharing toggle. Expand **Workspace → Preview context** to inspect the overview. It includes at most 32 direct entries and 8 KiB in total; bounded listing work can also leave partial coverage. The **Automatic reading** options, `.heliosignore` and protected boundaries also apply to Work tools that read the Workspace.

The overview refreshes for each new message and regeneration request, then stays fixed across subsequent model calls within that request. It is included in input estimation and budget checks. One-time summary recovery reuses the failed request's overview. The overview does not recursively traverse subfolders or automatically send file contents or absolute host paths. Explicitly select supported **Work tools** or attach files for additional structure and contents. Disconnecting a folder does not remove project information already mentioned in conversation history or memory.

Versions containing this exclusion-policy change **apply the new defaults to existing conversations too**. Hidden paths and `.gitignore` matches were previously excluded automatically; both filters are now optional and default to off, so automatic reading may include more paths. Review **Workspace → Automatic reading** and the root `.heliosignore`. An absent file means no custom exclusions; there is no automatic file creation, rule import or separate transition procedure. If a Paused checkpoint from the previous policy fails current validation, discard that run and prepare a new request. Saved conversations, work results and usage records remain available.

**Attach → Add files** opens the native file picker on the **computer running Helios**, like Workspace Browse. A connected Workspace supplies the starting folder; selecting a Workspace is optional. Files inside and outside it follow the same attachment-copy flow. File selection in the current UI requires an available native picker.

**Selected files** lists filenames and available file metadata. Long selections scroll within the list. Choose **Attach files** to check the selection locally and apply it. File-specific warnings and errors appear on the affected rows, with focus on the first affected file. Picker progress and selection-wide check results share the status area below the list. Choose **Attach anyway** to proceed after reviewing warnings. A blocking error disables **Attach files** until the selection or relevant settings change. The full message and model compatibility are checked when you send.

Cancel, the close X, backdrop clicks, and Escape ask before discarding unapplied changes. **Add files** becomes **Stop** during native selection. Closing the dialog waits for the picker to stop before checking for unapplied changes. Cancelling or failing a new selection preserves the previous selection, and Helios discards copies from an incomplete batch.

Attachments belong to the message you send. Once Helios saves that message, the files appear on it and the next message starts with an empty attachment selection. If sending fails before the message is saved, the selection stays in the composer. Reopening the conversation shows its sent attachments on their messages. Later changes to the original file or Workspace leave those copies intact.

While a message remains in the original history sent to the model, Helios can restore its UTF-8 text or extracted Office content from the local copy. The current question and its selected files take priority. Helios includes each older copy at most once, starting with the most recent messages, within the estimated input and local file limits. The reply notice identifies earlier attachments skipped because of limits or unavailable copies.

When memory covers a message, later requests that use that summary carry the facts retained in the summary. The summary is built from the conversation text and saved work results. The sent files remain visible on their messages.

Use **Use in next message** to send an earlier file explicitly, for example after summarization or to include an image or PDF. Helios opens **Attach files** with the same copy and keeps files already selected for the next message. You can add new files and check the combined selection. Editing and regenerating a sent message use its saved attachments and keep the next-message selection separate. If a saved copy is unavailable, you can attach the original again in a new message.

In **Storage cleanup**, you can remove an unreferenced copy during its upload grace period. Saved messages, open drafts, and active or paused work protect the copies they reference. Sending the same copy again links both messages to that copy.

Workspace path references in older conversations still point to the original Workspace connection. If that connection is unavailable or changed, the attachment is marked **Unavailable**. To use the file in a new message, choose it through **Add files**.

### Supported attachment formats

| Format | Content sent to the model |
| --- | --- |
| UTF-8 text | The text read from the file. UTF-8 BOM is supported. |
| PNG, JPEG, WebP, static GIF | Original image input after local checks. Animated images are unsupported. |
| PDF | Original file input after local structure and page checks. Local text extraction is not required. |
| DOCX | Body text in order, with heading levels, nested lists, and table cell positions. Headers and footers are labeled separately. |
| XLSX | Stored cells by sheet and address, including formulas and any saved results or errors. |
| PPTX | Slide text and tables, including those in grouped shapes, plus speaker notes, picture alt text, and saved chart data. |

Office extraction reads text and saved data. Provide a PDF or image for visual content or layout. Encrypted documents and unsupported binary formats are rejected. The actual deployment determines image and PDF support.

XLSX formula results and PPTX chart values come from the saved file and may be out of date. The attachment check counts missing formula results and saved errors in XLSX files and flags unavailable or unsupported chart data in PPTX files.

### Local file limits

Adjust these in **Context & attachments → Attachment resource limits**. **File selection** covers file count and original bytes. **Local processing** covers reading and extraction. The provisional defaults apply locally, independently of model capacity and provider limits. Runtime and decoder protections may impose lower limits. Actual memory use and processing time vary by file.

| Item | Default |
| --- | --- |
| Files per selection | 50 |
| Original bytes per file | 49,999,999 bytes |
| Combined original bytes per selection | 49,999,999 bytes |
| UTF-8 text read or extracted per file | 4,194,304 bytes (4 MiB) |
| Combined expanded ZIP bytes per Office file | 134,217,728 bytes (128 MiB) |
| ZIP entries per Office file | 10,000 |
| Decoded pixels per image | 50,000,000 pixels |
| Inspected pages per PDF | 1,024 |
| Stored cells per XLSX | 100,000 |

The XLSX cell limit counts only stored cells and skips gaps between them.

Oversized file content causes a selection error instead of being silently truncated. Extracted content, transmission serialization, and concurrent work can consume substantially more resources than the original file sizes suggest. Cancellation is cooperative; an individual parser or filesystem call may not stop immediately.

### Explore project

Connect a Workspace and turn on **Tools → Explore project** to allow read-only exploration in this conversation. The switch stays on across responses and is restored when you reopen the conversation or restart the app. Turn it off at any time between requests. Each new conversation starts with Tools off. Changing or disconnecting the Workspace folder, or changing its **Automatic reading** options, clears the selection. Regeneration and responses after message edits use the current selection.

When asking to read a specific file, include its Workspace-relative path if you know it. With a filename alone, Explore project can search allowed folders for an exact name. If the spelling is uncertain, the model can choose a likely folder and search for alternate names or literal fragments in one pass. For example, it can search `static/` for `script` or `scrp`. The model can ask which path you meant when several matches are plausible.

Follow-up answers can use saved results as historical evidence. If **Explore project** is off, turn it on or attach the file to inspect current contents.

**Tools → Settings** separates run limits and targets from Explore project's read scope and exclusions. Limits and targets currently apply only to Explore project. The model-call limit includes the final answer call; active time and estimated cost are targets checked between steps, not interruptions of in-flight calls or billing caps. All fields are empty by default. Only **Apply** updates request settings, which remain across new chats and Workspace changes until the page is reloaded. **Cancel**, X, Escape, and backdrop dismissal ask before discarding unapplied edits. Use the conversation's tool switch to enable exploration. Settings are read-only during response generation. Memory summaries follow separate settings and accounting. **Stop** ends further work while retaining records and costs of calls already made.

**Pause after current step** lets the current model call or tool finish before pausing. Work and costs continue during **Pause requested**. If the final answer finishes first, the run completes normally. **Paused** closes the Provider and MCP connections and releases the Workspace. With the same model, **Resume** continues the run with the prepared input, completed results, and pending tool requests. Model calls, costs, and active time remain cumulative. Paused time is excluded from the time target.

Before resuming, Helios checks the conversation branch, connection, memory permission, Workspace, and attachments. If a file edit changes the saved evidence, Helios can refresh the Workspace overview and reread the affected scopes in a new segment of the same run. The original question and cumulative usage stay with the run. If Helios cannot prepare a safe update, the run stays paused. During resumed work, Helios rechecks the evidence before model calls and before saving the answer.

While a run is paused, the conversation blocks new messages, edits, and regeneration. The message field, attachments, **Tools**, and Workspace context are locked. You can choose a model in **Conversation model**. The rightmost button becomes **Resume**, with the selected model in its accessible label and tooltip. It opens a confirmation dialog and is disabled if the original question cannot be verified or Resume is unavailable. To start a new request with the current Workspace, use **Discard run** to clear the checkpoint and unlock the composer. Helios keeps the draft, and other conversations and new chats remain available.

A saved pause lasts up to 24 hours and survives an app restart. Paid work resumes only on user confirmation. Disconnects, Provider or MCP errors, and app exits during an incomplete step end the attempt. Completion, stop, expiry, conversation deletion, or confirmed invalidation releases the saved resume input and its attachment holds. Recorded work and usage remain available.

Tool-assisted answers show the model and creation time in the same footer as ordinary answers. Their usage summary covers all model calls in that response: call count, combined tokens, elapsed run time, and estimated cost. **Details** explains the breakdown and aggregate scope. Active time includes model and tool work and excludes paused intervals. Incomplete records show only known values; missing data is not treated as `0`.

**App work result** presents attempts without a final answer in independent response rows with the same width as model answers. Its label and icon identify app guidance; it is neither stored as an assistant message nor added to conversation input. Profile, run start time, usage, and **Details** share the answer footer component. The result guidance distinguishes model-call limits, time/cost targets, missing cost records, local input checks, request cancellation, app interruption, and Provider errors. For a local tool failure, it shows the cause when known, such as a startup failure or a tool call timeout. After Stop, **Stopping** remains until cleanup and the saved terminal state are confirmed. Recorded activity and incurred usage remain available. Follow-up actions open the relevant limits, connection, input budget, Workspace, or usage view. **Review limits & targets** opens current applied settings; only the relevant target value appears in outcome guidance when a limit stops the attempt.

When the original question can be verified, **Prepare new request** asks for confirmation, copies it into the composer, and selects Explore project. Review the current Workspace, model, attachments, and applied limits, then press **Send** to start a new request. Preparation neither resumes the saved attempt nor sends automatically, and warns before replacing another message draft. Unmatched older records direct you to write a new request in the composer.

During a long tool call, the **Work process** header shows the latest count for that call. Filename searches show files checked. Text searches and file reads show bytes processed. Counts appear as work proceeds and clear when the tool call ends.

For runs with actual tool activity, **Work process** appears above model answers or app work result guidance. Attempts without a final answer occupy independent response rows linked to verified original questions. A failed regeneration follows the retained successful answer. Older records without a current message match remain under **Other runs**. Expand a record to page through public summaries and model updates grouped by call, tool steps, and per-call usage. Each call's **Details** is separate from the response aggregate; unadopted attempts show their profile, run start time, and run totals in the shared footer. Outcome guidance and follow-up actions are not repeated inside collapsed activity. Expanded state and loaded activity pages survive rerendering the same conversation. **Open saved result** prioritizes the file, requested and returned ranges, and whether EOF was reached or more results remain. Read fragments with continuous byte and line/column positions in the same file revision appear as one text block. Search results distinguish match positions from snippet starts, and folder results list returned files and folders. Long folder listings, search matches, multiple read ranges, and technical details each scroll within a bounded, keyboard-accessible region. **Result details** contains revisions, exact line/column/byte positions, and omissions; **Original result (JSON)** preserves the saved output. The view does not reread current files, represent partial coverage as the whole project, or fetch additional results automatically. Private model reasoning is not returned to the browser. The response-usage display preference controls response totals, unadopted run totals, and per-call usage.

Failed, cancelled, interrupted, and replaced runs remain available. Completed runs outside the current answer branch are labelled and never automatically adopted. Reopening a conversation restores its history; older runs and steps are paged. Conversation deletion does not automatically erase original run content or the separate usage ledger, but deleted conversations' activity cannot be opened through the UI/API.

## Storage usage

View local file sizes under **Settings → Storage → Storage usage**. Helios measures them the first time you visit the Storage tab after opening Settings. **Refresh** measures again while keeping the previous result visible. Bars show each category's share of the measured total. In a partial result, only counted files contribute to the total and shares. A category marked **Not measured** has no share.

The measurement includes app-managed files such as conversations, attachment copies, and migration backups. It does not estimate how much disk space a cleanup would free. See the [measurement scope](architecture.md#storage-usage).

### Storage cleanup

Choose Cache, Settings & profile backups, Older conversations, or Attachment copies under **Settings → Storage → Storage usage → Review cleanup**. For older conversations, choose a date in the app’s time zone. The list includes only conversations last updated before that day.

Select up to 100 items in one category, including across pages, then choose **Remove selected** to confirm. Choosing **Refresh** or changing the category or date clears the selection. Protected items show why they cannot be selected. After removal, the list and usage measurement refresh. The result identifies items that changed, could not be removed, or are awaiting an automatic retry. Removing attachment copies keeps the original files. Removing conversations also removes their saved memory summaries and keeps recorded usage.

## Storage diagnostics

Choose a check under **Settings → Storage → Storage diagnostics**.

- **Run basic check** inspects settings, profiles, conversations, and individual databases while Helios is open. Select **Stop check** to cancel it.
- **Run deep check** also verifies attachment contents and links across stores when Helios was started with `python app.py`. After you confirm, Helios finishes active requests, stops the server for the check, and restarts. Keep the browser tab open to see the result.

**Basic check** and **Deep check** each show their status and latest check time in the interface timezone. Expand a row with findings to review problems, deferred checks, and affected paths. Saved reports remain available after a browser refresh or server restart.

### Attachment recovery

When a storage check finds missing or damaged attachment copies, select **Attachment recovery** in Storage diagnostics. Use **Browse** to choose a Helios backup folder on the server computer, or enter its absolute path. Select **Preview recovery** to verify the available backups through a managed restart. **Recovery preview** shows the progress and result. Expand **Attachment details** to review verified and unresolved copies. This control stays disabled while the preview runs or when a completed preview has no findings. Use **Back** to choose another backup.

If the preview finds a verified backup, choose an existing **Output folder** outside the active storage and backup folders. Select **Create recovery copy**, then confirm with **Create copy** to restart Helios. The recovery verifies the preview again and applies the repairs to a separate copy. Helios reopens with the active storage and shows the copy's path and **Verification details**. Run a new preview if its inputs change.

You can close the dialog while either operation runs. In the tab following the job, **View recovery progress** reopens it, and **View recovery result** shows the outcome after restart. Once you close the result, the button reflects the current storage checks. Starting recovery from Settings requires the managed launcher (`python app.py`) and a check that identifies a candidate. To resume a reusable preview, choose the same backup folder and select **Use saved preview**.

Records for created copies are stored in `logs/storage-recovery/` under the Helios storage root. Each JSON record includes the copy's path and verification summary. See [offline attachment recovery](architecture.md#offline-attachment-recovery) for the files and retention rules.

If Helios cannot start, see [standalone diagnostics](architecture.md#standalone-diagnostics) and [offline attachment recovery](architecture.md#offline-attachment-recovery).

## Usage and costs

Use **Settings → Usage & costs** to inspect call records and date-based totals. Per-message and per-conversation displays are optional. Usage is based on provider-reported tokens and distinguishes missing values from `0`. Reasoning tokens are not added to output a second time.

Enter prices under **Connections → profile → Token pricing** in USD per 1M tokens. You can configure standard, cache read/write, and long-context rates, plus an input-token breakpoint. A blank standard rate means unknown; enter `0` for a free rate. A blank long-context rate uses its corresponding standard rate. Adjust the default breakpoint of 272,000 tokens to the model's actual pricing conditions. The badge reflects the current form, and the section lists missing standard rates when pricing is partial. Invalid rates and breakpoints are marked beneath their fields when you leave the field or try to save.

Costs are estimates using the prices saved at call time and the reported usage. Missing required values produce partial or unavailable estimates. The app does not retrieve Azure invoices or remaining account credits. The independent usage ledger remains after a conversation is deleted.
