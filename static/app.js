/* Connect frontend feature modules and start the initial page and session restoration. */

import { createChat } from './chat.js';
import { createProfiles } from './profiles.js';
import { createWorkspace } from './workspace.js';
import { initializeUI } from './ui.js';
import { initializeSettings } from './settings.js';
import { createUsage } from './usage.js';
import { createWorkRuns } from './work-runs.js';
import { createWorkProposalReview } from './work-proposal-review.js';
import { createWorkWriteRecovery } from './work-write-recovery.js';
import { createWorkToolSettings } from './work-tool-settings.js';
import { createContextUsage } from './context-usage.js';

const workspace = createWorkspace({
  getActiveProfileId: () => profiles.getSelectedProfileId(),
  getModelContextSignature: () => profiles.getModelContextSignature(),
  onWorkspaceSaved: (id, version, binding) => chat.setWorkspaceVersion(id, version, binding),
  onAttachmentsChange: () => contextUsage.refresh()
});
const profiles = createProfiles({ isGenerating: () => chat.isGenerating(), onModelContextChange: () => workspace.modelContextChanged(),
  onSelectionChange() {
    chat.updateComposerState();
    contextUsage.refresh();
  } });
const contextUsage = createContextUsage({ getWorkspace: workspace.getWorkspaceInfo,
  getModelSelection: profiles.getModelSelection, getAttachments: workspace.getAttachmentReferences,
  getPausedRun: () => chat.getPausedRun(), getActiveRequest: () => chat.getActiveRequest() });
const writeRecovery = createWorkWriteRecovery();
const exploration = createWorkRuns({
  getWorkspace: workspace.getWorkspaceInfo,
  chooseWorkspace: workspace.chooseWorkspace,
  getLimits: () => workToolSettings.limits(),
  getReadApproval: () => workToolSettings.readApproval(),
  getWorkspaceChangePolicy: () => workToolSettings.workspaceChangePolicy(),
  proposalReview: createWorkProposalReview(),
  writeRecovery,
  onSelectionChange() {
    workToolSettings.updateState();
    contextUsage.refresh({ force: true });
  },
  onAction(action, context) {
    if (action === 'work-settings') return workToolSettings.open({ focusLimits: true, returnFocus: context.returnFocus });
    if (action === 'prepare-request') return chat.prepareExploration(context);
    if (action === 'resume-run') return chat.resumeWorkRun(context);
    if (action === 'stop-run') return chat.stopWorkRun(context);
    if (action === 'approve-read' || action === 'deny-read') return chat.decideWorkApproval(context, action === 'approve-read' ? 'approve' : 'deny');
    if (action === 'decide-edit') return chat.decideWorkApproval(context, context.decision);
    if (action === 'workspace') return workspace.chooseWorkspace();
    if (action === 'attachments') return document.querySelector('#load-file').click();
    return profiles.openSettings({ connections: 'connections', usage: 'usage', limits: 'context' }[action]);
  },
  renderContent: (render, options) => chat.renderUsageContent(render, options),
  onPausedChange: (id, run) => chat.setPausedRun(id, run),
  onApprovalChange: (id, run) => chat.setApprovalRun(id, run)
});
const chat = createChat({
  exploration,
  getActiveProfileId: profiles.getSelectedProfileId,
  getModelSelection: profiles.getModelSelection,
  onPausedModelChange: profiles.setPausedRun,
  prepareRequestProfile: profiles.prepareRequestProfile,
  selectModel: profiles.selectConversation,
  startModelDraft: profiles.startDraft,
  adoptModel: profiles.adoptConversation,
  refreshModelSelection: profiles.refreshModelSelection,
  prepareAttachmentSelection: workspace.prepareAttachmentSelection,
  restoreAttachments: workspace.restoreAttachments,
  reuseAttachment: workspace.openFileDialog,
  getWorkspaceContext: workspace.getWorkspaceContext,
  selectWorkspace: workspace.selectConversation,
  chooseWorkspace: workspace.chooseWorkspace,
  startWorkspaceDraft: workspace.startDraft,
  adoptWorkspace: workspace.adoptConversation,
  clearFocusFiles: workspace.clearFocusFiles,
  openSettings: profiles.openSettings,
  onInputContextEvent: contextUsage.updateCall,
  onDraftChange: contextUsage.refresh,
  onMemoryUpdated: () => contextUsage.refresh({ force: true }),
  onConversationChange: id => usage.selectConversation(id),
  onGeneratingChange(value) {
    workspace.setGenerating(value);
    profiles.setGenerating(value);
    usage.setGenerating(value);
    exploration.setGenerating(value);
    workToolSettings.updateState();
    contextUsage.refresh({ force: true });
  }
});
const workToolSettings = createWorkToolSettings({
  getWorkspace: workspace.getWorkspaceInfo, isGenerating: chat.isGenerating, editsEnabled: exploration.editsEnabled
});
const usage = createUsage({ footer: chat.usageFooter, renderFooter: chat.renderUsageContent });
usage.init();

document.addEventListener('workspace-change', () => contextUsage.refresh());
for (const type of ['app-settings-saved', 'tokenizer-changed']) {
  document.querySelector('#settings-dialog').addEventListener(type, () => contextUsage.refresh({ force: true }));
}

const settings = initializeSettings({
  onConversationUsageVisibilityChange(visible) {
    chat.setUsageVisibility(visible);
    usage.setFooterVisible(visible);
  },
  onResponseUsageVisibilityChange: chat.setResponseUsageVisibility,
  onConversationsRemoved: chat.forgetRemovedConversations,
  hasUnsavedProfileChanges: profiles.hasUnsavedChanges,
  isProfileSaving: profiles.isSaving
});
initializeUI({
  beforeDialogClose(dialog) {
    if (dialog.id === 'workspace-dialog') return workspace.beforeDialogClose();
    if (dialog.id === 'file-dialog') return workspace.beforeAttachmentDialogClose();
    if (dialog.id === 'settings-dialog') return settings.beforeDialogClose();
    if (dialog.id === 'storage-cleanup-dialog') return settings.canCloseStorageCleanup();
    if (dialog.id === 'work-tools-settings-dialog') return workToolSettings.beforeDialogClose();
    if (dialog.id === 'work-write-recovery-dialog') return writeRecovery.beforeDialogClose();
    return true;
  }
});
workspace.init();
profiles.init();
chat.init();

profiles.checkHealth();
const workspaceReady = chat.newChat();
profiles.load();
workspaceReady.then(() => workspace.restorePicker(workspaceReady));
