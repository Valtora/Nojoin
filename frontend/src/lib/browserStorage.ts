import { createJSONStorage } from "zustand/middleware";

/**
 * Browser storage for what a page can do without. The browser may refuse any
 * use of it: site data can be blocked, or its space used up. A refused read
 * then finds nothing, and a refused write or removal changes nothing: the page
 * carries on with what it has in memory.
 */
const forgiving = (storage: () => Storage) => {
  const attempt = <T>(run: (store: Storage) => T, otherwise: T): T => {
    try {
      return run(storage());
    } catch {
      return otherwise;
    }
  };
  return {
    getItem: (key: string) => attempt<string | null>((store) => store.getItem(key), null),
    setItem: (key: string, value: string) =>
      attempt<void>((store) => store.setItem(key, value), undefined),
    removeItem: (key: string) => attempt<void>((store) => store.removeItem(key), undefined),
  };
};

/** Kept until the browser's site data is cleared, and shared by its tabs. */
export const browserStorage = forgiving(() => window.localStorage);
/** Kept for this tab only, until it closes. */
export const tabStorage = forgiving(() => window.sessionStorage);

/**
 * Where a persisted store keeps its state. Zustand's own default throws a
 * refused write at whoever changed the store.
 */
export const persistedStorage = <T>() => createJSONStorage<T>(() => browserStorage);
