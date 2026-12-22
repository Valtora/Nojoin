import { useState } from "react";

import { without } from "./useSuggestionList";

/** The fields of a draft that differ from the suggestion's own. */
export function changedFields<Draft extends object>(
  own: Draft,
  draft: Partial<Draft>,
): Partial<Draft> {
  return Object.fromEntries(
    Object.entries(draft).filter(([field, value]) => own[field as keyof Draft] !== value),
  ) as Partial<Draft>;
}

/**
 * The edits a person makes to suggestions before adding them, by key.
 *
 * An edit holds only the fields the person changed, so a Refresh that corrects
 * another field of the same suggestion still reaches its row. A row being
 * edited holds them in `editing`. **Save** moves them to `saved`, where **Add**
 * and **Add all** read them, and **Cancel** drops them and keeps what was saved
 * before. `changes` is what Add sends for a row: the edit under way, else the
 * saved one, without any field that says what the suggestion says already.
 *
 * Held by the tab's section, which stays mounted while its tab is closed, so an
 * edit survives a look at another tab.
 */
export function useSuggestionDrafts<Draft extends object>() {
  const [saved, setSaved] = useState<Record<string, Partial<Draft>>>({});
  const [editing, setEditing] = useState<Record<string, Partial<Draft>>>({});

  const start = (key: string) =>
    setEditing((current) => ({ ...current, [key]: saved[key] ?? {} }));
  const change = (key: string, update: Partial<Draft>) =>
    setEditing((current) =>
      key in current ? { ...current, [key]: { ...current[key], ...update } } : current,
    );
  const save = (key: string, own: Draft) => {
    const draft = changedFields(own, editing[key] ?? {});
    setSaved((current) =>
      Object.keys(draft).length ? { ...current, [key]: draft } : without(current, key),
    );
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
  const changes = (key: string, own: Draft): Partial<Draft> =>
    changedFields(own, editing[key] ?? saved[key] ?? {});

  return { saved, editing, start, change, save, cancel, forget, clear, changes };
}

export type SuggestionDrafts<Draft extends object> = ReturnType<typeof useSuggestionDrafts<Draft>>;
