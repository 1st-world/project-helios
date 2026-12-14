/* Own applied work-tool settings, modal drafts, and guarded dismissal. */

import { $, setStatusMessage, toast } from './ui.js';
import { showActionDialog } from './dialogs.js';
import { initializeHelpPopovers } from './help-popovers.js';
import { createFieldValidation } from './field-validation.js';

const fields = [
  ['work-tools-call-limit', 'max_model_calls'],
  ['work-tools-time-target', 'elapsed_time_target_seconds'],
  ['work-tools-cost-target', 'cost_goal_usd']
];

export function createWorkToolSettings({ getWorkspace, isGenerating }) {
  const dialog = $('#work-tools-settings-dialog');
  const form = $('#work-tools-settings-form');
  const approval = $('#work-tools-read-approval');
  const validation = createFieldValidation(form, updateValidity);
  initializeHelpPopovers(dialog);
  let applied = {};
  let readApproval = 'automatic';

  function hasChanges() {
    return approval.value !== readApproval || fields.some(([id, key]) => {
      const input = $(`#${id}`);
      const value = input.value === '' ? undefined : input.valueAsNumber;
      return input.validity.badInput || value !== applied[key];
    });
  }

  function updateApplyButton() {
    $('#apply-work-tools-settings').disabled = isGenerating() || !hasChanges();
  }

  function updateState() {
    const busy = isGenerating();
    for (const [id] of fields) $(`#${id}`).disabled = busy;
    approval.disabled = busy;
    updateApplyButton();
    const status = $('#work-tools-settings-status');
    const message = busy ? 'Settings are read-only while a response is being generated.' : '';
    setStatusMessage(status, message, 'info');
    $('#work-tools-workspace').textContent = getWorkspace().root || 'No workspace connected. Choose one from the sidebar to use Explore project.';
  }

  function restoreDraft() {
    validation.reset();
    approval.value = readApproval;
    for (const [id, key] of fields) {
      const value = applied[key];
      $(`#${id}`).value = value == null ? '' : String(value);
    }
    updateApplyButton();
  }

  function updateValidity() {
    for (const [id, key] of fields) {
      const input = $(`#${id}`);
      input.setCustomValidity('');
      const modelCallLimit = key === 'max_model_calls';
      if (input.validity.badInput || (input.value !== '' && (!Number.isFinite(input.valueAsNumber) || input.valueAsNumber <= 0
          || (modelCallLimit && !Number.isSafeInteger(input.valueAsNumber))))) {
        const range = modelCallLimit
          ? input.valueAsNumber > Number.MAX_SAFE_INTEGER
            ? `Enter a whole number no greater than ${Number.MAX_SAFE_INTEGER.toLocaleString()}`
            : 'Enter a whole number of at least 1'
          : 'Enter a number greater than 0';
        input.setCustomValidity(`${range}, or leave blank for ${modelCallLimit ? 'no limit' : 'no target'}.`);
      }
    }
  }

  function beforeDialogClose() {
    if (!hasChanges()) return true;
    return showActionDialog({ title: 'Discard Work tools changes?',
      description: 'Discard your unapplied changes to Work tools settings?',
      confirmLabel: 'Discard changes', cancelLabel: 'Keep editing', danger: true });
  }

  function open({ focusLimits = false } = {}) {
    $('#work-tools').open = false;
    restoreDraft();
    updateState();
    dialog.showModal();
    if (focusLimits && !isGenerating()) $('#work-tools-call-limit').focus();
  }

  $('#work-tools-settings').onclick = open;
  form.addEventListener('input', updateApplyButton);
  form.addEventListener('change', updateApplyButton);
  form.onsubmit = event => {
    event.preventDefault();
    if (isGenerating() || !hasChanges() || !validation.showErrors()) return;
    applied = Object.fromEntries(fields.map(([id, key]) => [key, $(`#${id}`).valueAsNumber])
      .filter(([, value]) => Number.isFinite(value)));
    readApproval = approval.value;
    dialog.close();
    toast('Work tools settings applied.', 'success');
  };
  document.addEventListener('workspace-change', updateState);
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    restoreDraft();
    $('#work-tools-trigger').focus({ preventScroll: true });
  });
  restoreDraft();
  updateState();
  return { limits: () => ({ ...applied }), readApproval: () => readApproval, beforeDialogClose, updateState, open };
}
