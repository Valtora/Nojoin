/** What came of sending a meeting's notes to the server once. */
export type NotesPutResult =
  | { status: "saved"; revision?: string }
  /** They changed since `base`, to `notes`. */
  | { status: "conflict"; base?: string; revision: string; notes: string | null }
  /** A run under way will write them. */
  | { status: "run"; base?: string; message: string | null }
  /** The server or the connection failed, or the session has ended. */
  | { status: "failure"; base?: string; message?: undefined }
  /** Sending it again would be refused again. */
  | { status: "refused"; message: string | null };

/** How an edit of a meeting's notes ended. Until then it is not saved, and the page holds it. */
export type NotesSaveOutcome =
  | { status: "saved"; revision?: string }
  /** The user took the other version of the notes instead. */
  | { status: "theirs" }
  /** A newer save, which holds the text typed since, took its place. */
  | { status: "superseded" }
  /** Never saved. The user has been told, with the text to copy. */
  | { status: "failed" };

/** The newest text of a meeting's notes that is not saved yet, from when it is sent. */
export interface UnsavedNotes {
  notes: string;
  /** The revision the text was edited from. */
  base: () => string | undefined;
  /** Resolves once it is saved, or given up. */
  ended: Promise<NotesSaveOutcome>;
}
