import { describe, expect, it } from "vitest";

import {
  audioContextSampleRate,
  describeReopenedSources,
  type CaptureSourceReportSnapshot,
  type CaptureTrackReport,
} from "./sourceReport";

const track = (settings: CaptureTrackReport["settings"]): CaptureTrackReport => ({
  kind: "audio",
  label: "Desk microphone",
  enabled: true,
  muted: false,
  ready_state: "live",
  settings,
});

const snapshot = (
  microphone: CaptureTrackReport | null,
  loopback: CaptureTrackReport | null = null,
) => ({
  browser_microphone_track: microphone,
  browser_loopback_track: loopback,
}) as CaptureSourceReportSnapshot;

describe("describeReopenedSources", () => {
  it("compares the group as well, which a default input keeps its id across", () => {
    const before = snapshot(track({ deviceId: "default", groupId: "headset" }));
    const after = snapshot(track({ deviceId: "default", groupId: "laptop" }));

    expect(describeReopenedSources(before, after, ["microphone"]).reopened).toEqual([
      { source: "microphone", device_changed: true },
    ]);
  });

  it("says the device is the same only when the browser said which it was", () => {
    const same = snapshot(track({ deviceId: "mic-a", groupId: "desk" }));
    const unsaid = snapshot(track({}));

    expect(describeReopenedSources(same, same, ["microphone"]).reopened).toEqual([
      { source: "microphone", device_changed: false },
    ]);
    expect(describeReopenedSources(same, unsaid, ["microphone"]).reopened).toEqual([
      { source: "microphone", device_changed: null },
    ]);
  });

  it("compares the audio device's own tracks", () => {
    const before = snapshot(track({ deviceId: "mic-a" }), track({ deviceId: "monitor-1" }));
    const after = snapshot(track({ deviceId: "mic-a" }), track({ deviceId: "monitor-2" }));

    expect(describeReopenedSources(before, after, ["audio_device"])).toEqual({
      new_audio_context: false,
      reopened: [{ source: "audio_device", device_changed: true }],
    });
  });
});

describe("audioContextSampleRate", () => {
  it("reads the rate only when the mixer has a running context", () => {
    expect(audioContextSampleRate({ context: { sampleRate: 48000 } })).toBe(48000);
    expect(audioContextSampleRate({})).toBeNull();
    expect(audioContextSampleRate(null)).toBeNull();
    expect(audioContextSampleRate({ context: { sampleRate: Number.NaN } })).toBeNull();
  });
});
