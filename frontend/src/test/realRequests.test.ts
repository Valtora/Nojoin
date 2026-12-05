import http from "node:http";

import axios from "axios";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  createRealRequestGuard,
  networkUrl,
  refusedError,
  refusedMessage,
  type RequestGlobals,
  takeRefusedRequests,
  tcpEndpoint,
} from "./realRequests";
import { describeFrames } from "./stackFrames";

const THIS_FILE = /^ {4}(\S+ \()?src\/test\/realRequests\.test\.ts:\d+:\d+\)?$/m;
const PAGE = { baseURI: "http://localhost:3000/" };

// Guards these tests build over fakes; each is restored after its test.
const guards: Array<{ restore: () => void }> = [];

function guardOver(target: RequestGlobals, socket?: Parameters<typeof createRealRequestGuard>[1]) {
  const guard = createRealRequestGuard(target, socket);
  guards.push(guard);
  guard.startTest("a");
  return guard;
}

class FakeXhr {
  static sent: string[] = [];
  url = "";
  open(_method: string, url: string) {
    this.url = url;
  }
  send() {
    FakeXhr.sent.push(this.url);
  }
}

afterEach(() => {
  for (const guard of guards.splice(0)) guard.restore();
  FakeXhr.sent = [];
});

describe("real request check", () => {
  it("refuses and records a fetch to an absolute URL, localhost included, naming where it was sent", async () => {
    const realFetch = vi.fn();
    const target: RequestGlobals = { fetch: realFetch };
    const guard = guardOver(target);

    await expect(target.fetch!("https://localhost:14443/api/v1/settings")).rejects.toThrow(TypeError);
    await expect(
      target.fetch!(new Request("http://127.0.0.1:9/notes", { method: "POST" })),
    ).rejects.toThrow("The test setup refused a real request: POST http://127.0.0.1:9/notes");
    const refused = guard.endTest();

    expect(realFetch).not.toHaveBeenCalled();
    expect(refused).toMatchObject([
      { api: "fetch", target: "GET https://localhost:14443/api/v1/settings", testId: "a" },
      { api: "fetch", target: "POST http://127.0.0.1:9/notes" },
    ]);
    const message = refusedMessage(refused);
    expect(message).toContain("This test sent 2 real requests, which the test setup refused.");
    expect(message).toContain("  GET https://localhost:14443/api/v1/settings, by fetch, sent from:");
    expect(message).toMatch(THIS_FILE);
    expect(message).not.toMatch(/node_modules\/vitest|^\s+at /m);
    expect(refusedError(refused).stack).toMatch(/^Error: This test sent[^]*\n\s+at .*realRequests\.test\.ts:\d+:\d+/);
  });

  it("lists a request sent more than once from the same place once, with a count", async () => {
    const target: RequestGlobals = { fetch: vi.fn() };
    const guard = guardOver(target);

    for (let attempt = 0; attempt < 3; attempt += 1) {
      await target.fetch!("https://localhost:14443/api/v1/settings").catch(() => {});
    }
    const message = refusedMessage(guard.endTest());

    expect(message).toContain("This test sent 3 real requests");
    expect(message.match(/api\/v1\/settings/g)).toHaveLength(1);
    expect(message).toContain("  GET https://localhost:14443/api/v1/settings, by fetch, 3 times, sent from:");
  });

  it("passes a relative fetch and a data: URL on to the real fetch", async () => {
    const realFetch = vi.fn(async () => new Response("ok"));
    const target: RequestGlobals = { fetch: realFetch, document: PAGE };
    const guard = guardOver(target);

    await target.fetch!("/dictionaries/en/index.aff.gz");
    await target.fetch!("data:text/plain,ok");

    expect(realFetch).toHaveBeenCalledTimes(2);
    expect(guard.endTest()).toEqual([]);
  });

  it("relies on Node's fetch rejecting a relative URL before it connects", async () => {
    // The setup's own guard passes this through to Node's fetch.
    await expect(fetch("/dictionaries/en/index.aff.gz")).rejects.toThrow(/Failed to parse URL/);
    expect(takeRefusedRequests()).toEqual([]);
  });

  it("refuses an XMLHttpRequest to the page's origin and lets a data: URL through", () => {
    const target = { XMLHttpRequest: FakeXhr, document: PAGE } as unknown as RequestGlobals;
    const guard = guardOver(target);

    const relative = new FakeXhr();
    relative.open("get", "/api/v1/settings");
    expect(() => relative.send()).toThrow(
      expect.objectContaining({ name: "NetworkError", message: expect.stringContaining("/api/v1/settings") }),
    );
    const inline = new FakeXhr();
    inline.open("GET", "data:,ok");
    inline.send();

    expect(FakeXhr.sent).toEqual(["data:,ok"]);
    expect(guard.endTest()).toMatchObject([
      { api: "XMLHttpRequest", target: "GET http://localhost:3000/api/v1/settings" },
    ]);
  });

  it("refuses a WebSocket or EventSource to a network URL and constructs any other", () => {
    class FakeSocket {
      static OPEN = 1;
      constructor(readonly url: string) {}
    }
    const target: RequestGlobals = { WebSocket: FakeSocket, EventSource: FakeSocket, document: PAGE };
    const guard = guardOver(target);
    const Guarded = target.WebSocket as typeof FakeSocket;
    const GuardedEvents = target.EventSource as typeof FakeSocket;

    expect(() => new Guarded("wss://localhost:14443/api/v1/system/logs/live")).toThrow(/refused a real request/);
    expect(() => new GuardedEvents("/api/v1/events")).toThrow(/refused a real request/);
    const local = new Guarded("blob:local");

    expect(local).toBeInstanceOf(FakeSocket);
    expect(Guarded.OPEN).toBe(1);
    expect(guard.endTest()).toMatchObject([
      { api: "WebSocket", target: "wss://localhost:14443/api/v1/system/logs/live" },
      { api: "EventSource", target: "http://localhost:3000/api/v1/events" },
    ]);
  });

  it("refuses a TCP connection with an error event and lets a Unix socket through", async () => {
    const realConnect = vi.fn<(this: unknown, ...args: unknown[]) => unknown>(function () {
      return this;
    });
    const socket = { connect: realConnect };
    const guard = guardOver({}, socket as never);
    const destroyed: unknown[] = [];
    const fakeSocket = { destroy: (error: unknown) => destroyed.push(error) };

    expect(socket.connect.call(fakeSocket as never, { host: "localhost", port: 14443 })).toBe(fakeSocket);
    socket.connect.call(fakeSocket as never, { path: "/run/example.sock" });
    await new Promise((resolve) => process.nextTick(resolve));

    expect(realConnect).toHaveBeenCalledOnce();
    expect(destroyed).toEqual([expect.objectContaining({ message: expect.stringContaining("localhost:14443") })]);
    const refused = guard.endTest();
    expect(refused).toMatchObject([{ api: "socket", target: "localhost:14443" }]);
    expect(refusedMessage(refused)).toContain("  a TCP connection to localhost:14443, opened from:");
  });

  it("reads the endpoint from each form of a socket connect", () => {
    expect(tcpEndpoint([[{ host: "example.com", port: 443 }, () => {}]])).toBe("example.com:443");
    expect(tcpEndpoint([{ port: 80 }])).toBe("localhost:80");
    expect(tcpEndpoint([[{ host: "127.0.0.1", port: 80, path: null }]])).toBe("127.0.0.1:80");
    expect(tcpEndpoint([8080, "127.0.0.1"])).toBe("127.0.0.1:8080");
    expect(tcpEndpoint(["8080", () => {}])).toBe("localhost:8080");
    expect(tcpEndpoint([[{ path: "/run/example.sock" }]])).toBeNull();
    expect(tcpEndpoint(["/run/example.sock"])).toBeNull();
  });

  it("counts http, https, ws and wss URLs only", () => {
    expect(networkUrl("https://localhost:14443/api/v1")).toBe("https://localhost:14443/api/v1");
    expect(networkUrl("ws://10.0.0.1/x")).toBe("ws://10.0.0.1/x");
    expect(networkUrl("/api/v1/settings")).toBeNull();
    expect(networkUrl("/api/v1/settings", PAGE.baseURI)).toBe("http://localhost:3000/api/v1/settings");
    expect(networkUrl("data:,x", PAGE.baseURI)).toBeNull();
    expect(networkUrl("blob:http://localhost:3000/1", PAGE.baseURI)).toBeNull();
  });

  it("checks only the requests the ending test sent, and leaves the rest to the file", async () => {
    const target: RequestGlobals = { fetch: vi.fn() };
    const guard = createRealRequestGuard(target);
    guards.push(guard);

    await target.fetch!("https://localhost/outside").catch(() => {});
    guard.startTest("a");
    await target.fetch!("https://localhost/inside").catch(() => {});

    expect(guard.endTest()).toMatchObject([{ target: "GET https://localhost/inside" }]);
    const outside = guard.takeAll();
    expect(outside).toMatchObject([{ target: "GET https://localhost/outside", testId: null }]);
    expect(refusedMessage(outside, true)).toContain(
      "This test file sent a real request outside its tests, which the test setup refused.",
    );
  });

  it("wraps the real function when installed twice, and restores what it replaced", async () => {
    const realFetch = vi.fn();
    const target: RequestGlobals = { fetch: realFetch };
    const first = guardOver(target);
    const firstFetch = target.fetch;
    const second = guardOver(target);

    await target.fetch!("data:,ok");
    await target.fetch!("https://localhost/").catch(() => {});

    expect(realFetch).toHaveBeenCalledOnce();
    expect(first.endTest()).toEqual([]);
    expect(second.endTest()).toHaveLength(1);
    second.restore();
    expect(target.fetch).toBe(firstFetch);
    first.restore();
    expect(target.fetch).toBe(realFetch);
  });

  describe("as the setup installs it", () => {
    it("refuses an axios request through jsdom's XMLHttpRequest", async () => {
      await expect(axios.get("https://localhost:14443/api/v1/settings")).rejects.toThrow(
        "The test setup refused a real request: GET https://localhost:14443/api/v1/settings",
      );

      const refused = takeRefusedRequests();
      expect(refused).toMatchObject([
        { api: "XMLHttpRequest", target: "GET https://localhost:14443/api/v1/settings" },
      ]);
      expect(describeFrames(refused[0].origin.stack, true).join("\n")).toMatch(THIS_FILE);
    });

    it("refuses jsdom's WebSocket", () => {
      expect(() => new WebSocket("wss://localhost:14443/api/v1/system/logs/live")).toThrow(
        /refused a real request/,
      );
      expect(takeRefusedRequests()).toMatchObject([{ api: "WebSocket" }]);
    });

    it("refuses a connection that Node's http module opens", async () => {
      const failed = new Promise<Error>((resolve) => {
        http.get("http://127.0.0.1:9/api/v1/settings").on("error", resolve);
      });

      expect((await failed).message).toContain("refused a real request: 127.0.0.1:9");
      expect(takeRefusedRequests()).toMatchObject([{ api: "socket", target: "127.0.0.1:9" }]);
    });
  });
});
