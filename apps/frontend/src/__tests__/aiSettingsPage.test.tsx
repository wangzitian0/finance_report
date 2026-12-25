import { render as R } from "@testing-library/react";
import { beforeEach, describe, it, vi } from "vitest";
import { AiSettingsPanel } from "@/components/settings/SettingsPanels";
import { apiOperation } from "@/lib/api";
import * as X from "./helpers/shellTestFixtures";

const showToast = vi.fn();
vi.mock("@/lib/api", () => ({ apiOperation: vi.fn() }));
vi.mock("@/components/ui/Toast", () => ({ useToast: () => ({ showToast }) }));
const api = vi.mocked(apiOperation), D = X.AI_SETTINGS_DEFAULT;

describe("AiSettingsPanel", () => {
  beforeEach(() => { showToast.mockReset(); api.mockReset(); X.mockAiSettingsRoutes(api); });

  it("saves the classification switch, its only one, and resets an unsaved edit", async () => {
    X.mockAiSettingsRoutes(api, D, { ...D, enable_ai_classification: true });
    R(<AiSettingsPanel />); await X.runAiSettingsSaveFlow(api, showToast);
  });

  it("shows a failed save and a failed load", async () => {
    await X.runAiSettingsErrorFlows(api, () => R(<AiSettingsPanel />));
  });
});
