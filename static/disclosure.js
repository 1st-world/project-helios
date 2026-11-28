/* Animate disclosures and reveal them for validation or browser navigation. Settle interrupted transitions and disconnect observers on teardown. */

const revealers = new WeakMap();

export function revealDisclosureAncestors(element, boundary) {
  for (let ancestor = element.parentElement; ancestor && boundary.contains(ancestor); ancestor = ancestor.parentElement) {
    const reveal = revealers.get(ancestor);
    if (reveal) reveal();
    else if (ancestor.localName === 'details') ancestor.open = true;
  }
}

export function createDisclosure(
  container, body, reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)'),
  { header = container.querySelector(':scope > summary'), button } = {},
) {
  const trigger = button ?? header;
  const isOpen = () => button ? !body.hidden : container.open;
  let targetOpen = isOpen();
  let heightAnimation = null;
  let opacityAnimation = null;
  let bodyHeight = body.getBoundingClientRect().height;

  function cancelAnimations() {
    if (heightAnimation) heightAnimation.onfinish = null;
    heightAnimation?.cancel();
    opacityAnimation?.cancel();
    heightAnimation = null;
    opacityAnimation = null;
  }

  function setOpen(open) {
    if (button) {
      if (isOpen() !== open) body.hidden = open ? false : 'until-found';
      const expanded = String(open);
      if (button.getAttribute('aria-expanded') !== expanded) button.setAttribute('aria-expanded', expanded);
    } else {
      if (container.open !== open) container.open = open;
    }
    // Only react to attribute changes that came from outside this controller.
    observer.takeRecords();
  }

  function finish(open = targetOpen) {
    cancelAnimations();
    targetOpen = open;
    setOpen(open);
    container.style.overflow = '';
    delete container.dataset.expanded;
    bodyHeight = body.getBoundingClientRect().height;
  }

  function toggle(open) {
    const startHeight = container.getBoundingClientRect().height;
    const startOpacity = isOpen() ? Number(getComputedStyle(body).opacity) : 0;
    cancelAnimations();
    targetOpen = open;
    if (reducedMotion.matches) return finish();

    if (open) setOpen(true);
    const style = getComputedStyle(container);
    const borderHeight = parseFloat(style.borderTopWidth) + parseFloat(style.borderBottomWidth);
    const endHeight = open ? container.getBoundingClientRect().height : header.getBoundingClientRect().height + borderHeight;
    bodyHeight = body.getBoundingClientRect().height;
    container.style.overflow = 'hidden';
    container.dataset.expanded = String(open);
    const duration = parseFloat(style.getPropertyValue('--motion-duration'));
    const easing = style.getPropertyValue('--motion-easing').trim();
    heightAnimation = container.animate({ height: [`${startHeight}px`, `${endHeight}px`] }, { duration, easing, fill: 'forwards' });
    opacityAnimation = body.animate({ opacity: [startOpacity, open ? 1 : 0] }, { duration, easing, fill: 'forwards' });
    heightAnimation.onfinish = () => finish();
  }

  function onClick(event) {
    event.preventDefault();
    toggle(!targetOpen);
  }

  function onReducedMotion() {
    if (reducedMotion.matches) finish();
  }

  // The browser removes the hidden attribute when revealing a search result or fragment.
  const observer = new MutationObserver(() => {
    const open = isOpen();
    if (open !== targetOpen) finish(open);
  });
  observer.observe(button ? body : container, { attributes: true, attributeFilter: [button ? 'hidden' : 'open'] });
  const resizeObserver = new ResizeObserver(() => {
    const height = body.getBoundingClientRect().height;
    if (heightAnimation && Math.abs(height - bodyHeight) > 0.5) toggle(targetOpen);
    bodyHeight = height;
  });
  resizeObserver.observe(body);
  revealers.set(container, () => finish(true));
  trigger.addEventListener('click', onClick);
  reducedMotion.addEventListener('change', onReducedMotion);

  function destroy() {
    finish();
    revealers.delete(container);
    observer.disconnect();
    resizeObserver.disconnect();
    trigger.removeEventListener('click', onClick);
    reducedMotion.removeEventListener('change', onReducedMotion);
  }

  return { finish, destroy, setOpen: toggle };
}
