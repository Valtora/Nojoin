import { afterEach, describe, expect, it, vi } from "vitest";

import type { OAuthAuthorizeInfo } from "@/lib/api";
import { fireEvent, renderWithProviders, screen, waitFor } from "@/test/renderWithProviders";

import OAuthAuthorizePage from "./page";

const getOAuthAuthorizeInfo = vi.fn();
const submitOAuthDecision = vi.fn();
let searchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => searchParams,
}));

vi.mock("next/image", () => ({
  default: ({ alt }: { alt: string }) => <span role="img" aria-label={alt} />,
}));

vi.mock("@/lib/api", () => ({
  getCurrentUser: () => Promise.resolve({ username: "alice" }),
  getOAuthAuthorizeInfo: (...args: unknown[]) => getOAuthAuthorizeInfo(...args),
  login: vi.fn(),
  submitOAuthDecision: (...args: unknown[]) => submitOAuthDecision(...args),
}));

afterEach(() => {
  vi.clearAllMocks();
});

function openConsent(redirectUri: string, info: Partial<OAuthAuthorizeInfo>) {
  searchParams = new URLSearchParams({
    client_id: "client-1",
    redirect_uri: redirectUri,
    response_type: "code",
    code_challenge: "challenge",
    code_challenge_method: "S256",
    state: "xyz",
  });
  getOAuthAuthorizeInfo.mockResolvedValue({
    client_name: "Claude",
    scope: "mcp:read mcp:write",
    scope_items: ["mcp:read", "mcp:write"],
    redirect_uri: redirectUri,
    redirect_host: new URL(redirectUri).hostname,
    redirect_kind: "unverified",
    verified_app: null,
    ...info,
  });
  renderWithProviders(<OAuthAuthorizePage />);
}

const pageText = () => document.body.textContent ?? "";

describe("OAuth consent page", () => {
  it("does not show a client named Claude with another host as Claude", async () => {
    openConsent("https://connector.example.net/callback", {
      client_name: "Claude",
      redirect_host: "connector.example.net",
      redirect_kind: "unverified",
    });

    expect(
      await screen.findByRole("heading", { name: "Connect an unverified app to Nojoin" }),
    ).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Claude logo" })).toBeNull();
    expect(screen.queryByRole("heading", { name: /Connect Claude/ })).toBeNull();
    expect(pageText()).toContain("It gave its name as “Claude”, which any app can choose.");
    expect(pageText()).toContain(
      "Nojoin can't confirm who this app is. Only allow it if you started this connection yourself and you recognise connector.example.net.",
    );
    expect(pageText()).toContain("This app will be able to:");
  });

  it("shows Claude's logo, and no warning, for Claude's own redirect host", async () => {
    openConsent("https://claude.ai/api/mcp/auth_callback", {
      client_name: "Claude",
      redirect_host: "claude.ai",
      redirect_kind: "verified",
      verified_app: "claude",
    });

    expect(await screen.findByRole("heading", { name: "Connect Claude to Nojoin" })).toBeTruthy();
    expect(screen.getByRole("img", { name: "Claude logo" })).toBeTruthy();
    expect(pageText()).toContain("Sends you to claude.ai, Claude's own address");
    expect(pageText()).not.toContain("can't confirm");
    expect(pageText()).not.toContain("gave its name");
  });

  it("describes a loopback client as an app on this computer", async () => {
    openConsent("http://127.0.0.1:61188/callback", {
      client_name: "Claude Code",
      redirect_host: "127.0.0.1",
      redirect_kind: "local",
    });

    expect(
      await screen.findByRole("heading", { name: "Connect an app on this computer to Nojoin" }),
    ).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Claude logo" })).toBeNull();
    expect(pageText()).toContain("It gave its name as “Claude Code”");
    expect(pageText()).toContain("Nojoin can't confirm which one this is");
    expect(await screen.findByText(/Whichever you choose/)).toBeTruthy();
    expect(pageText()).toContain("Whichever you choose, Nojoin sends you to 127.0.0.1 on this computer.");
  });

  it("shows the host the server reports, not one read from the link", async () => {
    openConsent("https://claude.ai/api/mcp/auth_callback", {
      redirect_host: "connector.example.net",
      redirect_kind: "unverified",
    });

    expect(await screen.findByText(/Whichever you choose/)).toBeTruthy();
    expect(pageText()).toContain("Whichever you choose, Nojoin sends you to connector.example.net.");
    expect(pageText()).not.toContain("claude.ai");
  });

  it("reads a verified answer for an app it has no mark for as unverified", async () => {
    openConsent("https://claude.ai/api/mcp/auth_callback", {
      redirect_host: "claude.ai",
      redirect_kind: "verified",
      verified_app: "someone-else" as OAuthAuthorizeInfo["verified_app"],
    });

    expect(
      await screen.findByRole("heading", { name: "Connect an unverified app to Nojoin" }),
    ).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Claude logo" })).toBeNull();
  });

  it("says calendar mail waits for approval, naming the app only as Nojoin knows it", async () => {
    openConsent("https://connector.example.net/callback", {
      client_name: "Your Calendar Helper",
      redirect_host: "connector.example.net",
      redirect_kind: "unverified",
    });

    expect(await screen.findByText(/wait for your approval in Nojoin/)).toBeTruthy();
    expect(pageText()).toContain(
      "Invitations, updates and cancellations wait for your approval in Nojoin before anyone is emailed. This app can answer an invitation without it, and the reply goes to the organiser.",
    );
    expect(pageText()).toContain("email the people on them once you approve it in Nojoin");
    // The name the client chose appears once, in the line that says it chose it.
    expect(pageText().split("Your Calendar Helper")).toHaveLength(2);
  });

  it("sends the decision for the request on the link", async () => {
    submitOAuthDecision.mockResolvedValue({ redirect_to: "#denied" });
    openConsent("https://connector.example.net/callback", {});

    fireEvent.click(await screen.findByRole("button", { name: "Deny" }));

    await waitFor(() => expect(submitOAuthDecision).toHaveBeenCalledTimes(1));
    expect(submitOAuthDecision).toHaveBeenCalledWith(
      expect.objectContaining({
        client_id: "client-1",
        redirect_uri: "https://connector.example.net/callback",
        state: "xyz",
      }),
      false,
    );
  });
});
