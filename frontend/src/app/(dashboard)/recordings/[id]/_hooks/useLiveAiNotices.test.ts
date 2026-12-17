import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useNotificationStore } from "@/lib/notificationStore";
import { ClientStatus, RecordingStatus, type LiveAiNotice, type Recording } from "@/types";
import { liveAiNotification, useLiveAiNotices } from "./useLiveAiNotices";

const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => router }));

const retrying: LiveAiNotice = {
  id: "n-retry", purposes: ["meeting_edge"], provider: "Ollama", model: "fake-500",
  kind: "unavailable", action: "retrying", retry_at: "2026-11-13T10:00:30Z",
  fixable_by: "you", settings: null,
  message: "Meeting Edge: Ollama returned a server error for fake-500. Nojoin will try it again in 30 seconds.",
};
const stopped: LiveAiNotice = {
  id: "n-stop", purposes: ["meeting_edge"], provider: "Ollama", model: "fake-401",
  kind: "auth", action: "stopped", retry_at: null, fixable_by: "you", settings: "ai-providers",
  message: "Meeting Edge: Ollama refused the API key for fake-401. Nojoin has stopped using it until the AI settings change.",
};

const capture = (notices: LiveAiNotice[], overrides: Partial<Recording> = {}): Recording => ({
  id: "rec-1", created_at: "2026-11-13T10:00:00Z", updated_at: "2026-11-13T10:00:00Z",
  name: "Weekly sync", meeting_uid: "m-1", audio_path: "/a.wav", status: RecordingStatus.UPLOADING,
  client_status: ClientStatus.RECORDING, upload_progress: 0, processing_progress: 0,
  is_archived: false, is_deleted: false, live_ai_notices: notices, ...overrides,
});

const active = () => useNotificationStore.getState().activeNotifications;

describe("live AI notices", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    useNotificationStore.setState({ activeNotifications: [], history: [] });
    router.push.mockReset();
  });
  afterEach(cleanup);

  it("shows a retrying notice once, as a transient warning with no action", () => {
    const { rerender } = renderHook(({ recording }) => useLiveAiNotices(recording), {
      initialProps: { recording: capture([retrying]) },
    });
    rerender({ recording: capture([{ ...retrying, message: "Nojoin will try it again in 25 seconds." }]) });

    expect(active()).toHaveLength(1);
    expect(active()[0]).toMatchObject({
      id: "live-ai-n-retry", type: "warning", message: retrying.message, persistent: false,
    });
    expect(active()[0].actions).toBeUndefined();
  });

  it("keeps a stopped notice on screen and opens the Settings page that fixes it", () => {
    renderHook(() => useLiveAiNotices(capture([stopped])));

    const [toast] = active();
    expect(toast).toMatchObject({ type: "error", persistent: true, message: stopped.message });
    expect(toast.actions?.map((action) => action.label)).toEqual(["Open Settings"]);
    act(() => toast.actions?.[0].onClick());
    expect(router.push).toHaveBeenCalledWith("/settings/ai-providers");
  });

  it("opens the Transcription settings for a live captions notice", () => {
    const captions: LiveAiNotice = {
      id: "n-captions", purposes: ["live_captions"], provider: "OVHcloud AI Endpoints",
      model: "whisper-large-v3-turbo", kind: "auth", action: "stopped", retry_at: null,
      fixable_by: "you", settings: "transcription",
      message: "Live captions: OVHcloud AI Endpoints refused the key, so this server's engine writes them instead.",
    };

    renderHook(() => useLiveAiNotices(capture([captions])));

    const [toast] = active();
    expect(toast).toMatchObject({ type: "error", persistent: true, message: captions.message });
    act(() => toast.actions?.[0].onClick());
    expect(router.push).toHaveBeenCalledWith("/settings/transcription");
  });

  it.each(["admin", "owner"] as const)("offers no Settings page when %s must fix it", (fixableBy) => {
    const notification = liveAiNotification(
      { ...stopped, fixable_by: fixableBy, settings: null }, router.push,
    );

    expect(notification.actions).toBeUndefined();
    expect(notification.persistent).toBe(true);
  });

  it("tells someone who can edit the meeting, and never someone who can only view it", () => {
    const { rerender } = renderHook(({ recording }) => useLiveAiNotices(recording), {
      initialProps: { recording: capture([stopped], { access: "view" }) },
    });
    expect(active()).toHaveLength(0);

    rerender({ recording: capture([stopped], { access: "edit" }) });
    expect(active().map((toast) => toast.message)).toEqual([stopped.message]);

    // Their share cut to view mid-capture takes the notice away with it.
    rerender({ recording: capture([stopped], { access: "view" }) });
    expect(active()).toHaveLength(0);
  });

  it("takes a notice's toast away once its provider answers, and does not bring it back", () => {
    const { rerender } = renderHook(({ recording }) => useLiveAiNotices(recording), {
      initialProps: { recording: capture([stopped]) },
    });
    expect(active()).toHaveLength(1);

    rerender({ recording: capture([]) });
    expect(active()).toHaveLength(0);

    rerender({ recording: capture([stopped]) });
    expect(active()).toHaveLength(0);
  });

  it("does not repeat a notice after the page reloads", () => {
    renderHook(() => useLiveAiNotices(capture([retrying])));
    cleanup();
    useNotificationStore.setState({ activeNotifications: [] });

    renderHook(() => useLiveAiNotices(capture([retrying])));

    expect(active()).toHaveLength(0);
  });

  it("closes its toasts once the capture ends, and is quiet after that", () => {
    const { rerender } = renderHook(({ recording }) => useLiveAiNotices(recording), {
      initialProps: { recording: capture([stopped]) },
    });
    expect(active()).toHaveLength(1);

    const ended = capture([], { status: RecordingStatus.PROCESSING, client_status: ClientStatus.IDLE });
    rerender({ recording: { ...ended, live_ai_notices: undefined } });
    expect(active()).toHaveLength(0);
    expect(useNotificationStore.getState().history.map((n) => n.message)).toContain(stopped.message);

    const listener = vi.fn();
    const unsubscribe = useNotificationStore.subscribe(listener);
    rerender({ recording: { ...ended, live_ai_notices: undefined, name: "Weekly sync, renamed" } });
    unsubscribe();
    expect(listener).not.toHaveBeenCalled();
  });

  it("leaves another recording's toast alone when it closes its own", () => {
    const ended = { status: RecordingStatus.PROCESSING, client_status: ClientStatus.IDLE };
    // An earlier capture's notice, closed when that capture ended.
    const earlier = renderHook(({ recording }) => useLiveAiNotices(recording), {
      initialProps: { recording: capture([{ ...stopped, id: "n-stop-earlier" }], { id: "rec-0" }) },
    });
    earlier.rerender({ recording: capture([], { id: "rec-0", ...ended }) });
    earlier.unmount();

    // The same failure in this capture: the server gives it an id of its own (#994).
    renderHook(() => useLiveAiNotices(capture([stopped])));
    expect(active().map((notification) => notification.id)).toEqual(["live-ai-n-stop"]);

    // Opening the earlier recording in the same tab closes only its own notices.
    renderHook(() => useLiveAiNotices(capture([], { id: "rec-0", ...ended })));
    expect(active().map((notification) => notification.id)).toEqual(["live-ai-n-stop"]);
  });

  it("shows nothing for a recording that is no longer being captured", () => {
    renderHook(() => useLiveAiNotices(capture([retrying], {
      status: RecordingStatus.PROCESSING, client_status: ClientStatus.IDLE,
    })));

    expect(active()).toHaveLength(0);
  });
});
