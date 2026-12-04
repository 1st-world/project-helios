/* Show attachments on sent messages and let users select saved copies for their next message. */

import { attachmentIcon, attachmentKey, attachmentSize, attachmentSourceLabel } from './attachment-display.js';
import { refreshIcons } from './ui.js';

function icon(name) {
  const element = document.createElement('i');
  element.dataset.lucide = name;
  element.setAttribute('aria-hidden', 'true');
  return element;
}

function messageAttachment(reference, filesById, workspaceBinding) {
  if (reference.source === 'workspace') {
    const available = Boolean(workspaceBinding?.root && workspaceBinding.available === true
      && Number.isInteger(reference.workspace_revision) && reference.workspace_session_id
      && reference.workspace_revision === workspaceBinding.revision
      && reference.workspace_session_id === workspaceBinding.session_id);
    return { reference, path: reference.path, available };
  }
  const info = filesById?.[reference.attachment_id];
  return {
    reference,
    path: info?.filename || `Attachment (${reference.attachment_id.slice(0, 8)})`,
    size_bytes: info?.size_bytes,
    available: info?.available
  };
}

export function createMessageAttachments({ onReuse, isLocked }) {
  const el = document.createElement('ul');
  el.className = 'message-attachments';
  el.setAttribute('role', 'list');
  el.setAttribute('aria-label', 'Attachments');
  el.hidden = true;
  let rendered = '';

  function renderAttachment(file) {
    const chip = document.createElement('li');
    chip.className = 'message-attachment-chip';
    const name = document.createElement('span');
    name.className = 'message-attachment-name';
    name.textContent = file.path;
    const unavailable = file.available === false;
    chip.title = [file.path, attachmentSourceLabel(file), attachmentSize(file.size_bytes), unavailable ? 'Unavailable' : '']
      .filter(Boolean).join('\n');
    chip.append(icon(attachmentIcon(file.path)), name);

    if (unavailable) {
      const status = document.createElement('span');
      status.className = 'message-attachment-status';
      status.textContent = 'Unavailable';
      chip.append(status);
    }
    if (file.reference.source === 'upload' && file.available === true) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'message-attachment-reuse';
      button.dataset.mutatesConversation = '';
      button.dataset.requiresResolvedWork = '';
      button.title = 'Use in next message';
      button.setAttribute('aria-label', `Use ${file.path} in next message`);
      button.disabled = isLocked();
      button.append(icon('plus'));
      button.onclick = () => {
        if (!isLocked()) onReuse(file);
      };
      chip.append(button);
    }
    return chip;
  }

  function setSources(sources, filesById, workspaceBinding) {
    const files = (sources || []).map(reference => messageAttachment(reference, filesById, workspaceBinding));
    const key = JSON.stringify(files.map(file => [attachmentKey(file), file.path, file.size_bytes, file.available]));
    if (rendered === key) return;
    rendered = key;
    el.hidden = !files.length;
    el.replaceChildren(...files.map(renderAttachment));
    refreshIcons(el);
  }

  return { el, setSources };
}
