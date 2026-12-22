import type { ComponentType } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { act, fireEvent, renderWithProviders, screen } from "@/test/renderWithProviders";
import { RecordingStatus, type Recording } from "@/types";

const api = vi.hoisted(() => ({
  getGlossarySuggestions: vi.fn(),
  generateGlossarySuggestions: vi.fn(),
  dismissGlossarySuggestion: vi.fn(),
  addGlossarySuggestions: vi.fn(),
  getTaskSuggestions: vi.fn(),
  generateTaskSuggestions: vi.fn(),
  dismissTaskSuggestion: vi.fn(),
  addTaskSuggestions: vi.fn(),
  getUserTasks: vi.fn(),
  updateUserTask: vi.fn(),
}));

vi.mock("@/lib/api", () => api);

import GlossarySection from "./GlossarySection";
import TasksSection from "./TasksSection";

type Section = ComponentType<{ active: boolean; recording: Pick<Recording, "id" | "status"> }>;

const list = (suggestions: object[]) => ({
  recording_id: "rec-1",
  available: true,
  status: "generating",
  error_message: null,
  suggestions,
  total: suggestions.length,
  limit: 40,
});
const TERMS = [
  { term: "ARR", kind: "acronym", line: "ARR: annual recurring revenue", heard_as: null },
  { term: "SLO", kind: "acronym", line: "SLO: service level objective", heard_as: null },
];
const task = (key: string, title: string) => ({
  key,
  title,
  detail: null,
  assignee: null,
  due: null,
  due_text: null,
  body: "Not assigned to anyone in the meeting.",
});

describe.each<{
  tab: string;
  Section: Section;
  read: ReturnType<typeof vi.fn>;
  suggestions: object[];
  names: [string, string];
  field: (name: string) => string;
}>([
  {
    tab: "Glossary",
    Section: GlossarySection,
    read: api.getGlossarySuggestions,
    suggestions: TERMS,
    names: ["ARR", "SLO"],
    field: (name) => `Glossary entry for ${name}`,
  },
  {
    tab: "Tasks",
    Section: TasksSection,
    read: api.getTaskSuggestions,
    suggestions: [task("budget", "Send the budget"), task("room", "Book a room")],
    names: ["Send the budget", "Book a room"],
    field: () => "Title",
  },
])("the $tab tab's edits", ({ Section, read, suggestions, names, field }) => {
  const [first, second] = names;
  const recording = (id: string) => ({ id, status: RecordingStatus.PROCESSED });
  const editName = (name: string) => `Edit ${name} before adding it`;
  const type = (name: string, value: string) =>
    fireEvent.change(screen.getByLabelText(field(name)), { target: { value } });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    read.mockResolvedValue(list(suggestions));
    api.getUserTasks.mockResolvedValue([]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("survive a look at another tab, with nothing read while it is closed", async () => {
    const page = renderWithProviders(<Section active recording={recording("rec-1")} />);
    fireEvent.click(await screen.findByRole("button", { name: editName(first) }));
    expect(screen.getByLabelText(field(first))).toHaveFocus();
    type(first, "Saved: before the look");
    fireEvent.click(screen.getByRole("button", { name: `Save the edit of ${first}` }));
    fireEvent.click(screen.getByRole("button", { name: editName(second) }));
    type(second, "Open: during the look");

    page.rerender(<Section active={false} recording={recording("rec-1")} />);
    expect(screen.queryByText("Edited")).toBeNull();
    const reads = read.mock.calls.length;
    const taskReads = api.getUserTasks.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(read).toHaveBeenCalledTimes(reads);
    expect(api.getUserTasks).toHaveBeenCalledTimes(taskReads);

    page.rerender(<Section active recording={recording("rec-1")} />);
    expect(await screen.findByText("Edited")).toBeInTheDocument();
    expect(screen.getByLabelText(field(second))).toHaveValue("Open: during the look");
    // The tab was opened, not the edit, so focus stays with the tab row.
    expect(screen.getByLabelText(field(second))).not.toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: `Cancel the edit of ${second}` }));
    fireEvent.click(screen.getByRole("button", { name: editName(first) }));
    expect(screen.getByLabelText(field(first))).toHaveValue("Saved: before the look");
  });

  it("belong to one meeting, and another starts with none", async () => {
    const page = renderWithProviders(<Section active recording={recording("rec-1")} />);
    fireEvent.click(await screen.findByRole("button", { name: editName(first) }));
    type(first, "Saved: for the first meeting");
    fireEvent.click(screen.getByRole("button", { name: `Save the edit of ${first}` }));
    expect(screen.getByText("Edited")).toBeInTheDocument();

    page.rerender(<Section active recording={recording("rec-2")} />);

    expect(await screen.findByRole("button", { name: editName(first) })).toBeInTheDocument();
    expect(read).toHaveBeenLastCalledWith("rec-2");
    expect(screen.queryByText("Edited")).toBeNull();
  });
});
