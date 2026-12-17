import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ComponentPropsWithoutRef } from "react";

import { LEAVE_WITH_UNSAVED_PERSON, PersonModal } from "./PersonModal";
import { pressWhileComposing } from "@/test/composition";
import { httpError } from "@/test/httpErrors";
import type { GlobalSpeaker, PeopleTag } from "@/types";
import {
  getGlobalSpeakers,
  getPeopleTags,
  getPersonMeetings,
  mergeSpeakers,
} from "@/lib/api";

const addNotification = vi.fn();
const updateGlobalSpeaker = vi.fn();
const deleteGlobalSpeakerEmbedding = vi.fn();
const createPeopleTag = vi.fn();

vi.mock("@/lib/notificationStore", () => ({
  useNotificationStore: Object.assign(() => ({ addNotification }), {
    getState: () => ({ addNotification }),
  }),
}));

vi.mock("@/lib/useUserTimeZone", () => ({ useUserTimeZone: () => "UTC" }));

// Next's Link runs the link's onClick first, leaves a modified click to the
// browser, and otherwise routes only when onClick left the default alone. Here
// routing records where it would have gone, and jsdom navigates nowhere.
const routedTo = vi.hoisted(() => vi.fn());
vi.mock("next/link", () => ({
  default: ({ children, onClick, ...props }: ComponentPropsWithoutRef<"a">) => (
    <a {...props} onClick={(event) => {
      onClick?.(event);
      const modified = event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
      if (event.defaultPrevented) return;
      event.preventDefault();
      if (!modified) routedTo(props.href);
    }}>{children}</a>
  ),
}));

vi.mock("@/lib/api", () => ({
  getPeopleTags: vi.fn().mockResolvedValue([]),
  createPeopleTag: (...a: unknown[]) => createPeopleTag(...a),
  getGlobalSpeakers: vi.fn().mockResolvedValue([]),
  getPersonMeetings: vi.fn().mockResolvedValue({
    meetings: [], meeting_count: 0, total_talk_time_seconds: 0,
    first_seen: null, last_seen: null, talk_time_by_month: [],
  }),
  mergeSpeakers: vi.fn(),
  deleteGlobalSpeakerEmbedding: (...a: unknown[]) =>
    deleteGlobalSpeakerEmbedding(...a),
  updateGlobalSpeaker: (...a: unknown[]) => updateGlobalSpeaker(...a),
}));

// "Link to different speaker" is what Create Voiceprint calls a force link.
const LOCKED_LINE =
  "Locked: only Link to different speaker, recalibrating or splitting changes it.";

const person = (
  id: number,
  name: string,
  voiceprint: boolean,
  locked: boolean,
): GlobalSpeaker =>
  ({
    id,
    name,
    has_voiceprint: voiceprint,
    is_voiceprint_locked: locked,
  }) as GlobalSpeaker;

const dana = (voiceprint: boolean, locked: boolean) =>
  person(7, "Dana", voiceprint, locked);

const modal = (
  shown: GlobalSpeaker,
  { onSave = vi.fn(), onVoiceprintLockChanged = vi.fn() } = {},
) => (
  <PersonModal
    person={shown}
    isOpen
    onClose={vi.fn()}
    onSave={onSave}
    onVoiceprintLockChanged={onVoiceprintLockChanged}
  />
);

/** The next lock request waits until the test answers it. */
const answerLater = () => {
  let answer: (value: GlobalSpeaker) => void = () => undefined;
  updateGlobalSpeaker.mockImplementationOnce(
    () =>
      new Promise<GlobalSpeaker>((resolve) => {
        answer = resolve;
      }),
  );
  return (value: GlobalSpeaker) => act(async () => answer(value));
};

describe("PersonModal meeting history lifecycle", () => {
  beforeEach(() => { vi.mocked(getPersonMeetings).mockClear(); });

  it("requests an existing person's history only when opened and refreshes after reopening", async () => {
    const props = { person: dana(true, false), onClose: vi.fn(), onSave: vi.fn() };
    const view = render(<PersonModal {...props} isOpen={false} />);
    expect(getPersonMeetings).not.toHaveBeenCalled();
    view.rerender(<PersonModal {...props} isOpen />);
    await screen.findByText(/No linked meetings yet/);
    expect(getPersonMeetings).toHaveBeenCalledExactlyOnceWith(7);
    view.rerender(<PersonModal {...props} isOpen={false} />);
    view.rerender(<PersonModal {...props} isOpen />);
    await waitFor(() => expect(getPersonMeetings).toHaveBeenCalledTimes(2));
  });
});

