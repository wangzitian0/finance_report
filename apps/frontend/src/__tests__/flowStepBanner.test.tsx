import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { FlowStepBanner } from "@/components/workflow/WorkflowNotifications";
vi.mock("next/link", () => ({
  __esModule: true,
  default: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: ReactNode;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
describe("FlowStepBanner", () => {
  it("renders the Upload -> Review & approve -> Reports path", () => {
    render(<FlowStepBanner current="upload" />);
    expect(screen.getByRole("link", { name: /Upload/ })).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Review & approve/ }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Reports/ })).toBeInTheDocument();
  });
  it("marks the current step with aria-current", () => {
    render(<FlowStepBanner current="review" />);
    const current = screen.getByRole("link", { name: /Review & approve/ });
    expect(current).toHaveAttribute("aria-current", "step");
    expect(screen.getByRole("link", { name: /Upload/ })).not.toHaveAttribute(
      "aria-current",
    );
  });
  it("shows a next-step hint for the current step", () => {
    render(<FlowStepBanner current="upload" />);
    expect(
      screen.getByText(/Next: we read your statement and your reports update/i),
    ).toBeInTheDocument();
  });
  it("says how many rows a statement in the reports still has to confirm", () => {
    render(<FlowStepBanner current="reports" toConfirm={2} />);
    expect(screen.getByText("In your reports. 2 transactions below still to confirm.")).toBeInTheDocument();
  });
  it("uses semantic icons instead of unicode status glyphs", () => {
    const { container } = render(<FlowStepBanner current="reports" />);
    expect(container.textContent).not.toContain("✓");
    expect(container.textContent).not.toContain("→");
    expect(screen.getByRole("link", { name: /Upload/ })).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Review & approve/ }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Reports/ })).toHaveAttribute(
      "aria-current",
      "step",
    );
  });
});
