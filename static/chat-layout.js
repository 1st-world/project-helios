/* Measure chat scrollbar gutters and manage the layout and keyboard access of message tables. */

export function observeChatGutter(chat) {
  const paneStyle = chat.parentElement.style;
  const setChatGutter = (gutterWidth) => {
    const gutter = Math.max(0, gutterWidth / 2);
    const value = `${Number(gutter.toFixed(2))}px`;
    if (paneStyle.getPropertyValue('--chat-scrollbar-gutter') !== value) {
      paneStyle.setProperty('--chat-scrollbar-gutter', value);
    }
  };
  setChatGutter(chat.offsetWidth - chat.clientWidth);
  const observer = new ResizeObserver(([entry]) => {
    const borderBox = entry?.borderBoxSize;
    const borderWidth = (borderBox?.[0] ?? borderBox)?.inlineSize;
    const contentWidth = entry?.contentRect?.width;
    let gutterWidth;
    if (Number.isFinite(borderWidth) && Number.isFinite(contentWidth)) {
      const { paddingLeft, paddingRight } = getComputedStyle(chat);
      gutterWidth = borderWidth - contentWidth - parseFloat(paddingLeft) - parseFloat(paddingRight);
    }
    if (!Number.isFinite(gutterWidth)) gutterWidth = chat.offsetWidth - chat.clientWidth;
    // Apply the inset after observer delivery because it changes the content box.
    setTimeout(() => setChatGutter(gutterWidth), 0);
  });
  observer.observe(chat);
}

export function createMessageTableLayout() {
  const observer = new ResizeObserver((entries) => {
    entries.forEach(({ target }) => {
      const scroll = target.closest('.message-table-scroll');
      if (scroll) scroll.tabIndex = scroll.scrollWidth > scroll.clientWidth ? 0 : -1;
    });
  });

  return {
    wrap(root) {
      root.querySelectorAll('table').forEach((table) => {
        const scroll = document.createElement('div');
        scroll.className = 'message-table-scroll';
        scroll.tabIndex = -1;
        table.replaceWith(scroll);
        scroll.append(table);
        observer.observe(scroll);
        observer.observe(table);
      });
    },
    unobserve(root) {
      root.querySelectorAll('.message-table-scroll > table').forEach((table) => {
        observer.unobserve(table);
        observer.unobserve(table.parentElement);
      });
    }
  };
}
