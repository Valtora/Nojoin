// @vitest-environment node

import { describe, expect, it, vi } from "vitest";

import { PickSourceError, pickCaptureSource } from "./pickSource";
import { DEFAULT_CAPTURE_SETTINGS } from "./shared";

const buildTrack = (kind: "audio" | "video", label: string, settings = {}) =>
  ({
    kind,
    label,
    enabled: true,
    muted: false,
    readyState: "live",
    stop: vi.fn(),
    getSettings: () => settings,
  }) as unknown as MediaStreamTrack;

const buildStream = (options: {
  audioTracks?: MediaStreamTrack[];
  videoTracks?: MediaStreamTrack[];
}) => {
  const audioTracks = options.audioTracks ?? [];
  const videoTracks = options.videoTracks ?? [];
  const tracks = [...audioTracks, ...videoTracks];
  return {
    getTracks: () => tracks,
    getAudioTracks: () => audioTracks,
    getVideoTracks: () => videoTracks,
  } as unknown as MediaStream;
};

describe("capture source picker", () => {
  it("releases its current microphone after a paused capture replaces the stream", async () => {
    const original = buildTrack("audio", "Original");
    const replacement = buildTrack("audio", "Replacement");
    const display = buildTrack("audio", "Shared");
    const sources = await pickCaptureSource({
      mode: "shared_audio",
      settings: DEFAULT_CAPTURE_SETTINGS,
      mediaDevices: {
        enumerateDevices: vi.fn().mockResolvedValue([]),
        getDisplayMedia: vi.fn().mockResolvedValue(buildStream({ audioTracks: [display] })),
        getUserMedia: vi.fn().mockResolvedValue(buildStream({ audioTracks: [original] })),
      } as unknown as MediaDevices,
    });
    original.stop();
    sources.microphoneStream = buildStream({ audioTracks: [replacement] });

    sources.release();

    expect(replacement.stop).toHaveBeenCalledOnce();
    expect(display.stop).toHaveBeenCalledOnce();
    expect(original.stop).toHaveBeenCalledOnce();
  });

  it("uses display and microphone sources for shared-audio capture", async () => {
    const displayStream = buildStream({
      audioTracks: [buildTrack("audio", "System Audio")],
      videoTracks: [
        buildTrack("video", "Meeting Tab", { displaySurface: "browser" }),
      ],
    });
    const microphoneStream = buildStream({
      audioTracks: [
        buildTrack("audio", "USB Microphone", {
          deviceId: "mic-1",
          groupId: "group-1",
        }),
      ],
    });
    const mediaDevices = {
      getDisplayMedia: vi.fn().mockResolvedValue(displayStream),
      getUserMedia: vi.fn().mockResolvedValue(microphoneStream),
      enumerateDevices: vi.fn().mockResolvedValue([
        {
          kind: "audioinput",
          deviceId: "mic-1",
          label: "USB Microphone",
        },
      ]),
    } as unknown as MediaDevices;

    const sources = await pickCaptureSource({
      mode: "shared_audio",
      mediaDevices,
      microphoneDeviceId: "mic-1",
      settings: {
        ...DEFAULT_CAPTURE_SETTINGS,
        microphoneGain: 1.4,
        systemGain: 0.9,
      },
    });

    expect(sources.mode).toBe("shared_audio");
    expect(sources.displayStream).toBe(displayStream);
    expect(sources.microphoneStream).toBe(microphoneStream);
    expect(sources.captureReport.requested_microphone_device_id).toBe("mic-1");
    expect(sources.captureReport.shared_audio_available).toBe(true);
    expect(mediaDevices.getDisplayMedia).toHaveBeenCalledWith({
      video: true,
      audio: true,
      systemAudio: "include",
      windowAudio: "system",
      selfBrowserSurface: "include",
      surfaceSwitching: "include",
    });
    expect(mediaDevices.getUserMedia).toHaveBeenCalledWith({
        audio: {
          deviceId: { exact: "mic-1" },
          echoCancellation: true,
          noiseSuppression: false,
          autoGainControl: true,
        },
      });
    expect(sources.captureReport.configured_microphone_gain).toBe(1.4);
    expect(sources.captureReport.configured_system_gain).toBe(0.9);
  });

  it("uses only the microphone source for microphone-only capture", async () => {
    const microphoneStream = buildStream({
      audioTracks: [buildTrack("audio", "Phone Microphone")],
    });
    const mediaDevices = {
      getDisplayMedia: vi.fn(),
      getUserMedia: vi.fn().mockResolvedValue(microphoneStream),
      enumerateDevices: vi.fn().mockResolvedValue([]),
    } as unknown as MediaDevices;

    const sources = await pickCaptureSource({
      mode: "microphone_only",
      mediaDevices,
      settings: DEFAULT_CAPTURE_SETTINGS,
    });

    expect(sources.mode).toBe("microphone_only");
    expect(sources.displayStream).toBeNull();
    expect(sources.microphoneStream).toBe(microphoneStream);
    expect(mediaDevices.getDisplayMedia).not.toHaveBeenCalled();
    expect(mediaDevices.getUserMedia).toHaveBeenCalledTimes(1);
  });

  it("classifies a cancelled display picker as display_cancelled", async () => {
    const mediaDevices = {
      getDisplayMedia: vi.fn().mockRejectedValue(
        Object.assign(new Error("Permission denied by user"), {
          name: "NotAllowedError",
        }),
      ),
      getUserMedia: vi.fn(),
      enumerateDevices: vi.fn().mockResolvedValue([]),
    } as unknown as MediaDevices;

    await expect(
      pickCaptureSource({
        mode: "shared_audio",
        mediaDevices,
        settings: DEFAULT_CAPTURE_SETTINGS,
      }),
    ).rejects.toMatchObject({
      code: "display_cancelled",
      message: "Display capture was cancelled before the recording started.",
    } satisfies Partial<PickSourceError>);

    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it.each([
    { error: Object.assign(new Error("Permission denied by system"), { name: "NotAllowedError" }), why: "the operating system" },
    { error: Object.assign(new Error("getDisplayMedia() requires transient activation"), { name: "InvalidStateError" }), why: "a lapsed user activation" },
  ])("classifies a share refused by $why as display_denied", async ({ error }) => {
    const mediaDevices = {
      getDisplayMedia: vi.fn().mockRejectedValue(error),
      getUserMedia: vi.fn(),
      enumerateDevices: vi.fn().mockResolvedValue([]),
    } as unknown as MediaDevices;

    await expect(
      pickCaptureSource({ mode: "shared_audio", mediaDevices, settings: DEFAULT_CAPTURE_SETTINGS }),
    ).rejects.toMatchObject({ code: "display_denied" } satisfies Partial<PickSourceError>);
    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it("refuses a share with no sound before asking for the microphone", async () => {
    const picture = buildTrack("video", "Meeting Window", { displaySurface: "window" });
    const mediaDevices = {
      getDisplayMedia: vi.fn().mockResolvedValue(buildStream({ videoTracks: [picture] })),
      getUserMedia: vi.fn(),
      enumerateDevices: vi.fn().mockResolvedValue([]),
    } as unknown as MediaDevices;

    const error = await pickCaptureSource({
      mode: "shared_audio",
      mediaDevices,
      settings: DEFAULT_CAPTURE_SETTINGS,
    }).catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(PickSourceError);
    expect(error).toMatchObject({
      code: "missing_display_audio",
      displaySurface: "window",
      captureReport: { shared_audio_available: false, notes: ["display_capture_without_audio"] },
    });
    expect(picture.stop).toHaveBeenCalledOnce();
    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it("fails closed when the selected microphone is unavailable", async () => {
    const mediaDevices = {
      getDisplayMedia: vi.fn(),
      getUserMedia: vi.fn(),
      enumerateDevices: vi.fn().mockResolvedValue([
        {
          kind: "audioinput",
          deviceId: "mic-2",
          label: "Fallback Microphone",
        },
      ]),
    } as unknown as MediaDevices;

    await expect(
      pickCaptureSource({
        mode: "microphone_only",
        mediaDevices,
        microphoneDeviceId: "mic-1",
        settings: DEFAULT_CAPTURE_SETTINGS,
      }),
    ).rejects.toMatchObject({
      code: "selected_microphone_unavailable",
      message:
        "The selected microphone is not available to the browser. Choose another microphone in Settings > Recording before starting the recording.",
    } satisfies Partial<PickSourceError>);

    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  describe("when the listing cannot vouch for the saved microphone", () => {
    // Listed before the page has microphone permission (Media Capture and
    // Streams, section 9.2.1).
    const placeholder = { kind: "audioinput", deviceId: "", label: "", groupId: "" };
    const listings = [
      { description: "blank-id placeholders", listed: () => Promise.resolve([placeholder]) },
      { description: "no microphones", listed: () => Promise.resolve([]) },
      { description: "a failed enumeration", listed: () => Promise.reject(new Error("not visible")) },
    ];
    const modes = ["shared_audio", "microphone_only"] as const;

    const build = (
      listed: () => Promise<unknown[]>,
      getUserMedia: ReturnType<typeof vi.fn>,
      shared = buildTrack("audio", "Shared"),
    ) =>
      ({
        enumerateDevices: vi.fn(listed),
        getDisplayMedia: vi.fn().mockResolvedValue(buildStream({ audioTracks: [shared] })),
        getUserMedia,
      }) as unknown as MediaDevices;

    it.each(listings.flatMap((listing) => modes.map((mode) => ({ ...listing, mode }))))(
      "starts with the exact id after $description in $mode",
      async ({ listed, mode }) => {
        const microphoneStream = buildStream({
          audioTracks: [buildTrack("audio", "USB Microphone", { deviceId: "mic-1" })],
        });
        const getUserMedia = vi.fn().mockResolvedValue(microphoneStream);

        const sources = await pickCaptureSource({
          mode,
          mediaDevices: build(listed, getUserMedia),
          microphoneDeviceId: "mic-1",
          settings: DEFAULT_CAPTURE_SETTINGS,
        });

        expect(sources.microphoneStream).toBe(microphoneStream);
        expect(getUserMedia).toHaveBeenCalledExactlyOnceWith({
          audio: expect.objectContaining({ deviceId: { exact: "mic-1" } }),
        });
        expect(sources.captureReport.notes).toEqual([]);
      },
    );

    it("keeps the placeholders in the source report", async () => {
      const sources = await pickCaptureSource({
        mode: "microphone_only",
        mediaDevices: build(
          () => Promise.resolve([placeholder]),
          vi.fn().mockResolvedValue(
            buildStream({ audioTracks: [buildTrack("audio", "USB Microphone", { deviceId: "mic-1" })] }),
          ),
        ),
        microphoneDeviceId: "mic-1",
        settings: DEFAULT_CAPTURE_SETTINGS,
      });

      expect(sources.captureReport.available_microphones).toEqual([
        { device_id: "", label: "Microphone 1" },
      ]);
      expect(sources.captureReport.requested_microphone_label).toBeNull();
    });

    it.each(["NotFoundError", "OverconstrainedError"])(
      "refuses once getUserMedia rejects the saved id with %s",
      async (name) => {
        const shared = buildTrack("audio", "Shared");
        const getUserMedia = vi.fn().mockRejectedValue(Object.assign(new Error(name), { name }));

        const failure = pickCaptureSource({
          mode: "shared_audio",
          mediaDevices: build(() => Promise.resolve([placeholder]), getUserMedia, shared),
          microphoneDeviceId: "mic-1",
          settings: DEFAULT_CAPTURE_SETTINGS,
        });

        await expect(failure).rejects.toMatchObject({
          code: "selected_microphone_unavailable",
          captureReport: expect.objectContaining({
            available_microphones: [{ device_id: "", label: "Microphone 1" }],
            notes: ["selected_microphone_rejected_by_getUserMedia"],
          }),
        } satisfies Partial<PickSourceError>);
        expect(shared.stop).toHaveBeenCalledOnce();
      },
    );

    it("still refuses up front when a listing with real ids lacks it", async () => {
      const getUserMedia = vi.fn();
      const mediaDevices = build(
        () => Promise.resolve([{ kind: "audioinput", deviceId: "mic-2", label: "Fallback Microphone" }]),
        getUserMedia,
      );

      await expect(
        pickCaptureSource({
          mode: "shared_audio",
          mediaDevices,
          microphoneDeviceId: "mic-1",
          settings: DEFAULT_CAPTURE_SETTINGS,
        }),
      ).rejects.toMatchObject({
        code: "selected_microphone_unavailable",
        captureReport: expect.objectContaining({
          notes: ["selected_microphone_missing_from_enumerated_devices"],
        }),
      } satisfies Partial<PickSourceError>);
      expect(mediaDevices.getDisplayMedia).not.toHaveBeenCalled();
      expect(getUserMedia).not.toHaveBeenCalled();
    });
  });

  describe("recording an audio device beside the microphone (issue #793)", () => {
    const LOOPBACK_SETTINGS = {
      ...DEFAULT_CAPTURE_SETTINGS,
      microphoneDeviceId: "mic-1",
      loopbackDeviceId: "monitor-1",
    };
    const inputs = [
      { kind: "audioinput", deviceId: "mic-1", label: "Desk Microphone", groupId: "a" },
      { kind: "audioinput", deviceId: "monitor-1", label: "Monitor of Desk Speakers", groupId: "b" },
    ];

    it("opens exactly the chosen device, with voice processing off, before the microphone", async () => {
      const monitor = buildTrack("audio", "Monitor of Desk Speakers", { deviceId: "monitor-1" });
      const microphone = buildTrack("audio", "Desk Microphone", { deviceId: "mic-1" });
      const loopbackStream = buildStream({ audioTracks: [monitor] });
      const microphoneStream = buildStream({ audioTracks: [microphone] });
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn()
          .mockResolvedValueOnce(loopbackStream)
          .mockResolvedValueOnce(microphoneStream),
        enumerateDevices: vi.fn().mockResolvedValue(inputs),
      } as unknown as MediaDevices;

      const sources = await pickCaptureSource({
        mode: "loopback_device",
        mediaDevices,
        microphoneDeviceId: "mic-1",
        settings: LOOPBACK_SETTINGS,
      });

      expect(mediaDevices.getDisplayMedia).not.toHaveBeenCalled();
      expect(mediaDevices.getUserMedia).toHaveBeenNthCalledWith(1, {
        audio: {
          deviceId: { exact: "monitor-1" },
          echoCancellation: false,
          noiseSuppression: false,
          autoGainControl: false,
        },
      });
      expect(mediaDevices.getUserMedia).toHaveBeenNthCalledWith(2, {
        audio: expect.objectContaining({ deviceId: { exact: "mic-1" } }),
      });
      expect(sources).toMatchObject({
        mode: "loopback_device",
        displayStream: null,
        loopbackStream,
        microphoneStream,
      });
      expect(sources.captureReport).toMatchObject({
        mode: "loopback_device",
        requested_loopback_device_id: "monitor-1",
        requested_loopback_label: "Monitor of Desk Speakers",
        browser_loopback_track: { label: "Monitor of Desk Speakers" },
        browser_display_audio_track: null,
        shared_audio_available: true,
      });

      sources.release();
      expect(monitor.stop).toHaveBeenCalledOnce();
      expect(microphone.stop).toHaveBeenCalledOnce();
    });

    it("asks for nothing when no device is chosen", async () => {
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn(),
        enumerateDevices: vi.fn().mockResolvedValue(inputs),
      } as unknown as MediaDevices;

      await expect(
        pickCaptureSource({
          mode: "loopback_device",
          mediaDevices,
          settings: { ...LOOPBACK_SETTINGS, loopbackDeviceId: null },
        }),
      ).rejects.toMatchObject({ code: "loopback_device_unset" } satisfies Partial<PickSourceError>);
      expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
    });

    it("refuses a device the named listing no longer has, without falling back", async () => {
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn(),
        enumerateDevices: vi.fn().mockResolvedValue([inputs[0]]),
      } as unknown as MediaDevices;

      const error = await pickCaptureSource({
        mode: "loopback_device",
        mediaDevices,
        settings: LOOPBACK_SETTINGS,
      }).catch((caught: unknown) => caught);

      expect(error).toMatchObject({
        code: "loopback_device_unavailable",
        captureReport: { notes: ["loopback_device_unavailable"], shared_audio_available: false },
      });
      expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
    });

    it("leaves a device behind blank placeholder ids to the exact request (#792)", async () => {
      const placeholder = { kind: "audioinput", deviceId: "", label: "", groupId: "" };
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn().mockRejectedValue(
          Object.assign(new Error("Requested device not found"), { name: "OverconstrainedError" }),
        ),
        enumerateDevices: vi.fn().mockResolvedValue([placeholder]),
      } as unknown as MediaDevices;

      await expect(
        pickCaptureSource({ mode: "loopback_device", mediaDevices, settings: LOOPBACK_SETTINGS }),
      ).rejects.toMatchObject({ code: "loopback_device_unavailable" } satisfies Partial<PickSourceError>);
      expect(mediaDevices.getUserMedia).toHaveBeenCalledOnce();
      expect(mediaDevices.getUserMedia).toHaveBeenCalledWith({
        audio: expect.objectContaining({ deviceId: { exact: "monitor-1" } }),
      });
    });

    it("starts from the saved ids on a page where Firefox has named nothing yet (#1167)", async () => {
      // A fresh visit that skipped Settings: Firefox lists one placeholder.
      const placeholder = { kind: "audioinput", deviceId: "", label: "", groupId: "" };
      const monitor = buildTrack("audio", "Monitor of Desk Speakers", { deviceId: "monitor-1" });
      const microphone = buildTrack("audio", "Desk Microphone", { deviceId: "mic-1" });
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn()
          .mockResolvedValueOnce(buildStream({ audioTracks: [monitor] }))
          .mockResolvedValueOnce(buildStream({ audioTracks: [microphone] })),
        enumerateDevices: vi.fn().mockResolvedValue([placeholder]),
      } as unknown as MediaDevices;

      const sources = await pickCaptureSource({
        mode: "loopback_device",
        mediaDevices,
        microphoneDeviceId: "mic-1",
        settings: {
          ...LOOPBACK_SETTINGS,
          microphoneDeviceId: "mic-1",
          microphoneDeviceLabel: "Desk Microphone",
          loopbackDeviceLabel: "Monitor of Desk Speakers",
        },
      });

      expect(mediaDevices.getUserMedia).toHaveBeenNthCalledWith(1, {
        audio: expect.objectContaining({ deviceId: { exact: "monitor-1" } }),
      });
      expect(mediaDevices.getUserMedia).toHaveBeenNthCalledWith(2, {
        audio: expect.objectContaining({ deviceId: { exact: "mic-1" } }),
      });
      expect(sources.captureReport).toMatchObject({
        available_microphones: [{ device_id: "", label: "Microphone 1" }],
        browser_loopback_track: { label: "Monitor of Desk Speakers" },
        browser_microphone_track: { label: "Desk Microphone" },
        shared_audio_available: true,
        notes: [],
      });
      sources.release();
    });

    it.each([
      { microphoneDeviceId: "monitor-1", loopbackDeviceId: "monitor-1", why: "the chosen microphone" },
      { microphoneDeviceId: null, loopbackDeviceId: "default", why: "the default input the microphone opens" },
    ])("refuses $why as the audio device", async ({ microphoneDeviceId, loopbackDeviceId }) => {
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn(),
        enumerateDevices: vi.fn().mockResolvedValue(inputs),
      } as unknown as MediaDevices;

      await expect(
        pickCaptureSource({
          mode: "loopback_device",
          mediaDevices,
          microphoneDeviceId,
          settings: { ...LOOPBACK_SETTINGS, microphoneDeviceId, loopbackDeviceId },
        }),
      ).rejects.toMatchObject({
        code: "loopback_device_failed",
        message: expect.stringContaining("the same input"),
      } satisfies Partial<PickSourceError>);
      expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
    });

    it("stops the opened device when the microphone then fails", async () => {
      const monitor = buildTrack("audio", "Monitor of Desk Speakers", { deviceId: "monitor-1" });
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn()
          .mockResolvedValueOnce(buildStream({ audioTracks: [monitor] }))
          .mockRejectedValueOnce(Object.assign(new Error("denied"), { name: "NotAllowedError" })),
        enumerateDevices: vi.fn().mockResolvedValue(inputs),
      } as unknown as MediaDevices;

      await expect(
        pickCaptureSource({
          mode: "loopback_device",
          mediaDevices,
          microphoneDeviceId: "mic-1",
          settings: LOOPBACK_SETTINGS,
        }),
      ).rejects.toBeInstanceOf(PickSourceError);
      expect(monitor.stop).toHaveBeenCalledOnce();
    });

    it("refuses a System-default microphone that opened the audio device's input (#1163)", async () => {
      // Firefox reports the real input a default request opened, here the
      // virtual cable the computer has as its default input.
      const cable = buildTrack("audio", "CABLE Output", { deviceId: "cable-output" });
      const sameCable = buildTrack("audio", "CABLE Output", { deviceId: "cable-output" });
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn()
          .mockResolvedValueOnce(buildStream({ audioTracks: [cable] }))
          .mockResolvedValueOnce(buildStream({ audioTracks: [sameCable] })),
        enumerateDevices: vi.fn().mockResolvedValue([
          { kind: "audioinput", deviceId: "", label: "", groupId: "" },
        ]),
      } as unknown as MediaDevices;

      const error = await pickCaptureSource({
        mode: "loopback_device",
        mediaDevices,
        microphoneDeviceId: null,
        settings: { ...LOOPBACK_SETTINGS, microphoneDeviceId: null, loopbackDeviceId: "cable-output" },
      }).catch((caught: unknown) => caught);

      expect(error).toMatchObject({
        code: "loopback_device_failed",
        message: expect.stringContaining("same input as the audio device"),
        captureReport: { notes: ["loopback_device_opened_as_microphone"] },
      });
      expect(cable.stop).toHaveBeenCalledOnce();
      expect(sameCable.stop).toHaveBeenCalledOnce();
    });

    it("refuses an input the browser substituted for the chosen device", async () => {
      const other = buildTrack("audio", "Desk Microphone", { deviceId: "mic-1" });
      const mediaDevices = {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn().mockResolvedValue(buildStream({ audioTracks: [other] })),
        enumerateDevices: vi.fn().mockResolvedValue(inputs),
      } as unknown as MediaDevices;

      await expect(
        pickCaptureSource({ mode: "loopback_device", mediaDevices, settings: LOOPBACK_SETTINGS }),
      ).rejects.toMatchObject({ code: "loopback_device_failed" } satisfies Partial<PickSourceError>);
      expect(other.stop).toHaveBeenCalledOnce();
    });
  });
});
