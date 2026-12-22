import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Settings } from "@/types";
import LiveMeetingSection from "./LiveMeetingSection";

describe("Live title and summary", () => {
  it("sits in the During the meeting card", () => {
    render(<LiveMeetingSection settings={{} as Settings} onPersist={vi.fn()} />);
    const select = screen.getByRole("combobox", { name: "Live title and summary" });
    expect(select.closest("#notes-during-meeting")).not.toBeNull();
  });

  it("shows on after five minutes until the user chooses", () => {
    const persist = vi.fn();
    render(<LiveMeetingSection settings={{} as Settings} onPersist={persist} />);
    const select = screen.getByRole("combobox", { name: "Live title and summary" });
    expect(select).toHaveValue("5");
    expect(persist).not.toHaveBeenCalled();
    fireEvent.change(select, { target: { value: "10" } });
    expect(persist).toHaveBeenCalledWith({ live_title_delay_minutes: 10 });
  });
});
