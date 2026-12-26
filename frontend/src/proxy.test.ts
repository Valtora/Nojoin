import { readdirSync } from "node:fs";
import path from "node:path";

import { afterEach, describe, it, expect, vi } from "vitest";
import { proxy, config } from "./proxy";
import { NextRequest } from "next/server";
import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";

function cspDirectives(): Map<string, string> {
  const request = new NextRequest(new URL("https://example.com/dashboard"));
  const csp = proxy(request).headers.get("Content-Security-Policy") ?? "";
  return new Map(
    csp.split("; ").map((directive) => {
      const [name, ...sources] = directive.split(" ");
      return [name, sources.join(" ")];
    }),
  );
}

describe("proxy", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("should set Content-Security-Policy and x-nonce headers", () => {
    // Construct a simulated NextRequest
    const request = new NextRequest(new URL("https://example.com/dashboard"));
    const response = proxy(request);

    expect(response).toBeDefined();

    // Verify Content-Security-Policy is set on the response
    const csp = response.headers.get("Content-Security-Policy");
    expect(csp).toBeDefined();
    expect(typeof csp).toBe("string");
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("'strict-dynamic'");

    // Extract the nonce from the CSP header to verify its structure
    const match = csp!.match(/'nonce-([^']+)'/);
    expect(match).not.toBeNull();
    const nonce = match![1];
    expect(nonce).toBeDefined();
    expect(nonce.length).toBeGreaterThan(0);

    // Verify request headers have been configured with the nonce
    // (NextJS NextResponse.next sets it on the request headers internally)
    expect(response.headers.get("x-nonce") || request.headers.get("x-nonce")).toBeDefined();
  });

  it("allows no other host when the API is same-origin", () => {
    // The release build's value. nginx sends no CSP of its own on app pages,
    // so this policy is the whole of it and must not widen to other hosts.
    vi.stubEnv("NEXT_PUBLIC_API_URL", "/api");
    const directives = cspDirectives();

    expect(directives.get("connect-src")).toBe("'self'");
    expect(directives.get("font-src")).toBe("'self'");
    expect(directives.get("img-src")).toBe("'self' data:");
    expect(directives.get("media-src")).toBe("'self' blob:");
    for (const sources of directives.values()) {
      expect(sources.split(" ")).not.toContain("http:");
      expect(sources.split(" ")).not.toContain("https:");
    }
  });

  it("allows an absolute API origin for fetches, the log viewer, recording streams and capture images", () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.example.com/api");
    const directives = cspDirectives();

    expect(directives.get("connect-src")).toBe(
      "'self' https://api.example.com wss://api.example.com",
    );
    expect(directives.get("media-src")).toBe(
      "'self' https://api.example.com blob:",
    );
    expect(directives.get("img-src")).toBe("'self' data: https://api.example.com");
  });
});

describe("Cross-Origin-Opener-Policy", () => {
  function coop(route: string): string | null {
    return proxy(new NextRequest(new URL(`https://example.com${route}`))).headers.get(
      "Cross-Origin-Opener-Policy",
    );
  }

  it("puts app pages in a browsing context group of their own", () => {
    for (const route of ["/", "/recordings/12", "/settings/integrations", "/login", "/setup"]) {
      expect(coop(route), route).toBe("same-origin");
    }
  });

  it("leaves the OAuth consent page reachable from the client that opened it", () => {
    // An MCP client can open the consent page in a popup and wait for the
    // redirect back through window.opener or popup.closed.
    expect(coop("/oauth/authorize")).toBeNull();
  });
});

describe("proxy matcher", () => {
  const runs = (route: string) =>
    unstable_doesMiddlewareMatch({ config, url: `https://example.com${route}` });

  it("skips Next's static output and the files in public/", () => {
    for (const route of [
      "/_next/static/chunks/main.js",
      "/_next/static/css/app.css",
      "/_next/image?url=%2Fassets%2FNojoinLogo.png&w=64&q=75",
      "/favicon.ico",
      "/manifest.webmanifest",
      "/assets/NojoinLogo.png",
      "/assets/app-icons/icon-512.png",
      "/audio-worklets/pcm-tap.js",
      "/dictionaries/en-GB/index.dic.gz",
      "/styles/optional.css",
    ]) {
      expect(runs(route), route).toBe(false);
    }
  });

  it("knows every top-level entry of public/", () => {
    const publicDir = path.resolve(__dirname, "../public");
    for (const entry of readdirSync(publicDir, { withFileTypes: true })) {
      const file = entry.isDirectory() ? `/${entry.name}/file.txt` : `/${entry.name}`;
      expect(runs(file), file).toBe(false);
    }
  });

  it("runs on every page, including a path that ends in a file extension", () => {
    for (const route of [
      "/",
      "/recordings/12",
      "/recordings/12.png",
      "/recordings/12.js",
      "/settings/profile.css",
      "/oauth/authorize",
      "/assets",
      "/favicon.ico.html",
      "/manifest.webmanifest.html",
    ]) {
      expect(runs(route), route).toBe(true);
    }
  });
});
