import type { ComponentPropsWithoutRef, ReactNode } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useNavigationStore } from "@/lib/store";
import { setCachedUserTimeZone } from "@/lib/timezone";
import type { UserTask } from "@/types";

const api = vi.hoisted(() => ({
  getUserTasks: vi.fn(),
  getTags: vi.fn(),
  getRecordings: vi.fn(),
  createUserTask: vi.fn(),
  updateUserTask: vi.fn(),
  deleteUserTask: vi.fn(),
}));

vi.mock("@/lib/api", () => api);
vi.mock("next/link", () => ({
  default: ({ children, ...props }: ComponentPropsWithoutRef<"a">) => <a {...props}>{children}</a>,
}));
vi.mock("./Workspace", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

import TasksWorkspace from "./TasksWorkspace";
import TasksPage from "@/app/(dashboard)/tasks/page";

const makeTask = (id: number, title: string, overrides: Partial<UserTask> = {}): UserTask => ({
  id,
  title,
  created_at: "2026-10-20T09:00:00Z",
  updated_at: "2026-10-20T09:00:00Z",
  ...overrides,
});

const tasks = [
  makeTask(1, "Unrelated open task"),
  makeTask(7, "Completed meeting follow-up", { completed_at: "2026-10-21T09:00:00Z" }),
  makeTask(8, "Archived meeting follow-up", {
    completed_at: "2026-10-21T09:00:00Z",
    archived_at: "2026-10-22T09:00:00Z",
  }),
];

const scrollIntoView = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  // jsdom has no layout, so no scrollIntoView; a linked task is scrolled to.
  Element.prototype.scrollIntoView = scrollIntoView;
  useNavigationStore.setState({ selectedTagIds: [] });
  setCachedUserTimeZone("UTC");
  api.getUserTasks.mockResolvedValue(tasks);
  api.getTags.mockResolvedValue([]);
  api.getRecordings.mockResolvedValue([]);
});

describe("task links", () => {
  it.each([
    [7, "Completed meeting follow-up"],
    [8, "Archived meeting follow-up"],
  ])("opens task %i in its status group", async (initialTaskId, title) => {
    render(<TasksWorkspace initialTaskId={initialTaskId} />);

    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Unrelated open task" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "open" }));
    expect(await screen.findByRole("heading", { name: "Unrelated open task" })).toBeInTheDocument();
  });

  it.each([undefined, 999])("keeps the Open view when target is %s", async (initialTaskId) => {
    render(<TasksWorkspace initialTaskId={initialTaskId} />);

    expect(await screen.findByRole("heading", { name: "Unrelated open task" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Completed meeting follow-up" })).not.toBeInTheDocument();
  });

  it("doesn't reopen the linked task's view when a tag filter reloads the list", async () => {
    render(<TasksWorkspace initialTaskId={7} />);
    expect(await screen.findByRole("heading", { name: "Completed meeting follow-up" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "open" }));
    expect(await screen.findByRole("heading", { name: "Unrelated open task" })).toBeInTheDocument();

    act(() => useNavigationStore.getState().toggleTagFilter(1));
    await waitFor(() => expect(api.getUserTasks).toHaveBeenLastCalledWith("all", { tagIds: [1] }));
    await act(async () => {});

    expect(screen.getByRole("heading", { name: "Unrelated open task" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Completed meeting follow-up" })).not.toBeInTheDocument();
  });

  it("keeps a view chosen while tasks are still loading", async () => {
    let resolveTasks: (value: UserTask[]) => void = () => {};
    api.getUserTasks.mockReturnValue(new Promise<UserTask[]>((resolve) => { resolveTasks = resolve; }));
    render(<TasksWorkspace />);

    fireEvent.click(screen.getByRole("button", { name: "completed" }));
    resolveTasks(tasks);

    expect(await screen.findByRole("heading", { name: "Completed meeting follow-up" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Unrelated open task" })).not.toBeInTheDocument();
  });

  it("passes a numeric task query from the server page into navigation", async () => {
    render(await TasksPage({ searchParams: Promise.resolve({ task: "8" }) }));
    expect(await screen.findByRole("heading", { name: "Archived meeting follow-up" })).toBeInTheDocument();
  });

  it.each(["bad", "0"])("ignores invalid task query %s", async (task) => {
    render(await TasksPage({ searchParams: Promise.resolve({ task }) }));
    expect(await screen.findByRole("heading", { name: "Unrelated open task" })).toBeInTheDocument();
  });

  const card = (title: string) => screen.getByRole("heading", { name: title }).closest("article")!;

  it("scrolls to the linked task, focuses it and keeps it highlighted", async () => {
    render(<TasksWorkspace initialTaskId={7} />);
    await screen.findByRole("heading", { name: "Completed meeting follow-up" });
    const linked = card("Completed meeting follow-up");

    await waitFor(() => expect(linked).toHaveFocus());
    expect(scrollIntoView).toHaveBeenCalledOnce();
    expect(scrollIntoView.mock.contexts[0]).toBe(linked);
    expect(linked).toHaveAttribute("aria-current", "true");
    expect(linked).toHaveClass("ring-2", "ring-action");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    // Moving between views keeps the highlight and does not scroll again.
    fireEvent.click(screen.getByRole("button", { name: "open" }));
    expect(card("Unrelated open task")).not.toHaveAttribute("aria-current");
    fireEvent.click(screen.getByRole("button", { name: "completed" }));
    expect(card("Completed meeting follow-up")).toHaveAttribute("aria-current", "true");
    expect(scrollIntoView).toHaveBeenCalledOnce();
  });

  it("says when the selected tags hide the linked task, and clearing them shows it", async () => {
    useNavigationStore.setState({ selectedTagIds: [3] });
    api.getUserTasks.mockImplementation(async (_status: string, options?: { tagIds?: number[] }) =>
      options?.tagIds?.length ? [tasks[0]] : tasks);
    render(<TasksWorkspace initialTaskId={7} />);

    const notice = await screen.findByRole("status");
    expect(notice).toHaveTextContent("The task you opened does not match the selected tags.");
    expect(api.getUserTasks).toHaveBeenCalledWith("all");
    fireEvent.click(within(notice).getByRole("button", { name: "Clear tag filters" }));

    expect(useNavigationStore.getState().selectedTagIds).toEqual([]);
    await waitFor(() => expect(card("Completed meeting follow-up")).toHaveFocus());
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it.each([[[]], [[3]]])("says when the linked task cannot be found (tags %j)", async (selectedTagIds) => {
    useNavigationStore.setState({ selectedTagIds });
    render(<TasksWorkspace initialTaskId={999} />);

    expect(await screen.findByRole("status")).toHaveTextContent("The task you opened could not be found.");
    expect(screen.queryByRole("button", { name: "Clear tag filters" })).not.toBeInTheDocument();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("lets a long unbroken title wrap rather than overflow the card", async () => {
    render(<TasksWorkspace />);

    const title = await screen.findByRole("heading", { name: "Unrelated open task" });

    expect(title).toHaveClass("min-w-0", "break-words");
    // An implicit grid column is as wide as its longest word, so the list
    // names its column for the cards to wrap at the page's width.
    expect(title.closest("section")).toHaveClass("grid-cols-1");
  });
});
