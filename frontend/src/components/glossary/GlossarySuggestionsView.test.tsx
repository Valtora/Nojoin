import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  act,
  fireEvent,
  renderWithProviders,
  screen,
  waitFor,
} from "@/test/renderWithProviders";
import type { GlossarySuggestion, GlossarySuggestions } from "@/types";

const getGlossarySuggestions = vi.fn();
const generateGlossarySuggestions = vi.fn();
const dismissGlossarySuggestion = vi.fn();
const addGlossarySuggestions = vi.fn();

vi.mock("@/lib/api", () => ({
  getGlossarySuggestions: (...args: unknown[]) => getGlossarySuggestions(...args),
  generateGlossarySuggestions: (...args: unknown[]) => generateGlossarySuggestions(...args),
  dismissGlossarySuggestion: (...args: unknown[]) => dismissGlossarySuggestion(...args),
  addGlossarySuggestions: (...args: unknown[]) => addGlossarySuggestions(...args),
}));

import { useSuggestionDrafts } from "@/components/suggestions/useSuggestionDrafts";
import { LIST_CHANGED } from "@/components/suggestions/useSuggestionList";
import GlossarySuggestionsView, {
  readGlossaryLine,
  type GlossaryDraft,
} from "./GlossarySuggestionsView";

const ARR: GlossarySuggestion = {
  term: "ARR",
  kind: "acronym",
  line: "ARR: annual recurring revenue",
  heard_as: null,
};
const KUBERNETES: GlossarySuggestion = {
  term: "Kubernetes",
  kind: "product",
  line: 'Kubernetes: container platform; heard as "cubanetties"',
  heard_as: "cubanetties",
};

const state = (overrides: Partial<GlossarySuggestions> = {}): GlossarySuggestions => ({
  recording_id: "rec-1",
  available: true,
  status: "completed",
  error_message: null,
  suggestions: [ARR, KUBERNETES],
  total: 2,
  limit: 20,
  ...overrides,
});

const refusal = (status: number, detail: string) =>
  Object.assign(new Error(detail), { response: { status, data: { detail } } });

function Tab({ processed }: { processed: boolean }) {
  const drafts = useSuggestionDrafts<GlossaryDraft>();
  return <GlossarySuggestionsView recordingId="rec-1" processed={processed} drafts={drafts} />;
}
const render = (processed = true) => renderWithProviders(<Tab processed={processed} />);

