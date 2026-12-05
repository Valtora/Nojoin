import net from "node:net";

import { afterAll, beforeEach } from "vitest";

import { describeFrames, errorAt } from "./stackFrames";

/**
 * Fails a test that sends a real request (#1121).
 *
 * jsdom's XMLHttpRequest and WebSocket and Node's fetch go out over the
 * network. An axios call that a test does not mock goes to the API client's
 * default base URL, `https://localhost:14443/api/v1`. Nothing answers there in
 * CI, but on a machine that runs Nojoin the local stack does, and the test
 * then depends on what that stack says. The setup refuses such a request
 * before it leaves the process, failing it as an unreachable server would,
 * and fails the test once its hooks have run, with the URL and the stack that
 * sent it. The callers catch their own failures, so a refusal alone would let
 * the test pass.
 *
 * A request counts when its URL, resolved as the API resolves it, is http,
 * https, ws or wss, whatever the host: localhost is where a local stack
 * answers. XMLHttpRequest, WebSocket and EventSource resolve a relative URL
 * against the page, `http://localhost:3000/` under jsdom, so a relative URL
 * counts for them. Node's fetch has no page to resolve against and rejects a
 * relative URL before it connects, so the spell checker's dictionary fetches
 * pass through and fail as they always have. data: and blob: URLs never leave
 * the process.
 *
 * Anything that reaches Node's sockets another way, such as axios's Node
 * adapter in a file on the node environment, is refused at
 * `net.Socket.prototype.connect`: every TCP connection, loopback included. A
 * Unix socket or pipe is local and left alone. `navigator.sendBeacon` needs no
 * guard, because jsdom does not implement it and the tests that reach it stub
 * it.
 */

export type RequestApi = "fetch" | "XMLHttpRequest" | "WebSocket" | "EventSource" | "socket";

export interface RefusedRequest {
  api: RequestApi;
  /** The method and URL, or for a socket the host and port. */
  target: string;
  testId: string | null;
  /** Captured when the request was sent; V8 formats `stack` on first read. */
  origin: { stack?: string };
}

/** The globals the guard wraps, as `globalThis` has them. */
export interface RequestGlobals {
  fetch?: typeof fetch;
  XMLHttpRequest?: { prototype: XMLHttpRequest };
  WebSocket?: unknown;
  EventSource?: unknown;
  document?: { baseURI: string };
}

type SocketConnect = (this: net.Socket, ...args: unknown[]) => net.Socket;

const NETWORK_SCHEMES = new Set(["http:", "https:", "ws:", "wss:"]);
const STACK_LIMIT = 30;
const CONSTRUCTORS = ["WebSocket", "EventSource"] as const;

// Each wrapper maps to what it wraps, on the global so that a second install
// in the same worker wraps the real function and not a previous file's guard.
const ORIGINALS = Symbol.for("nojoin.test.realRequestOriginals");
type GlobalWithOriginals = typeof globalThis & { [ORIGINALS]?: WeakMap<object, unknown> };

function originals(): WeakMap<object, unknown> {
  const global = globalThis as GlobalWithOriginals;
  global[ORIGINALS] ??= new WeakMap();
  return global[ORIGINALS];
}

function unwrap<T>(value: T): T {
  return typeof value === "function" ? ((originals().get(value) as T | undefined) ?? value) : value;
}

function wrapped<T extends object>(wrapper: T, original: unknown): T {
  originals().set(wrapper, original);
  return wrapper;
}

/**
 * The URL a request would go to over the network, resolved against `base` as
 * the API resolves it, or null when it would not: a URL that does not resolve,
 * which the API then rejects itself, or one with another scheme.
 */
export function networkUrl(url: unknown, base?: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(String(url), base);
  } catch {
    return null;
  }
  return NETWORK_SCHEMES.has(parsed.protocol) ? parsed.href : null;
}

/** The host and port a socket connects to, or null for a Unix socket or pipe. */
export function tcpEndpoint(args: readonly unknown[]): string | null {
  // net.connect() passes its normalised arguments as one array.
  const [first, second] = Array.isArray(args[0]) ? (args[0] as unknown[]) : args;
  if (typeof first === "object" && first !== null) {
    const options = first as { path?: unknown; host?: unknown; port?: unknown };
    // As net does: http passes `path: null` for a TCP connection.
    if (options.path) return null;
    return `${String(options.host ?? "localhost")}:${String(options.port)}`;
  }
  if (typeof first === "string" && !/^\d+$/.test(first)) return null;
  return `${typeof second === "string" ? second : "localhost"}:${String(first)}`;
}

