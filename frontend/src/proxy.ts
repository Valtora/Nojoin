import { NextRequest, NextResponse } from "next/server";

// Generate a per-request nonce and emit a strict Content-Security-Policy.
// Next.js automatically applies the nonce to its framework-injected
// <script> and <style> tags when it observes the `x-nonce` request header.
//
// This is the only CSP on app pages: the bundled nginx adds none on `/`.
// Images, fonts and media come from the app's own origin. The API does too,
// unless the image was built with an absolute NEXT_PUBLIC_API_URL, and then
// fetches, recording streams and capture images need that origin allowed too.
//
// The log viewer's WebSocket goes to the API as well. 'self' covers ws: and
// wss: on the page's own host and port, but an https: source does not cover
// wss:, so an absolute API origin is named for both.

// Mirrors the fallback in lib/api/client.ts. A relative URL such as the
// release build's "/api" is same-origin and adds nothing.
function apiOrigin(): string | null {
  try {
    return new URL(process.env.NEXT_PUBLIC_API_URL || "https://localhost:14443")
      .origin;
  } catch {
    return null;
  }
}

function generateNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

export function proxy(request: NextRequest) {
  const nonce = generateNonce();
  const api = apiOrigin();
  const apiSource = api ? ` ${api}` : "";
  const apiSocket = api ? ` ${api.replace(/^http/, "ws")}` : "";

  const csp = [
    "default-src 'self'",
    "base-uri 'self'",
    `connect-src 'self'${apiSource}${apiSocket}`,
    "font-src 'self'",
    "frame-ancestors 'none'",
    "form-action 'self'",
    // Captures draw from the API: their previews and images are `<img>` loads.
    `img-src 'self' data:${apiSource}`,
    `media-src 'self'${apiSource} blob:`,
    "object-src 'none'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'`,
    `style-src 'self' 'nonce-${nonce}'`,
    "style-src-attr 'unsafe-inline'",
  ].join("; ");

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);

  const response = NextResponse.next({
    request: {
      headers: requestHeaders,
    },
  });

  response.headers.set("Content-Security-Policy", csp);
  if (opensInOwnGroup(request.nextUrl.pathname)) {
    response.headers.set("Cross-Origin-Opener-Policy", "same-origin");
  }
  return response;
}

// Cross-Origin-Opener-Policy keeps app pages out of reach of any window that
// opened them, and of any window they open on another site, a link from the
// notes included. The OAuth consent page goes without it: an MCP client may
// open it in a popup and wait, through window.opener or popup.closed, for the
// redirect back to its own site, and the header would cut that popup off from
// the client before the user had decided.
function opensInOwnGroup(pathname: string): boolean {
  return !pathname.startsWith("/oauth/");
}

export const config = {
  // Skip Next's static output and the files in public/ only, the app
  // manifest among them. A path that merely ends in a file extension, such as
  // /recordings/12.png, still renders a page, so it gets the CSP like any other.
  matcher: [
    "/((?!_next/static/|_next/image|favicon\\.ico$|manifest\\.webmanifest$|assets/|audio-worklets/|dictionaries/|styles/).*)",
  ],
};
