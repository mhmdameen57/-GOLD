// localStorage can throw (private mode, blocked storage) or be missing (tests); never let it break the app.

export function load(key, fallback = null) {
  try {
    const value = globalThis.localStorage?.getItem(key);
    return value ?? fallback;
  } catch {
    return fallback;
  }
}

export function save(key, value) {
  try {
    if (value === null || value === undefined) globalThis.localStorage?.removeItem(key);
    else globalThis.localStorage?.setItem(key, String(value));
  } catch {
    // Ignore: preferences just won't persist.
  }
}
