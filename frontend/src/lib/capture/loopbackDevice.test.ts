import { waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CaptureController } from "./controller";
import {
  audioTrack, mediaStream, microphoneDevice, installCaptureBrowser,
  getUserMedia, getDisplayMedia, enumerateDevices,
} from "./releaseMicrophone.fixtures";
import { createCaptureMixer } from "./mixer";
import { createBrowserRecorder } from "./recorder";
import { readPausedCaptureContext, writePausedCaptureContext, type CaptureSettings } from "./shared";

/**
 * Microphone and an audio device (issue #793): an input that carries what the
 * computer plays is recorded on channel 0, the microphone on channel 1, and an
 * audio device that goes away pauses the recording instead of ending it.
 */
const api = vi.hoisted(() => ({
  initRecording: vi.fn(), pauseRecordingCapture: vi.fn(), resumeRecordingCapture: vi.fn(),
  finalizeRecordingCapture: vi.fn(), discardRecordingCapture: vi.fn(),
  getRecording: vi.fn(), getUnfinishedCaptures: vi.fn(), getUserMe: vi.fn(),
  reportRecordingCaptureSources: vi.fn(),
}));
const environment = vi.hoisted(() => ({ notify: vi.fn() }));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/api")>(), ...api,
}));
vi.mock("./featureDetect", () => ({
  // Desktop Firefox: no shared audio, but an audio device.
  detectCaptureSupport: () => ({ supported: true, mode: "microphone_only", loopbackDevice: true }),
}));
vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: { getState: () => ({ addNotification: environment.notify }) },
}));
vi.mock("@/lib/session", () => ({
  holdSignInInPlace: vi.fn(), noteSignedIn: vi.fn(),
  retryAfterSignIn: (request: () => Promise<unknown>) => request(),
  useSessionStore: { getState: () => ({ heldInPlace: false, user: null }) },
}));
vi.mock("@/lib/connectivity/monitor", () => ({
  useConnectivityStore: {
    getState: () => ({ status: "online", lastReachableAt: null }),
    subscribe: () => () => {},
  },
}));
vi.mock("./captureLock", () => ({
  holdCaptureLock: () => vi.fn(),
  isCaptureHeldInThisBrowser: async () => false,
}));
vi.mock("./mixer", () => ({
  createCaptureMixer: vi.fn(async () => ({
    pcmSource: {}, systemAnalyser: {}, microphoneAnalyser: {}, mixedAnalyser: {},
    detachMicrophone: vi.fn(), replaceMicrophone: vi.fn(), replaceSharedAudio: vi.fn(),
    resumeContext: vi.fn(async () => true), applySettings: vi.fn(),
    updateAutomaticGain: vi.fn(), dispose: vi.fn(async () => {}),
  })),
}));
vi.mock("./recorder", () => ({
  CAPTURE_SEGMENT_SECONDS: 2,
  createBrowserRecorder: vi.fn(() => ({
    start: vi.fn(), pause: vi.fn(async () => {}), resume: vi.fn(), stop: vi.fn(async () => {}),
    nextSegmentSequence: 0,
  })),
}));
vi.mock("./uploader", () => ({
  createSegmentUploader: vi.fn(() => ({
    enqueue: vi.fn(), restore: vi.fn(), recover: vi.fn(), waitForIdle: vi.fn(async () => {}),
    dispose: vi.fn(), settled: vi.fn(async () => {}),
    pendingSegmentCount: vi.fn(() => 0), pendingAudioSeconds: vi.fn(() => 0),
  })),
}));
vi.mock("./waveform", () => ({
  createWaveformMonitor: vi.fn(() => ({ start: vi.fn(), stop: vi.fn() })),
}));

const lifecycle = (status: string) => ({
  recording_id: "rec-1", status, last_sequence: -1, capture_epoch: 3,
});
const LOOPBACK_CONSTRAINTS = {
  audio: {
    deviceId: { exact: "monitor-1" },
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
  },
};

const controllers: CaptureController[] = [];
let monitor: MediaStreamTrack;
let microphone: MediaStreamTrack;

function controller(settings: Partial<CaptureSettings> = {}) {
  const capture = new CaptureController();
  controllers.push(capture);
  capture.updateSettings({
    startMode: "loopback_device",
    microphoneDeviceId: "mic-a",
    loopbackDeviceId: "monitor-1",
    ...settings,
  });
  return capture;
}

/** Ends a track as unplugging its device does: the browser fires `ended`. */
function unplug(track: MediaStreamTrack) {
  (track.stop as () => void)();
  track.dispatchEvent(new Event("ended"));
}