describe("PersonModal voiceprint lock", () => {
  beforeEach(() => {
    addNotification.mockReset();
    deleteGlobalSpeakerEmbedding.mockReset();
    updateGlobalSpeaker
      .mockReset()
      .mockImplementation(async (id: number, data: Partial<GlobalSpeaker>) => ({
        ...dana(true, false),
        id,
        ...data,
      }));
  });

  it.each([
    { locked: false, button: "Lock voiceprint", after: "Unlock voiceprint" },
    { locked: true, button: "Unlock voiceprint", after: "Lock voiceprint" },
  ])(
    "$button saves only the lock and keeps the voiceprint",
    async ({ locked, button, after }) => {
      const onVoiceprintLockChanged = vi.fn();
      render(modal(dana(true, locked), { onVoiceprintLockChanged }));

      fireEvent.click(screen.getByRole("button", { name: button }));

      expect(await screen.findByRole("button", { name: after })).toBeTruthy();
      expect(updateGlobalSpeaker).toHaveBeenCalledWith(7, {
        is_voiceprint_locked: !locked,
      });
      expect(deleteGlobalSpeakerEmbedding).not.toHaveBeenCalled();
      expect(onVoiceprintLockChanged).toHaveBeenCalledWith(7, !locked);
      expect(addNotification).toHaveBeenCalledWith({
        type: "success",
        message: `Dana's voiceprint is ${locked ? "unlocked" : "locked"}.`,
      });
      expect(screen.getByText("Voiceprint Active")).toBeTruthy();
      // The line saying what still changes it shows exactly while locked.
      expect(Boolean(screen.queryByText(LOCKED_LINE))).toBe(!locked);
    },
  );

  it("says what still changes a locked voiceprint", () => {
    render(modal(dana(true, true)));

    expect(screen.getByText(LOCKED_LINE)).toBeTruthy();
  });

  it("offers no lock for a person without a voiceprint", () => {
    render(modal(dana(false, false)));

    expect(screen.getByText("No Voiceprint")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Lock voiceprint" })).toBeNull();
  });

  it("still offers Unlock for a locked person whose voiceprint was cleared", () => {
    render(modal(dana(false, true)));

    expect(screen.getByRole("button", { name: "Unlock voiceprint" })).toBeTruthy();
  });

  it.each([
    { locked: false, button: "Lock voiceprint" },
    { locked: true, button: "Unlock voiceprint" },
  ])("$button carries the design system's focus ring", ({ locked, button }) => {
    render(modal(dana(true, locked)));

    // The ring the Button primitive draws (docs/DESIGN.md, "The flat canon").
    expect(screen.getByRole("button", { name: button }).className).toContain(
      "focus-visible:outline-focus-ring",
    );
  });

  it("lets the voiceprint row wrap, so Delete stays in a phone-width dialog", () => {
    render(modal(dana(true, true)));

    // jsdom has no layout. In a 375px viewport the unwrapped row put Delete
    // past the dialog's edge once the lock sat beside it.
    const row = screen.getByText("Voiceprint Active").closest(".justify-between");
    expect(row?.className).toContain("flex-wrap");
    expect(row?.contains(screen.getByRole("button", { name: "Delete" }))).toBe(true);
  });

  it("says it is saving and ignores another click meanwhile", async () => {
    const answer = answerLater();
    render(modal(dana(true, false)));

    fireEvent.click(screen.getByRole("button", { name: "Lock voiceprint" }));

    const saving = screen.getByRole("button", { name: "Saving..." });
    expect(saving.getAttribute("aria-disabled")).toBe("true");
    expect(saving.getAttribute("aria-busy")).toBe("true");
    fireEvent.click(saving);
    expect(updateGlobalSpeaker).toHaveBeenCalledTimes(1);
    await answer(dana(true, true));
    expect(screen.getByRole("button", { name: "Unlock voiceprint" })).toBeTruthy();
  });

  // In Chrome a disabled toggle lost its focus to the page body, outside the
  // dialog's focus trap (#539). jsdom keeps focus on a disabled button, so
  // this checks the toggle is never disabled.
  it("keeps the toggle focused while the lock saves", async () => {
    const answer = answerLater();
    render(modal(dana(true, false)));
    const toggle = screen.getByRole("button", { name: "Lock voiceprint" });
    toggle.focus();

    fireEvent.click(toggle);

    expect(screen.getByRole("button", { name: "Saving..." })).toBe(toggle);
    expect((toggle as HTMLButtonElement).disabled).toBe(false);
    expect(document.activeElement).toBe(toggle);
    await answer(dana(true, true));
    expect(screen.getByRole("button", { name: "Unlock voiceprint" })).toBe(toggle);
    expect(document.activeElement).toBe(toggle);
  });

  it("leaves focus where it was when the toggle did not have it", async () => {
    const answer = answerLater();
    render(modal(dana(true, false)));
    const name = screen.getByDisplayValue("Dana");
    name.focus();

    fireEvent.click(screen.getByRole("button", { name: "Lock voiceprint" }));
    await answer(dana(true, true));

    expect(document.activeElement).toBe(name);
  });

  it("keeps a late answer for Dana off Eli's dialog", async () => {
    const answer = answerLater();
    const onVoiceprintLockChanged = vi.fn();
    const view = render(modal(dana(true, false), { onVoiceprintLockChanged }));
    fireEvent.click(screen.getByRole("button", { name: "Lock voiceprint" }));

    // The dialog moves on to Eli, who is unlocked, before Dana's answer lands.
    view.rerender(
      modal(person(8, "Eli", true, false), { onVoiceprintLockChanged }),
    );
    await answer(dana(true, true));

    expect(screen.getByRole("button", { name: "Lock voiceprint" })).toBeTruthy();
    expect(screen.queryByText(LOCKED_LINE)).toBeNull();
    // The list still learns that Dana is locked.
    expect(onVoiceprintLockChanged).toHaveBeenCalledWith(7, true);
  });

  it("keeps unsaved edits and never submits the person form", async () => {
    const answer = answerLater();
    const onSave = vi.fn();
    render(modal(dana(true, false), { onSave }));
    fireEvent.change(screen.getByDisplayValue("Dana"), {
      target: { value: "Dana Q" },
    });
    fireEvent.change(
      screen.getByPlaceholderText("Additional notes about this person..."),
      { target: { value: "Chairs the meeting." } },
    );

    fireEvent.click(screen.getByRole("button", { name: "Lock voiceprint" }));
    await answer(dana(true, true));

    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByDisplayValue("Dana Q")).toBeTruthy();
    expect(screen.getByDisplayValue("Chairs the meeting.")).toBeTruthy();
  });

  it("keeps the lock as it was when saving it fails", async () => {
    updateGlobalSpeaker.mockReset().mockRejectedValue(new Error("offline"));
    const onVoiceprintLockChanged = vi.fn();
    render(modal(dana(true, true), { onVoiceprintLockChanged }));

    fireEvent.click(screen.getByRole("button", { name: "Unlock voiceprint" }));

    await waitFor(() =>
      expect(addNotification).toHaveBeenCalledWith({
        type: "error",
        message: "Failed to unlock Dana's voiceprint.",
      }),
    );
    expect(screen.getByRole("button", { name: "Unlock voiceprint" })).toBeTruthy();
    expect(onVoiceprintLockChanged).not.toHaveBeenCalled();
  });
});

