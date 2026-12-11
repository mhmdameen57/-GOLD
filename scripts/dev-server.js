// Local dev server (no Docker needed): serves ./frontend with the production CSP
// and proxies /api/* to the FastAPI dev server. Usage: npm run serve
import { createReadStream } from 'node:fs';
import { stat } from 'node:fs/promises';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'frontend');
const PORT = Number(process.env.PORT ?? 5173);
// Loopback only: this server also runs the trading machine's UI. HOST=0.0.0.0 opens it to the LAN.
const HOST = process.env.HOST ?? '127.0.0.1';
const API = new URL(process.env.API_URL ?? 'http://127.0.0.1:8000');

const CSP =
  "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; " +
  "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; " +
  "form-action 'self'; object-src 'none'";

const TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
  '.webmanifest': 'application/manifest+json',
};

// The API rate-limits logins by X-Real-IP: set it from the socket, never from the client.
function proxiedHeaders(req) {
  const headers = { ...req.headers };
  delete headers['x-forwarded-for'];
  headers['x-real-ip'] = req.socket.remoteAddress ?? '';
  return headers;
}

function proxy(req, res) {
  const upstream = http.request(
    {
      host: API.hostname,
      port: API.port,
      path: req.url,
      method: req.method,
      headers: proxiedHeaders(req),
    },
    (up) => {
      res.writeHead(up.statusCode ?? 502, up.headers);
      up.pipe(res);
    },
  );
  upstream.on('error', () => {
    res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        error: { code: 'BAD_GATEWAY', message: 'API is not running', details: {} },
      }),
    );
  });
  req.pipe(upstream);
}

async function resolveFile(urlPath) {
  let clean;
  try {
    clean = decodeURIComponent(urlPath.split('?')[0]);
  } catch {
    return null; // malformed escape such as /%E0: a 404, not a crash of the whole server
  }
  const candidates = clean.endsWith('/') ? [`${clean}index.html`] : [clean, `${clean}.html`];
  for (const candidate of candidates) {
    const file = path.join(ROOT, path.normalize(candidate));
    if (!file.startsWith(ROOT + path.sep)) return null; // path traversal (and ../frontend-x)
    try {
      if ((await stat(file)).isFile()) return file;
    } catch {
      // try next candidate
    }
  }
  return null;
}

const server = http.createServer(async (req, res) => {
  if (req.url.startsWith('/api/')) return proxy(req, res);

  const file = (await resolveFile(req.url)) ?? path.join(ROOT, '404.html');
  const status = file.endsWith('404.html') && !req.url.startsWith('/404') ? 404 : 200;
  res.writeHead(status, {
    'Content-Type': TYPES[path.extname(file)] ?? 'application/octet-stream',
    'Content-Security-Policy': CSP,
    'X-Content-Type-Options': 'nosniff',
    'Cache-Control': 'no-cache',
  });
  createReadStream(file).pipe(res);
});

// WebSocket: /ws → API /api/v1/ws (same mapping as nginx). Raw TCP pipe after rewriting the path.
server.on('upgrade', (req, socket, head) => {
  if (!req.url.startsWith('/ws')) return socket.destroy();
  const upstream = net.connect(Number(API.port || 80), API.hostname, () => {
    const lines = [`GET /api/v1/ws HTTP/1.1`];
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      const name = req.rawHeaders[i].toLowerCase();
      if (name === 'x-real-ip' || name === 'x-forwarded-for') continue;
      lines.push(`${req.rawHeaders[i]}: ${req.rawHeaders[i + 1]}`);
    }
    lines.push(`X-Real-IP: ${req.socket.remoteAddress ?? ''}`);
    upstream.write(`${lines.join('\r\n')}\r\n\r\n`);
    if (head?.length) upstream.write(head);
    socket.pipe(upstream).pipe(socket);
  });
  const close = () => {
    socket.destroy();
    upstream.destroy();
  };
  upstream.on('error', close);
  socket.on('error', close);
});

server.listen(PORT, HOST, () => {
  console.log(`Frontend: http://${HOST}:${PORT}  (API proxied to ${API.origin})`);
});
