// P4-T05 gate: ar.json and en.json must have identical keys and matching {placeholders},
// and every key used in HTML (data-i18n) or JS (t('...')) must exist.
import { readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'frontend');
const LANGS = ['ar', 'en'];

function flatten(obj, prefix = '', out = {}) {
  for (const [k, v] of Object.entries(obj)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === 'object') flatten(v, key, out);
    else out[key] = v;
  }
  return out;
}

const dicts = Object.fromEntries(
  LANGS.map((l) => [l, flatten(JSON.parse(readFileSync(path.join(ROOT, 'assets/i18n', `${l}.json`), 'utf8')))]),
);

const errors = [];
const [base, ...others] = LANGS;
const placeholders = (s) => [...String(s).matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort().join(',');

for (const other of others) {
  for (const key of Object.keys(dicts[base])) {
    if (!(key in dicts[other])) errors.push(`missing in ${other}.json: ${key}`);
    else if (placeholders(dicts[base][key]) !== placeholders(dicts[other][key])) {
      errors.push(`placeholder mismatch for "${key}": ${base}={${placeholders(dicts[base][key])}} ${other}={${placeholders(dicts[other][key])}}`);
    }
  }
  for (const key of Object.keys(dicts[other])) {
    if (!(key in dicts[base])) errors.push(`missing in ${base}.json: ${key}`);
  }
}

// Collect statically referenced keys from source files.
function walk(dir, files = []) {
  for (const name of readdirSync(dir)) {
    if (['vendor', 'mocks', 'tests', 'node_modules'].includes(name)) continue;
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) walk(full, files);
    else if (/\.(html|js)$/.test(name)) files.push(full);
  }
  return files;
}

const used = new Map();
const note = (key, file) => used.set(key, used.get(key) ?? path.relative(ROOT, file));
for (const file of walk(ROOT)) {
  const src = readFileSync(file, 'utf8');
  // Matches HTML (data-i18n="k") and JS object literals ('data-i18n': 'k').
  for (const m of src.matchAll(/data-i18n['"]?\s*[=:]\s*['"]([\w.]+)['"]/g)) note(m[1], file);
  for (const m of src.matchAll(/data-i18n-attr['"]?\s*[=:]\s*['"]([^'"]+)['"]/g)) {
    for (const pair of m[1].split(';')) {
      const key = pair.split(':')[1]?.trim();
      if (key && /^[\w.]+$/.test(key)) note(key, file);
    }
  }
  // Only literal keys: t('a.b') / t("a.b"). Template keys (t(`status.${x}`)) can't be resolved statically.
  for (const m of src.matchAll(/\bt\(\s*['"]([\w.]+)['"]/g)) note(m[1], file);
}

for (const [key, file] of used) {
  if (!(key in dicts[base])) errors.push(`unknown key "${key}" used in ${file}`);
}

if (errors.length) {
  errors.forEach((e) => console.error(`✖ ${e}`));
  process.exit(1);
}
console.log(`✔ i18n: ${Object.keys(dicts[base]).length} keys in ${LANGS.join('/')}, ${used.size} static references resolved.`);