function fetchTarget(input: unknown, init: RequestInit | undefined): string | null {
  const request =
    typeof input === "object" && input !== null && "url" in input
      ? (input as { url: unknown; method?: unknown })
      : null;
  const url = networkUrl(request ? request.url : input);
  if (!url) return null;
  return `${String(init?.method ?? request?.method ?? "GET").toUpperCase()} ${url}`;
}

/** One entry per distinct request and call site, with how often it was sent. */
function describeRequests(refused: readonly RefusedRequest[]): string[] {
  const entries = new Map<string, { request: RefusedRequest; frames: string[]; times: number }>();
  for (const request of refused) {
    const frames = describeFrames(request.origin.stack, true);
    const key = [request.api, request.target, ...frames].join("\n");
    const entry = entries.get(key);
    if (entry) entry.times += 1;
    else entries.set(key, { request, frames, times: 1 });
  }
  return [...entries.values()].map(({ request, frames, times }) => {
    const repeated = times > 1 ? `, ${times} times` : "";
    const what =
      request.api === "socket"
        ? `  a TCP connection to ${request.target}${repeated}, opened from:`
        : `  ${request.target}, by ${request.api}${repeated}, sent from:`;
    return [what, ...frames].join("\n");
  });
}

export function refusedMessage(refused: readonly RefusedRequest[], outsideTests = false): string {
  const count = refused.length === 1 ? "a real request" : `${refused.length} real requests`;
  const who = outsideTests ? "This test file sent" : "This test sent";
  return [
    `${who} ${count}${outsideTests ? " outside its tests" : ""}, which the test setup refused. On a`,
    "machine that runs Nojoin, a request a test does not mock reaches the local stack (#1121).",
    "Mock the API function the code calls, or stub fetch or WebSocket for the test.",
    'docs/DEVELOPMENT.md, "Frontend Test Reliability", has the details.',
    "",
    ...describeRequests(refused),
  ].join("\n");
}

/**
 * The error a test fails with. Its stack is where the first request was sent,
 * so Vitest shows that line of source rather than this file's hook.
 */
export function refusedError(refused: readonly RefusedRequest[], outsideTests = false): Error {
  return errorAt(refusedMessage(refused, outsideTests), refused[0]?.origin.stack);
}

/**
 * Replaces the request functions on `target`, and `connect` on `socket`, with
 * ones that refuse and record a real request and pass anything else on to the
 * function they replaced.
 */
