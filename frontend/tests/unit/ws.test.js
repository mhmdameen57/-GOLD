import assert from 'node:assert/strict';
import { afterEach, beforeEach, mock, test } from 'node:test';

import { Socket } from '../../assets/js/core/ws.js';

class FakeWS {
  static instances = [];
  readyState = 0;
  sent = [];
  constructor(url) {
    this.url = url;
    FakeWS.instances.push(this);
  }
  send(data) {
    this.sent.push(JSON.parse(data));
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  receive(msg) {
    this.onmessage?.({ data: typeof msg === 'string' ? msg : JSON.stringify(msg) });
  }
  close() {
    this.readyState = 3;
    this.onclose?.({});
  }
}

beforeEach(() => {
  FakeWS.instances = [];
  mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
});
afterEach(() => mock.timers.reset());

function make(opts = {}) {
  const statuses = [];
  const socket = new Socket({
    url: 'ws://test/ws',
    WebSocketImpl: FakeWS,
    random: () => 1, // deterministic jitter: upper bound
    onStatus: (s) => statuses.push(s),
    ...opts,
  });
  return { socket, statuses };
}

test('backoff doubles up to the cap, with jitter between 50% and 100%', () => {
  const { socket } = make({ random: () => 0 });
  assert.deepEqual(
    [0, 1, 2, 3, 10].map((a) => socket.nextDelay(a)),
    [500, 1000, 2000, 4000, 15000],
  );
  const high = make({ random: () => 1 }).socket;
  assert.deepEqual(
    [0, 5, 10].map((a) => high.nextDelay(a)),
    [1000, 30000, 30000],
  );
});

test('subscribes on open and dispatches messages by type', () => {
  const { socket, statuses } = make();
  socket.subscribe('prices', 'signals');
  const got = [];
  socket.on('price.tick', (data) => got.push(data.price));
  socket.connect();
  const ws = FakeWS.instances[0];
  ws.open();
  assert.deepEqual(ws.sent[0], { op: 'subscribe', channels: ['prices', 'signals'] });
  ws.receive({ type: 'price.tick', data: { price: 2650.1 } });
  ws.receive('not json'); // ignored
  assert.deepEqual(got, [2650.1]);
  assert.deepEqual(statuses, ['connecting', 'open']);
});

test('reconnects after an unexpected close and re-subscribes', () => {
  const { socket, statuses } = make();
  socket.subscribe('signals');
  socket.connect();
  FakeWS.instances[0].open();
  FakeWS.instances[0].close();
  assert.equal(statuses.at(-1), 'reconnecting');
  assert.equal(FakeWS.instances.length, 1);
  mock.timers.tick(1000); // first retry delay with random=1
  assert.equal(FakeWS.instances.length, 2);
  FakeWS.instances[1].open();
  assert.deepEqual(FakeWS.instances[1].sent[0], { op: 'subscribe', channels: ['signals'] });
  assert.equal(statuses.at(-1), 'open');
});

test('heartbeat: ping every interval, close when no pong arrives', () => {
  const { socket } = make({ pingIntervalMs: 20000, pongTimeoutMs: 10000 });
  socket.connect();
  const ws = FakeWS.instances[0];
  ws.open();
  mock.timers.tick(20000);
  assert.deepEqual(ws.sent.at(-1), { op: 'ping' });
  ws.receive({ type: 'pong' }); // answered → stays open
  mock.timers.tick(10000);
  assert.equal(ws.readyState, 1);
  mock.timers.tick(10000); // next ping, no pong this time
  mock.timers.tick(10000);
  assert.equal(ws.readyState, 3);
  assert.equal(socket.status, 'reconnecting');
});

test('manual close does not reconnect', () => {
  const { socket, statuses } = make();
  socket.connect();
  FakeWS.instances[0].open();
  socket.close();
  mock.timers.tick(60000);
  assert.equal(FakeWS.instances.length, 1);
  assert.equal(statuses.at(-1), 'closed');
});

test('a throwing handler does not break other handlers', () => {
  const { socket } = make();
  const seen = [];
  mock.method(console, 'error', () => {});
  socket.on('x', () => {
    throw new Error('boom');
  });
  socket.on('x', () => seen.push('ok'));
  socket.connect();
  FakeWS.instances[0].open();
  FakeWS.instances[0].receive({ type: 'x', data: {} });
  assert.deepEqual(seen, ['ok']);
});
