// @vitest-environment node
import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * The frontend image preloads scripts/stop-exit-code.mjs so a normal
 * `docker stop` ends the container with 0 rather than the 143 Next exits with
 * after a clean stop (#1182). These run a stand-in for Next's server under the
 * preload as a real process and stop it with a real signal.
 */
const FRONTEND = path.resolve(__dirname, "../..");
const PRELOAD = path.join(FRONTEND, "scripts/stop-exit-code.mjs");

// What next/dist/server/lib/start-server.js does on a stop signal: close the
// server, then exit with 128 + the signal's number.
const NEXT_STOP =
  "for (const [name, code] of [['SIGTERM', 143], ['SIGINT', 130]]) " +
  "process.on(name, () => setTimeout(() => process.exit(code), 20));";
const SERVE = "console.log('ready'); globalThis.serving = setInterval(() => {}, 1000);";

type Exit = { code: number | null; signal: NodeJS.Signals | null };

function run(script: string, stop?: NodeJS.Signals): Promise<Exit> {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--import", PRELOAD, "-e", script], {
      stdio: ["ignore", "pipe", "inherit"],
    });
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      reject(new Error("the process did not exit"));
    }, 10_000);
    child.stdout.on("data", (chunk: Buffer) => {
      if (stop && chunk.toString().includes("ready")) child.kill(stop);
    });
    child.on("error", reject);
    child.on("exit", (code, signal) => {
      clearTimeout(timer);
      resolve({ code, signal });
    });
  });
}

describe("the frontend's exit code after a stop", () => {
  it.each([
    { stop: "SIGTERM", when: "after Next's clean stop", handler: NEXT_STOP },
    { stop: "SIGINT", when: "after Next's clean stop", handler: NEXT_STOP },
    {
      stop: "SIGTERM",
      when: "and the code comes as a string",
      handler: "process.on('SIGTERM', () => process.exit('143'));",
    },
    {
      stop: "SIGTERM",
      when: "and the code is left in process.exitCode",
      handler:
        "process.on('SIGTERM', () => { process.exitCode = 143; clearInterval(globalThis.serving); });",
    },
    { stop: "SIGTERM", when: "before Next listens for it", handler: "" },
  ] as const)("is 0 when $stop arrives $when", async ({ stop, handler }) => {
    await expect(run(handler + SERVE, stop)).resolves.toEqual({ code: 0, signal: null });
  });

  it("keeps the code of a shutdown that fails", async () => {
    const script = "process.on('SIGTERM', () => process.exit(1));" + SERVE;
    await expect(run(script, "SIGTERM")).resolves.toEqual({ code: 1, signal: null });
  });

  it("keeps 143 when no stop signal came", async () => {
    await expect(run("process.exit(143);")).resolves.toEqual({ code: 143, signal: null });
  });

  it("is still killed by SIGKILL", async () => {
    await expect(run(NEXT_STOP + SERVE, "SIGKILL")).resolves.toEqual({
      code: null,
      signal: "SIGKILL",
    });
  });

  it("runs in the image, and Next still exits 143 after a SIGTERM stop", () => {
    const dockerfile = readFileSync(path.join(FRONTEND, "Dockerfile"), "utf8");
    expect(dockerfile).toContain("COPY scripts/stop-exit-code.mjs ./stop-exit-code.mjs");
    expect(dockerfile).toContain(
      'CMD ["node", "--import", "./stop-exit-code.mjs", "server.js"]',
    );
    // If a Next upgrade changes how it ends a stop, revisit the preload. The
    // standalone server.js Next writes starts the server through start-server.
    const next = path.join(FRONTEND, "node_modules/next/dist");
    const standalone = readFileSync(path.join(next, "build/utils.js"), "utf8");
    expect(standalone).toContain("require('next/dist/server/lib/start-server')");
    const startServer = readFileSync(path.join(next, "server/lib/start-server.js"), "utf8");
    expect(startServer).toMatch(/case 'SIGTERM':\s*process\.exit\(143\);/);
  });
});
