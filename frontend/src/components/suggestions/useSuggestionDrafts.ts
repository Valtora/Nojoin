import { useState } from "react";

import { without } from "./useSuggestionList";

/**
 * The edits a person makes to suggestions before adding them, by key.
 *
 * A row being edited holds its fields in `editing`. **Save** moves them to
 * `saved`, where **Add** and **Add all** read them, unless they are the
 * suggestion's own; **Cancel** drops the edit and keeps what was saved
 * before. `current` is what Add would send for a row: the edit under way,
 * else the saved one, else nothing (the suggestion as it is).
 */
export function useSuggestionDrafts<Draft>(same: (key: string, draft: Draft) => boolean) {
  const [saved, setSaved] = useState<Record<string, Draft>>({});
  const [editing, setEditing] = useState<Record<string, Draft>>({});

  const start = (key: string, initial: Draft) =>
    setEditing((current) => ({ ...current, [key]: saved[key] ?? initial }));
  const change = (key: string, update: Partial<Draft>) =>
    setEditing((current) =>
      key in current ? { ...current, [key]: { ...current[key], ...update } } : current,
    );
  const save = (key: string) => {
    const draft = editing[key];
    if (draft === undefined) return;
    setSaved((current) => (same(key, draft) ? without(current, key) : { ...current, [key]: draft }));
    setEditing((current) => without(current, key));
  };
  const cancel = (key: string) => setEditing((current) => without(current, key));
  /** Forget a row's edits, as once it is added or dismissed. */
  const forget = (key: string) => {
    setSaved((current) => without(current, key));
    setEditing((current) => without(current, key));
  };
  const clear = () => {
    setSaved({});
    setEditing({});
  };
  const current = (key: string): Draft | undefined => editing[key] ?? saved[key];

  return { saved, editing, start, change, save, cancel, forget, clear, current };
}
