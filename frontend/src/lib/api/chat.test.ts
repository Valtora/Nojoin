import { afterEach, describe, expect, it, vi } from "vitest";

import { streamChatMessage } from "./chat";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("streamChatMessage", () => {
  it("hands over notes an answer proposes with the stored answer's id", async () => {
    const proposal = { status: "pending", base_revision: "r1", changes: [] };
    const frames = [
      `data: ${JSON.stringify({ token: "Proposed." })}\n\n`,
      `event: notes_proposal\ndata: ${JSON.stringify({ message_id: 7, notes_proposal: proposal })}\n\n`,
      "data: [DONE]\n\n",
    ].join("");
    // Cut inside the proposal, as a long one arrives.
    const cut = frames.indexOf("base_revision");
    const body = new Response(
      new ReadableStream({
        start(controller) {
          const encoder = new TextEncoder();
          controller.enqueue(encoder.encode(frames.slice(0, cut)));
          controller.enqueue(encoder.encode(frames.slice(cut)));
          controller.close();
        },
      }),
    );
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(body));
    const onToken = vi.fn();
    const onNotesProposal = vi.fn();

    await new Promise<void>((resolve, reject) => {
      streamChatMessage("rec-1", "Edit", onToken, resolve, reject, undefined, onNotesProposal);
    });

    expect(onToken.mock.calls).toEqual([["Proposed."]]);
    expect(onNotesProposal.mock.calls).toEqual([[7, proposal]]);
  });
});
