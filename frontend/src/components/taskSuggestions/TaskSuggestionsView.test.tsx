import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  act,
  fireEvent,
  renderWithProviders,
  screen,
  waitFor,
  within,
} from "@/test/renderWithProviders";
import type { TaskSuggestion, TaskSuggestions } from "@/types";

const getTaskSuggestions = vi.fn();
const generateTaskSuggestions = vi.fn();
const dismissTaskSuggestion = vi.fn();
const addTaskSuggestions = vi.fn();

vi.mock("@/lib/api", () => ({
  getTaskSuggestions: (...args: unknown[]) => getTaskSuggestions(...args),
  generateTaskSuggestions: (...args: unknown[]) => generateTaskSuggestions(...args),
  dismissTaskSuggestion: (...args: unknown[]) => dismissTaskSuggestion(...args),
  addTaskSuggestions: (...args: unknown[]) => addTaskSuggestions(...args),
}));

import { useSuggestionDrafts } from "@/components/suggestions/useSuggestionDrafts";
import {
  LIST_CHANGED,
  LIST_CHANGED_NOT_LOADED,
} from "@/components/suggestions/useSuggestionList";
import TaskSuggestionsView, { formatDeadline, type TaskDraft } from "./TaskSuggestionsView";

const BUDGET: TaskSuggestion = {
  key: "send the revised budget",
  title: "Send the revised budget",
  detail: "Include the hiring figures.",
  assignee: "Alice Example",
  due: "2026-12-25",
  due_text: "by Friday",
  body: "Include the hiring figures.\n\nAssigned to Alice Example in the meeting.",
};
const ROOM: TaskSuggestion = {
  key: "book a room",
  title: "Book a room",
  detail: null,
  assignee: null,
  due: null,
  due_text: null,
  body: "Not assigned to anyone in the meeting.",
};

const state = (overrides: Partial<TaskSuggestions> = {}): TaskSuggestions => ({
  recording_id: "rec-1",
  available: true,
  status: "completed",
  error_message: null,
  suggestions: [BUDGET, ROOM],
  total: 2,
  limit: 40,
  ...overrides,
});

const refusal = (status: number, detail: string) =>
  Object.assign(new Error(detail), { response: { status, data: { detail } } });

const onAdded = vi.fn();
function Tab({ processed }: { processed: boolean }) {
  const drafts = useSuggestionDrafts<TaskDraft>();
  return (
    <TaskSuggestionsView
      recordingId="rec-1"
      processed={processed}
      drafts={drafts}
      onAdded={onAdded}
    />
  );
}
const render = (processed = true) => renderWithProviders(<Tab processed={processed} />);
const row = (title: string) => screen.getByText(title).closest("li")!;

