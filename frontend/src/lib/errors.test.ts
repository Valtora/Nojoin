import { describe, expect, it } from "vitest";

import {
  describeErrorDetail,
  getErrorMessage,
  getErrorStatus,
  isAbortError,
  isApiErrorPayload,
  isRecord,
} from "./errors";

describe("isRecord", () => {
  it("accepts plain objects", () => {
    expect(isRecord({})).toBe(true);
    expect(isRecord({ a: 1 })).toBe(true);
  });

  it("rejects null, arrays, and primitives", () => {
    expect(isRecord(null)).toBe(false);
    expect(isRecord([1, 2])).toBe(false);
    expect(isRecord("x")).toBe(false);
    expect(isRecord(42)).toBe(false);
    expect(isRecord(undefined)).toBe(false);
  });
});

describe("isApiErrorPayload", () => {
  it("narrows record-shaped bodies", () => {
    expect(isApiErrorPayload({ detail: "boom" })).toBe(true);
    expect(isApiErrorPayload({})).toBe(true);
  });

  it("rejects non-objects", () => {
    expect(isApiErrorPayload("boom")).toBe(false);
    expect(isApiErrorPayload(null)).toBe(false);
  });
});

describe("getErrorStatus", () => {
  it("returns null when no status is present", () => {
    expect(getErrorStatus(new Error("nope"))).toBeNull();
    expect(getErrorStatus("nope")).toBeNull();
  });
});

// FastAPI answers a request it cannot validate with a 422 whose detail is a
// list, and some routes refuse with a coded object (#1008).
describe("describeErrorDetail", () => {
  it("reads a request validation list as its messages, each after its field", () => {
    expect(
      describeErrorDetail([
        { loc: ["query", "max_speakers"], msg: "Input should be less than or equal to 50", type: "less_than_equal" },
        { loc: ["body"], msg: "Field required", type: "missing" },
      ]),
    ).toBe("max speakers: Input should be less than or equal to 50 body: Field required");
    expect(describeErrorDetail([{ loc: [0], msg: "Bad entry" }])).toBe("Bad entry");
  });

  it("reads a bare code as its sentence, and never shows the code itself", () => {
    expect(describeErrorDetail("insufficient_access")).toBe(
      "Your access to this meeting does not allow that. Ask its owner.",
    );
    expect(describeErrorDetail("a_code_added_later")).toBeNull();
    expect(describeErrorDetail("Tag with this name already exists")).toBe(
      "Tag with this name already exists",
    );
  });

  it("finds no text in a detail that has none", () => {
    expect(describeErrorDetail([{ loc: ["query", "max_speakers"], type: "missing" }])).toBeNull();
    expect(describeErrorDetail({ code: "example" })).toBeNull();
    expect(describeErrorDetail([])).toBeNull();
    expect(describeErrorDetail("  ")).toBeNull();
    expect(describeErrorDetail(42)).toBeNull();
  });
});

describe("getErrorMessage with a detail that is not text", () => {
  const failed = (detail: unknown) =>
    Object.assign(new Error("Request failed with status code 422"), {
      response: { status: 422, data: { detail } },
    });

  it("falls back as before when the detail holds no text", () => {
    expect(getErrorMessage(failed([{ type: "missing" }]), "fallback")).toBe(
      "Request failed with status code 422",
    );
    expect(getErrorMessage({ response: { data: { detail: { code: "x" } } } }, "fallback")).toBe(
      "fallback",
    );
  });
});

describe("isAbortError", () => {
  it("detects AbortError-shaped values", () => {
    expect(isAbortError({ name: "AbortError" })).toBe(true);
    expect(isAbortError(new Error("other"))).toBe(false);
  });
});
