"use client";

import { ButtonBase, InputBase } from '@/components/ui/nativeBases';
import { SurfaceBase } from '@/components/ui/SurfaceBase';
import { Suspense, useEffect, useMemo, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Image from "next/image";
import {
  AlertTriangle,
  CalendarDays,
  FileText,
  Globe,
  Info,
  Link2,
  ListTodo,
  Loader2,
  Lock,
  Mic,
  Monitor,
  Pencil,
  Plug,
  RefreshCw,
  Search,
  ShieldCheck,
  Tag,
  User as UserIcon,
  UserPlus,
  Users,
} from "lucide-react";

import {
  getCurrentUser,
  getOAuthAuthorizeInfo,
  login,
  submitOAuthDecision,
  type OAuthAuthorizeInfo,
  type OAuthAuthorizeParams,
  type OAuthRedirectKind,
  type OAuthVerifiedApp,
} from "@/lib/api";
import { getErrorMessage } from "@/lib/errors";
import { passwordChangePath } from "@/lib/passwordChangeReturn";
import { loadingButtonProps } from "@/components/ui/loadingButton";

// The server names an app from the host its redirect URI sends the browser to
// (VERIFIED_REDIRECT_HOSTS in backend/api/services/oauth_service.py). The name
// a client registered with never picks a logo, since any client can register
// under any name.
const VERIFIED_APPS: Record<OAuthVerifiedApp, { name: string; logo: string }> = {
  claude: { name: "Claude", logo: "/assets/connectors/claude.png" },
};

const HEADINGS: Record<Exclude<OAuthRedirectKind, "verified">, string> = {
  local: "Connect an app on this computer to Nojoin",
  unverified: "Connect an unverified app to Nojoin",
};

// Human-readable consent copy per scope; an unknown scope falls back to
// its raw name so the user is never shown less than what is requested.
const SCOPE_CAPABILITIES: Record<
  string,
  { icon: typeof Mic; label: string }[]
> = {
  "mcp:read": [
    { icon: Mic, label: "View your recordings" },
    {
      icon: FileText,
      label: "Read transcripts, notes, and attached documents",
    },
    { icon: Search, label: "Search across your meetings and documents" },
    { icon: Users, label: "See meeting speakers and your People library" },
    { icon: Tag, label: "See your tags" },
    { icon: CalendarDays, label: "See your synced calendars and when you are free" },
  ],
  "mcp:write": [
    {
      icon: Mic,
      label: "Organise recordings (rename, tag, archive, move to bin)",
    },
    { icon: ListTodo, label: "Create and manage your tasks" },
    {
      icon: Pencil,
      label:
        "Correct transcripts, release edit locks, and regenerate meeting notes",
    },
    {
      icon: RefreshCw,
      label: "Re-run processing on a recording, replacing its transcript",
    },
    { icon: FileText, label: "Attach text documents and append to notes" },
    { icon: UserPlus, label: "Add or update people and name speakers" },
    {
      icon: CalendarDays,
      label:
        "Create, change and cancel events in calendars Nojoin can write to, answer invitations, and email the people on them once you approve it in Nojoin",
    },
  ],
};

const inputClasses =
  "appearance-none block w-full pl-10 pr-3 py-3 border border-control-border rounded-lg bg-control-bg text-foreground placeholder:text-control-placeholder focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-focus-ring sm:text-sm transition-colors";

function AuthorizeContent() {
  const router = useRouter();
  const searchParams = useSearchParams();

  const params: OAuthAuthorizeParams | null = useMemo(() => {
    const client_id = searchParams.get("client_id");
    const redirect_uri = searchParams.get("redirect_uri");
    if (!client_id || !redirect_uri) {
      return null;
    }
    return {
      client_id,
      redirect_uri,
      response_type: searchParams.get("response_type") ?? "code",
      scope: searchParams.get("scope") ?? undefined,
      state: searchParams.get("state") ?? undefined,
      code_challenge: searchParams.get("code_challenge") ?? undefined,
      code_challenge_method:
        searchParams.get("code_challenge_method") ?? undefined,
      resource: searchParams.get("resource") ?? undefined,
    };
  }, [searchParams]);

  const [loading, setLoading] = useState(true);
  const [signedInUsername, setSignedInUsername] = useState<string | null>(null);
  const [info, setInfo] = useState<OAuthAuthorizeInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [signingIn, setSigningIn] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    const initialise = async () => {
      if (!params) {
        setError(
          "This authorisation link is incomplete. Ask the connecting app to retry.",
        );
        setLoading(false);
        return;
      }
      try {
        const authorizeInfo = await getOAuthAuthorizeInfo(params);
        setInfo(authorizeInfo);
      } catch (e: unknown) {
        setError(getErrorMessage(e, "This authorisation request is invalid."));
        setLoading(false);
        return;
      }
      try {
        const user = await getCurrentUser();
        setSignedInUsername(user.username);
      } catch {
        setSignedInUsername(null);
      }
      setLoading(false);
    };
    initialise();
  }, [params]);

  const handleSignIn = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setSigningIn(true);
    try {
      const response = await login(username, password);
      if (response.force_password_change) {
        // As on /login: the settings layout mounts fresh and loads the signed-in user itself.
        // The consent URL rides along so the password change returns here.
        router.push(
          passwordChangePath(`/oauth/authorize?${searchParams.toString()}`),
        );
        return;
      }
      setSignedInUsername(response.username);
    } catch (e: unknown) {
      setError(getErrorMessage(e, "Sign-in failed. Please try again."));
    } finally {
      setSigningIn(false);
    }
  };

  const handleDecision = async (approve: boolean) => {
    if (!params) {
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const result = await submitOAuthDecision(params, approve);
      window.location.href = result.redirect_to;
    } catch (e: unknown) {
      setError(getErrorMessage(e, "Unable to complete the authorisation."));
      setSubmitting(false);
    }
  };

  const verifiedApp =
    info?.redirect_kind === "verified" && info.verified_app
      ? (VERIFIED_APPS[info.verified_app] ?? null)
      : null;
  // A "verified" answer naming an app this build has no mark for reads as
  // unverified rather than borrowing another app's name.
  const redirectKind: OAuthRedirectKind | null = info
    ? info.redirect_kind === "verified" && !verifiedApp
      ? "unverified"
      : info.redirect_kind
    : null;
  const appLabel = verifiedApp?.name ?? "This app";
  const destination = info ? (
    <>
      <span className="font-semibold text-foreground break-words">
        {info.redirect_host}
      </span>
      {redirectKind === "local" ? " on this computer" : ""}
    </>
  ) : null;
  const isReadOnly = Boolean(
    info && info.scope_items.every((scope) => scope === "mcp:read"),
  );
  const capabilities = info
    ? info.scope_items.flatMap(
        (scope) =>
          SCOPE_CAPABILITIES[scope] ?? [{ icon: ShieldCheck, label: scope }],
      )
    : [];

  return (
    // page-shell: this route owns its scroll; <body> is overflow-hidden. See
    // the note on .page-shell in globals.css. The card gets tall when a client
    // asks for many scopes, and without page scroll the return host, the
    // revocation note and, on a short window, Allow itself fall off the bottom.
    <div className="page-shell flex flex-col items-center bg-surface-page px-4 py-8 sm:px-6 sm:py-12 lg:px-8">
      <div className="my-auto w-full max-w-lg flex flex-col items-center">
        <SurfaceBase data-ui-fill="card" data-ui-border="full" kind="card" className="w-full bg-surface-card rounded-surface border border-surface-border shadow-card overflow-hidden">
          <div className="px-8 pt-10 pb-8">
            {loading && (
              <div className="flex justify-center py-16">
                <Loader2 className="h-6 w-6 animate-spin text-action-text" />
              </div>
            )}

            {!loading && error && !info && (
              <div className="text-center space-y-4 py-6">
                <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-surface-panel bg-status-danger-bg">
                  <Plug className="h-6 w-6 text-danger-text" />
                </div>
                <p className="text-sm text-contrast-muted">{error}</p>
              </div>
            )}

            {!loading && info && (
              <>
                {/* App-to-app connection header */}
                <div className="flex items-center justify-center gap-4">
                  <div className="flex h-16 w-16 items-center justify-center rounded-surface-panel bg-surface-inset overflow-hidden">
                    {verifiedApp ? (
                      <Image
                        src={verifiedApp.logo}
                        alt={`${verifiedApp.name} logo`}
                        width={64}
                        height={64}
                        className="object-cover"
                      />
                    ) : redirectKind === "local" ? (
                      <Monitor aria-hidden="true" className="h-7 w-7 text-contrast-icon-muted" />
                    ) : (
                      <Plug aria-hidden="true" className="h-7 w-7 text-contrast-icon-muted" />
                    )}
                  </div>
                  <Link2 className="h-4 w-4 text-contrast-icon-muted" />
                  <div className="flex h-16 w-16 items-center justify-center rounded-surface-panel bg-surface-inset">
                    <Image
                      src="/assets/NojoinLogo.png"
                      alt="Nojoin logo"
                      width={40}
                      height={40}
                      className="object-contain"
                    />
                  </div>
                </div>

                <div className="mt-6 text-center">
                  <h1 className="text-xl font-semibold text-foreground">
                    {verifiedApp
                      ? `Connect ${verifiedApp.name} to Nojoin`
                      : HEADINGS[redirectKind === "local" ? "local" : "unverified"]}
                  </h1>
                  {!verifiedApp && (
                    <p className="mt-1.5 text-sm text-contrast-helper">
                      It gave its name as{" "}
                      <span className="font-medium text-foreground break-words">
                        &ldquo;{info.client_name}&rdquo;
                      </span>
                      , which any app can choose.
                    </p>
                  )}
                  <p className="mt-3 text-sm text-contrast-muted">
                    {verifiedApp ? (
                      <ShieldCheck aria-hidden="true" className="mr-1.5 inline h-4 w-4 align-[-3px] text-status-success-fg" />
                    ) : redirectKind === "local" ? (
                      <Monitor aria-hidden="true" className="mr-1.5 inline h-4 w-4 align-[-3px] text-contrast-icon-muted" />
                    ) : (
                      <Globe aria-hidden="true" className="mr-1.5 inline h-4 w-4 align-[-3px] text-contrast-icon-muted" />
                    )}
                    Sends you to {destination}
                    {verifiedApp ? `, ${verifiedApp.name}'s own address` : ""}
                  </p>
                </div>

                {redirectKind === "unverified" && (
                  <div className="mt-4 flex gap-3 rounded-lg border border-status-warning-border bg-status-warning-bg p-4">
                    <AlertTriangle aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-status-warning-fg" />
                    <p className="text-sm text-status-warning-fg">
                      Nojoin can&apos;t confirm who this app is. Only allow it
                      if you started this connection yourself and you
                      recognise{" "}
                      <span className="font-semibold break-words">
                        {info.redirect_host}
                      </span>
                      .
                    </p>
                  </div>
                )}

                {redirectKind === "local" && (
                  <div className="mt-4 flex gap-3 rounded-lg border border-status-info-border bg-status-info-bg p-4">
                    <Info aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0 text-status-info-fg" />
                    <p className="text-sm text-status-info-fg">
                      Any program on this computer can ask to connect, and
                      Nojoin can&apos;t confirm which one this is. Only allow
                      it if you just started this connection from an app
                      here.
                    </p>
                  </div>
                )}

                <p className="mt-5 text-center text-sm text-contrast-helper">
                  {appLabel} will be able to:
                </p>

                {/* Capability list */}
                <ul className="relative mt-3 max-h-[45dvh] overflow-y-auto divide-y divide-surface-divider rounded-surface-panel border border-surface-border bg-surface-inset">
                  {capabilities.map(({ icon: Icon, label }) => (
                    <li
                      key={label}
                      className="flex items-center gap-3 px-4 py-3 text-sm text-contrast-muted"
                    >
                      <Icon className="h-4 w-4 shrink-0 text-action-text" />
                      <span>{label}</span>
                    </li>
                  ))}
                </ul>

                <p className="mt-3 flex items-start gap-2 text-xs text-contrast-helper">
                  <ShieldCheck className="h-3.5 w-3.5 mt-0.5 shrink-0 text-status-success-fg" />
                  {isReadOnly ? (
                    <>
                      Read-only access. {appLabel} cannot change or delete
                      anything in Nojoin.
                    </>
                  ) : (
                    <>
                      In your library, archived and binned items can be
                      restored and transcript edits are tracked. Calendar
                      changes happen at your calendar provider: a cancelled
                      event is removed there. Invitations, updates and
                      cancellations wait for your approval in Nojoin before
                      anyone is emailed, and a reply to an invitation
                      reaches its organiser when {info.client_name} sends it.
                    </>
                  )}
                </p>

                {error && (
                  <p
                    className="mt-4 text-sm text-danger-text text-center"
                    role="alert"
                  >
                    {error}
                  </p>
                )}

                {!signedInUsername ? (
                  <form className="mt-6 space-y-4" onSubmit={handleSignIn}>
                    <p className="text-sm font-medium text-foreground text-center">
                      Sign in to continue
                    </p>
                    <div className="relative">
                      <div className="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
                        <UserIcon className="h-5 w-5 text-contrast-icon-muted" />
                      </div>
                      <InputBase
                        data-ui-fill="control"
                        data-ui-border="full"
                        id="oauth-username"
                        name="username"
                        type="text"
                        autoComplete="username"
                        autoCapitalize="none"
                        required
                        className={inputClasses}
                        placeholder="Username"
                        value={username}
                        onChange={(e) => setUsername(e.target.value)}
                      />
                    </div>
                    <div className="relative">
                      <div className="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
                        <Lock className="h-5 w-5 text-contrast-icon-muted" />
                      </div>
                      <InputBase
                        data-ui-fill="control"
                        data-ui-border="full"
                        id="oauth-password"
                        name="password"
                        type="password"
                        autoComplete="current-password"
                        required
                        className={inputClasses}
                        placeholder="Password"
                        value={password}
                        onChange={(e) => setPassword(e.target.value)}
                      />
                    </div>
                    <ButtonBase
                      data-ui-fill="action"
                      data-ui-hover="action-hover" chrome="action"
                      type="submit"
                      {...loadingButtonProps(signingIn)}
                      className="w-full inline-flex items-center justify-center gap-2 py-3 px-4 rounded-lg text-sm font-semibold text-action-on bg-action hover:bg-action-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring disabled:opacity-60 transition-colors aria-disabled:opacity-60"
                    >
                      {signingIn && (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      )}
                      {signingIn ? "Signing in..." : "Sign in"}
                    </ButtonBase>
                  </form>
                ) : (
                  <div className="mt-6 space-y-5">
                    <div className="flex items-center justify-center gap-2.5 rounded-lg border border-surface-border px-4 py-2.5">
                      <span className="flex h-6 w-6 items-center justify-center rounded-full bg-action-tint text-xs font-semibold text-action-tint-fg">
                        {signedInUsername.charAt(0).toUpperCase()}
                      </span>
                      <span className="text-sm text-contrast-helper">
                        Signed in as{" "}
                        <span className="font-medium text-foreground">
                          {signedInUsername}
                        </span>
                      </span>
                    </div>
                    <p className="text-center text-sm text-contrast-muted">
                      Whichever you choose, Nojoin sends you to {destination}.
                    </p>
                    <div className="flex gap-3">
                      <ButtonBase
                        data-ui-hover="inset"
                        data-ui-border="full" chrome="action"
                        type="button"
                        {...loadingButtonProps(submitting, undefined, () => handleDecision(false))}
                        className="flex-1 py-3 px-4 rounded-lg text-sm font-semibold text-foreground border border-control-border hover:bg-surface-inset focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring disabled:opacity-60 transition-colors aria-disabled:opacity-60"
                      >
                        Deny
                      </ButtonBase>
                      <ButtonBase
                        data-ui-fill="action"
                        data-ui-hover="action-hover" chrome="action"
                        type="button"
                        {...loadingButtonProps(submitting, undefined, () => handleDecision(true))}
                        className="flex-1 inline-flex items-center justify-center gap-2 py-3 px-4 rounded-lg text-sm font-semibold text-action-on bg-action hover:bg-action-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring disabled:opacity-60 transition-colors aria-disabled:opacity-60"
                      >
                        {submitting && (
                          <Loader2 className="h-4 w-4 animate-spin" />
                        )}
                        {submitting ? "Connecting..." : "Allow"}
                      </ButtonBase>
                    </div>
                  </div>
                )}
              </>
            )}
          </div>

          {!loading && info && (
            <div className="border-t border-surface-divider bg-surface-inset px-8 py-4 text-center">
              <p className="text-xs text-contrast-icon-muted">
                You can revoke this connection at any time in Settings &rsaquo;
                Connected Apps.
              </p>
            </div>
          )}
        </SurfaceBase>

        <p className="mt-6 text-xs text-contrast-icon-muted">
          Secured by your Nojoin server
        </p>
      </div>
    </div>
  );
}

export default function OAuthAuthorizePage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-dvh flex items-center justify-center bg-surface-page">
          <Loader2 className="h-6 w-6 animate-spin text-action-text" />
        </div>
      }
    >
      <AuthorizeContent />
    </Suspense>
  );
}
