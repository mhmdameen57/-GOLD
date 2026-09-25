import { load, save } from './storage.js';

export const API_BASE = '/api/v1';
export const WS_PATH = '/ws';
export const SUPPORTED_LANGS = ['ar', 'en'];
export const DEFAULT_LANG = 'ar';
export const REQUEST_TIMEOUT_MS = 15000;

/** Candle duration in seconds per timeframe. */
export const TIMEFRAMES = Object.freeze({
  M1: 60,
  M5: 300,
  M15: 900,
  H1: 3600,
  H4: 14400,
  D1: 86400,
  W1: 604800,
});

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);

/**
 * Mock mode (P4-T11): serve fixtures instead of the API. Only allowed on localhost so a
 * production user can never be shown fake prices. `?mock=1` turns it on (sticky), `?mock=0` off.
 */
export function isMockEnabled(loc = globalThis.location) {
  if (!loc || !LOCAL_HOSTS.has(loc.hostname)) return false;
  const param = new URLSearchParams(loc.search).get('mock');
  if (param === '1' || param === '0') save('mock', param === '1' ? '1' : null);
  return load('mock') === '1';
}
