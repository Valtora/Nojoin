import { useSyncExternalStore } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AUDIO_START_TIMEOUT_MS } from "@/lib/capture/audioStart";
import { CaptureController } from "@/lib/capture/controller";
import { audioTrack, mediaStream } from "@/lib/capture/releaseMicrophone.fixtures";
import type { CaptureSupport } from "@/lib/capture/shared";
import CaptureSettings from "./CaptureSettings";

let controller: CaptureController;

let support: CaptureSupport = { supported: true, mode: "shared_audio" };

vi.mock("@/lib/capture/featureDetect", () => ({
  detectCaptureSupport: (): CaptureSupport => support,
}));

// Keep the real controller/store/settings persistence; avoid provider lifecycle
// network calls, which are unrelated to configuring this browser.
vi.mock("@/lib/capture/CaptureProvider", () => ({
  useCapture: () => ({
    ...useSyncExternalStore(controller.subscribe, controller.getState, controller.getState),
    updateSettings: controller.updateSettings,
  }),
}));

beforeEach(() => {
  vi.stubGlobal("navigator", {
    mediaDevices: {
      enumerateDevices: vi.fn().mockResolvedValue([]),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    },
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Recording source (issue #958)", () => {
  afterEach(() => {
    support = { supported: true, mode: "shared_audio" };
  });

  it("defaults to system audio and keeps the choice for the next page load", async () => {
    window.localStorage.clear();
    controller = new CaptureController();
    const view = render(<CaptureSettings />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
    const select = screen.getByRole("combobox", { name: "Recording source" });
    expect(select).toHaveValue("shared_audio");
    expect(select).toHaveAccessibleDescription(/What Start Meeting records in this browser/);
    expect([...(select as HTMLSelectElement).options].map((option) => option.text)).toEqual([
      "Microphone and system audio",
      "Microphone only",
      "Ask each time",
    ]);

    fireEvent.change(select, { target: { value: "ask" } });
    view.unmount();

    controller = new CaptureController();
    render(<CaptureSettings />);
    expect(screen.getByRole("combobox", { name: "Recording source" })).toHaveValue("ask");
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
  });

  it("offers no choice in a browser that cannot share audio", async () => {
    support = { supported: true, mode: "microphone_only" };
    controller = new CaptureController();
    render(<CaptureSettings />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
    expect(screen.queryByRole("combobox", { name: "Recording source" })).not.toBeInTheDocument();
    expect(screen.getByText("Microphone only")).toBeInTheDocument();
    expect(screen.getByText(/can't share system audio/)).toBeInTheDocument();
  });
});

describe("Microphone and an audio device (issue #793)", () => {
  const input = (deviceId: string, label = deviceId) =>
    ({ kind: "audioinput", deviceId, label, groupId: deviceId }) as MediaDeviceInfo;
  const listInputs = (devices: MediaDeviceInfo[]) =>
    vi.stubGlobal("navigator", {
      mediaDevices: {
        enumerateDevices: vi.fn().mockResolvedValue(devices),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      },
    });
  const optionTexts = (name: string) =>
    [...(screen.getByRole("combobox", { name }) as HTMLSelectElement).options].map((option) => option.text);
  const renderSettings = async () => {
    controller = new CaptureController();
    render(<CaptureSettings />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
  };

  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    support = { supported: true, mode: "shared_audio" };
  });

  it("offers it beside system audio in desktop Chromium, and saves the chosen device", async () => {
    support = { supported: true, mode: "shared_audio", loopbackDevice: true };
    listInputs([input("mic-a", "Desk Microphone"), input("monitor-1", "Monitor of Desk Speakers")]);
    await renderSettings();

    expect(optionTexts("Recording source")).toEqual([
      "Microphone and system audio",
      "Microphone and an audio device",
      "Microphone only",
      "Ask each time",
    ]);
    const device = screen.getByRole("combobox", { name: "Audio device" });
    expect(device).toHaveValue("");
    expect(optionTexts("Audio device")).toEqual(["None", "Desk Microphone", "Monitor of Desk Speakers"]);

    fireEvent.change(device, { target: { value: "monitor-1" } });
    fireEvent.change(screen.getByRole("combobox", { name: "Recording source" }), {
      target: { value: "loopback_device" },
    });

    expect(controller.getState().settings).toMatchObject({
      startMode: "loopback_device",
      loopbackDeviceId: "monitor-1",
    });
    expect(JSON.parse(window.localStorage.getItem("nojoin.capture.settings") ?? "{}")).toMatchObject({
      startMode: "loopback_device",
      loopbackDeviceId: "monitor-1",
    });
  });

  it("gives desktop Firefox and Safari a real choice, defaulting to the microphone", async () => {
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    window.localStorage.setItem("nojoin.capture.settings", JSON.stringify({ startMode: "ask", version: 2 }));
    await renderSettings();

    const select = screen.getByRole("combobox", { name: "Recording source" });
    expect(optionTexts("Recording source")).toEqual(["Microphone only", "Microphone and an audio device"]);
    // A choice this browser cannot make records the microphone, and shows so.
    expect(select).toHaveValue("microphone_only");
    expect(screen.getByRole("combobox", { name: "Audio device" })).toBeInTheDocument();
  });

  it("keeps a chosen device that is not connected, and names it so", async () => {
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({ startMode: "loopback_device", loopbackDeviceId: "monitor-1", version: 2 }),
    );
    listInputs([input("mic-a", "Desk Microphone")]);
    await renderSettings();

    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveValue("monitor-1");
    expect(optionTexts("Audio device")).toEqual(["None", "Chosen device (not connected)", "Desk Microphone"]);
  });

  it("lists no blank placeholder before the page may use the microphone (#792)", async () => {
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    listInputs([input(""), input("")]);
    await renderSettings();

    expect(optionTexts("Audio device")).toEqual(["None"]);
    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveAccessibleDescription(
      /lists its inputs only once Nojoin may use the microphone: select Refresh devices/,
    );
  });

  it("warns when the audio device is the microphone too", async () => {
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({ microphoneDeviceId: "mic-a", loopbackDeviceId: "mic-a", version: 2 }),
    );
    listInputs([input("mic-a", "Desk Microphone")]);
    await renderSettings();

    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveAccessibleDescription(
      /microphone's input too/,
    );
  });

  it("offers no audio device on a phone", async () => {
    support = { supported: true, mode: "microphone_only", loopbackDevice: false };
    await renderSettings();

    expect(screen.queryByRole("combobox", { name: "Audio device" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Recording source" })).not.toBeInTheDocument();
  });
});

/**
 * Firefox lists one blank placeholder input until a microphone request has
 * succeeded in the page; Chromium and Safari do the same until permission is
 * granted (issue #1163). These browsers name every input while a stream is live.
 */
describe("choosing inputs before the browser names them (issue #1163)", () => {
  const input = (deviceId: string, label = "") =>
    ({ kind: "audioinput", deviceId, label, groupId: deviceId }) as MediaDeviceInfo;
  const PLACEHOLDER = input("");
  const NAMED = [
    input("headset-mic", "Headset Microphone"),
    input("cable-output", "CABLE Output (VB-Audio Virtual Cable)"),
  ];
  const optionTexts = (name: string) =>
    [...(screen.getByRole("combobox", { name }) as HTMLSelectElement).options].map((option) => option.text);

  let opened: MediaStreamTrack[];
  let mediaDevices: {
    enumerateDevices: ReturnType<typeof vi.fn>;
    getUserMedia: ReturnType<typeof vi.fn>;
    addEventListener: ReturnType<typeof vi.fn>;
    removeEventListener: ReturnType<typeof vi.fn>;
  };

  beforeEach(() => {
    window.localStorage.clear();
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    opened = [];
    mediaDevices = {
      // Named only while a microphone the page opened is live.
      enumerateDevices: vi.fn(async () =>
        opened.some((track) => track.readyState === "live") ? NAMED : [PLACEHOLDER],
      ),
      getUserMedia: vi.fn(async () => {
        const track = audioTrack("headset-mic");
        opened.push(track);
        return mediaStream(track);
      }),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    vi.stubGlobal("navigator", { mediaDevices });
  });

  afterEach(() => {
    support = { supported: true, mode: "shared_audio" };
  });

  const renderSettings = async () => {
    controller = new CaptureController();
    render(<CaptureSettings />);
    await waitFor(() => expect(mediaDevices.enumerateDevices).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
  };

  it("offers no placeholder as a microphone, since it would save System default", async () => {
    await renderSettings();

    expect(optionTexts("Microphone")).toEqual(["System default"]);
    expect(optionTexts("Audio device")).toEqual(["None"]);
    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveAccessibleDescription(
      /Select Refresh devices and allow the microphone/,
    );
    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it("keeps saved inputs selected while the browser has not named them", async () => {
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({ microphoneDeviceId: "headset-mic", loopbackDeviceId: "cable-output", version: 2 }),
    );
    await renderSettings();

    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveValue("headset-mic");
    expect(optionTexts("Microphone")).toEqual(["System default", "Chosen microphone"]);
    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveValue("cable-output");
    expect(optionTexts("Audio device")).toEqual(["None", "Chosen device"]);
    expect(controller.getState().settings).toMatchObject({
      microphoneDeviceId: "headset-mic",
      loopbackDeviceId: "cable-output",
    });
  });

  it("asks for the microphone at Refresh devices, lists while it is open, then releases it", async () => {
    await renderSettings();

    fireEvent.click(screen.getByRole("button", { name: "Refresh devices" }));

    await waitFor(() =>
      expect(optionTexts("Audio device")).toEqual([
        "None",
        "Headset Microphone",
        "CABLE Output (VB-Audio Virtual Cable)",
      ]),
    );
    expect(mediaDevices.getUserMedia).toHaveBeenCalledExactlyOnceWith({ audio: true });
    expect(opened.map((track) => track.readyState)).toEqual(["ended"]);
    expect(optionTexts("Microphone")).toEqual([
      "System default",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
    expect(screen.getByRole("combobox", { name: "Microphone" })).not.toHaveAccessibleDescription(
      /Select Refresh devices/,
    );

    fireEvent.change(screen.getByRole("combobox", { name: "Microphone" }), {
      target: { value: "headset-mic" },
    });
    fireEvent.change(screen.getByRole("combobox", { name: "Audio device" }), {
      target: { value: "cable-output" },
    });

    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveValue("headset-mic");
    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveValue("cable-output");
    expect(controller.getState().settings).toMatchObject({
      microphoneDeviceId: "headset-mic",
      loopbackDeviceId: "cable-output",
    });
  });

  it("asks for nothing when the browser already names its inputs", async () => {
    mediaDevices.enumerateDevices.mockResolvedValue(NAMED);
    await renderSettings();

    fireEvent.click(screen.getByRole("button", { name: "Refresh devices" }));

    await waitFor(() => expect(mediaDevices.enumerateDevices).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
    expect(optionTexts("Audio device")).toEqual([
      "None",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
  });

  it("says how to allow the microphone when Refresh devices is refused", async () => {
    mediaDevices.getUserMedia.mockRejectedValue(
      Object.assign(new Error("The request is not allowed"), { name: "NotAllowedError" }),
    );
    await renderSettings();

    fireEvent.click(screen.getByRole("button", { name: "Refresh devices" }));

    expect(await screen.findByText(/Allow the microphone for this site/)).toBeInTheDocument();
    expect(optionTexts("Microphone")).toEqual(["System default"]);
    expect(optionTexts("Audio device")).toEqual(["None"]);
  });

  it("names the inputs once the input test has the microphone open", async () => {
    vi.stubGlobal(
      "AudioContext",
      class {
        state: AudioContextState = "running";
        resume = vi.fn(async () => {});
        close = vi.fn(async () => {});
        createMediaStreamSource = vi.fn(() => ({ connect: vi.fn() }));
        createGain = vi.fn(() => ({ connect: vi.fn(), gain: { value: 1 } }));
        createAnalyser = vi.fn(() => ({
          connect: vi.fn(),
          fftSize: 256,
          smoothingTimeConstant: 0,
          getByteTimeDomainData: (samples: Uint8Array) => samples.fill(128),
        }));
      },
    );
    vi.stubGlobal("requestAnimationFrame", vi.fn(() => 1));
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
    await renderSettings();

    fireEvent.click(screen.getByRole("button", { name: "Start input test" }));

    await waitFor(() =>
      expect(optionTexts("Audio device")).toEqual([
        "None",
        "Headset Microphone",
        "CABLE Output (VB-Audio Virtual Cable)",
      ]),
    );
    expect(opened.map((track) => track.readyState)).toEqual(["live"]);
    fireEvent.click(screen.getByRole("button", { name: "Stop input test" }));
    expect(opened.map((track) => track.readyState)).toEqual(["ended"]);
  });
});

/**
 * Refresh devices in real Firefox, and the names of saved inputs on a later
 * visit, when Firefox has not yet named its inputs in the page (issue #1167).
 */
describe("Refresh devices and saved input names (issue #1167)", () => {
  const input = (deviceId: string, label = "") =>
    ({ kind: "audioinput", deviceId, label, groupId: deviceId }) as MediaDeviceInfo;
  const PLACEHOLDER = input("");
  const NAMED = [
    input("headset-mic", "Headset Microphone"),
    input("cable-output", "CABLE Output (VB-Audio Virtual Cable)"),
  ];
  const optionTexts = (name: string) =>
    [...(screen.getByRole("combobox", { name }) as HTMLSelectElement).options].map((option) => option.text);
  const saved = () => JSON.parse(window.localStorage.getItem("nojoin.capture.settings") ?? "{}") as Record<string, unknown>;

  let opened: MediaStreamTrack[];
  let unnamed: () => MediaDeviceInfo[];
  let onDeviceChange: (() => void) | null;
  let mediaDevices: {
    enumerateDevices: ReturnType<typeof vi.fn>;
    getUserMedia: ReturnType<typeof vi.fn>;
    addEventListener: ReturnType<typeof vi.fn>;
    removeEventListener: ReturnType<typeof vi.fn>;
  };

  beforeEach(() => {
    window.localStorage.clear();
    support = { supported: true, mode: "microphone_only", loopbackDevice: true };
    opened = [];
    unnamed = () => [PLACEHOLDER];
    onDeviceChange = null;
    mediaDevices = {
      // Named once a microphone the page opened has been live, as Firefox does.
      enumerateDevices: vi.fn(async () => (opened.length > 0 ? NAMED : unnamed())),
      getUserMedia: vi.fn(async () => {
        const track = audioTrack("headset-mic");
        opened.push(track);
        return mediaStream(track);
      }),
      addEventListener: vi.fn((type: string, listener: () => void) => {
        if (type === "devicechange") onDeviceChange = listener;
      }),
      removeEventListener: vi.fn(),
    };
    vi.stubGlobal("navigator", { mediaDevices });
  });

  afterEach(() => {
    support = { supported: true, mode: "shared_audio" };
  });

  const renderSettings = async () => {
    controller = new CaptureController();
    const view = render(<CaptureSettings />);
    await waitFor(() => expect(mediaDevices.enumerateDevices).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
    return view;
  };

  const refresh = async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh devices" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
  };

  it("asks for the microphone when the browser lists ids without names", async () => {
    // Firefox's legacy listing, for a few sites or a changed preference.
    unnamed = () => [input("headset-mic"), input("cable-output")];
    await renderSettings();
    await waitFor(() => expect(optionTexts("Audio device")).toEqual(["None", "Microphone 1", "Microphone 2"]));
    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveAccessibleDescription(
      /Select Refresh devices and allow the microphone/,
    );

    await refresh();

    expect(mediaDevices.getUserMedia).toHaveBeenCalledOnce();
    expect(optionTexts("Audio device")).toEqual([
      "None",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
  });

  it("asks for the microphone when the browser lists no input", async () => {
    unnamed = () => [];
    await renderSettings();

    await refresh();

    expect(mediaDevices.getUserMedia).toHaveBeenCalledOnce();
    expect(optionTexts("Microphone")).toEqual([
      "System default",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
  });

  it("opens the chosen microphone, as Start does, rather than the default input", async () => {
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({ microphoneDeviceId: "headset-mic", version: 2 }),
    );
    await renderSettings();

    await refresh();

    expect(mediaDevices.getUserMedia).toHaveBeenCalledExactlyOnceWith({ audio: { deviceId: "headset-mic" } });
    expect(opened.map((track) => track.readyState)).toEqual(["ended"]);
    expect(optionTexts("Microphone")).toEqual([
      "System default",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
  });

  it("keeps the names when a device change lists placeholders while Refresh devices waits", async () => {
    await renderSettings();
    mediaDevices.getUserMedia.mockImplementationOnce(async () => {
      // The browser reports a device change before it grants the request.
      onDeviceChange?.();
      await new Promise((resolve) => setTimeout(resolve, 0));
      const track = audioTrack("headset-mic");
      opened.push(track);
      return mediaStream(track);
    });

    await refresh();

    // The device change's listing, taken before access and finished first, did not replace the names.
    expect(mediaDevices.enumerateDevices).toHaveBeenCalledTimes(4);
    expect(optionTexts("Audio device")).toEqual([
      "None",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
  });

  it("saves each choice with its name and shows the names on the next visit", async () => {
    const firstVisit = await renderSettings();
    await refresh();
    fireEvent.change(screen.getByRole("combobox", { name: "Microphone" }), {
      target: { value: "headset-mic" },
    });
    fireEvent.change(screen.getByRole("combobox", { name: "Audio device" }), {
      target: { value: "cable-output" },
    });
    expect(saved()).toMatchObject({
      microphoneDeviceId: "headset-mic",
      microphoneDeviceLabel: "Headset Microphone",
      loopbackDeviceId: "cable-output",
      loopbackDeviceLabel: "CABLE Output (VB-Audio Virtual Cable)",
    });
    firstVisit.unmount();

    // A new page: the browser has opened nothing in it yet.
    opened = [];
    mediaDevices.getUserMedia.mockClear();
    mediaDevices.enumerateDevices.mockClear();
    await renderSettings();

    // Shown as saved, not as connected.
    for (const name of ["Microphone", "Audio device"]) {
      await waitFor(() =>
        expect(screen.getByRole("combobox", { name })).toHaveAccessibleDescription(
          /a saved choice shows the name it had when you chose it, whether or not it is connected now/,
        ),
      );
    }
    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveValue("headset-mic");
    expect(optionTexts("Microphone")).toEqual(["System default", "Headset Microphone"]);
    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveValue("cable-output");
    expect(optionTexts("Audio device")).toEqual(["None", "CABLE Output (VB-Audio Virtual Cable)"]);
    expect(mediaDevices.getUserMedia).not.toHaveBeenCalled();
  });

  it("names choices saved before names were kept once a listing names them", async () => {
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({ microphoneDeviceId: "headset-mic", loopbackDeviceId: "cable-output", version: 2 }),
    );
    await renderSettings();
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveAccessibleDescription(/Select Refresh devices/),
    );
    expect(optionTexts("Microphone")).toEqual(["System default", "Chosen microphone"]);
    expect(saved()).not.toHaveProperty("microphoneDeviceLabel");

    await refresh();

    await waitFor(() =>
      expect(saved()).toMatchObject({
        microphoneDeviceLabel: "Headset Microphone",
        loopbackDeviceLabel: "CABLE Output (VB-Audio Virtual Cable)",
      }),
    );
  });

  it("calls saved inputs missing from a named listing not connected, by their saved names", async () => {
    window.localStorage.setItem(
      "nojoin.capture.settings",
      JSON.stringify({
        microphoneDeviceId: "desk-mic",
        microphoneDeviceLabel: "Desk Microphone",
        loopbackDeviceId: "monitor-1",
        loopbackDeviceLabel: "Monitor of Desk Speakers",
        version: 2,
      }),
    );
    unnamed = () => NAMED;
    await renderSettings();

    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveValue("monitor-1");
    await waitFor(() => expect(optionTexts("Audio device")).toHaveLength(4));
    expect(optionTexts("Audio device")).toEqual([
      "None",
      "Monitor of Desk Speakers (not connected)",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
    expect(optionTexts("Microphone")).toEqual([
      "System default",
      "Desk Microphone (not connected)",
      "Headset Microphone",
      "CABLE Output (VB-Audio Virtual Cable)",
    ]);
    // Said beside each select too, which can clip the end of a long name.
    expect(screen.getByRole("combobox", { name: "Audio device" })).toHaveAccessibleDescription(
      /The chosen device is not connected\./,
    );
    expect(screen.getByRole("combobox", { name: "Microphone" })).toHaveAccessibleDescription(
      /The chosen microphone is not connected\./,
    );
    expect(screen.getByRole("combobox", { name: "Audio device" })).not.toHaveAccessibleDescription(
      /whether or not it is connected/,
    );
  });

  it("never saves a stand-in name for an input the browser has not named", async () => {
    unnamed = () => [input("headset-mic"), input("cable-output")];
    await renderSettings();
    await waitFor(() => expect(optionTexts("Audio device")).toEqual(["None", "Microphone 1", "Microphone 2"]));

    fireEvent.change(screen.getByRole("combobox", { name: "Audio device" }), {
      target: { value: "cable-output" },
    });

    expect(saved()).toMatchObject({ loopbackDeviceId: "cable-output", loopbackDeviceLabel: null });
  });
});

describe("microphone release setting", () => {
  it("starts off and keeps the choice for the next page load", async () => {
    window.localStorage.clear();
    controller = new CaptureController();
    const view = render(<CaptureSettings />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
    const toggle = screen.getByRole("switch", { name: "Release the microphone while paused" });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(/this browser.*shared audio/i);

    fireEvent.click(toggle);
    view.unmount();

    controller = new CaptureController();
    render(<CaptureSettings />);
    expect(screen.getByRole("switch", { name: "Release the microphone while paused" })).toBeChecked();
    await waitFor(() => expect(screen.getByRole("button", { name: "Refresh devices" })).toBeEnabled());
  });
});

describe("the microphone input test (issue #925)", () => {
  const audioNode = () => ({ connect: vi.fn(), disconnect: vi.fn() });

  /** The input test's audio context, which this browser starts or never does. */
  class PreviewAudioContext {
    static instances: PreviewAudioContext[] = [];

    static startsAudio = true;

    state: AudioContextState = "suspended";

    constructor() {
      PreviewAudioContext.instances.push(this);
    }

    // Headless Firefox with no sound server leaves resume() pending for ever.
    resume = vi.fn(() => {
      if (!PreviewAudioContext.startsAudio) return new Promise<void>(() => {});
      this.state = "running";
      return Promise.resolve();
    });

    close = vi.fn(async () => {
      this.state = "closed";
    });

    createMediaStreamSource = vi.fn(audioNode);

    createGain = vi.fn(() => ({ ...audioNode(), gain: { value: 1 } }));

    createAnalyser = vi.fn(() => ({
      ...audioNode(),
      fftSize: 2048,
      smoothingTimeConstant: 0,
      getByteTimeDomainData: (samples: Uint8Array) => samples.fill(128),
    }));
  }

  let microphone: MediaStreamTrack;

  beforeEach(() => {
    window.localStorage.clear();
    controller = new CaptureController();
    microphone = audioTrack();
    PreviewAudioContext.instances = [];
    PreviewAudioContext.startsAudio = false;
    vi.stubGlobal("navigator", {
      mediaDevices: {
        enumerateDevices: vi.fn().mockResolvedValue([]),
        getUserMedia: vi.fn(async () => mediaStream(microphone)),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      },
    });
    vi.stubGlobal("AudioContext", PreviewAudioContext);
    vi.stubGlobal("requestAnimationFrame", vi.fn(() => 1));
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
    vi.useFakeTimers();
  });

  /** Renders the settings and selects Start input test, leaving it waiting on the browser. */
  const startTheTest = async () => {
    const view = render(<CaptureSettings />);
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Start input test" }));
    await act(async () => {});
    expect(PreviewAudioContext.instances).toHaveLength(1);
    return { view, context: PreviewAudioContext.instances[0] };
  };

  const callout = () => screen.queryByText(/did not start audio/);

  it("gives up when the browser never starts audio, and releases the microphone", async () => {
    const { context } = await startTheTest();
    expect(screen.getByRole("button", { name: "Stop input test" })).toHaveAttribute("aria-busy", "true");

    await act(() => vi.advanceTimersByTimeAsync(AUDIO_START_TIMEOUT_MS - 1));
    expect(microphone.readyState).toBe("live");

    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(microphone.readyState).toBe("ended");
    expect(context.close).toHaveBeenCalled();
    expect(callout()).toHaveTextContent(
      "The browser did not start audio, so the input test stopped and released the microphone.",
    );
    expect(screen.getByRole("button", { name: "Start input test" })).not.toHaveAttribute("aria-busy");
  });

  it("releases the microphone when turned off while the browser starts audio", async () => {
    const { context } = await startTheTest();

    fireEvent.click(screen.getByRole("button", { name: "Stop input test" }));

    expect(microphone.readyState).toBe("ended");
    expect(context.close).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Start input test" })).not.toHaveAttribute("aria-busy");
    // The start it cancelled says nothing when its time runs out.
    await act(() => vi.advanceTimersByTimeAsync(AUDIO_START_TIMEOUT_MS));
    expect(callout()).not.toBeInTheDocument();
  });

  it("releases the microphone when the page is left while the browser starts audio", async () => {
    const { view, context } = await startTheTest();

    view.unmount();

    expect(microphone.readyState).toBe("ended");
    expect(context.close).toHaveBeenCalled();
  });

  it("runs as before in a browser that starts audio, until turned off", async () => {
    PreviewAudioContext.startsAudio = true;
    const { context } = await startTheTest();

    expect(context.state).toBe("running");
    expect(context.createMediaStreamSource).toHaveBeenCalledOnce();
    expect(microphone.readyState).toBe("live");
    const stop = screen.getByRole("button", { name: "Stop input test" });
    expect(stop).not.toHaveAttribute("aria-busy");

    fireEvent.click(stop);

    expect(microphone.readyState).toBe("ended");
    expect(context.close).toHaveBeenCalled();
  });
});
