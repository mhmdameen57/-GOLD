// Minimal global state (P4-T08): key/value with change events, no dependencies.

export class Store extends EventTarget {
  #state;

  constructor(initial = {}) {
    super();
    this.#state = { ...initial };
  }

  get(key) {
    return this.#state[key];
  }

  /** Set a value; listeners fire only when it actually changes (Object.is). */
  set(key, value) {
    const prev = this.#state[key];
    if (Object.is(prev, value)) return;
    this.#state[key] = value;
    this.dispatchEvent(new CustomEvent(`change:${key}`, { detail: { key, value, prev } }));
    this.dispatchEvent(new CustomEvent('change', { detail: { key, value, prev } }));
  }

  /** Shallow-merge into an object value. */
  patch(key, partial) {
    this.set(key, { ...(this.#state[key] ?? {}), ...partial });
  }

  /**
   * Subscribe to one key. Returns an unsubscribe function.
   * With `immediate: true` the handler also runs once now with the current value.
   */
  subscribe(key, handler, { immediate = false } = {}) {
    const listener = (e) => handler(e.detail.value, e.detail.prev);
    this.addEventListener(`change:${key}`, listener);
    if (immediate) handler(this.#state[key], undefined);
    return () => this.removeEventListener(`change:${key}`, listener);
  }
}

export const store = new Store({
  user: null,
  settings: null,
  killSwitch: { active: false },
  connection: 'idle', // idle | connecting | open | reconnecting | closed
  openTrades: [],
  mock: false,
});
