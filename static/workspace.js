/* Coordinate workspace context and the attachment selection for the next message. */

import { $, closeMobileSidebar, refreshIcons, setStatusIcon, setStatusMessage, setText, toast } from './ui.js';
import { createWorkspacePicker } from './workspace-picker.js';
import { attachmentIcon, attachmentKey, attachmentSize, attachmentSourceLabel, attachmentSummary, attachmentWarnings } from './attachment-display.js';
import { createAttachmentPicker } from './attachment-picker.js';
import { createAttachmentDrafts } from './attachment-drafts.js';
import { createAttachmentRail } from './attachment-rail.js';
import { describeRequestError } from './chat-feedback.js';
import { createDisclosure } from './disclosure.js';
import { showActionDialog } from './dialogs.js';
import { initializeHelpPopovers } from './help-popovers.js';
import { createFieldValidation } from './field-validation.js';

const ignoreFilePattern = /(\.heliosignore\b)/g;

export function createWorkspace({ getActiveProfileId, getModelContextSignature = getActiveProfileId, onWorkspaceSaved, onAttachmentsChange = () => {} }) {
  // Bound selected-file rendering without changing attachment resource limits.
  const selectionPageSize = 200;
  const state = {
    attachments: [],
    workspaceRoot: null,
    workspaceRevision: null,
    workspaceSessionId: null,
    conversationId: null,
    workspaceAvailable: false,
    workspaceReadOptions: { ignore_hidden: false },
    workspacePolicyStatus: null,
    workspaceFeedback: null,
    workspaceReady: null,
    workspaceController: null,
    changingWorkspace: false,
    contextController: null,
    pendingFiles: [],
    visiblePending: 200,
    attachingFile: false,
    generating: false,
    fileDialogVersion: 0,
    workspaceRequest: 0,
    inspection: null,
    inspectionFeedback: null,
    inspectionController: null
  };

  let contextDisclosure = null;
  let pathCheck = null;
  let checkedPath = null;
  const workspaceDialog = $('#workspace-dialog');
  const pathInput = $('#workspace-path-input');
  const applyButton = $('#apply-workspace');
  const attachmentRail = createAttachmentRail($('.attachment-rail'));
  const pathValidation = createFieldValidation($('#workspace-form'), () => {
    const path = pathInput.value.trim();
    pathInput.setCustomValidity([...path].length > 4096 ? 'Use a folder path of up to 4,096 characters.' : '');
  });
  const requestAttachments = new Set();
  const attachmentDrafts = createAttachmentDrafts({
    getFiles: () => [...state.attachments, ...($('#file-dialog').open ? state.pendingFiles : []), ...[...requestAttachments].flat()]
  });
  const picker = createWorkspacePicker({ openWorkspaceDialog, getWorkspaceRoot: () => state.workspaceRoot, getWorkspaceScope: workspaceScope,
    isBusy: () => state.generating || state.changingWorkspace || !state.workspaceSessionId,
    onStateChange() {
      if (picker.isPicking()) cancelPathCheck();
      state.workspaceFeedback = null;
      updateWorkspaceControls();
    }, onCloseRequested: requestWorkspaceDialogClose });

  const filePicker = createAttachmentPicker({
    async getWorkspaceScope() {
      await state.workspaceReady;
      if (!state.workspaceSessionId) throw new Error('Workspace session unavailable.');
      return workspaceScope();
    },
    isBusy: () => state.attachingFile || state.generating,
    onSelected(files) {
      if (!$('#file-dialog').open || state.generating) return;
      invalidateInspection();
      state.pendingFiles.push(...files);
      updateSelection();
    },
    onChange: updateSelection,
    onStatusChange: renderAttachmentStatus,
    onCloseRequested: requestAttachmentDialogClose
  });

  function workspaceFile(path) {
    return { path, reference: { source: 'workspace', path, workspace_revision: state.workspaceRevision, workspace_session_id: state.workspaceSessionId } };
  }

  function workspaceScope() {
    return { conversation_id: state.conversationId ?? undefined, workspace_session_id: state.workspaceSessionId ?? undefined };
  }

  function selectConversation(id, binding, { preserveSelection = false } = {}) {
    state.conversationId = id;
    ++state.workspaceRequest;
    state.workspaceController?.abort();
    state.workspaceController = null;
    if (!preserveSelection) clearFocusFiles();
    applyWorkspace({ ...binding, entries_loaded: false });
    state.workspaceReady = Promise.resolve();
  }

  async function startDraft() {
    state.conversationId = null;
    const request = ++state.workspaceRequest;
    state.workspaceController?.abort();
    state.workspaceController = null;
    clearFocusFiles();
    applyWorkspace({ root: null, revision: null, session_id: null, entries_loaded: false });
    state.workspaceReady = (async () => {
      const response = await fetch('/api/workspace', { method: 'POST' });
      if (request !== state.workspaceRequest) return;
      if (!response.ok) throw new Error('Could not start the workspace draft. Open a new chat to try again.');
      const data = await response.json();
      if (request !== state.workspaceRequest) return;
      applyWorkspace(data);
    })();
    try { await state.workspaceReady; }
    catch (error) { if (request === state.workspaceRequest) toast(error.message, 'error'); }
  }

  function adoptConversation(id) {
    state.conversationId = id;
  }

  function sameSelection(first, second) {
    return first.length === second.length && first.every((file, index) => attachmentKey(file) === attachmentKey(second[index]));
  }

  function applyWorkspace(data) {
    const revision = Number.isSafeInteger(data.revision) ? data.revision : null;
    const sessionId = typeof data.session_id === 'string' ? data.session_id : null;
    const changed = state.workspaceRoot !== data.root || state.workspaceRevision !== revision || state.workspaceSessionId !== sessionId;
    state.workspaceRoot = data.root;
    state.workspaceRevision = revision;
    state.workspaceSessionId = sessionId;
    state.workspaceAvailable = Boolean(data.root) && data.available !== false;
    state.workspaceReadOptions = { ignore_hidden: Boolean(data.read_options?.ignore_hidden) };
    state.workspacePolicyStatus = data.read_policy_status || null;
    for (const file of [...state.attachments, ...state.pendingFiles]) {
      if (file.reference.source === 'workspace') file.available = state.workspaceAvailable
        && file.reference.workspace_revision === revision && file.reference.workspace_session_id === sessionId;
    }
    const workTools = data.work_tools && { ...data.work_tools, effective: data.effective_work_tools };
    document.dispatchEvent(new CustomEvent('workspace-change', { detail: { changed, workTools } }));
    if (changed) {
      const removed = state.pendingFiles.filter(file => file.reference.source === 'workspace').length;
      state.attachments = state.attachments.filter(file => file.reference.source === 'upload');
      state.pendingFiles = state.pendingFiles.filter(file => file.reference.source === 'upload');
      if ($('#file-dialog').open && removed) {
        $('#attachment-selection-notice').hidden = false;
        setStatusMessage($('#attachment-selection-notice'), `Workspace changed. Removed ${removed} workspace file selection${removed === 1 ? '' : 's'}. Attachment copies are kept.`, 'warning');
      }
      invalidateInspection();
      resetContextPreview();
    }
    const folderName = data.root?.split(/[/\\]/).filter(Boolean).pop() || 'No workspace';
    $('#workspace-folder-name').textContent = folderName;
    $('#workspace-card').title = data.root ? `Manage workspace: ${data.root}` : 'Choose an optional workspace';
    $('#composer-workspace-name').textContent = folderName;
    if (state.inspection && !inspectionIsCurrent()) invalidateInspection();
    renderAttachments();
    updateSelection();
    updateWorkspaceControls();
  }

  async function loadWorkspace() {
    const request = ++state.workspaceRequest;
    state.workspaceController?.abort();
    const controller = new AbortController();
    state.workspaceController = controller;
    updateSelection();
    try {
      await state.workspaceReady;
      if (request !== state.workspaceRequest) return;
      const query = new URLSearchParams({ include_entries: 'false' });
      for (const [key, value] of Object.entries(workspaceScope())) if (value !== undefined) query.set(key, value);
      const response = await fetch(`/api/workspace?${query}`, { signal: controller.signal });
      if (!response.ok) throw new Error('Could not load workspace.');
      const data = await response.json();
      if (request !== state.workspaceRequest) return;
      applyWorkspace(data);
    } catch (error) {
      if (error.name === 'AbortError' || request !== state.workspaceRequest) return;
      $('#workspace-file-count').textContent = 'Folder unavailable';
      $('#composer-workspace-sub').textContent = 'Unavailable';
      invalidateInspection();
      updateSelection();
      toast('Could not load workspace.', 'error');
    } finally {
      if (state.workspaceController === controller) {
        state.workspaceController = null;
        updateSelection();
      }
    }
  }

  function updateSelection() {
    attachmentDrafts.update();
    const busy = state.attachingFile || state.generating || filePicker.isPicking();
    const count = state.pendingFiles.length;
    const inspection = inspectionIsCurrent() ? state.inspection : null;
    const blocked = Boolean(inspection?.data.context_policy.blocked || state.inspectionFeedback?.requiresChange);
    $('#selected-file-count').textContent = count ? `${count} file${count === 1 ? '' : 's'}` : '';
    $('#selected-file-label').hidden = count === 0;
    $('#selected-file-label').dataset.hasFile = String(count > 0);
    const button = $('#attach-selected-file');
    const [label, shortLabel] = state.attachingFile ? ['Checking…', 'Checking…']
      : !count && state.attachments.length ? ['Remove attachments', 'Remove']
      : inspection && !blocked ? ['Attach anyway', 'Attach'] : ['Attach files', 'Attach'];
    button.disabled = busy || (!count && !state.attachments.length) || blocked;
    button.setAttribute('aria-busy', String(state.attachingFile));
    button.setAttribute('aria-label', label);
    button.title = label;
    $('#attach-selected-file-label').textContent = label;
    $('#attach-selected-file-short').textContent = shortLabel;
    renderPendingAttachments(inspection);
    renderAttachmentStatus();
    filePicker.update();
  }

  function renderPendingAttachments(inspection = inspectionIsCurrent() ? state.inspection : null) {
    const list = $('#selected-attachments');
    if (!$('#file-dialog').open) { list.replaceChildren(); return; }
    const active = document.activeElement;
    const focused = active?.closest('#selected-attachments [data-attachment-key]')?.dataset.attachmentKey;
    const focusedRow = focused && active.dataset.attachmentKey === focused;
    list.replaceChildren();
    $('#attachment-selection-empty').hidden = state.pendingFiles.length > 0;
    list.setAttribute('aria-busy', String(state.attachingFile || filePicker.isPicking()));
    state.pendingFiles.slice(0, state.visiblePending).forEach((file, index) => {
      const key = attachmentKey(file);
      const metadata = inspection?.data.files[index] || file;
      const error = state.inspectionFeedback?.index === index ? state.inspectionFeedback.message : '';
      const warnings = inspection?.fileWarnings[index];
      const row = document.createElement('li');
      row.dataset.attachmentKey = key;
      const tone = error ? 'error' : warnings?.length ? 'warning' : '';
      if (tone) row.dataset.feedback = tone;
      row.tabIndex = -1;
      const icon = document.createElement('i');
      icon.dataset.lucide = attachmentIcon(file.path, metadata.kind);
      icon.setAttribute('aria-hidden', 'true');
      const copy = document.createElement('div');
      copy.className = 'attachment-file-copy';
      const name = document.createElement('strong');
      name.textContent = file.path;
      name.title = file.path;
      name.id = `attachment-selection-file-${index}`;
      row.setAttribute('aria-labelledby', name.id);
      const detail = document.createElement('small');
      detail.textContent = [file.reference.source === 'workspace' ? attachmentSourceLabel(file) : '',
        metadata.kind ? attachmentSummary(metadata, { showDelivery: metadata.delivery !== 'text' }) : attachmentSize(file.size_bytes)].filter(Boolean).join(' · ');
      copy.append(name);
      if (detail.textContent) copy.append(detail);
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'attachment-remove';
      remove.disabled = state.attachingFile || state.generating || filePicker.isPicking();
      remove.setAttribute('aria-label', `Remove selection: ${file.path}`);
      remove.title = `Remove from this selection: ${file.path}`;
      remove.innerHTML = '<i data-lucide="x" aria-hidden="true"></i>';
      remove.onclick = () => {
        const index = state.pendingFiles.findIndex(item => attachmentKey(item) === key);
        toggleAttachment(file);
        (list.children[Math.min(index, list.children.length - 1)]?.querySelector('button') || $('#choose-attachment-files')).focus({ preventScroll: true });
      };
      row.append(icon, copy, remove);
      if (tone) {
        const note = document.createElement('p');
        note.className = error ? 'field-error' : 'field-review';
        note.id = `attachment-selection-feedback-${index}`;
        setStatusMessage(note, error || [...new Set(warnings)].join('\n'), tone);
        row.append(note);
        row.setAttribute('aria-describedby', note.id);
      }
      list.append(row);
      if (focused === key) (focusedRow ? row : remove).focus({ preventScroll: true });
    });
    if (state.pendingFiles.length > state.visiblePending) {
      const row = document.createElement('li');
      const more = document.createElement('button');
      more.type = 'button';
      more.className = 'quiet sm-btn';
      more.disabled = state.attachingFile || state.generating || filePicker.isPicking();
      more.textContent = 'Show more selected files';
      more.onclick = () => {
        const firstNew = state.visiblePending;
        state.visiblePending += selectionPageSize;
        renderPendingAttachments();
        list.children[firstNew]?.querySelector('button')?.focus({ preventScroll: true });
      };
      row.append(more);
      list.append(row);
    }
    refreshIcons(list);
  }

  function toggleAttachment(file) {
    if (state.attachingFile || state.generating || filePicker.isPicking()) return;
    invalidateInspection();
    const key = attachmentKey(file);
    if (state.pendingFiles.some(item => attachmentKey(item) === key)) {
      state.pendingFiles = state.pendingFiles.filter(item => attachmentKey(item) !== key);
    } else {
      state.pendingFiles.push(file);
    }
    updateSelection();
  }

  function renderAttachments() {
    const { track } = attachmentRail;
    const focusedKey = document.activeElement?.closest('[data-attachment-key]')?.dataset.attachmentKey;
    const chips = document.createDocumentFragment();
    let focusedRemove = null;
    for (const [index, file] of state.attachments.entries()) {
      const chip = $('#file-chip-template').content.firstElementChild.cloneNode(true);
      const key = attachmentKey(file);
      chip.dataset.attachmentKey = key;
      chip.dataset.source = file.reference.source;
      if (file.reference.source === 'workspace') chip.dataset.workspaceFile = file.path;
      chip.querySelector('i[data-lucide]').setAttribute('data-lucide', attachmentIcon(file.path, file.kind));
      chip.title = [file.path, attachmentSourceLabel(file), file.reference.attachment_id || '', attachmentSummary(file), ...attachmentWarnings(file),
        file.available === false ? file.reference.source === 'workspace' ? 'Workspace changed or unavailable. Select the file again or remove this attachment.'
          : 'Original unavailable. Select the file again or remove this attachment.' : 'Attached to the next message.'].filter(Boolean).join('\n');
      chip.dataset.unavailable = String(file.available === false);
      chip.querySelector('.file-chip-name').textContent = file.path;
      chip.querySelector('.file-chip-source').textContent = file.available === false ? 'Unavailable' : chip.dataset.source === 'workspace' ? 'Workspace' : 'Copy';
      const remove = chip.querySelector('button');
      remove.disabled = state.generating;
      const identity = file.reference.source === 'upload' ? ` (${file.reference.attachment_id.slice(0, 8)})` : '';
      remove.title = `Remove ${file.reference.source === 'workspace' ? 'workspace attachment' : 'attachment'}: ${file.path}${identity}`;
      remove.setAttribute('aria-label', remove.title);
      remove.onclick = () => {
        if (state.generating) return;
        state.attachments = state.attachments.filter(item => attachmentKey(item) !== key);
        state.pendingFiles = state.pendingFiles.filter(item => attachmentKey(item) !== key);
        invalidateInspection();
        renderAttachments();
        updateSelection();
        const adjacent = track.children[index] || track.lastElementChild;
        (adjacent?.querySelector('button') || $('#load-file')).focus();
      };
      chips.append(chip);
      if (focusedKey === key) focusedRemove = remove;
    }
    track.replaceChildren(chips);
    refreshIcons(track);
    attachmentRail.refresh();
    focusedRemove?.focus({ preventScroll: true });
    onAttachmentsChange();
  }

  function clearFocusFiles() {
    filePicker.cancel();
    state.attachments = [];
    state.pendingFiles = [];
    invalidateInspection();
    renderAttachments();
    updateSelection();
  }

  function restoreAttachments(draft, files) {
    filePicker.cancel();
    state.pendingFiles = [];
    state.attachments = draft.attachment_sources.map(reference => {
      if (reference.source === 'workspace') return { path: reference.path, reference };
      const file = files?.[reference.attachment_id];
      return { path: file?.filename || reference.attachment_id, size_bytes: file?.size_bytes, reference };
    });
    if (state.attachments.some(file => file.reference.source === 'upload')) attachmentDrafts.adopt(draft.draft_id);
    invalidateInspection();
    renderAttachments();
    updateSelection();
  }

  function prepareAttachmentSelection() {
    const files = [...state.attachments];
    if (files.some(file => file.available === false)) throw new Error('Some attachments are unavailable. Select them again or remove them before sending.');
    if (!files.length) return { files };
    requestAttachments.add(files);
    return { files, ready: attachmentDrafts.flush(), release() {
      if (requestAttachments.delete(files)) attachmentDrafts.update();
    } };
  }

  async function openWorkspaceDialog() {
    try { if (!state.workspaceSessionId) await state.workspaceReady; }
    catch { toast('Could not load workspace. Open a new chat to try again.', 'error'); return false; }
    closeMobileSidebar();
    cancelPathCheck();
    checkedPath = null;
    pathValidation.reset();
    pathInput.value = state.workspaceRoot || '';
    $('#workspace-ignore-hidden').checked = state.workspaceReadOptions.ignore_hidden;
    state.workspaceFeedback = null;
    picker.clearStatus();
    updateWorkspaceControls();
    $('#workspace-dialog').showModal();
    if (!picker.isPicking()) void loadWorkspace();
    return true;
  }

  async function chooseWorkspace() {
    if (!await openWorkspaceDialog()) return false;
    return new Promise(resolve => {
      $('#workspace-dialog').addEventListener('close', () => resolve(Boolean(state.workspaceRoot)), { once: true });
    });
  }

  async function openFileDialog(savedFile = null) {
    if (state.generating || $('#file-dialog').open) return;
    ++state.fileDialogVersion;
    filePicker.cancel();
    invalidateInspection();
    closeMobileSidebar();
    state.pendingFiles = [...state.attachments];
    if (savedFile && !state.pendingFiles.some(file => attachmentKey(file) === attachmentKey(savedFile))) {
      state.pendingFiles.push(savedFile);
    }
    state.visiblePending = selectionPageSize;
    filePicker.clearStatus();
    $('#attachment-selection-notice').hidden = true;
    $('#file-dialog').showModal();
    $('.attachment-body').scrollTop = 0;
    updateSelection();
    $(savedFile ? '#attach-selected-file' : '#choose-attachment-files').focus();
    await loadWorkspace();
  }

  function setGenerating(value) {
    state.generating = value;
    if (value) { invalidateInspection(); filePicker.cancel(); }
    ['workspace-card', 'workspace-context-chip'].forEach((id) => {
      const el = $(`#${id}`);
      if (el) el.disabled = value;
    });
    attachmentRail.track.querySelectorAll('button').forEach((button) => { button.disabled = value; });
    if (value) resetContextPreview();
    updateWorkspaceControls();
    updateSelection();
  }

  function clearContextPreview() {
    state.contextController?.abort();
    state.contextController = null;
    $('#workspace-context-preview').hidden = true;
    $('#workspace-context-preview').textContent = '';
    setContextStatus('');
    $('.workspace-context-preview-body').setAttribute('aria-busy', 'false');
  }

  function resetContextPreview() {
    contextDisclosure?.finish(false);
    clearContextPreview();
  }

  async function getWorkspaceContext() {
    await state.workspaceReady;
    if (state.changingWorkspace) throw new Error('Wait for the Workspace change to finish before sending.');
    if (!state.workspaceSessionId) throw new Error('Could not load workspace. Reopen this conversation or start a new chat.');
    return {
      workspace_revision: state.workspaceRevision ?? undefined,
      workspace_session_id: state.workspaceSessionId ?? undefined
    };
  }

  function workspaceReadOptions() {
    return { ignore_hidden: $('#workspace-ignore-hidden').checked };
  }

  function workspaceFormChanged() {
    const options = workspaceReadOptions();
    return $('#workspace-path-input').value.trim() !== (state.workspaceRoot || '')
      || options.ignore_hidden !== state.workspaceReadOptions.ignore_hidden;
  }

  function setWorkspacePolicyStatus(message, tone) {
    setStatusMessage($('#workspace-ignore-status'), message, tone, ignoreFilePattern);
  }

  function renderWorkspacePolicy() {
    const status = $('#workspace-ignore-status');
    const path = pathInput.value.trim();
    status.dataset.state = 'idle';
    if (!path) {
      setWorkspacePolicyStatus('Connect a folder to check for .heliosignore.');
      return;
    }
    if (path !== state.workspaceRoot) {
      setWorkspacePolicyStatus('Apply the folder change to check for .heliosignore.');
      return;
    }
    const custom = state.workspacePolicyStatus?.custom;
    if (custom?.status === 'error') {
      const reasons = { invalid_encoding: 'Use UTF-8 text.', invalid_control: 'Remove unsupported control characters.', invalid_pattern: 'Correct the invalid ignore pattern.', too_large: 'Keep the file within 64 KiB.', unsafe_file: 'Use a regular file without links.', changed: 'The file changed while being read. Try again.', unreadable: 'Check file access and try again.' };
      status.dataset.state = 'error';
      setWorkspacePolicyStatus(`Cannot use .heliosignore. ${reasons[custom.reason] || reasons.unreadable} Automatic reading is unavailable until the policy is valid.`, 'error');
    } else if (custom?.status === 'ready') {
      setWorkspacePolicyStatus('Custom rules loaded from .heliosignore.');
    } else if (custom?.status === 'missing') {
      setWorkspacePolicyStatus('No .heliosignore found. No custom exclusions are applied.');
    } else {
      const unavailable = custom?.status === 'unavailable';
      setWorkspacePolicyStatus(unavailable ? 'The connected folder is unavailable. Custom exclusions could not be checked.' : 'Checking .heliosignore…',
        unavailable ? 'warning' : 'running');
    }
  }

  function renderWorkspaceFeedback() {
    const status = $('#workspace-status');
    const feedback = state.workspaceFeedback || (state.changingWorkspace
      ? { message: 'Applying workspace changes…', type: 'busy' } : null);
    const message = feedback?.message || '';
    setStatusMessage(status, message, feedback?.type === 'busy' ? 'running' : feedback?.type, ignoreFilePattern);
    status.dataset.state = feedback?.type || 'idle';
  }

  function cancelPathCheck() {
    pathCheck?.abort();
    pathCheck = null;
  }

  async function checkWorkspacePath() {
    const path = pathInput.value.trim();
    if (!workspaceDialog.open || pathInput.disabled || !pathInput.validity.valid
      || !path || path === state.workspaceRoot || path === checkedPath || pathCheck) return;

    const controller = new AbortController();
    pathCheck = controller;
    try {
      const response = await fetch('/api/workspace/path-check', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path }), signal: controller.signal
      });
      const message = response.status === 400
        ? describeRequestError(await response.json(), 'Choose an existing folder.').message : '';
      if (pathCheck !== controller || !workspaceDialog.open || pathInput.disabled || pathInput.value.trim() !== path) return;
      if (response.ok || message) {
        checkedPath = path;
        pathValidation.showFieldError(pathInput, message);
      }
    } catch {
      // Apply rechecks the folder and reports request failures.
    } finally {
      if (pathCheck === controller) pathCheck = null;
    }
  }

  function updateWorkspaceControls() {
    const busy = state.generating || state.changingWorkspace || picker.isPicking() || !state.workspaceSessionId;
    const connected = Boolean(state.workspaceRoot);
    const changed = workspaceFormChanged();
    const iconName = connected ? 'folder' : 'folder-plus';
    ['#workspace-card', '#workspace-context-chip'].forEach(selector => {
      const control = $(selector);
      control.dataset.connected = String(connected);
      const icon = control.querySelector('[data-workspace-icon]');
      if (icon && icon.getAttribute('data-lucide') !== iconName) {
        const replacement = document.createElement('i');
        replacement.setAttribute('data-lucide', iconName);
        replacement.setAttribute('data-workspace-icon', '');
        replacement.setAttribute('aria-hidden', 'true');
        icon.replaceWith(replacement);
        refreshIcons(control);
      }
    });
    pathInput.disabled = busy;
    const exclusionOptionsDisabled = busy || !pathInput.value.trim();
    $('#workspace-ignore-hidden').disabled = exclusionOptionsDisabled;
    picker.update();
    applyButton.disabled = exclusionOptionsDisabled || !changed;
    $('#disconnect-workspace').disabled = busy || !connected;
    $('#preview-workspace-context').setAttribute('aria-disabled', String(busy || !connected || changed));
    $('#preview-workspace-context').title = connected ? 'Preview the connected workspace context' : 'Connect a workspace to preview its context';
    $('.workspace-context-preview-body').setAttribute('aria-busy', String(Boolean(state.contextController)));
    $('#composer-workspace-sub').hidden = !connected;
    $('#composer-workspace-sub').textContent = state.workspaceAvailable ? 'Project context' : 'Unavailable';
    $('#workspace-context-chip').title = connected ? 'Project context is included with messages. Open Workspace to preview it or change folders.'
      : 'Chat without a folder, or choose a Workspace to add project context.';
    $('#workspace-file-count').textContent = connected
      ? state.workspaceAvailable ? 'Chat with a connected folder' : 'Folder unavailable · Choose another folder'
      : 'Chat without a folder · Optional';
    renderWorkspacePolicy();
    renderWorkspaceFeedback();
  }

  function setContextStatus(message, type = 'info') {
    const status = $('#workspace-context-status');
    setStatusMessage(status, message, type === 'busy' ? 'running' : type, ignoreFilePattern);
    status.dataset.state = type;
  }

  async function previewProjectContext() {
    if (state.generating || state.changingWorkspace || picker.isPicking() || !state.workspaceRoot) {
      resetContextPreview();
      return;
    }
    clearContextPreview();
    const revision = state.workspaceRevision;
    const sessionId = state.workspaceSessionId;
    const controller = new AbortController();
    const fallback = 'Could not preview project context. Reopen Workspace and try again.';
    state.contextController = controller;
    setContextStatus('Preparing project context locally…', 'busy');
    updateWorkspaceControls();
    try {
      const response = await fetch('/api/workspace/context', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...workspaceScope(), workspace_revision: revision ?? undefined, workspace_session_id: sessionId ?? undefined }), signal: controller.signal
      });
      const data = await response.json();
      if (!response.ok) {
        const feedback = describeRequestError(data, fallback);
        throw new Error(feedback.message);
      }
      if (state.contextController !== controller || revision !== state.workspaceRevision || sessionId !== state.workspaceSessionId) return;
      $('#workspace-context-preview').textContent = data.context;
      $('#workspace-context-preview').hidden = false;
      setContextStatus('');
    } catch (error) {
      if (error.name !== 'AbortError' && state.contextController === controller) setContextStatus(error.message || fallback, 'error');
    } finally {
      if (state.contextController === controller) {
        state.contextController = null;
        updateWorkspaceControls();
      }
    }
  }

  async function changeWorkspace(path) {
    if (state.generating || state.changingWorkspace || picker.isPicking()) return;
    cancelPathCheck();
    let pathError = '';
    state.changingWorkspace = true;
    state.workspaceFeedback = null;
    const request = ++state.workspaceRequest;
    resetContextPreview();
    invalidateInspection();
    updateWorkspaceControls();
    try {
      const response = await fetch('/api/workspace/root', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path, read_options: path === null ? state.workspaceReadOptions : workspaceReadOptions(), ...workspaceScope(), workspace_revision: state.workspaceRevision ?? undefined, include_entries: false })
      });
      const data = await response.json();
      if (request !== state.workspaceRequest) return;
      if (!response.ok) {
        const feedback = describeRequestError(data, 'Could not change the workspace.');
        if (path !== null && response.status === 400) {
          pathError = feedback.message;
          return;
        }
        throw new Error(feedback.message);
      }
      applyWorkspace(data);
      onWorkspaceSaved?.(state.conversationId, data.conversation_version, data);
      $('#workspace-dialog').close();
      toast(path === null ? 'Workspace disconnected.' : 'Workspace updated.', 'success');
    } catch (error) {
      if (request === state.workspaceRequest) {
        const message = error.message || 'Could not change the workspace.';
        if ($('#workspace-dialog').open) state.workspaceFeedback = { message, type: 'error' };
        else toast(message, 'error');
      }
    } finally {
      state.changingWorkspace = false;
      updateWorkspaceControls();
      updateSelection();
      if (pathError && workspaceDialog.open && !pathInput.disabled) {
        checkedPath = path;
        pathValidation.showFieldError(pathInput, pathError, { focus: true });
      }
    }
  }

  function beforeAttachmentDialogClose() {
    if (filePicker.isPicking()) {
      filePicker.cancel({ close: true });
      return false;
    }
    if (state.attachingFile) {
      invalidateInspection();
      updateSelection();
    }
    if (sameSelection(state.pendingFiles, state.attachments)) return true;
    return showActionDialog({ title: 'Discard attachment changes?', description: 'Your unapplied file selection will be lost. Previously attached files will stay unchanged.',
      confirmLabel: 'Discard changes', cancelLabel: 'Keep editing', danger: true });
  }

  async function requestAttachmentDialogClose() {
    if (await beforeAttachmentDialogClose()) $('#file-dialog').close();
  }

  function beforeDialogClose() {
    if (state.changingWorkspace) {
      return false;
    }
    if (picker.isPicking()) {
      picker.cancel({ close: true });
      return false;
    }
    if (!workspaceFormChanged()) return true;
    return showActionDialog({ title: 'Discard Workspace changes?', description: 'Your unapplied folder path and exclusion choices will be lost. The saved workspace for this conversation will stay unchanged.',
      confirmLabel: 'Discard changes', cancelLabel: 'Keep editing', danger: true });
  }

  async function requestWorkspaceDialogClose() {
    if (await beforeDialogClose()) $('#workspace-dialog').close();
  }

  function inspectionIsCurrent() {
    const inspection = state.inspection;
    return Boolean(inspection && inspection.root === state.workspaceRoot && inspection.revision === state.workspaceRevision
      && inspection.sessionId === state.workspaceSessionId && inspection.profileId === getActiveProfileId()
      && inspection.modelSignature === getModelContextSignature()
      && inspection.version === state.fileDialogVersion && sameSelection(inspection.files, state.pendingFiles));
  }

  function invalidateInspection() {
    state.inspectionController?.abort();
    state.inspectionController = null;
    state.attachingFile = false;
    state.inspection = null;
    state.inspectionFeedback = null;
    filePicker.clearNotice();
    renderAttachmentStatus();
  }

  function getInspectionStatus() {
    const feedback = state.inspectionFeedback;
    const inspection = state.inspection;
    if (feedback && feedback.index === undefined) {
      return { message: feedback.message, tone: feedback.type, details: feedback.details };
    }
    if (!inspection) return null;
    const policy = inspection.data.context_policy;
    const message = policy.blocked ? 'The estimated attachment input exceeds the input budget. Remove files or change the context policy.'
      : policy.warning ? 'The estimated attachment input exceeds the input budget. You can attach the files anyway.'
      : 'Review the file warnings before attaching.';
    const details = [];
    if (Number.isSafeInteger(policy.estimated_input_tokens)) details.push(`Estimated attachment input: ${policy.estimated_input_tokens.toLocaleString()} tokens.`);
    if (Number.isSafeInteger(policy.input_budget)) details.push(`Input budget: ${policy.input_budget.toLocaleString()} tokens.`);
    if (Number.isSafeInteger(policy.declared_model_input_limit)) details.push(`Declared model input limit: ${policy.declared_model_input_limit.toLocaleString()} tokens.`);
    if (policy.legacy_input_policy) details.push('Review the previous input policy in Settings.');
    return { message, tone: policy.blocked ? 'error' : 'warning', details };
  }

  function renderAttachmentStatus() {
    const picker = filePicker.getFeedback();
    const inspection = filePicker.isPicking() ? null : getInspectionStatus();
    const primary = inspection || picker;
    const showSecondary = inspection && !state.attachingFile && ['warning', 'error'].includes(picker?.tone);
    const context = $('#attachment-status-context');
    const secondary = $('#attachment-status .attachment-status-secondary');
    setText($('#attachment-status-message'), primary?.message || '');
    setText(context, primary?.details?.join('\n') || '');
    context.hidden = !primary?.details?.length;
    setStatusIcon($('#attachment-status .attachment-status-primary'), primary?.tone);
    setStatusMessage(secondary, showSecondary ? picker.message : '', showSecondary ? picker.tone : null);
    secondary.hidden = !showSecondary;
    $('#attachment-status').hidden = !primary?.message;
  }

  function focusAttachmentFile(index) {
    if (index >= state.visiblePending) {
      state.visiblePending = Math.ceil((index + 1) / selectionPageSize) * selectionPageSize;
      renderPendingAttachments();
    }
    const list = $('#selected-attachments');
    const row = list.children[index];
    if (!row) return;
    row.focus({ preventScroll: true });
    const viewport = list.parentElement;
    const viewTop = viewport.getBoundingClientRect().top + viewport.clientTop;
    const { top, bottom, height } = row.getBoundingClientRect();
    if (top < viewTop || bottom > viewTop + viewport.clientHeight) {
      const centerOffset = Math.max(0, (viewport.clientHeight - height) / 2);
      viewport.scrollTop += top - viewTop - centerOffset;
    }
    row.scrollIntoView({ block: 'nearest' });
  }

  function applyAttachmentSelection(checkedFiles) {
    state.attachments = checkedFiles.map((file, index) => ({ ...state.pendingFiles[index], ...file }));
    renderAttachments();
    $('#file-dialog').close();
    $('#prompt').focus();
  }

  async function attachSelectedFiles() {
    const files = [...state.pendingFiles];
    if (state.attachingFile || state.generating || state.inspectionFeedback?.requiresChange
        || (!files.length && !state.attachments.length) || filePicker.isPicking()) return;
    filePicker.clearNotice();
    if (!files.length) {
      applyAttachmentSelection([]);
      return;
    }
    if (inspectionIsCurrent()) {
      if (!state.inspection.data.context_policy.blocked) {
        applyAttachmentSelection(state.inspection.data.files);
      }
      return;
    }
    const unavailable = files.findIndex(file => file.available === false);
    if (unavailable >= 0) {
      state.inspectionFeedback = { type: 'error', message: 'This file is unavailable. Select the original again or remove it.',
        index: unavailable, requiresChange: true };
      updateSelection();
      focusAttachmentFile(unavailable);
      return;
    }
    const root = state.workspaceRoot;
    const revision = state.workspaceRevision;
    const sessionId = state.workspaceSessionId;
    const version = state.fileDialogVersion;
    const profileId = getActiveProfileId();
    if (!profileId) {
      state.inspectionFeedback = { type: 'error', message: 'Select a model in the composer before attaching files.', requiresChange: true };
      updateSelection();
      return;
    }
    const modelSignature = getModelContextSignature();
    const controller = new AbortController();
    const isCurrent = () => state.inspectionController === controller && $('#file-dialog').open && !state.generating
      && version === state.fileDialogVersion && root === state.workspaceRoot && revision === state.workspaceRevision
      && sessionId === state.workspaceSessionId && profileId === getActiveProfileId()
      && modelSignature === getModelContextSignature()
      && sameSelection(files, state.pendingFiles);
    state.inspectionController = controller;
    state.attachingFile = true;
    state.inspection = null;
    state.inspectionFeedback = { type: 'running', message: 'Checking selected files locally…' };
    updateSelection();
    let issueIndex;
    try {
      const response = await fetch('/api/attachments/inspect', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ attachment_sources: files.map(file => file.reference), profile_id: profileId, ...workspaceScope(), workspace_revision: revision ?? undefined, workspace_session_id: sessionId ?? undefined }), signal: controller.signal
      });
      let data;
      try { data = await response.json(); }
      catch { throw new Error(`Could not read the file check result. (HTTP ${response.status})`); }
      if (!response.ok) {
        const feedback = describeRequestError(data, 'Could not check the selected files.', `HTTP ${response.status}`);
        const index = data?.detail?.source_index;
        const sourceIndex = Number.isInteger(index) && index >= 0 && index < files.length ? index : undefined;
        const requiresChange = [400, 403, 404, 410, 413, 415, 422].includes(response.status)
          || (response.status === 409 && (sourceIndex !== undefined || data?.detail?.code === 'workspace_unavailable'));
        throw Object.assign(new Error(feedback.message), { feedback, sourceIndex, requiresChange });
      }
      if (!isCurrent()) return;
      if (!Array.isArray(data.files) || !data.files.length || data.files.some(file => !file || typeof file.path !== 'string')
          || !data.context_policy || !['warn', 'block', 'off'].includes(data.context_policy.mode)) {
        throw new Error('Could not read the file check result. Check the selection again.');
      }
      data.files = data.files.map(file => ({ ...file, reference: file.reference || workspaceFile(file.path).reference }));
      if (!sameSelection(data.files, files)) throw new Error('The checked sources changed. Check the selection again.');
      const fileWarnings = data.files.map(attachmentWarnings);
      const firstWarning = fileWarnings.findIndex(warnings => warnings.length);
      const policy = data.context_policy;
      state.inspectionFeedback = null;
      if (!policy.blocked && !policy.warning && firstWarning === -1) {
        applyAttachmentSelection(data.files);
        return;
      }
      state.inspection = { files, root, revision, sessionId, version, profileId, modelSignature, data, fileWarnings };
      issueIndex = firstWarning >= 0 && !policy.blocked ? firstWarning : undefined;
    } catch (error) {
      if (error.name !== 'AbortError' && isCurrent()) {
        const feedback = error.feedback || describeRequestError({ message: error.message }, 'Could not check the selected files.');
        state.inspection = null;
        issueIndex = error.sourceIndex;
        state.inspectionFeedback = { type: 'error', ...feedback, index: issueIndex, requiresChange: error.requiresChange === true };
      }
    } finally {
      if (state.inspectionController === controller) {
        state.inspectionController = null;
        state.attachingFile = false;
        if (state.inspectionFeedback?.type === 'running') {
          state.inspectionFeedback = null;
        }
        updateSelection();
        if ($('#file-dialog').open && Number.isInteger(issueIndex)) focusAttachmentFile(issueIndex);
      }
    }
  }

  function init() {
    initializeHelpPopovers($('#workspace-dialog'));
    initializeHelpPopovers($('#file-dialog'));
    attachmentDrafts.init();
    filePicker.init();
    $('#workspace-card').onclick = openWorkspaceDialog;
    $('#workspace-context-chip').onclick = openWorkspaceDialog;
    $('#disconnect-workspace').onclick = () => changeWorkspace(null);

    const preview = $('#workspace-context-disclosure');
    $('#preview-workspace-context').addEventListener('click', event => {
      if ($('#preview-workspace-context').getAttribute('aria-disabled') !== 'true' || preview.open) return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }, { capture: true });
    contextDisclosure = createDisclosure(preview, $('.workspace-context-preview-body'));
    preview.addEventListener('toggle', () => {
      if (preview.open) previewProjectContext();
      else clearContextPreview();
    });
    workspaceDialog.addEventListener('close', () => {
      if (workspaceDialog.open) return;
      cancelPathCheck();
      resetContextPreview();
    });

    $('#attach-selected-file').onclick = attachSelectedFiles;
    $('#file-dialog').addEventListener('close', () => {
      // Ignore a queued close event after the dialog has already reopened.
      if ($('#file-dialog').open) return;
      ++state.fileDialogVersion;
      filePicker.cancel();
      invalidateInspection();
      state.pendingFiles = [...state.attachments];
      updateSelection();
    });

    pathInput.addEventListener('input', () => {
      cancelPathCheck();
      checkedPath = null;
      state.workspaceFeedback = null;
      picker.clearStatus();
      updateWorkspaceControls();
    });
    pathInput.addEventListener('blur', checkWorkspacePath);
    $('#workspace-ignore-hidden').addEventListener('change', () => {
      state.workspaceFeedback = null;
      resetContextPreview();
      updateWorkspaceControls();
    });
    $('#workspace-form').onsubmit = async event => {
      event.preventDefault();
      if (applyButton.disabled) return;
      const path = pathInput.value.trim();
      if (path && (checkedPath === path || pathValidation.showErrors())) await changeWorkspace(path);
    };
    $('#load-file').onclick = () => openFileDialog();
    picker.init();
  }

  return {
    init, load: loadWorkspace, startDraft, selectConversation, adoptConversation, clearFocusFiles, setGenerating, beforeDialogClose, beforeAttachmentDialogClose, chooseWorkspace,
    restorePicker: picker.restore, prepareAttachmentSelection, restoreAttachments, openFileDialog, getWorkspaceContext,
    getAttachmentReferences: () => state.attachments.map(file => file.reference),
    getWorkspaceInfo() {
      return { root: state.workspaceRoot, revision: state.workspaceRevision, sessionId: state.workspaceSessionId,
        conversationId: state.conversationId, available: state.workspaceAvailable };
    },
    modelContextChanged() { invalidateInspection(); updateSelection(); }
  };
}
