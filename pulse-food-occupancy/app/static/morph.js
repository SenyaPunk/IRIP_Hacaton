// Обновление разметки на месте: меняем только то, что изменилось. Картинки не загружаются
// заново, фокус и прокрутка остаются, страница не мигает и не прыгает при каждом обновлении.
// Элементы списков сопоставляются по data-key. Узел с data-island (например, список
// с собственным поведением) заменяется целиком и только если изменилась его разметка.

export function morph(target, html) {
  const template = document.createElement('template');
  template.innerHTML = html;
  children(target, template.content);
}

const key = node => node.nodeType === Node.ELEMENT_NODE ? node.getAttribute('data-key') : null;

function same(a, b) {
  if (a.nodeType !== b.nodeType) return false;
  if (a.nodeType !== Node.ELEMENT_NODE) return true;
  return a.tagName === b.tagName && key(a) === key(b)
    && a.getAttribute('data-island') === b.getAttribute('data-island')
    && (a.tagName !== 'INPUT' || a.type === b.type);
}

// Исходная разметка острова: по ней видно, нужно ли его заменять.
function remember(node) {
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  if (node.hasAttribute('data-island')) node.islandSource = node.outerHTML;
  for (const island of node.querySelectorAll('[data-island]')) island.islandSource = island.outerHTML;
}

function children(parent, source) {
  const keyed = new Map();
  for (const child of parent.children) if (key(child) !== null) keyed.set(key(child), child);
  let cursor = parent.firstChild;
  for (const incoming of [...source.childNodes]) {
    const id = key(incoming);
    let match = id !== null ? keyed.get(id) : cursor && key(cursor) === null ? cursor : null;
    if (match && !same(match, incoming)) match = null;
    if (!match) {
      remember(incoming);
      parent.insertBefore(incoming, cursor);
      continue;
    }
    if (id !== null) keyed.delete(id);
    if (match === cursor) cursor = cursor.nextSibling;
    else parent.insertBefore(match, cursor);
    update(match, incoming);
  }
  while (cursor) {
    const next = cursor.nextSibling;
    cursor.remove();
    cursor = next;
  }
}

function update(node, incoming) {
  if (node.nodeType !== Node.ELEMENT_NODE) {
    if (node.nodeValue !== incoming.nodeValue) node.nodeValue = incoming.nodeValue;
    return;
  }
  if (node.hasAttribute('data-island')) {
    const source = incoming.outerHTML;
    if (node.islandSource !== source) {
      incoming.islandSource = source;
      node.replaceWith(incoming);
    }
    return;
  }
  if (node.isEqualNode(incoming)) {
    formState(node, incoming);
    return;
  }
  for (const { name } of [...node.attributes]) if (!incoming.hasAttribute(name)) node.removeAttribute(name);
  for (const { name, value } of incoming.attributes) if (node.getAttribute(name) !== value) node.setAttribute(name, value);
  formState(node, incoming);
  children(node, incoming);
}

// Состояние полей как после новой отрисовки, кроме текста, который сейчас набирают.
function formState(node, incoming) {
  if (node.tagName !== 'INPUT') return;
  if (node.type === 'checkbox' || node.type === 'radio') {
    node.checked = incoming.hasAttribute('checked');
  } else if (node.type !== 'file' && node !== document.activeElement) {
    const value = incoming.getAttribute('value') ?? '';
    if (node.value !== value) node.value = value;
  }
}
