// WebSocket client (P4-T07): one shared connection, auto-reconnect with exponential backoff +
// jitter, heartbeat, and channel re-subscription after every reconnect.
import { isMockEnabled, WS_PATH } from './config.js';
import { store } from './store.js';

export class Socket {
  #ws = null;
  #handlers = new Map(); // type → Set<fn>
  #channels = new Set();
  #attempt = 0;
  #manualClose = false;
  #reconnectTimer = null;
  #pingTimer = null;
  #pongTimer = null;
  #status = 'idle';

  constructor({
    url,
    WebSocketImpl = globalThis.WebSocket,
    pingIntervalMs = 20000,
    pongTimeoutMs = 10000,
    minDelayMs = 1000,
    maxDelayMs = 30000,
    random = Math.random,
    onStatus = () => {},
  }) {
    Object.assign(this, {
      url,
      WebSocketImpl,
      pingIntervalMs,
      pongTimeoutMs,
      minDelayMs,
      maxDelayMs,
      random,
      onStatus,
    });
  }

  get status() {
    return this.#status;
  }

  #setStatus(status) {
    if (this.#status === status) return;
    this.#status = status;
    this.onStatus(status);
  }

  /** Backoff with "equal jitter": between 50% and 100% of min(max, min·2^attempt). */
  nextDelay(attempt) {
    const base = Math.min(this.maxDelayMs, this.minDelayMs * 2 ** attempt);
    return Math.round(base / 2 + (base / 2) * this.random());
  }

  connect() {
    this.#manualClose = false;
    clearTimeout(this.#reconnectTimer);
    this.#setStatus(this.#attempt === 0 ? 'connecting' : 'reconnecting');

    const ws = new this.WebSocketImpl(this.url);
    this.#ws = ws;

    ws.onopen = () => {
      this.#attempt = 0;
      this.#setStatus('open');
      if (this.#channels.size) this.#send({ op: 'subscribe', channels: [...this.#channels] });
      this.#startHeartbeat();
    };

    ws.onmessage = (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return; // ignore malformed frames
      }
      if (msg?.type === 'pong') {
        clearTimeout(this.#pongTimer);
        return;
      }
      this.#emit(msg?.type, msg);
      this.#emit('*', msg);
    };

    ws.onclose = () => {
      this.#stopHeartbeat();
      if (this.#ws !== ws) return; // a newer socket replaced this one
      this.#ws = null;
      if (this.#manualClose) {
        this.#setStatus('closed');
        return;
      }
      const delay = this.nextDelay(this.#attempt);
      this.#attempt += 1;
      this.#setStatus('reconnecting');
      this.#reconnectTimer = setTimeout(() => this.connect(), delay);
    };

    // Errors are always followed by close, which handles reconnection.
    ws.onerror = () => {};
    return this;
  }

  close() {
    this.#manualClose = true;
    clearTimeout(this.#reconnectTimer);
    this.#stopHeartbeat();
    if (this.#ws) this.#ws.close();
    else this.#setStatus('closed');
  }

  subscribe(...channels) {
    const added = channels.filter((c) => !this.#channels.has(c));
    added.forEach((c) => this.#channels.add(c));
    if (added.length) this.#send({ op: 'subscribe', channels: added });
  }

  unsubscribe(...channels) {
    const removed = channels.filter((c) => this.#channels.delete(c));
    if (removed.length) this.#send({ op: 'unsubscribe', channels: removed });
  }

  /** Listen for a message type ('*' for all). Returns an unsubscribe function. */
  on(type, handler) {
    if (!this.#handlers.has(type)) this.#handlers.set(type, new Set());
    this.#handlers.get(type).add(handler);
    return () => this.#handlers.get(type)?.delete(handler);
  }

  #emit(type, msg) {
    for (const handler of this.#handlers.get(type) ?? []) {
      try {
        handler(msg.data, msg);
      } catch (err) {
        console.error('[ws] handler error', err);
      }
    }
  }

  #send(payload) {
    if (this.#ws && this.#ws.readyState === 1) this.#ws.send(JSON.stringify(payload));
  }

  #startHeartbeat() {
    this.#stopHeartbeat();
    this.#pingTimer = setInterval(() => {
      this.#send({ op: 'ping' });
      clearTimeout(this.#pongTimer);
      // No pong in time → the connection is dead even if the browser hasn't noticed.
      this.#pongTimer = setTimeout(() => this.#ws?.close(), this.pongTimeoutMs);
    }, this.pingIntervalMs);
  }

  #stopHeartbeat() {
    clearInterval(this.#pingTimer);
    clearTimeout(this.#pongTimer);
  }
}

let shared = null;

/**
 * The app-wide socket, created and connected on first call (concurrent callers share it).
 * Uses the mock feed in mock mode.
 */
export function connectSocket() {
  shared ??= (async () => {
    const loc = globalThis.location;
    let WebSocketImpl = globalThis.WebSocket;
    if (isMockEnabled()) {
      ({ MockWebSocket: WebSocketImpl } = await import('./mock.js'));
    }
    const scheme = loc.protocol === 'https:' ? 'wss' : 'ws';
    return new Socket({
      url: `${scheme}://${loc.host}${WS_PATH}`,
      WebSocketImpl,
      onStatus: (status) => store.set('connection', status),
    }).connect();
  })();
  return shared;
}
