import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { InfoHint, GLOSSARY } from "@/components/ui/InfoHint";
describe("InfoHint", () => {
  it("exposes the plain-language glossary text to assistive tech", () => {
    render(<InfoHint term="transfers_in_transit" label="Transfers in transit" />);
    const hint = screen.getByRole("img");
    expect(hint.getAttribute("aria-label")).toContain(GLOSSARY.transfers_in_transit);
    expect(hint.getAttribute("aria-label")).toContain("Transfers in transit");
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      GLOSSARY.transfers_in_transit,
    );
  });
  it("is keyboard focusable so the hint is not mouse-only", () => {
    render(<InfoHint term="drift" />);
    expect(screen.getByRole("img")).toHaveAttribute("tabindex", "0");
  });
  it("covers the core jargon terms", () => {
    for (const term of [
      "balanced",
      "drift",
      "needs_review",
      "transfers_in_transit",
    ] as const) {
      expect(GLOSSARY[term]).toBeTruthy();
    }
  });
});
