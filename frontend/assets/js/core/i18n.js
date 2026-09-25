// Translations (P4-T05): JSON dictionaries, data-i18n attributes, and document direction.
import { DEFAULT_LANG, SUPPORTED_LANGS } from './config.js';
import { setFormatLanguage } from './format.js';
import { load, save } from './storage.js';

let dict = {};
let lang = DEFAULT_LANG;
const warned = new Set();

/** Resolve a dotted key ("nav.signals") in a nested dictionary. */
export function lookup(dictionary, key) {
  const value = key
    .split('.')
    .reduce(
      (node, part) => (node === null || node === undefined ? undefined : node[part]),
      dictionary,
    );
  return typeof value === 'string' ? value : undefined;
}

/** Replace {name} placeholders; unknown placeholders are left as-is. */
export function interpolate(template, vars = {}) {
  return template.replace(/\{(\w+)\}/g, (match, name) =>
    name in vars ? String(vars[name]) : match,
  );
}

/** Translate a key. Missing keys return the key itself (and warn once) so the UI never shows blanks. */
export function t(key, vars) {
  const value = lookup(dict, key);
  if (value === undefined) {
    if (!warned.has(key)) {
      warned.add(key);
      console.warn(`[i18n] missing key "${key}" for "${lang}"`);
    }
    return key;
  }
  return vars ? interpolate(value, vars) : value;
}

/** True when the current dictionary has a string for `key`. */
export function hasKey(key) {
  return lookup(dict, key) !== undefined;
}

export function getLanguage() {
  return lang;
}

export function getDirection(language = lang) {
  return language === 'ar' ? 'rtl' : 'ltr';
}

/**
 * Apply translations to every element under `root`:
 *   data-i18n="<key>"                           → textContent
 *   data-i18n-attr="placeholder:<key>;title:<key>" → attributes
 */
export function applyTranslations(root = document) {
  for (const el of root.querySelectorAll('[data-i18n]')) {
    el.textContent = t(el.dataset.i18n);
  }
  for (const el of root.querySelectorAll('[data-i18n-attr]')) {
    for (const pair of el.dataset.i18nAttr.split(';')) {
      const [attr, key] = pair.split(':').map((s) => s.trim());
      if (attr && key) el.setAttribute(attr, t(key));
    }
  }
}

async function fetchDictionary(language) {
  const res = await fetch(`/assets/i18n/${language}.json`, { cache: 'no-cache' });
  if (!res.ok) throw new Error(`Failed to load ${language}.json (${res.status})`);
  return res.json();
}

/** Switch language: load dictionary, update <html lang/dir>, re-translate, notify listeners. */
export async function setLanguage(language, { persist = true } = {}) {
  const next = SUPPORTED_LANGS.includes(language) ? language : DEFAULT_LANG;
  dict = await fetchDictionary(next);
  lang = next;
  setFormatLanguage(next);
  if (persist) save('lang', next);

  const root = document.documentElement;
  root.lang = next;
  root.dir = getDirection(next);
  applyTranslations(document);
  document.dispatchEvent(new CustomEvent('languagechange', { detail: { lang: next } }));
}

/** Initial load: saved preference → <html lang> → default. */
export function initI18n() {
  const saved = load('lang');
  const initial = SUPPORTED_LANGS.includes(saved)
    ? saved
    : document.documentElement.lang || DEFAULT_LANG;
  return setLanguage(initial, { persist: false });
}

/** Test helper: inject a dictionary without fetching. */
export function _setDictionary(language, dictionary) {
  lang = language;
  dict = dictionary;
  setFormatLanguage(language);
}
