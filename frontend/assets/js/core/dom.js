// Safe DOM building: strings always become text nodes, never HTML (P4-T12).

const SVG_NS = 'http://www.w3.org/2000/svg';

/**
 * h('button', { class: 'btn', type: 'button', onClick: fn, dataset: { id: 1 }, hidden: true }, 'Label', childNode)
 * - `on<Event>` keys attach listeners; `dataset` sets data-*; booleans toggle attributes;
 *   null/undefined/false attributes are skipped; children may be strings, nodes, arrays or null.
 */
export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'dataset') Object.assign(el.dataset, value);
    else if (key === 'style' && typeof value === 'object') {
      for (const [prop, v] of Object.entries(value)) el.style.setProperty(prop, v);
    } else if (/^on[A-Z]/.test(key)) el.addEventListener(key.slice(2).toLowerCase(), value);
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

function append(parent, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

/** <svg class="icon"><use href="/assets/icons/sprite.svg#name"/></svg>; `flip` mirrors it in RTL. */
export function icon(name, { flip = false, label } = {}) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'icon');
  if (flip) svg.setAttribute('data-flip', '');
  if (label) {
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', label);
  } else {
    svg.setAttribute('aria-hidden', 'true');
  }
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `/assets/icons/sprite.svg#${name}`);
  svg.append(use);
  return svg;
}

/** Define a custom element once (modules can be imported by several pages). */
export function define(name, ctor) {
  if (!customElements.get(name)) customElements.define(name, ctor);
}

/** Re-run `fn` whenever the language changes while `el` is connected. Returns a disposer. */
export function onLanguageChange(fn) {
  document.addEventListener('languagechange', fn);
  return () => document.removeEventListener('languagechange', fn);
}
