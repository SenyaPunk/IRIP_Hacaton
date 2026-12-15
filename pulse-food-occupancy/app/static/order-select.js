// Общий список для способа оплаты и времени выдачи. На старых устройствах
// остаётся системный select с теми же значениями и ограничениями.
let nextId = 0;

export function orderSelect(select) {
  if (!select || !('showPopover' in HTMLElement.prototype)) return;
  const label = select.getAttribute('aria-label');
  const trigger = document.createElement('button');
  trigger.className = 'order-select';
  trigger.type = 'button';
  trigger.disabled = select.disabled;
  trigger.setAttribute('aria-haspopup', 'listbox');
  trigger.setAttribute('aria-expanded', 'false');
  const list = document.createElement('div');
  list.id = 'order-options-' + ++nextId;
  list.popover = 'auto';
  list.className = 'order-options';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', label);
  trigger.setAttribute('aria-controls', list.id);
  trigger.popoverTargetElement = list;
  select.hidden = true;
  select.after(trigger, list);

  function display() {
    const option = select.selectedOptions[0];
    trigger.textContent = option?.dataset.title || option?.label || label;
    trigger.classList.toggle('placeholder', !select.value);
    trigger.setAttribute('aria-label', label + ', ' + trigger.textContent);
    for (const row of list.children) row.setAttribute('aria-selected', row.value === select.value);
  }
  // Сотня интервалов не должна пересобираться при каждом обновлении корзины.
  function build() {
    if (list.childElementCount) return;
    for (const option of select.options) {
      if (!option.value) continue;
      const row = document.createElement('button');
      row.type = 'button';
      row.tabIndex = -1;
      row.value = option.value;
      row.disabled = option.disabled;
      row.setAttribute('role', 'option');
      row.textContent = option.dataset.title || option.label;
      if (option.dataset.note) {
        const note = document.createElement('span');
        note.textContent = option.dataset.note;
        row.append(note);
      }
      list.append(row);
    }
    display();
  }
  function position(event) {
    const rect = trigger.getBoundingClientRect();
    if (!trigger.isConnected || !list.matches(':popover-open')) {
      detach();
      return;
    }
    if (rect.bottom < 0 || rect.top > innerHeight) {
      if (event?.type === 'scroll') list.hidePopover();
      return;
    }
    const above = rect.top - 10;
    const below = innerHeight - rect.bottom - 10;
    const up = below < Math.min(256, list.scrollHeight + 2) && above > below;
    Object.assign(list.style, {
      width: rect.width + 'px', left: rect.left + 'px',
      top: up ? 'auto' : rect.bottom + 4 + 'px',
      bottom: up ? innerHeight - rect.top + 4 + 'px' : 'auto',
      maxHeight: Math.min(288, Math.max(84, up ? above : below)) + 'px',
    });
  }
  function focusRow(row) {
    if (!row) return;
    row.focus({ preventScroll: true });
    row.scrollIntoView({ block: 'nearest' });
  }
  const enabled = () => [...list.querySelectorAll('button:enabled')];
  list.addEventListener('beforetoggle', event => {
    const open = event.newState === 'open';
    trigger.setAttribute('aria-expanded', String(open));
    if (open) build();
  });
  function detach() {
    window.removeEventListener('resize', position);
    window.removeEventListener('scroll', position);
  }
  list.addEventListener('toggle', event => {
    if (event.newState !== 'open' || !list.isConnected) return detach();
    window.addEventListener('resize', position);
    window.addEventListener('scroll', position, { passive: true });
    position();
    focusRow(list.querySelector('[aria-selected=true]:enabled') || enabled()[0]);
  });
  trigger.addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    list.showPopover();
  });
  list.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      event.preventDefault();
      list.hidePopover();
      trigger.focus({ preventScroll: true });
      return;
    }
    if (event.key === 'Tab') {
      list.hidePopover();
      trigger.focus({ preventScroll: true });
      return;
    }
    const rows = enabled();
    const index = rows.indexOf(document.activeElement);
    const next = { ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: rows.length - 1,
      PageDown: index + 6, PageUp: index - 6 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    focusRow(rows[Math.max(0, Math.min(next, rows.length - 1))]);
  });
  list.addEventListener('click', event => {
    const row = event.target.closest('button:enabled');
    if (!row) return;
    list.hidePopover();
    trigger.focus({ preventScroll: true });
    if (row.value === select.value) return;
    select.value = row.value;
    display();
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
  display();
}