describe("PersonModal refused changes", () => {
  const onClose = vi.fn();

  beforeEach(() => {
    addNotification.mockReset();
    onClose.mockReset();
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const taken = "A person with the name 'Alice Example' already exists in your library.";

  it.each([
    { action: "adding", shown: null, error: httpError(400, taken), message: taken },
    { action: "adding", shown: null, error: httpError(500), message: "Failed to add person." },
    { action: "renaming", shown: dana(false, false), error: httpError(400, taken), message: taken },
    { action: "renaming", shown: dana(false, false), error: httpError(500), message: "Failed to save person." },
  ])("keeps the dialog and its text when $action fails, and says: $message", async ({ shown, error, message }) => {
    const onSave = vi.fn().mockRejectedValue(error);
    render(<PersonModal person={shown} isOpen onClose={onClose} onSave={onSave} />);
    fireEvent.change(screen.getByLabelText(/Full Name/), {
      target: { value: "Alice Example" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Save Person" }));

    await waitFor(() =>
      expect(addNotification).toHaveBeenCalledExactlyOnceWith({ type: "error", message }),
    );
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/Full Name/)).toHaveValue("Alice Example");
    // It can be tried again at once.
    expect(await screen.findByRole("button", { name: "Save Person" })).toBeEnabled();
  });

  it("says why a merge was refused and keeps the person to merge into", async () => {
    vi.mocked(getGlobalSpeakers).mockResolvedValueOnce([person(8, "Eli", false, false)]);
    vi.mocked(mergeSpeakers).mockRejectedValueOnce(httpError(404, "Speaker not found"));
    const onDelete = vi.fn();
    render(
      <PersonModal person={dana(false, false)} isOpen onClose={onClose} onSave={vi.fn()} onDelete={onDelete} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Merge into another person..." }));
    fireEvent.change(screen.getByPlaceholderText("Search person..."), { target: { value: "Eli" } });
    fireEvent.click(await screen.findByRole("button", { name: "Eli" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm Merge" }));
    const confirm = await screen.findByRole("dialog", { name: "Merge Speakers" });

    fireEvent.click(within(confirm).getByRole("button", { name: "Confirm Merge" }));

    await waitFor(() =>
      expect(addNotification).toHaveBeenCalledExactlyOnceWith({
        type: "error",
        message: "Speaker not found",
      }),
    );
    expect(mergeSpeakers).toHaveBeenCalledExactlyOnceWith(7, 8);
    expect(onClose).not.toHaveBeenCalled();
    expect(onDelete).not.toHaveBeenCalled();
    expect(screen.getByText("Eli")).toBeInTheDocument();
  });
});

describe("PersonModal new tag", () => {
  beforeEach(() => {
    addNotification.mockReset();
    createPeopleTag.mockReset();
    vi.spyOn(console, "error").mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("says why a new tag was refused and keeps its name", async () => {
    createPeopleTag.mockRejectedValue(httpError(400, "Tag already exists"));
    render(modal(dana(false, false)));

    fireEvent.click(screen.getByRole("button", { name: "New Tag" }));
    const field = screen.getByPlaceholderText("New tag name...");
    fireEvent.change(field, { target: { value: "Clients" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() =>
      expect(addNotification).toHaveBeenCalledWith({
        type: "error",
        message: "Tag already exists",
      }),
    );
    expect(createPeopleTag).toHaveBeenCalledWith("Clients");
    expect(screen.getByPlaceholderText("New tag name...")).toHaveValue(
      "Clients",
    );
  });

  it("adds a tag on Enter, but not on the Enter of an input method's composition", async () => {
    createPeopleTag.mockResolvedValue({ id: 9, name: "きゃく", color: "orange" });
    render(modal(dana(false, false)));

    fireEvent.click(screen.getByRole("button", { name: "New Tag" }));
    const field = screen.getByPlaceholderText("New tag name...");
    fireEvent.change(field, { target: { value: "きゃく" } });
    pressWhileComposing(field, "Enter");
    await act(async () => {});
    expect(createPeopleTag).not.toHaveBeenCalled();

    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(createPeopleTag).toHaveBeenCalledWith("きゃく"));
  });

  it("tells the page about a tag it made, before the person is saved", async () => {
    const made = { id: 9, name: "Clients", color: "orange" };
    createPeopleTag.mockResolvedValue(made);
    const onTagCreated = vi.fn();
    const onSave = vi.fn();
    render(
      <PersonModal person={null} isOpen onClose={vi.fn()} onSave={onSave} onTagCreated={onTagCreated} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "New Tag" }));
    fireEvent.change(screen.getByPlaceholderText("New tag name..."), {
      target: { value: "Clients" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(onTagCreated).toHaveBeenCalledWith(made));
    expect(onSave).not.toHaveBeenCalled();
  });
});

describe("PersonModal unsaved edits and meeting links", () => {
  const tag = (id: number, name: string): PeopleTag =>
    ({ id, name, created_at: "", updated_at: "" }) as PeopleTag;
  const tagged = { ...dana(false, false), tags: [tag(1, "Clients"), tag(2, "Board")] };

  beforeEach(() => {
    vi.mocked(getPersonMeetings).mockResolvedValueOnce({
      meetings: [{
        recording_id: "rec-1", title: "Planning sync", date: "2026-10-01T10:00:00",
        duration_seconds: 600, talk_time_seconds: 120,
      }],
      meeting_count: 1, total_talk_time_seconds: 120,
      first_seen: "2026-10-01T10:00:00", last_seen: "2026-10-01T10:00:00",
      talk_time_by_month: [{ month: "2026-10", talk_time_seconds: 120 }],
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    routedTo.mockReset();
  });

  it("follows a meeting link at once when nothing was changed", async () => {
    const confirm = vi.spyOn(window, "confirm");
    render(modal(dana(false, false)));

    fireEvent.click(await screen.findByRole("link", { name: /Planning sync/ }));

    expect(routedTo).toHaveBeenCalledExactlyOnceWith("/recordings/rec-1");
    expect(confirm).not.toHaveBeenCalled();
  });

  it("asks before a meeting link drops unsaved edits, and staying keeps them", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(modal(dana(false, false)));
    const link = await screen.findByRole("link", { name: /Planning sync/ });
    fireEvent.change(screen.getByDisplayValue("Dana"), { target: { value: "Dana Q" } });

    fireEvent.click(link);
    expect(confirm).toHaveBeenCalledExactlyOnceWith(LEAVE_WITH_UNSAVED_PERSON);
    expect(routedTo).not.toHaveBeenCalled();
    expect(screen.getByDisplayValue("Dana Q")).toBeTruthy();

    // A modified click opens the meeting in another tab and leaves the dialog as it is.
    fireEvent.click(link, { ctrlKey: true });
    expect(confirm).toHaveBeenCalledTimes(1);

    confirm.mockReturnValue(true);
    fireEvent.click(link);
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(routedTo).toHaveBeenCalledExactlyOnceWith("/recordings/rec-1");
  });

  it("counts an edit put back, or the same tags in another order, as no change", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    vi.mocked(getPeopleTags).mockResolvedValueOnce([tag(1, "Clients"), tag(2, "Board")]);
    render(modal(tagged));
    const link = await screen.findByRole("link", { name: /Planning sync/ });
    const clients = await screen.findByRole("button", { name: "Clients" });

    fireEvent.click(clients);
    fireEvent.click(link);
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(routedTo).not.toHaveBeenCalled();
    fireEvent.click(clients);
    fireEvent.change(screen.getByDisplayValue("Dana"), { target: { value: "Dana Q" } });
    fireEvent.change(screen.getByDisplayValue("Dana Q"), { target: { value: "Dana" } });

    fireEvent.click(link);
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(routedTo).toHaveBeenCalledOnce();
  });
});

describe("PersonModal skip link", () => {
  const TABBABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  /** Moves focus where Tab would: the next tabbable element in document order. */
  const pressTab = () => {
    const from = document.activeElement ?? document.body;
    const next = [...document.querySelectorAll<HTMLElement>(TABBABLE)].find((element) =>
      !element.hasAttribute("data-headlessui-focus-guard")
      && Boolean(from.compareDocumentPosition(element) & Node.DOCUMENT_POSITION_FOLLOWING));
    next?.focus();
    return next;
  };

  it("is the first Tab stop, and takes focus past every meeting to Full Name", async () => {
    vi.mocked(getPersonMeetings).mockResolvedValueOnce({
      meetings: Array.from({ length: 50 }, (_, index) => ({
        recording_id: `rec-${index}`, title: `Weekly sync ${index}`, date: "2026-10-01T10:00:00",
        duration_seconds: 600, talk_time_seconds: 120,
      })),
      meeting_count: 50, total_talk_time_seconds: 6000,
      first_seen: "2026-10-01T10:00:00", last_seen: "2026-10-01T10:00:00",
      talk_time_by_month: [{ month: "2026-10", talk_time_seconds: 6000 }],
    });
    render(modal(dana(false, false)));
    expect(await screen.findAllByRole("link", { name: /Weekly sync/ })).toHaveLength(50);
    await waitFor(() => expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true));

    const skip = pressTab();

    expect(skip).toBe(screen.getByRole("link", { name: "Skip to contact details" }));
    fireEvent.click(skip!);
    expect(document.activeElement).toBe(screen.getByLabelText(/Full Name/));
  });

  it("is left out of Add Person, which has no meetings to pass", () => {
    render(<PersonModal person={null} isOpen onClose={vi.fn()} onSave={vi.fn()} />);

    expect(screen.queryByRole("link", { name: "Skip to contact details" })).toBeNull();
  });
});