describe("TaskSuggestionsView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("says suggestions wait for processing and asks the server nothing", () => {
    render(false);

    expect(
      screen.getByText("Task suggestions are available once processing finishes."),
    ).toBeInTheDocument();
    expect(getTaskSuggestions).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /Suggest tasks/ })).toBeNull();
  });

  it("runs only when asked, then lists each task with whom it is for and its deadline", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    getTaskSuggestions.mockResolvedValueOnce(
      state({ status: "pending", suggestions: [], total: 0 }),
    );
    generateTaskSuggestions.mockResolvedValue(
      state({ status: "generating", suggestions: [], total: 0 }),
    );
    getTaskSuggestions.mockResolvedValue(state());
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Suggest tasks" }));

    expect(await screen.findByText(/A long meeting on a local model/)).toBeInTheDocument();
    expect(generateTaskSuggestions).toHaveBeenCalledWith("rec-1");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(await screen.findByText("Send the revised budget")).toBeInTheDocument();
    expect(within(row("Send the revised budget")).getByText("For Alice Example")).toBeInTheDocument();
    expect(
      within(row("Send the revised budget")).getByText(
        `Due ${formatDeadline("2026-12-25")} (by Friday)`,
      ),
    ).toBeInTheDocument();
    expect(within(row("Send the revised budget")).getByText("Include the hiring figures.")).toBeInTheDocument();
    expect(within(row("Book a room")).getByText("Unassigned")).toBeInTheDocument();
    expect(within(row("Book a room")).queryByText(/^Due /)).toBeNull();
    expect(screen.getByText("2 suggestions ready.")).toBeInTheDocument();
  });

  it("shows a deadline on the day the meeting set, whatever the reader's time zone", () => {
    expect(formatDeadline("2026-12-25")).toBe(
      new Date(2026, 11, 25).toLocaleDateString(undefined, {
        weekday: "short",
        day: "numeric",
        month: "short",
        year: "numeric",
      }),
    );
  });

  it("adds a suggestion to the caller's tasks, tells the tab, and moves focus to the next", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    addTaskSuggestions.mockResolvedValue({
      added: [{ key: BUDGET.key, task_id: 9, title: BUDGET.title }],
      already: [],
      state: state({ suggestions: [ROOM] }),
    });
    render();

    fireEvent.click(
      await screen.findByRole("button", { name: "Add Send the revised budget to your tasks" }),
    );

    await waitFor(() => expect(screen.queryByText("Send the revised budget")).toBeNull());
    expect(addTaskSuggestions).toHaveBeenCalledWith("rec-1", [{ key: BUDGET.key }]);
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Added Send the revised budget to your tasks.")).toBeInTheDocument();
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "Add Book a room to your tasks" }),
    );
  });

  it("edits the title, details and deadline in place, then adds them, and shows a refusal", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    addTaskSuggestions.mockRejectedValueOnce(refusal(422, "Keep the task's title on one line."));
    render();

    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Send the revised budget before adding it" }),
    );
    const title = screen.getByLabelText("Title");
    expect(title).toHaveValue("Send the revised budget");
    expect(title).toHaveFocus();
    expect(screen.getByLabelText("Details")).toHaveValue(BUDGET.body);
    expect(screen.getByLabelText("Deadline")).toHaveValue("2026-12-25");
    fireEvent.change(title, { target: { value: "Send the budget" } });
    fireEvent.change(screen.getByLabelText("Details"), { target: { value: "For finance." } });
    fireEvent.change(screen.getByLabelText("Deadline"), { target: { value: "" } });
    fireEvent.keyDown(title, { key: "Enter" });

    expect(addTaskSuggestions).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("Title")).toBeNull();
    expect(row("Send the budget")).toHaveTextContent("Edited");
    expect(row("Send the budget")).toHaveTextContent("For finance.");
    expect(within(row("Send the budget")).queryByText(/^Due /)).toBeNull();
    const add = screen.getByRole("button", { name: "Add Send the revised budget to your tasks" });
    expect(add).toHaveFocus();
    fireEvent.click(add);

    expect(await screen.findByText("Keep the task's title on one line.")).toBeInTheDocument();
    expect(addTaskSuggestions).toHaveBeenLastCalledWith("rec-1", [
      { key: BUDGET.key, title: "Send the budget", body: "For finance.", due: null },
    ]);
    expect(onAdded).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Edit Send the revised budget before adding it" }));
    expect(screen.getByLabelText("Title")).toHaveValue("Send the budget");
    fireEvent.keyDown(screen.getByLabelText("Title"), { key: "Escape" });
    expect(screen.queryByLabelText("Title")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Edit Send the revised budget before adding it" }),
    ).toHaveFocus();
  });

  it("dismisses a suggestion for the caller alone", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    dismissTaskSuggestion.mockResolvedValue(state({ suggestions: [BUDGET] }));
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Dismiss Book a room" }));

    await waitFor(() => expect(screen.queryByText("Book a room")).toBeNull());
    expect(dismissTaskSuggestion).toHaveBeenCalledWith("rec-1", ROOM.key);
    expect(screen.getByText("Dismissed Book a room.")).toBeInTheDocument();
    expect(onAdded).not.toHaveBeenCalled();
  });

  it("adds every remaining suggestion at once, edits included", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    addTaskSuggestions.mockResolvedValue({
      added: [{ key: ROOM.key, task_id: 10, title: ROOM.title }],
      already: [BUDGET.key],
      state: state({ suggestions: [] }),
    });
    render();

    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Book a room before adding it" }),
    );
    fireEvent.change(screen.getByLabelText("Deadline"), { target: { value: "2027-01-08" } });
    fireEvent.click(screen.getByRole("button", { name: "Save the edit of Book a room" }));
    expect(row("Book a room")).toHaveTextContent(`Due ${formatDeadline("2027-01-08")}`);
    fireEvent.click(screen.getByRole("button", { name: "Add all" }));

    expect(
      await screen.findByText("You have added or dismissed every suggestion."),
    ).toBeInTheDocument();
    expect(addTaskSuggestions).toHaveBeenCalledWith("rec-1", [
      { key: BUDGET.key },
      // Only the field the edit changed.
      { key: ROOM.key, due: "2027-01-08" },
    ]);
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Added 1 task to your tasks. 1 was already handled.")).toBeInTheDocument();
  });

  it("names whom a task is for in its controls when another has its title", async () => {
    const shared = { ...BUDGET, key: "for-bob", assignee: "Bob Example" };
    getTaskSuggestions.mockResolvedValue(state({ suggestions: [BUDGET, shared, ROOM], total: 3 }));
    dismissTaskSuggestion.mockResolvedValue(state({ suggestions: [shared, ROOM], total: 3 }));
    render();

    fireEvent.click(
      await screen.findByRole("button", {
        name: "Dismiss Send the revised budget for Alice Example",
      }),
    );

    expect(
      await screen.findByText("Dismissed Send the revised budget for Alice Example."),
    ).toBeInTheDocument();
    expect(dismissTaskSuggestion).toHaveBeenCalledWith("rec-1", BUDGET.key);
    // The one left needs no telling apart.
    expect(
      screen.getByRole("button", { name: "Dismiss Send the revised budget" }),
    ).toBeInTheDocument();
    expect(screen.getByText("For Bob Example")).toBeInTheDocument();
  });

  it("keeps an edit to its own field, so a Refresh still corrects the others", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    getTaskSuggestions.mockResolvedValueOnce(state());
    generateTaskSuggestions.mockResolvedValue(state({ status: "generating" }));
    getTaskSuggestions.mockResolvedValue(
      state({
        suggestions: [
          { ...BUDGET, due: "2027-01-04", due_text: "on Monday week", body: "Corrected." },
          { ...ROOM, title: "Book a room." },
        ],
      }),
    );
    addTaskSuggestions.mockResolvedValue({
      added: [],
      already: [BUDGET.key],
      state: state({ suggestions: [ROOM] }),
    });
    render();

    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Send the revised budget before adding it" }),
    );
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Send the budget" } });
    fireEvent.click(screen.getByRole("button", { name: "Save the edit of Send the revised budget" }));
    // One left open keeps to what was typed too.
    fireEvent.click(screen.getByRole("button", { name: "Edit Book a room before adding it" }));
    fireEvent.change(screen.getByLabelText("Details"), { target: { value: "For ten people." } });
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await screen.findByText(/A long meeting on a local model/);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });

    const budget = row("Send the budget");
    expect(
      within(budget).getByText(`Due ${formatDeadline("2027-01-04")} (on Monday week)`),
    ).toBeInTheDocument();
    expect(budget).toHaveTextContent("Edited");
    expect(screen.getByLabelText("Title")).toHaveValue("Book a room.");
    expect(screen.getByLabelText("Details")).toHaveValue("For ten people.");

    fireEvent.click(
      screen.getByRole("button", { name: "Add Send the revised budget to your tasks" }),
    );
    await waitFor(() =>
      expect(addTaskSuggestions).toHaveBeenCalledWith("rec-1", [
        { key: BUDGET.key, title: "Send the budget" },
      ]),
    );
  });

  it("drops an edit a Refresh has made the suggestion's own", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Edit Book a room before adding it" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Book a big room" } });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Book a room" } });
    fireEvent.click(screen.getByRole("button", { name: "Save the edit of Book a room" }));

    expect(row("Book a room")).not.toHaveTextContent("Edited");
  });

  describe("when another person's Refresh replaced the list", () => {
    const LATER: TaskSuggestion = { ...ROOM, key: "chase-minutes", title: "Chase the minutes" };
    const stale = refusal(409, "That task is not among this meeting's suggestions.");
    const add = "Add Send the revised budget to your tasks";

    beforeEach(() => {
      getTaskSuggestions
        .mockReset()
        .mockResolvedValueOnce(state())
        .mockResolvedValue(state({ suggestions: [ROOM, LATER] }));
      addTaskSuggestions.mockReset().mockRejectedValue(stale);
      dismissTaskSuggestion.mockReset().mockRejectedValue(stale);
    });

    it.each([
      ["Add", add],
      ["Dismiss", "Dismiss Send the revised budget"],
      ["Add all", "Add all"],
    ])("shows the current list and says so after %s, keeping an edit still listed", async (_, name) => {
      render();
      fireEvent.click(await screen.findByRole("button", { name: "Edit Book a room before adding it" }));
      fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Book a big room" } });
      fireEvent.click(screen.getByRole("button", { name: "Save the edit of Book a room" }));

      const button = screen.getByRole("button", { name });
      button.focus();
      fireEvent.click(button);

      expect(await screen.findByText("Chase the minutes")).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent(LIST_CHANGED);
      expect(screen.queryByText("Send the revised budget")).toBeNull();
      expect(row("Book a big room")).toHaveTextContent("Edited");
      expect(onAdded).not.toHaveBeenCalled();
      // The row took its place, or the button is still there.
      expect(document.activeElement).toBe(
        name === "Add all"
          ? button
          : screen.getByRole("button", { name: "Add Book a room to your tasks" }),
      );

      // The next try goes from the current list.
      addTaskSuggestions.mockResolvedValue({
        added: [{ key: ROOM.key, task_id: 11, title: "Book a big room" }],
        already: [],
        state: state({ suggestions: [LATER] }),
      });
      fireEvent.click(screen.getByRole("button", { name: "Add Book a room to your tasks" }));
      await waitFor(() => expect(screen.queryByText("Book a big room")).toBeNull());
      expect(addTaskSuggestions).toHaveBeenLastCalledWith("rec-1", [
        { key: ROOM.key, title: "Book a big room" },
      ]);
      expect(screen.queryByRole("alert")).toBeNull();
    });

    it("says when the current list could not be read either, and leaves the old one", async () => {
      getTaskSuggestions
        .mockReset()
        .mockResolvedValueOnce(state())
        .mockRejectedValue(new Error("Network Error"));
      render();

      fireEvent.click(await screen.findByRole("button", { name: add }));

      expect(await screen.findByRole("alert")).toHaveTextContent(LIST_CHANGED_NOT_LOADED);
      expect(screen.getByText("Send the revised budget")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: add })).toBeEnabled();
    });
  });

  it("keeps an added row gone when a poll that started before the Add answers after it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let answerPoll!: (value: TaskSuggestions) => void;
    getTaskSuggestions
      .mockResolvedValueOnce(state({ status: "generating" }))
      .mockReturnValueOnce(
        new Promise<TaskSuggestions>((resolve) => {
          answerPoll = resolve;
        }),
      )
      .mockReturnValue(new Promise(() => {}));
    addTaskSuggestions.mockResolvedValue({
      added: [{ key: BUDGET.key, task_id: 9, title: BUDGET.title }],
      already: [],
      state: state({ status: "generating", suggestions: [ROOM] }),
    });
    render();
    const add = await screen.findByRole("button", {
      name: "Add Send the revised budget to your tasks",
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(getTaskSuggestions).toHaveBeenCalledTimes(2);

    fireEvent.click(add);
    await waitFor(() => expect(screen.queryByText("Send the revised budget")).toBeNull());
    await act(async () => answerPoll(state({ status: "generating" })));

    expect(screen.queryByText("Send the revised budget")).toBeNull();
    expect(screen.getByText("Book a room")).toBeInTheDocument();
  });

  it("holds Add all while a row is adding, so nothing is added twice", async () => {
    getTaskSuggestions.mockResolvedValue(state());
    addTaskSuggestions.mockReturnValue(new Promise(() => {}));
    render();

    fireEvent.click(
      await screen.findByRole("button", { name: "Add Send the revised budget to your tasks" }),
    );

    expect(screen.getByRole("button", { name: "Add all" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Dismiss Send the revised budget" })).toBeDisabled();
  });

  it("says when a run found no action items, and offers Refresh", async () => {
    getTaskSuggestions.mockResolvedValue(state({ suggestions: [], total: 0 }));
    render();

    expect(await screen.findByText("No action items found in this meeting.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  it("shows a failed run's reason above the list it kept", async () => {
    getTaskSuggestions.mockResolvedValue(
      state({ status: "error", error_message: "Task suggestions could not be generated." }),
    );
    render();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Task suggestions could not be generated.",
    );
    expect(screen.getByText("Send the revised budget")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  it("shows another person's run under way instead of refusing", async () => {
    getTaskSuggestions
      .mockResolvedValueOnce(state())
      .mockResolvedValue(state({ status: "generating" }));
    generateTaskSuggestions.mockRejectedValue(
      refusal(409, "Task suggestions are already being generated."),
    );
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Refresh" }));

    expect(await screen.findByText(/Reading the transcript for action items/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Task suggestions are already being generated.",
    );
  });
});
