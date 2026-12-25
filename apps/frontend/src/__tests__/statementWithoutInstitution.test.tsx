import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { StatementHeader } from "@/components/statements/StatementView";
import {
  INSTITUTION_NOT_STATED,
  institutionLabel,
  statementDisplayTitle,
} from "@/lib/statusLabels";

it("shows one fixed text for a statement without an institution and keeps a stated institution (#3167)", () => {
  expect([
    institutionLabel(null),
    institutionLabel(undefined),
    institutionLabel("  "),
    institutionLabel("ACME"),
  ]).toEqual([
    INSTITUTION_NOT_STATED,
    INSTITUTION_NOT_STATED,
    INSTITUTION_NOT_STATED,
    "ACME",
  ]);
  expect(INSTITUTION_NOT_STATED).toBe("Institution not stated");
  expect(
    statementDisplayTitle({
      institution: null,
      period_start: "2026-03-01",
      period_end: "2026-03-31",
    }),
  ).toBe("Institution not stated (2026-03-01 – 2026-03-31)");
});
