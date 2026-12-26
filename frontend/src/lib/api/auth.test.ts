import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearStoredNotes,
  MemoryNoteStore,
  NOTE_RECORD_VERSION,
  setNoteStoreForTests,
  sharedNoteStore,
  storingStopped,
  type StoredOutbox,
} from "@/lib/notes/noteStore";
import { useNotificationStore } from "@/lib/notificationStore";
import { noteSignedIn, resetSessionForTests, useSessionStore } from "@/lib/session";

import { clearCacheLeftBehind, getCurrentUser, login, logout } from "./auth";
import api from "./client";
import { getUserMe } from "./users";

// The real axios instance runs on the fetch adapter against a stubbed fetch.
// jsdom cannot navigate, so location is a stand-in that logs every
// navigation, whether by href, assign or replace.
const originalAdapter = api.defaults.adapter;

let navigations: string[] = [];

const navigate = (url: string) => {
  navigations.push(url);
};

const serverAnswers = (answer: (url: string) => Promise<Response>) => {
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request | string) => answer(typeof request === "string" ? request : request.url)),
  );
};
const noContent = async () => new Response(null, { status: 204 });
const signedOut = async () => new Response("{}", { status: 401 });
const serverSaysAlice = () =>
  serverAnswers(
    async () =>
      new Response(JSON.stringify({ id: 1, username: "alice", force_password_change: false }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
  );
const cacheRequests = () =>
  vi.mocked(fetch).mock.calls.filter(([request]) => String(request).endsWith("/login/clear-cache"));

describe("logout", () => {
  beforeEach(() => {
    api.defaults.adapter = "fetch";
    navigations = [];
    vi.stubGlobal("location", {
      pathname: "/recordings",
      get href() {
        return "https://nojoin.test/recordings";
      },
      set href(url: string) {
        navigate(url);
      },
      assign: navigate,
      replace: navigate,
    });
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("leaves for the sign-in page once the server ends the session", async () => {
    serverAnswers(async () => new Response(null, { status: 204 }));

    await logout();

    expect(navigations).toEqual(["/login"]);
  });

  it("signs out when what the page keeps cannot be removed", async () => {
    vi.spyOn(useNotificationStore.persist, "clearStorage").mockImplementation(() => {
      throw new Error("no storage");
    });
    serverAnswers(noContent);

    await logout();

    expect(navigations).toEqual(["/login"]);
  });

  it("stays, and says so, when the server does not answer within ten seconds", async () => {
    vi.useFakeTimers();
    useNotificationStore.setState({ activeNotifications: [], history: [] });
    vi.stubGlobal("fetch", vi.fn((request: Request) => new Promise((_, reject) => {
      request.signal.addEventListener("abort", () => reject(request.signal.reason));
    })));
    const signedOut = vi.fn();
    void logout().then(signedOut);

    await vi.advanceTimersByTimeAsync(9_000);
    expect(signedOut).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1_500);

    // The session may still work, so the page must not look signed out.
    expect(signedOut).toHaveBeenCalledWith(false);
    expect(navigations).toEqual([]);
    expect(useNotificationStore.getState().activeNotifications).toEqual([
      expect.objectContaining({ persistent: true, message: expect.stringContaining("may still be signed in") }),
    ]);
    expect(storingStopped()).toBe(false);
  });

  it("does not wait for the browser's cache to be cleared", async () => {
    // Chrome answers this one only once it has been through its whole cache.
    serverAnswers((url) =>
      url.endsWith("/login/clear-cache") ? new Promise(() => undefined) : noContent(),
    );

    await logout();

    expect(navigations).toEqual(["/login"]);
    // It goes on after the page has gone.
    expect(cacheRequests()).toEqual([
      [expect.any(String), expect.objectContaining({ method: "POST", keepalive: true })],
    ]);
  });

  it("has removed what the page keeps before the session ends", async () => {
    noteSignedIn({ username: "alice", id: 1, force_password_change: false });
    useNotificationStore.getState().addNotification({ type: "info", message: "Saved" });
    let leftWhenItEnds: unknown = null;
    serverAnswers(async (url) => {
      if (url.endsWith("/login/logout")) {
        leftWhenItEnds = useNotificationStore.getState().history;
      }
      return noContent();
    });

    await logout();

    expect(leftWhenItEnds).toEqual([]);
    resetSessionForTests();
  });
});

describe("the cache of a session that ended by itself", () => {
  beforeEach(() => {
    api.defaults.adapter = "fetch";
    vi.stubGlobal("location", { pathname: "/login" });
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    vi.unstubAllGlobals();
    resetSessionForTests();
  });

  it("is cleared once from the sign-in page, and again only after another sign-in", async () => {
    serverAnswers(signedOut);
    clearCacheLeftBehind();
    // Nobody had signed in here.
    expect(cacheRequests()).toHaveLength(0);

    serverSaysAlice();
    await getCurrentUser();
    serverAnswers(noContent);
    clearCacheLeftBehind();
    clearCacheLeftBehind();
    expect(cacheRequests()).toHaveLength(1);
  });

  it("is asked for again on the next visit when the server cannot be reached", async () => {
    serverSaysAlice();
    await getCurrentUser();
    serverAnswers(async () => {
      throw new TypeError("Failed to fetch");
    });
    clearCacheLeftBehind();

    await vi.waitFor(() => {
      clearCacheLeftBehind();
      expect(cacheRequests()).toHaveLength(2);
    });
  });
});

describe("a browser that refuses to store anything", () => {
  beforeEach(() => {
    api.defaults.adapter = "fetch";
    navigations = [];
    vi.stubGlobal("location", {
      pathname: "/recordings",
      set href(url: string) {
        navigate(url);
      },
    });
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    resetSessionForTests();
  });

  it("signs in and out when it refuses a write", async () => {
    vi.spyOn(localStorage, "setItem").mockImplementation(() => {
      throw new DOMException("The operation is insecure.", "SecurityError");
    });
    serverSaysAlice();

    expect(await getCurrentUser()).toMatchObject({ username: "alice" });
    useNotificationStore.getState().addNotification({ type: "info", message: "Saved" });
    serverAnswers(noContent);
    await logout();

    expect(navigations).toEqual(["/login"]);
  });
});

describe("notes kept in the browser", () => {
  const ALICE = 1;
  const BOB = 2;
  const alicesNotes: StoredOutbox = {
    version: NOTE_RECORD_VERSION,
    account: ALICE,
    recordingId: "rec-1",
    notes: [],
    draft: { text: "Half a thought", mode: "typing", typingStartMs: null },
    discards: [],
  };
  let store: MemoryNoteStore;

  // `/users/me` names the account by id; the sign-in endpoint does not.
  const signedInAnswer = (username: string, id?: number) => async () =>
    new Response(JSON.stringify({ id, username, force_password_change: false }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });

  beforeEach(async () => {
    api.defaults.adapter = "fetch";
    navigations = [];
    vi.stubGlobal("location", {
      pathname: "/recordings",
      get href() {
        return "https://nojoin.test/recordings";
      },
      set href(url: string) {
        navigate(url);
      },
      assign: navigate,
      replace: navigate,
    });
    resetSessionForTests();
    store = new MemoryNoteStore();
    setNoteStoreForTests(store);
    await store.put(alicesNotes);
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    vi.unstubAllGlobals();
    setNoteStoreForTests(null);
    resetSessionForTests();
  });

  it("removes them before leaving for the sign-in page on sign-out", async () => {
    // A storage that takes its time, as a real one does.
    const clear = store.clear.bind(store);
    vi.spyOn(store, "clear").mockImplementation(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
      await clear();
    });
    let storedAtNavigation: unknown = "unread";
    vi.stubGlobal("location", {
      pathname: "/recordings",
      set href(url: string) {
        navigations.push(url);
        void store.get(ALICE, "rec-1").then((found) => {
          storedAtNavigation = found;
        });
      },
    });
    serverAnswers(async () => new Response(null, { status: 204 }));

    await logout();

    expect(navigations).toEqual(["/login"]);
    await vi.waitFor(() => expect(storedAtNavigation).toBeUndefined());
  });

  it("removes another account's notes once the server names who signed in", async () => {
    serverAnswers(signedInAnswer("bob"));
    await login("bob", "secret");
    // The sign-in alone doesn't name the account by id, so nothing goes yet.
    expect(await store.get(ALICE, "rec-1")).toEqual(alicesNotes);

    serverAnswers(signedInAnswer("bob", BOB));
    await getCurrentUser();

    await vi.waitFor(async () => expect(await store.get(ALICE, "rec-1")).toBeUndefined());
  });

  it("keeps the session and the notes as they are when it is only asked who is signed in", async () => {
    noteSignedIn({ username: "alice", id: ALICE, force_password_change: false });
    serverAnswers(signedInAnswer("bob", BOB));

    expect(await getUserMe()).toMatchObject({ id: BOB, username: "bob" });

    expect(useSessionStore.getState()).toMatchObject({ username: "alice", userId: ALICE });
    expect(await store.get(ALICE, "rec-1")).toEqual(alicesNotes);
  });

  it("removes another account's notes when the browser turns out to be signed in as someone else", async () => {
    serverAnswers(signedInAnswer("bob", BOB));

    await getCurrentUser();

    await vi.waitFor(async () => expect(await store.get(ALICE, "rec-1")).toBeUndefined());
  });

  it("stores notes again once a sign-in is accepted after a sign-out that stayed on the page", async () => {
    await clearStoredNotes();
    expect(sharedNoteStore()).toBeNull();

    // The leave prompt was cancelled, and the user signs in in the dialog.
    serverAnswers(signedInAnswer("alice"));
    await login("alice", "secret");

    expect(sharedNoteStore()).toBe(store);
  });

  it("keeps the account's own notes when it signs in again, under its old name or a new one", async () => {
    serverAnswers(signedInAnswer("alice", ALICE));
    await login("alice", "secret");
    await getCurrentUser();
    expect(await store.get(ALICE, "rec-1")).toEqual(alicesNotes);

    serverAnswers(signedInAnswer("alice-renamed", ALICE));
    await login("alice-renamed", "secret");
    await getCurrentUser();
    expect(await store.get(ALICE, "rec-1")).toEqual(alicesNotes);
  });
});
