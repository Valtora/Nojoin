import { describe, expect, it, vi } from "vitest";

import { fireEvent, renderWithProviders, screen } from "@/test/renderWithProviders";

vi.mock("@/lib/api", () => ({
  // Suggestions only; pending, so none are offered.
  getTags: vi.fn(() => new Promise(() => {})),
}));

import ImportTagsField from "./ImportTagsField";

const typeTag = (onChange: (tags: string[]) => void, value: string[] = []) => {
  renderWithProviders(<ImportTagsField value={value} onChange={onChange} />);
  const field = screen.getByLabelText("Tags");
  fireEvent.change(field, { target: { value: "Plan" } });
  return field;
};

describe("ImportTagsField", () => {
  it("adds the tag typed on Enter", () => {
    const onChange = vi.fn();
    const field = typeTag(onChange);

    fireEvent.keyDown(field, { key: "Enter", keyCode: 13 });

    expect(onChange).toHaveBeenCalledWith(["Plan"]);
  });

  it.each([
    ["Chromium and Firefox", { key: "Enter", isComposing: true }],
    ["Safari", { key: "Enter", keyCode: 229 }],
  ])("leaves Enter to an input method's composition in %s (#1141 review)", (_browser, press) => {
    const onChange = vi.fn();
    const field = typeTag(onChange, ["Sales"]);

    fireEvent.keyDown(field, press);
    fireEvent.keyDown(field, { ...press, key: "," });

    expect(onChange).not.toHaveBeenCalled();
  });
});
