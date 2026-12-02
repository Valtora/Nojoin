import type { ConnectedAppIdentity, OAuthRedirectKind, OAuthVerifiedApp } from "@/types";

/**
 * Words for an app connected through the MCP connector. Any app can register
 * under any name, "Claude" included, so the server classes each app from the
 * redirect URIs its client registered, as the consent page does
 * (backend/services/oauth_client_identity.py), and only a verified app is
 * called by its product's name. Every other app is described by what it is,
 * with the name it chose shown as its own claim.
 */

type Identity = Pick<ConnectedAppIdentity, "client_name" | "redirect_kind" | "verified_app">;

/** Products the server can name from their redirect host, with their marks. */
export const VERIFIED_APPS: Record<OAuthVerifiedApp, { name: string; logo: string }> = {
  claude: { name: "Claude", logo: "/assets/connectors/claude.png" },
};

const TITLES: Record<Exclude<OAuthRedirectKind, "verified">, string> = {
  local: "App on this computer",
  unverified: "Unverified app",
};

const SUBJECTS: Record<Exclude<OAuthRedirectKind, "verified">, string> = {
  local: "An app on this computer",
  unverified: "An unverified app",
};

/** The product a verified app is, or null. */
export function verifiedAppOf(identity: Pick<Identity, "redirect_kind" | "verified_app">) {
  if (identity.redirect_kind !== "verified" || !identity.verified_app) {
    return null;
  }
  return VERIFIED_APPS[identity.verified_app] ?? null;
}

/**
 * The kind to show. A "verified" answer naming an app this build has no entry
 * for reads as unverified rather than borrowing another app's name.
 */
export function shownKind(identity: Pick<Identity, "redirect_kind" | "verified_app">): OAuthRedirectKind {
  if (verifiedAppOf(identity)) {
    return "verified";
  }
  return identity.redirect_kind === "local" ? "local" : "unverified";
}

/** The name the app chose for itself; null for a verified app or one that gave none. */
export function chosenName(identity: Identity): string | null {
  if (verifiedAppOf(identity)) {
    return null;
  }
  return identity.client_name?.trim() || null;
}

/** A heading: "Claude", "App on this computer" or "Unverified app". */
export function connectedAppTitle(identity: Identity): string {
  const kind = shownKind(identity);
  return kind === "verified" ? (verifiedAppOf(identity)?.name ?? TITLES.unverified) : TITLES[kind];
}

/** The start of a sentence: "Claude", "An app on this computer" or "An unverified app". */
export function connectedAppSubject(identity: Identity): string {
  const kind = shownKind(identity);
  return kind === "verified" ? (verifiedAppOf(identity)?.name ?? SUBJECTS.unverified) : SUBJECTS[kind];
}

/** One line for a list or a notification: "Claude", or "An app on this computer calling itself “Codex”". */
export function connectedAppInline(identity: Identity): string {
  const subject = connectedAppSubject(identity);
  const name = chosenName(identity);
  return name ? `${subject} calling itself “${name}”` : subject;
}