describe("GlossarySuggestionsView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("says suggestions wait for processing and asks the server nothing", () => {
    render(false);

    expect(
      screen.getByText("Glossary suggestions are available once processing finishes."),
    ).toBeInTheDocument();
    expect(getGlossarySuggestions).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /Suggest terms/ })).toBeNull();
  });

  it("runs only when asked, then shows the list once the run finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    getGlossarySuggestions.mockResolvedValueOnce(
      state({ status: "pending", suggestions: [], total: 0 }),
    );
    generateGlossarySuggestions.mockResolvedValue(
      state({ status: "generating", suggestions: [], total: 0 }),
    );
    getGlossarySuggestions.mockResolvedValue(state());
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Suggest terms" }));

    expect(await screen.findByText(/A long meeting on a local model/)).toBeInTheDocument();
    expect(generateGlossarySuggestions).toHaveBeenCalledWith("rec-1");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(await screen.findByText("annual recurring revenue")).toBeInTheDocument();
    // Each thing once: the term, its kind and its meaning, and a mishearing's
    // spelling as quiet text, never the whole line.
    expect(screen.getByText("container platform")).toBeInTheDocument();
    expect(screen.getByText(/Heard as \u201ccubanetties\u201d/)).toBeInTheDocument();
    expect(screen.queryByText(/Kubernetes: container platform/)).toBeNull();
    expect(screen.getAllByText("Acronym")).toHaveLength(1);
    expect(screen.getByText("2 suggestions ready.")).toBeInTheDocument();
  });

  it("adds a suggestion to the caller's glossary and moves focus to the next", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    addGlossarySuggestions.mockResolvedValue({
      added: [ARR.line],
      already: [],
      state: state({ suggestions: [KUBERNETES] }),
    });
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Add ARR to your glossary" }));

    await waitFor(() => expect(screen.queryByText("annual recurring revenue")).toBeNull());
    expect(addGlossarySuggestions).toHaveBeenCalledWith("rec-1", [
      { line: ARR.line, term: "ARR" },
    ]);
    expect(screen.getByText("Added ARR to your glossary.")).toBeInTheDocument();
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "Add Kubernetes to your glossary" }),
    );
  });

  it("edits the line in place, saves it for Add, and shows a refusal beside it", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    addGlossarySuggestions.mockRejectedValueOnce(
      refusal(422, "Write the entry as Term: meaning."),
    );
    render();

    const edit = await screen.findByRole("button", { name: "Edit ARR before adding it" });
    fireEvent.click(edit);
    const field = screen.getByLabelText("Glossary entry for ARR");
    // The exact line Add writes shows only while editing.
    expect(field).toHaveValue("ARR: annual recurring revenue");
    expect(field).toHaveFocus();
    fireEvent.change(field, { target: { value: "ARR annual revenue" } });
    fireEvent.keyDown(field, { key: "Enter" });

    // Enter saves the edit: nothing is added yet, and focus returns to the row's Add.
    expect(addGlossarySuggestions).not.toHaveBeenCalled();
    expect(screen.queryByLabelText("Glossary entry for ARR")).toBeNull();
    const add = screen.getByRole("button", { name: "Add ARR to your glossary" });
    expect(add).toHaveFocus();
    expect(screen.getByText("Edited")).toBeInTheDocument();
    fireEvent.click(add);

    expect(await screen.findByText("Write the entry as Term: meaning.")).toBeInTheDocument();
    expect(addGlossarySuggestions).toHaveBeenLastCalledWith("rec-1", [
      { line: "ARR annual revenue", term: "ARR" },
    ]);

    addGlossarySuggestions.mockResolvedValueOnce({
      added: ["ARR: annual revenue, per year"],
      already: [],
      state: state({ suggestions: [KUBERNETES] }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Edit ARR before adding it" }));
    expect(screen.getByLabelText("Glossary entry for ARR")).toHaveValue("ARR annual revenue");
    fireEvent.change(screen.getByLabelText("Glossary entry for ARR"), {
      target: { value: "ARR: annual revenue, per year" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save the edit of ARR" }));
    fireEvent.click(screen.getByRole("button", { name: "Add ARR to your glossary" }));

    await waitFor(() =>
      expect(addGlossarySuggestions).toHaveBeenLastCalledWith("rec-1", [
        { line: "ARR: annual revenue, per year", term: "ARR" },
      ]),
    );
    await waitFor(() => expect(screen.queryByText("ARR")).toBeNull());
  });

  it("cancels an edit with Escape, keeping the line as it was, and returns focus to Edit", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Edit Kubernetes before adding it" }));
    const field = screen.getByLabelText("Glossary entry for Kubernetes");
    fireEvent.change(field, { target: { value: "Kubernetes: something else" } });
    fireEvent.keyDown(field, { key: "Escape" });

    expect(screen.queryByLabelText("Glossary entry for Kubernetes")).toBeNull();
    expect(screen.getByText("container platform")).toBeInTheDocument();
    expect(screen.queryByText("Edited")).toBeNull();
    expect(screen.getByRole("button", { name: "Edit Kubernetes before adding it" })).toHaveFocus();
  });

  it("puts each row's actions beside its text, with Edit and Dismiss as named icons", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    render();

    const edit = await screen.findByRole("button", { name: "Edit ARR before adding it" });
    const dismiss = screen.getByRole("button", { name: "Dismiss ARR" });
    expect(edit).toHaveTextContent(/^$/);
    expect(dismiss).toHaveTextContent(/^$/);
    // 32px beside the text on a mouse, the full 44px target on a touch screen.
    for (const icon of [edit, dismiss]) {
      expect(icon).toHaveClass("h-8", "w-8", "pointer-coarse:h-[44px]", "pointer-coarse:w-[44px]");
    }
    // Add all is the one solid action; each row's Add is quiet.
    expect(screen.getByRole("button", { name: "Add all" })).toHaveAttribute("data-ui-fill", "action");
    expect(screen.getByRole("button", { name: "Add ARR to your glossary" })).toHaveAttribute(
      "data-ui-fill",
      "card",
    );
    act(() => edit.focus());
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Edit ARR before adding it");
  });

  it("dismisses a suggestion for the caller alone", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    dismissGlossarySuggestion.mockResolvedValue(state({ suggestions: [ARR] }));
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Dismiss Kubernetes" }));

    await waitFor(() => expect(screen.queryByText("Kubernetes")).toBeNull());
    expect(dismissGlossarySuggestion).toHaveBeenCalledWith("rec-1", "Kubernetes");
    expect(screen.getByText("Dismissed Kubernetes.")).toBeInTheDocument();
  });

  it("shows the current list when another person's Refresh dropped the term, keeping an edit still listed", async () => {
    const SLO: GlossarySuggestion = {
      term: "SLO",
      kind: "acronym",
      line: "SLO: service level objective",
      heard_as: null,
    };
    getGlossarySuggestions
      .mockResolvedValueOnce(state())
      .mockResolvedValue(state({ suggestions: [ARR, SLO] }));
    dismissGlossarySuggestion.mockRejectedValue(
      refusal(409, "That term is not among this meeting's suggestions."),
    );
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Edit ARR before adding it" }));
    fireEvent.change(screen.getByLabelText("Glossary entry for ARR"), {
      target: { value: "ARR: our revenue" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save the edit of ARR" }));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss Kubernetes" }));

    expect(await screen.findByText("service level objective")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(LIST_CHANGED);
    expect(screen.queryByText("Kubernetes")).toBeNull();
    expect(screen.getByText("our revenue")).toBeInTheDocument();
    expect(screen.getByText("Edited")).toBeInTheDocument();
    // The row that took its place.
    expect(screen.getByRole("button", { name: "Add SLO to your glossary" })).toHaveFocus();
  });

  it("adds every remaining suggestion at once, edits included", async () => {
    getGlossarySuggestions.mockResolvedValue(state());
    addGlossarySuggestions.mockResolvedValue({
      added: ["ARR: our revenue"],
      already: [KUBERNETES.line],
      state: state({ suggestions: [] }),
    });
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Edit ARR before adding it" }));
    fireEvent.change(screen.getByLabelText("Glossary entry for ARR"), {
      target: { value: "ARR: our revenue" },
    });
    // An edit still open is added as it stands.
    fireEvent.click(screen.getByRole("button", { name: "Add all" }));

    expect(
      await screen.findByText("You have added or dismissed every suggestion."),
    ).toBeInTheDocument();
    expect(addGlossarySuggestions).toHaveBeenCalledWith("rec-1", [
      { line: "ARR: our revenue", term: "ARR" },
      { line: KUBERNETES.line, term: "Kubernetes" },
    ]);
    expect(
      screen.getByText(
        "Added 1 term to your glossary. 1 was already in it and left as written.",
      ),
    ).toBeInTheDocument();
  });

  it("says when a run found nothing new, and offers Refresh", async () => {
    getGlossarySuggestions.mockResolvedValue(state({ suggestions: [], total: 0 }));
    render();

    expect(await screen.findByText("No new terms found in this meeting.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  it("shows why a request was refused", async () => {
    getGlossarySuggestions.mockResolvedValue(
      state({ status: "pending", suggestions: [], total: 0 }),
    );
    generateGlossarySuggestions.mockRejectedValue(
      refusal(
        400,
        "No API key configured for anthropic. Configure an AI provider and model in Settings.",
      ),
    );
    render();

    fireEvent.click(await screen.findByRole("button", { name: "Suggest terms" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No API key configured for anthropic.",
    );
  });

  it("shows a failed run's reason above the list it kept", async () => {
    getGlossarySuggestions.mockResolvedValue(
      state({ status: "error", error_message: "Glossary suggestions could not be generated." }),
    );
    render();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Glossary suggestions could not be generated.",
    );
    expect(screen.getByText("annual recurring revenue")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });

  it.each([
    ["ARR: annual recurring revenue", null, { term: "ARR", meaning: "annual recurring revenue" }],
    ['Kubernetes: container platform; heard as "cubanetties"', "cubanetties",
      { term: "Kubernetes", meaning: "container platform" }],
    ['Kubernetes: heard as "cubanetties"', "cubanetties", { term: "Kubernetes", meaning: null }],
    ["SLO = service level objective", null, { term: "SLO", meaning: "service level objective" }],
  ])("reads the term and meaning from %s", (line, heardAs, read) => {
    expect(readGlossaryLine(line, heardAs)).toEqual(read);
  });
});
