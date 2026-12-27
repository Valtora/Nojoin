import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import api from "./client";
import { recordingEtag } from "./recordingEtags";
import { getRecording, getRecordings } from "./recordings";

const originalAdapter = api.defaults.adapter;
const requests: Request[] = [];

/** Answers as the server does: the list for each query, or 304 for the tag of the current one. */
const lists = new Map<string, { etag: string; names: string[] }>();
const answer = (request: Request) => {
  const list = lists.get(new URL(request.url).search)!;
  return request.headers.get("if-none-match") === list.etag
    ? new Response(null, { status: 304, headers: { etag: list.etag } })
    : Response.json(list.names.map((name) => ({ name })), { headers: { etag: list.etag } });
};

describe("recording reads", () => {
  beforeEach(() => {
    requests.length = 0;
    lists.clear();
    api.defaults.adapter = "fetch";
    vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
      requests.push(request);
      return request.url.includes("/recordings/?")
        ? answer(request)
        : Response.json({ id: "rec-1" }, { headers: { etag: 'W/"PROCESSED-0"' } });
    }));
  });

  afterEach(() => {
    api.defaults.adapter = originalAdapter;
    vi.unstubAllGlobals();
  });

  it("gives a repeated query its own rows when the server says nothing changed", async () => {
    const names = async (q: string) => (await getRecordings({ q })).map((row) => row.name);
    lists.set("?q=budget", { etag: 'W/"a"', names: ["Budget review"] });
    lists.set("?q=hiring", { etag: 'W/"b"', names: ["Hiring sync"] });

    expect(await names("budget")).toEqual(["Budget review"]);
    expect(await names("hiring")).toEqual(["Hiring sync"]);
    expect(await names("budget")).toEqual(["Budget review"]);
    expect(requests.map((request) => request.headers.get("if-none-match"))).toEqual([null, null, 'W/"a"']);

    lists.set("?q=budget", { etag: 'W/"c"', names: ["Budget sign-off"] });
    expect(await names("budget")).toEqual(["Budget sign-off"]);
    expect(await names("budget")).toEqual(["Budget sign-off"]);
    expect(requests.at(-1)?.headers.get("if-none-match")).toBe('W/"c"');
  });

  it("reads a recording without its lines and keeps its ETag", async () => {
    const recording = await getRecording("rec-1");

    expect(new URL(requests[0].url).search).toBe("?lines=false");
    expect(recordingEtag(recording)).toBe('W/"PROCESSED-0"');
  });
});
