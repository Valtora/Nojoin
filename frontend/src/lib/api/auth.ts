import { browserStorage } from "@/lib/browserStorage";
import { errorCodeMessage } from "@/lib/errorCodes";
import { noteLegalAcceptance } from "@/lib/legalAcceptance";
import { clearStoredNotes, storedNotesSignedIn } from "@/lib/notes/noteStore";
import { useNotificationStore } from "@/lib/notificationStore";
import { noteSignedIn, useSessionStore } from "@/lib/session";
import type { User } from "@/types";
import api, { API_BASE_URL } from "./client";

/** What the sign-in endpoint answers: UI metadata, never the session token. */
export interface LoginResponse {
  force_password_change: boolean;
  is_superuser: boolean;
  username: string;
  /** Whether the account must accept the terms of use first (#1004). */
  legal_acceptance_required?: boolean;
}

/** Set while this browser's HTTP cache may hold what an account opened. */
const CACHE_IN_USE_KEY = "nojoin-cache-in-use";

/**
 * Asks the browser to drop its HTTP cache for Nojoin, which holds the audio,
 * images and previews an account opened. Resolves to whether the server could
 * be asked. No page may wait for it: a browser may go through its whole cache
 * first, for up to a minute, so the request outlives the page. Storage stays:
 * recorded audio still to be uploaded is kept there.
 */
const clearBrowserCache = (): Promise<boolean> =>
  fetch(`${API_BASE_URL}/login/clear-cache`, {
    method: "POST",
    credentials: "include",
    keepalive: true,
  }).then(({ ok }) => ok, () => false);

/**
 * For the sign-in page, once the server says nobody is signed in. A session
 * that ended by itself never signed out, so its cache is still there. After a
 * sign-out it asks once more, because the page that left could not see whether
 * its own request went out.
 */
export const clearCacheLeftBehind = (): void => {
  if (browserStorage.getItem(CACHE_IN_USE_KEY) === null) return;
  browserStorage.removeItem(CACHE_IN_USE_KEY);
  void clearBrowserCache().then((asked) => {
    // The next visit to the sign-in page asks again.
    if (!asked) browserStorage.setItem(CACHE_IN_USE_KEY, "1");
  });
};

/**
 * Records who the browser is signed in as. Once the account's id is known,
 * notes kept in this browser for any other account are removed, so they are
 * never shown or sent as this one (`storedNotesSignedIn`). Whether it must
 * accept the terms of use comes with it.
 */
const signedInAs = (user: {
  username: string;
  force_password_change: boolean;
  id?: number;
  legal_acceptance_required?: boolean;
}) => {
  if (browserStorage.getItem(CACHE_IN_USE_KEY) === null) {
    browserStorage.setItem(CACHE_IN_USE_KEY, "1");
  }
  noteSignedIn(user);
  noteLegalAcceptance(user);
  void storedNotesSignedIn(user.id);
};

export const login = async (
  username: string,
  password: string,
): Promise<LoginResponse> => {
  const formData = new FormData();
  formData.append("username", username);
  formData.append("password", password);

  const response = await api.post<LoginResponse>("/login/session", formData, {
    headers: {
      "Content-Type": "multipart/form-data",
    },
  });
  signedInAs(response.data);
  return response.data;
};

/**
 * Removes what this page keeps for the account: its notification history and
 * its notes not saved yet. It never throws, so nothing here stops a sign-out.
 */
const clearKeptByPage = async (): Promise<void> => {
  try {
    useNotificationStore.getState().clearHistory();
  } catch (error: unknown) {
    console.error("Failed to clear the notification history:", error);
  }
  try {
    await clearStoredNotes();
  } catch (error: unknown) {
    console.error("Failed to clear the notes kept in the browser:", error);
  }
};

/** How long a sign-out waits for the server. */
const LOGOUT_TIMEOUT_MS = 10_000;

/**
 * Signs out and leaves for the sign-in page. Resolves to false, with a notice,
 * if the server did not confirm it. The session may then still work, and only
 * the server can end it, so the page stays: the sign-in page would either look
 * like a finished sign-out or lead straight back here.
 */
export const logout = async (): Promise<boolean> => {
  // Before the session ends: from then on, any other request of this page may
  // be refused and send it to the sign-in page.
  await clearKeptByPage();
  try {
    await api.post("/login/logout", undefined, { timeout: LOGOUT_TIMEOUT_MS });
  } catch (error: unknown) {
    console.error("Logout failed:", error);
    // The page goes on, so it keeps unsaved notes in the browser again.
    void storedNotesSignedIn(useSessionStore.getState().userId ?? undefined);
    useNotificationStore.getState().addNotification({
      id: "sign-out-not-confirmed",
      type: "error",
      persistent: true,
      message:
        "The server did not confirm that you are signed out, so this browser may still be signed in. Try again.",
    });
    return false;
  }
  // Again, for anything kept while the server answered.
  await clearKeptByPage();
  void clearBrowserCache();
  if (typeof window !== "undefined") {
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination -- a full reload is required: this runs outside React (no router), and the reload clears the signed-in session's in-memory client state
    window.location.href = "/login";
  }
  return true;
};

export const getCurrentUser = async (): Promise<User> => {
  const response = await api.get<User>("/users/me");
  signedInAs(response.data);
  return response.data;
};

/** Which sign-in methods the server offers (`GET /login/methods`). */
export interface LoginMethods {
  password: boolean;
  password_policy: "enabled" | "owner_only" | "disabled";
  oidc: { enabled: boolean; display_name: string | null };
}

export const getLoginMethods = async (): Promise<LoginMethods> => {
  const response = await api.get<LoginMethods>("/login/methods");
  return response.data;
};

/**
 * Where a browser goes to sign in through the identity provider. A plain
 * navigation, not a request: the server answers with a redirect to the
 * provider, and the provider sends the browser back to `next`.
 */
export const ssoSignInUrl = (next = "/"): string =>
  `${API_BASE_URL}/login/oidc/start?${new URLSearchParams({ next }).toString()}`;

/**
 * Starts linking the signed-in account to an identity at the provider. A
 * POST, so the trusted-origin check applies; the browser then navigates to
 * the URL it returns.
 */
export const startSsoLink = async (): Promise<string> => {
  const response = await api.post<{ authorization_url: string }>("/login/oidc/link");
  return response.data.authorization_url;
};

/** A readable message for an SSO error code from a redirect's query string. */
export const ssoErrorMessage = (code: string): string =>
  errorCodeMessage(code) ?? "Single sign-on failed. Please try again.";
