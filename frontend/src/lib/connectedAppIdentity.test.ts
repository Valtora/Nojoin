// @vitest-environment node

import { describe, expect, it } from "vitest";

import {
  chosenName,
  connectedAppInline,
  connectedAppSubject,
  connectedAppTitle,
  shownKind,
} from "./connectedAppIdentity";

describe("connectedAppIdentity", () => {
  it("calls a verified app by its product name, whatever name it gave", () => {
    const claude = { client_name: "Some Assistant", redirect_kind: "verified", verified_app: "claude" } as const;
    expect(connectedAppTitle(claude)).toBe("Claude");
    expect(connectedAppSubject(claude)).toBe("Claude");
    expect(connectedAppInline(claude)).toBe("Claude");
    expect(chosenName(claude)).toBeNull();
  });

  it("describes any other app, with the name it chose as its own", () => {
    const local = { client_name: "Codex", redirect_kind: "local", verified_app: null } as const;
    const other = { client_name: " Claude ", redirect_kind: "unverified", verified_app: null } as const;
    expect(connectedAppTitle(local)).toBe("App on this computer");
    expect(connectedAppInline(local)).toBe("An app on this computer calling itself “Codex”");
    expect(connectedAppTitle(other)).toBe("Unverified app");
    expect(connectedAppInline(other)).toBe("An unverified app calling itself “Claude”");
  });

  it("leaves the name out when the app gave none", () => {
    expect(connectedAppInline({ client_name: null, redirect_kind: "unverified", verified_app: null })).toBe(
      "An unverified app",
    );
  });

  it("reads a verified answer for an app it has no entry for as unverified", () => {
    const unknown = {
      client_name: "Claude",
      redirect_kind: "verified",
      verified_app: "elsewhere" as unknown as "claude",
    } as const;
    expect(shownKind(unknown)).toBe("unverified");
    expect(connectedAppInline(unknown)).toBe("An unverified app calling itself “Claude”");
    expect(shownKind({ redirect_kind: "verified", verified_app: null })).toBe("unverified");
  });
});
