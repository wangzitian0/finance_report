import { fireEvent } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AiSettingsPanel } from "@/components/settings/SettingsPanels";
import { ConfidenceBadge } from "@/components/ui";
import { apiOperation } from "@/lib/api";
import * as F from "./helpers/statementTestFixtures";

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  apiOperation: vi.fn(),
}));
const showToastMock = vi.fn();
vi.mock("@/components/ui/Toast", () => ({
  useToast: () => ({ showToast: showToastMock }),
}));
const api = vi.mocked(apiOperation),
  A = F.AI,
  { chk, clk, fLbl, OP, ren, see, txt, txtIs, wCall } = F;

describe("Confidence + AI UI", () => {
  beforeEach(() => {
    api.mockReset();
    showToastMock.mockReset();
  });

  it("Badge & Journal LOW", async () => {
    const { unmount } = ren(
      <div>
        {A.tiers.map((t) => (
          <ConfidenceBadge key={t} tier={t} />
        ))}
      </div>,
    );
    for (const t of A.tiers)
      F.hasAttr(
        txt(t),
        "title",
        expect.stringContaining(
          "Deterministic system facts",
        ) as unknown as string,
      );
    unmount();
    api.mockResolvedValueOnce(A.journal as never);
    const { default: JournalPage } = await import("@/app/(main)/journal/page");
    ren(<JournalPage />);
    await see("Processing transfer");
    F.inDoc(txt("LOW"));
  });

  it("errors, AiSettings", async () => {
    F.aiSetApi(api, "ok");
    const v1 = ren(<AiSettingsPanel />);
    const cls = await fLbl(A.clsLbl);
    chk(cls, false);
    fireEvent.click(cls);
    clk(A.saveBtn);
    await wCall(api, OP.SET_PATCH, {
      body: { enable_ai_classification: true },
    });
    v1.unmount();

    api.mockRejectedValueOnce(new Error(A.setErrMsg));
    const v2 = ren(<AiSettingsPanel />);
    txtIs(await F.fAlrt(), A.setErrMsg);
    v2.unmount();

    F.aiSetApi(api, "fail");
    ren(<AiSettingsPanel />);
    const again = await fLbl(A.clsLbl);
    chk(again);
    fireEvent.click(again);
    clk(A.saveBtn);
    await see("update failed");
  });
});
