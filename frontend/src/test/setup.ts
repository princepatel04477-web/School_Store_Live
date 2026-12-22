/**
 * Vitest setup: Node 25+ exposes a global `localStorage` getter that returns
 * `undefined` (or throws) when `--localstorage-file` is omitted, which can
 * override jsdom's Storage in test suites. Provide a clean in-memory Storage
 * shim whenever `window.localStorage` / `window.sessionStorage` is missing.
 */
function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(String(key), String(value));
    },
  };
}

function ensureStorage(name: 'localStorage' | 'sessionStorage') {
  const target = typeof window !== 'undefined' ? window : globalThis;
  let existing: Storage | undefined;
  try {
    existing = (target as Record<string, unknown>)[name] as Storage | undefined;
  } catch {
    existing = undefined;
  }
  if (existing && typeof existing.getItem === 'function' && typeof existing.clear === 'function') {
    return;
  }
  const shim = createMemoryStorage();
  Object.defineProperty(globalThis, name, {
    value: shim,
    configurable: true,
    writable: true,
  });
  if (typeof window !== 'undefined' && window !== (globalThis as unknown)) {
    Object.defineProperty(window, name, {
      value: shim,
      configurable: true,
      writable: true,
    });
  }
}

if (typeof window !== 'undefined') {
  ensureStorage('localStorage');
  ensureStorage('sessionStorage');
}