beforeEach(() => {
  vi.clearAllMocks();
  installCaptureBrowser();
  monitor = audioTrack("monitor-1");
  microphone = audioTrack("mic-a");
  getUserMedia.mockReset()
    .mockResolvedValueOnce(mediaStream(monitor))
    .mockResolvedValueOnce(mediaStream(microphone));
  enumerateDevices.mockReset().mockResolvedValue([
    microphoneDevice("mic-a"), microphoneDevice("monitor-1"),
  ]);
  api.initRecording.mockResolvedValue({ id: "rec-1", name: "Meeting", capture_epoch: 3 });
  api.pauseRecordingCapture.mockResolvedValue(lifecycle("PAUSED"));
  api.resumeRecordingCapture.mockResolvedValue(lifecycle("UPLOADING"));
  api.discardRecordingCapture.mockResolvedValue(undefined);
  api.getUnfinishedCaptures.mockResolvedValue([]);
  api.getRecording.mockResolvedValue({
    id: "rec-1", name: "Meeting", status: "PAUSED", client_status: "PAUSED", capture_epoch: 3,
  });
  api.getUserMe.mockResolvedValue({ id: 1 });
  api.reportRecordingCaptureSources.mockResolvedValue(undefined);
  vi.spyOn(console, "info").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(async () => {
  await Promise.all(controllers.splice(0).map((capture) => capture.destroy()));
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Microphone and an audio device", () => {
  it("records the device on the shared-audio channel with no share picker", async () => {
    const capture = controller();

    await capture.start("Meeting");

    expect(getDisplayMedia).not.toHaveBeenCalled();
    expect(getUserMedia).toHaveBeenNthCalledWith(1, LOOPBACK_CONSTRAINTS);
    expect(getUserMedia).toHaveBeenNthCalledWith(2, {
      audio: expect.objectContaining({ deviceId: { exact: "mic-a" } }),
    });
    const mixerOptions = vi.mocked(createCaptureMixer).mock.calls.at(-1)![0];
    expect(mixerOptions.displayStream?.getAudioTracks()).toEqual([monitor]);
    expect(mixerOptions.microphoneStream.getAudioTracks()).toEqual([microphone]);
    expect(capture.getState().status).toBe("recording");
    expect(capture.captureMode("rec-1")).toBe("loopback_device");
    expect(api.reportRecordingCaptureSources).toHaveBeenCalledWith(
      "rec-1",
      expect.objectContaining({
        mode: "loopback_device",
        requested_loopback_device_id: "monitor-1",
        shared_audio_available: true,
      }),
    );
  });

  it("asks for an audio device before starting anything when none is chosen", async () => {
    const capture = controller({ loopbackDeviceId: null });

    await expect(capture.start("Meeting")).resolves.toBeNull();

    expect(capture.getState().sourceChoice).toEqual({ action: "start", reason: "device_unset" });
    expect(api.initRecording).not.toHaveBeenCalled();
    expect(getUserMedia).not.toHaveBeenCalled();
  });

  it("asks again, and discards the reservation, when the chosen device is not connected", async () => {
    enumerateDevices.mockResolvedValue([microphoneDevice("mic-a")]);
    const capture = controller();

    await expect(capture.start("Meeting")).resolves.toBeNull();

    expect(capture.getState()).toMatchObject({
      status: "idle",
      error: null,
      sourceChoice: { action: "start", reason: "device_unavailable" },
    });
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(api.discardRecordingCapture).toHaveBeenCalledWith(
      "rec-1", "loopback_device_unavailable", { epoch: 3 },
    );
  });

  it("pauses, keeping what was recorded, when the device goes away", async () => {
    const capture = controller();
    await capture.start("Meeting");
    const recorder = vi.mocked(createBrowserRecorder).mock.results.at(-1)!.value;

    unplug(monitor);

    await waitFor(() => expect(capture.getState().status).toBe("paused"));
    expect(recorder.pause).toHaveBeenCalledOnce();
    expect(recorder.stop).not.toHaveBeenCalled();
    expect(api.pauseRecordingCapture).toHaveBeenCalledOnce();
    expect(api.finalizeRecordingCapture).not.toHaveBeenCalled();
    expect(environment.notify).toHaveBeenCalledWith(expect.objectContaining({
      type: "warning",
      persistent: true,
      message: expect.stringContaining("The audio device stopped"),
    }));
    expect(readPausedCaptureContext()).toMatchObject({ recordingId: "rec-1", mode: "loopback_device" });
  });

  it("opens the device again at Resume and watches the new one", async () => {
    const capture = controller();
    await capture.start("Meeting");
    const mixer = await vi.mocked(createCaptureMixer).mock.results.at(-1)!.value;
    unplug(monitor);
    await waitFor(() => expect(capture.getState().status).toBe("paused"));
    const reconnected = audioTrack("monitor-1");
    getUserMedia.mockResolvedValueOnce(mediaStream(reconnected));

    await capture.resume("rec-1");

    expect(getUserMedia).toHaveBeenLastCalledWith(LOOPBACK_CONSTRAINTS);
    expect(mixer.replaceSharedAudio).toHaveBeenCalledOnce();
    expect(vi.mocked(mixer.replaceSharedAudio).mock.calls[0][0].getAudioTracks()).toEqual([reconnected]);
    expect(capture.getState().status).toBe("recording");
    expect(api.reportRecordingCaptureSources).toHaveBeenLastCalledWith(
      "rec-1",
      expect.objectContaining({
        attempt_kind: "resume",
        outcome: "success",
        source_changes: {
          new_audio_context: false,
          reopened: [{ source: "audio_device", device_changed: false }],
        },
      }),
    );

    unplug(reconnected);
    await waitFor(() => expect(capture.getState().status).toBe("paused"));
    expect(api.pauseRecordingCapture).toHaveBeenCalledTimes(2);
  });

  it("stays paused and asks what to record when the device is still gone at Resume", async () => {
    const capture = controller();
    await capture.start("Meeting");
    unplug(monitor);
    await waitFor(() => expect(capture.getState().status).toBe("paused"));
    enumerateDevices.mockResolvedValue([microphoneDevice("mic-a")]);
    const requests = getUserMedia.mock.calls.length;

    await expect(capture.resume("rec-1")).resolves.toBeNull();

    expect(getUserMedia).toHaveBeenCalledTimes(requests);
    expect(api.resumeRecordingCapture).not.toHaveBeenCalled();
    expect(capture.getState()).toMatchObject({
      status: "paused",
      error: null,
      sourceChoice: { action: "resume", reason: "device_unavailable", recordingId: "rec-1" },
    });

    // Resume microphone only goes on without it, channel 0 silent.
    await capture.resume("rec-1", { mode: "microphone_only" });

    expect(getUserMedia).toHaveBeenCalledTimes(requests);
    expect(capture.getState().status).toBe("recording");
    expect(capture.captureMode("rec-1")).toBe("microphone_only");
  });

  it("refuses at Resume a device the microphone already has open (#1163)", async () => {
    const capture = controller({ microphoneDeviceId: null });
    await capture.start("Meeting");
    const mixer = await vi.mocked(createCaptureMixer).mock.results.at(-1)!.value;
    unplug(monitor);
    await waitFor(() => expect(capture.getState().status).toBe("paused"));
    // Chosen while paused: the input the System-default microphone opened.
    capture.updateSettings({ loopbackDeviceId: "mic-a" });
    const headset = audioTrack("mic-a");
    getUserMedia.mockResolvedValueOnce(mediaStream(headset));

    await expect(capture.resume("rec-1")).rejects.toThrow("same input as the audio device");

    expect(headset.stop).toHaveBeenCalledOnce();
    expect(mixer.replaceSharedAudio).not.toHaveBeenCalled();
    expect(api.resumeRecordingCapture).not.toHaveBeenCalled();
    expect(capture.getState()).toMatchObject({
      status: "paused",
      error: expect.stringContaining("same input as the audio device"),
    });
  });

  it("refuses at Resume a released microphone that reopens as the audio device (#1163)", async () => {
    const capture = controller({ microphoneDeviceId: null, releaseMicrophoneOnPause: true });
    await capture.start("Meeting");
    const mixer = await vi.mocked(createCaptureMixer).mock.results.at(-1)!.value;
    await capture.pause();
    expect(microphone.stop).toHaveBeenCalled();
    // The computer's default input is now the device being recorded.
    const sameAsDevice = audioTrack("monitor-1");
    getUserMedia.mockResolvedValueOnce(mediaStream(sameAsDevice));

    await expect(capture.resume("rec-1")).rejects.toThrow("same input as the audio device");

    expect(sameAsDevice.stop).toHaveBeenCalledOnce();
    expect(mixer.replaceMicrophone).not.toHaveBeenCalled();
    expect(monitor.readyState).toBe("live");
    expect(capture.getState().status).toBe("paused");
  });

  it("reopens the saved device after a reload without the share picker", async () => {
    writePausedCaptureContext({
      recordingId: "rec-1", lastSequence: -1, persistedAt: Date.now(), epoch: 3, mode: "loopback_device",
    });
    const capture = controller({ startMode: "microphone_only" });

    await capture.resume("rec-1");

    expect(getDisplayMedia).not.toHaveBeenCalled();
    expect(getUserMedia).toHaveBeenNthCalledWith(1, LOOPBACK_CONSTRAINTS);
    expect(capture.getState().status).toBe("recording");
    expect(capture.captureMode("rec-1")).toBe("loopback_device");
  });
});
