import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { analyticsClientIdMissingInDeployedEnv } from "@/lib/observability/analytics-env";

describe("layout runtime env access", () => {
  it("never uses literal process.env.NEXT_PUBLIC_ dot access in layout.tsx", () => {
    const layoutSource = fs.readFileSync(
      path.resolve(__dirname, "../app/layout.tsx"),
      "utf8",
    );
    expect(layoutSource).not.toMatch(/process\.env\.NEXT_PUBLIC_/);
    expect(layoutSource).toMatch(/env\["SERVICE_VERSION"\]/);
  });
});

describe("analyticsClientIdMissingInDeployedEnv", () => {
  it("stays silent when clientId is present or env is local/preview", () => {
    expect(analyticsClientIdMissingInDeployedEnv("cid", "https://report.zitian.party")).toBe(false);
    expect(analyticsClientIdMissingInDeployedEnv("", "http://localhost:3000")).toBe(false);
    expect(analyticsClientIdMissingInDeployedEnv("", "https://preview-branch-main.zitian.party")).toBe(false);
    expect(analyticsClientIdMissingInDeployedEnv("", "https://report-branch-main.zitian.party", "branch-main")).toBe(false);
    expect(analyticsClientIdMissingInDeployedEnv("", "https://report.zitian.party", "preview")).toBe(false);
  });

  it("alerts in deployed non-preview HTTPS environments when clientId is empty", () => {
    expect(analyticsClientIdMissingInDeployedEnv("", "https://report.zitian.party", "production")).toBe(true);
    expect(analyticsClientIdMissingInDeployedEnv("   ", "https://report-staging.zitian.party", "staging")).toBe(true);
  });
});
