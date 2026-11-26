/* Manage the native folder picker connection, cancellation, and browser session restoration. */

import { $, setStatusMessage, toast } from './ui.js';

export function createWorkspacePicker({ openWorkspaceDialog, getWorkspaceRoot, getWorkspaceScope = () => ({}), isBusy = () => false, onStateChange = () => {}, onCloseRequested = () => $('#workspace-dialog').close() }) {
  const pickerStorageKey = 'helios.workspacePicker';
  let workspacePicker = null;
  let pickerPageLeaving = false;

  function setStatus(message, type = 'running') {
    const status = $('#workspace-path-status');
    setStatusMessage(status, message, type);
    status.dataset.state = type;
    status.hidden = !message;
  }

  function update() {
    const picking = Boolean(workspacePicker);
    const button = $('#browse-workspace-btn');
    button.disabled = picking ? Boolean(workspacePicker.cancelRequested && !workspacePicker.cancelFailed) : isBusy();
    button.title = picking ? 'Stop workspace folder selection' : 'Browse for a workspace folder';
    button.setAttribute('aria-label', button.title);
    $('#workspace-picker-browse-icon').toggleAttribute('hidden', picking);
    $('#workspace-picker-stop-icon').toggleAttribute('hidden', !picking);
    $('#workspace-picker-label').textContent = picking ? 'Stop' : 'Browse';
    $('#workspace-path-status').setAttribute('aria-busy', String(picking));
  }

  function disconnectWorkspacePicker(picker) {
    if (!picker || workspacePicker !== picker) return;
    picker.cancelRequested = true;
    picker.restartAfterCancel = false;
    sessionStorage.setItem(pickerStorageKey + '.cancel', picker.token);
    finishWorkspacePicker(picker, { status: 'disconnected' });
    if (picker.closeOnCancel || !$('#workspace-dialog').open) toast('Connection lost. The picker could not be confirmed closed. Its status will be checked before the next Browse.', 'warning');
  }

  function waitForPickerConnection(picker) {
    if (!picker.connectionTimer) {
      // Bound connection recovery only; an active folder selection has no timeout.
      picker.connectionTimer = setTimeout(() => disconnectWorkspacePicker(picker), 10000);
    }
  }

  function finishWorkspacePicker(picker, result) {
    if (workspacePicker !== picker) return;
    workspacePicker = null;
    clearTimeout(picker.retry);
    clearTimeout(picker.connectionTimer);
    clearTimeout(picker.cancelTimer);
    if (result.status !== 'disconnected') {
      sessionStorage.removeItem(pickerStorageKey);
      sessionStorage.removeItem(pickerStorageKey + '.cancel');
      sessionStorage.removeItem(pickerStorageKey + '.close');
      sessionStorage.removeItem(pickerStorageKey + '.path');
    }
    picker.socket?.close();
    picker.controls.forEach((control, index) => { control.disabled = picker.disabled[index]; });
    setStatus(picker.feedback.message, picker.feedback.type);
    if (!picker.closeOnCancel && result.status === 'selected' && $('#workspace-dialog').open) {
      const input = $('#workspace-path-input');
      input.value = result.path;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      setStatus('', 'idle');
    } else if (result.status === 'cancelled' || (result.status === 'missing' && picker.cancelRequested)) {
      setStatus('Folder selection cancelled. Your folder path is unchanged.', 'info');
    } else if (result.status === 'disconnected') {
      setStatus('Connection lost. Use Browse to check and close the previous folder picker.', 'warning');
    } else if (!picker.closeOnCancel && (result.status === 'error' || result.status === 'missing')) {
      const message = result.detail || 'The previous folder picker has closed. Use Browse to choose a folder again.';
      setStatus(message, 'error');
      if (!$('#workspace-dialog').open) toast(message, 'warning');
    }
    onStateChange();
    update();
    if (picker.closeOnCancel) onCloseRequested();
    else if ($('#workspace-dialog').open) (result.status === 'selected' ? $('#workspace-path-input') : $('#browse-workspace-btn')).focus({ preventScroll: true });
    if (picker.restartAfterCancel && ['cancelled', 'missing'].includes(result.status)) beginWorkspacePicker();
  }

  function connectWorkspacePicker(picker, start = false) {
    if (workspacePicker !== picker || pickerPageLeaving) return;
    waitForPickerConnection(picker);
    const url = new URL('/api/workspace/picker/' + picker.token, location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(url);
    picker.socket = socket;
    socket.onopen = () => {
      if (workspacePicker !== picker || picker.socket !== socket || pickerPageLeaving) { socket.close(); return; }
      socket.send(JSON.stringify({ action: start ? 'start' : 'resume', ...getWorkspaceScope() }));
      if (picker.cancelRequested) socket.send(JSON.stringify({ action: 'cancel' }));
    };
    socket.onmessage = (event) => {
      if (workspacePicker !== picker || picker.socket !== socket || pickerPageLeaving) return;
      const result = JSON.parse(event.data);
      if (result.status === 'reconnecting') {
        setStatus('Waiting for the previous picker connection to close…');
      } else if (result.status === 'pending') {
        clearTimeout(picker.connectionTimer);
        picker.connectionTimer = null;
        if (!picker.cancelFailed) setStatus(picker.cancelRequested ? 'Stopping folder selection…' : 'Waiting for folder selection…');
      } else if (result.status === 'cancel-error') {
        picker.cancelFailed = true;
        const message = result.detail || 'Could not stop folder selection. Try Stop again.';
        setStatus(message, 'error');
        if (!$('#workspace-dialog').open) toast(message, 'warning');
        update();
      } else if (picker.cancelRequested && !['cancelled', 'missing'].includes(result.status)) {
        // A selected result can race with cancellation. Wait for acknowledgement.
        socket.send(JSON.stringify({ action: 'cancel' }));
      } else {
        finishWorkspacePicker(picker, result);
      }
    };
    socket.onclose = () => {
      if (workspacePicker !== picker || picker.socket !== socket || pickerPageLeaving) return;
      waitForPickerConnection(picker);
      setStatus('Reconnecting to folder picker… Use Stop to cancel selection, or close Workspace to leave.');
      picker.retry = setTimeout(() => connectWorkspacePicker(picker), 1000);
    };
  }

  function beginWorkspacePicker(token = null, resume = false) {
    if (workspacePicker || (!resume && isBusy())) return;
    const savedToken = sessionStorage.getItem(pickerStorageKey);
    token = token || savedToken || crypto.randomUUID();
    const pendingCancel = sessionStorage.getItem(pickerStorageKey + '.cancel') === token;
    const restartAfterCancel = !resume && pendingCancel;
    resume = resume || token === savedToken;
    sessionStorage.setItem(pickerStorageKey, token);
    sessionStorage.setItem(pickerStorageKey + '.path', $('#workspace-path-input').value);
    const controls = Array.from($('#workspace-dialog').querySelectorAll('#apply-workspace, #disconnect-workspace, input'));
    const picker = {
      token, controls, disabled: controls.map((control) => control.disabled),
      feedback: { message: $('#workspace-path-status').textContent, type: $('#workspace-path-status').dataset.state || 'idle' },
      cancelRequested: pendingCancel, closeOnCancel: sessionStorage.getItem(pickerStorageKey + '.close') === token && !restartAfterCancel,
      cancelFailed: false,
      restartAfterCancel, socket: null, retry: null, connectionTimer: null, cancelTimer: null
    };
    if (!picker.closeOnCancel) sessionStorage.removeItem(pickerStorageKey + '.close');
    workspacePicker = picker;
    controls.forEach((control) => { control.disabled = true; });
    setStatus(resume ? 'Reconnecting to folder picker…' : 'Opening folder picker…');
    onStateChange();
    update();
    connectWorkspacePicker(picker, !resume);
    if (pendingCancel) picker.cancelTimer = setTimeout(() => disconnectWorkspacePicker(picker), 5000);
  }

  function cancelWorkspacePicker({ close = false } = {}) {
    const picker = workspacePicker;
    if (!picker) return;
    picker.cancelRequested = true;
    picker.closeOnCancel ||= close;
    picker.cancelFailed = false;
    picker.restartAfterCancel = false;
    sessionStorage.setItem(pickerStorageKey + '.cancel', picker.token);
    if (picker.closeOnCancel) sessionStorage.setItem(pickerStorageKey + '.close', picker.token);
    setStatus('Stopping folder selection…');
    update();
    if (picker.socket?.readyState === WebSocket.OPEN) {
      picker.socket.send(JSON.stringify({ action: 'cancel' }));
      if (!picker.cancelTimer) picker.cancelTimer = setTimeout(() => disconnectWorkspacePicker(picker), 5000);
    } else {
      disconnectWorkspacePicker(picker);
    }
  }

  function restoreWorkspacePicker(workspaceReady) {
    const token = sessionStorage.getItem(pickerStorageKey);
    if (!token) return;
    openWorkspaceDialog();
    const input = $('#workspace-path-input');
    const savedPath = sessionStorage.getItem(pickerStorageKey + '.path');
    if (savedPath !== null) input.value = savedPath;
    const initialPath = input.value;
    let edited = false;
    const markEdited = () => { edited = true; };
    input.addEventListener('input', markEdited);
    beginWorkspacePicker(token, true);
    workspaceReady.then(() => {
      input.removeEventListener('input', markEdited);
      // Fill only missing initial data, never a selected path or a user's draft.
      if (savedPath === null && !edited && input.value === initialPath && !initialPath) {
        input.value = getWorkspaceRoot() || '';
        onStateChange();
      }
    });
  }

  function init() {
    $('#browse-workspace-btn').onclick = () => workspacePicker ? cancelWorkspacePicker() : beginWorkspacePicker();
    window.addEventListener('pagehide', () => {
      pickerPageLeaving = true;
      if (workspacePicker) {
        clearTimeout(workspacePicker.retry);
        clearTimeout(workspacePicker.connectionTimer);
        workspacePicker.connectionTimer = null;
        clearTimeout(workspacePicker.cancelTimer);
        workspacePicker.cancelTimer = null;
        workspacePicker.socket?.close();
      }
    });
    window.addEventListener('pageshow', () => {
      if (!pickerPageLeaving) return;
      pickerPageLeaving = false;
      if (workspacePicker) {
        connectWorkspacePicker(workspacePicker);
        if (workspacePicker.cancelRequested) workspacePicker.cancelTimer = setTimeout(() => disconnectWorkspacePicker(workspacePicker), 5000);
      }
    });
  }

  return { init, update, cancel: cancelWorkspacePicker, restore: restoreWorkspacePicker, isPicking: () => workspacePicker !== null,
    clearStatus() { if (!workspacePicker) setStatus('', 'idle'); } };
}
