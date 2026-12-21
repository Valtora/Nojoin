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

import TaskSuggestionsView, { formatDeadline } from "./TaskSuggestionsView";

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
const render = (processed = true) =>
  renderWithProviders(
    <TaskSuggestionsView recordingId="rec-1" processed={processed} onAdded={onAdded} />,
  );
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
      { key: ROOM.key, title: "Book a room", body: ROOM.body, due: "2027-01-08" },
    ]);
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Added 1 task to your tasks. 1 was already handled.")).toBeInTheDocument();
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
