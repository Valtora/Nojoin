// Preloaded by the image (`node --import ./stop-exit-code.mjs server.js`) so a
// normal `docker stop` ends the frontend with exit code 0 (#1182).
//
// On SIGTERM or SIGINT, Next's standalone server stops taking connections,
// finishes the requests in flight, and then exits with 128 + the signal's
// number on purpose (next/dist/server/lib/start-server.js), 143 for SIGTERM.
// Docker records that as a failed container. This turns that one exit, the
// one that follows a stop signal the process received, into 0. Any other exit
// keeps its code, and a SIGKILL after the grace period still reads as 137.
//
// The code is changed in an "exit" listener rather than by wrapping
// process.exit, so every way out is covered: process.exit(143), a code given
// as a string, and process.exitCode set before the event loop drains. Node
// takes process.exitCode as the final code after its "exit" listeners run.
import { constants } from "node:os";

const STOP_SIGNALS = ["SIGTERM", "SIGINT"];
const received = new Set();

process.on("exit", (code) => {
  for (const name of received) {
    if (Number(code) === 128 + constants.signals[name]) process.exitCode = 0;
  }
});

for (const name of STOP_SIGNALS) {
  process.on(name, () => {
    received.add(name);
    // Next adds its own listener once the server is listening. A stop that
    // arrives before then finds only this one, which would otherwise keep the
    // process running until Docker kills it.
    if (process.listenerCount(name) === 1) process.exit(0);
  });
}