export function createRealRequestGuard(
  target: RequestGlobals,
  socket?: { connect: SocketConnect },
) {
  const refused: RefusedRequest[] = [];
  const restores: Array<() => void> = [];
  let currentTestId: string | null = null;

  const replace = <K extends string>(owner: Record<K, unknown>, key: K, wrapper: object) => {
    const previous = owner[key];
    owner[key] = wrapper;
    restores.push(() => {
      owner[key] = previous;
    });
  };

  const refuse = (api: RequestApi, requestTarget: string, caller: (...args: never[]) => unknown) => {
    const origin: { stack?: string } = {};
    // axios puts six or so frames of its own above the caller, and V8 keeps ten.
    const limit = Error.stackTraceLimit;
    Error.stackTraceLimit = Math.max(limit, STACK_LIMIT);
    Error.captureStackTrace(origin, caller);
    Error.stackTraceLimit = limit;
    refused.push({ api, target: requestTarget, testId: currentTestId, origin });
    return `The test setup refused a real request: ${requestTarget} (#1121).`;
  };

  const base = () => target.document?.baseURI;

  const realFetch = unwrap(target.fetch);
  if (realFetch) {
    const guardedFetch = function (this: unknown, input: unknown, init?: RequestInit) {
      const requestTarget = fetchTarget(input, init);
      if (requestTarget) {
        // fetch reports a network failure as a TypeError.
        return Promise.reject(new TypeError(refuse("fetch", requestTarget, guardedFetch)));
      }
      return Reflect.apply(realFetch, this, [input, init]) as Promise<Response>;
    };
    replace(target as Record<"fetch", unknown>, "fetch", wrapped(guardedFetch, realFetch));
  }

  const xhr = target.XMLHttpRequest?.prototype as
    | Record<"open" | "send", (...args: unknown[]) => unknown>
    | undefined;
  if (xhr) {
    const realOpen = unwrap(xhr.open);
    const realSend = unwrap(xhr.send);
    const opened = new WeakMap<object, string | null>();
    const open = function (this: object, ...args: unknown[]) {
      const result = Reflect.apply(realOpen, this, args);
      const url = networkUrl(args[1], base());
      opened.set(this, url && `${String(args[0]).toUpperCase()} ${url}`);
      return result;
    };
    const send = function (this: object, ...args: unknown[]) {
      const requestTarget = opened.get(this);
      if (requestTarget) {
        throw new DOMException(refuse("XMLHttpRequest", requestTarget, send), "NetworkError");
      }
      return Reflect.apply(realSend, this, args);
    };
    replace(xhr, "open", wrapped(open, realOpen));
    replace(xhr, "send", wrapped(send, realSend));
  }

  for (const name of CONSTRUCTORS) {
    const real = unwrap(target[name]);
    if (typeof real !== "function") continue;
    const construct = (
      Real: new (...args: unknown[]) => object,
      args: unknown[],
      newTarget: new (...args: never[]) => unknown,
    ) => {
      const url = networkUrl(args[0], base());
      if (url) throw new DOMException(refuse(name, url, construct), "NetworkError");
      return Reflect.construct(Real, args, newTarget);
    };
    replace(target as Record<typeof name, unknown>, name, wrapped(new Proxy(real, { construct }), real));
  }

  if (socket) {
    const realConnect = unwrap(socket.connect);
    const connect = function (this: net.Socket, ...args: unknown[]): net.Socket {
      const endpoint = tcpEndpoint(args);
      if (endpoint === null) return Reflect.apply(realConnect, this, args);
      // Fails the way a refused connection does: an error event, not a throw.
      const error = new Error(refuse("socket", endpoint, connect));
      process.nextTick(() => this.destroy(error));
      return this;
    };
    replace(socket, "connect", wrapped(connect, realConnect));
  }

  const take = (belongs: (request: RefusedRequest) => boolean) => {
    const taken = refused.filter(belongs);
    for (const request of taken) refused.splice(refused.indexOf(request), 1);
    return taken;
  };

  return {
    startTest(testId: string) {
      currentTestId = testId;
    },

    /** Returns and forgets the requests refused in the current test so far. */
    takeTest(): RefusedRequest[] {
      const testId = currentTestId;
      return testId === null ? [] : take((request) => request.testId === testId);
    },

    /** Ends the current test, returning the requests refused in it. */
    endTest(): RefusedRequest[] {
      const taken = this.takeTest();
      currentTestId = null;
      return taken;
    },

    /** Returns and forgets every request refused so far, in a test or not. */
    takeAll(): RefusedRequest[] {
      return take(() => true);
    },

    /** Puts back what the guard replaced. */
    restore() {
      for (const restoreOne of restores.splice(0).reverse()) restoreOne();
    },
  };
}

let installed: ReturnType<typeof createRealRequestGuard> | null = null;

/**
 * Takes the requests the setup refused in the current test, so that a test of
 * the check can assert on what it caused and not fail for it.
 */
export function takeRefusedRequests(): RefusedRequest[] {
  return installed?.takeTest() ?? [];
}

export function installRealRequestCheck(): void {
  const guard = createRealRequestGuard(
    globalThis as RequestGlobals,
    net.Socket.prototype as unknown as { connect: SocketConnect },
  );
  installed = guard;

  beforeEach((context) => {
    guard.startTest(context.task.id);
    // After every afterEach hook, cleanup() and the timer check included, so
    // that a request sent on unmount counts and a failure here skips none of
    // them. A test that already failed reports this as well, since a refused
    // request is often why it failed.
    context.onTestFinished(() => {
      const refused = guard.endTest();
      if (refused.length > 0) throw refusedError(refused);
    });
  });

  // Requests sent at import or in a beforeAll or afterAll hook belong to no
  // test, so the file reports them once its hooks have run.
  afterAll(() => {
    const refused = guard.takeAll();
    if (refused.length > 0) throw refusedError(refused, true);
  });
}
