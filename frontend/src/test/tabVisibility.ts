import { act } from "@testing-library/react";
import { vi } from "vitest";

/** Hides or shows the tab, as switching browser tabs does. `vi.restoreAllMocks` puts it back. */
export async function setTabHidden(hidden: boolean): Promise<void> {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(hidden ? "hidden" : "visible");
  await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
}
