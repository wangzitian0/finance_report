import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { InfoHint, GLOSSARY } from "@/components/ui/InfoHint";
describe("InfoHint", () => {
  it("exposes the plain-language glossary text to assistive tech", () => {
    render(<InfoHint term="transfer_pair" label="Transfer pair" />);
    const hint = screen.getByRole("img");
    expect(hint.getAttribute("aria-label")).toContain(GLOSSARY.transfer_pair);
    expect(hint.getAttribute("aria-label")).toContain("Transfer pair");
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      GLOSSARY.transfer_pair,
    );
  });
  it("is keyboard focusable so the hint is not mouse-only", () => {
    render(<InfoHint term="match_score" />);
    expect(screen.getByRole("img")).toHaveAttribute("tabindex", "0");
  });
  it("covers the core jargon terms", () => {
    for (const term of [
      "drift",
      "needs_review",
      "anomaly",
      "duplicate",
      "consistency_check",
    ] as const) {
      expect(GLOSSARY[term]).toBeTruthy();
    }
  });
  it("exposes a single reconciliation-coverage term for the unified label", () => {
    expect(GLOSSARY.reconciliation_coverage).toBeTruthy();
    render(
      <InfoHint
        term="reconciliation_coverage"
        label="Reconciliation coverage"
      />,
    );
    expect(screen.getByRole("tooltip")).toHaveTextContent(
      GLOSSARY.reconciliation_coverage,
    );
  });
});
