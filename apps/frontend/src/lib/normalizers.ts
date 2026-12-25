/**
 * Normalizers and ViewModels for Frontend UI (#1985).
 *
 * Explicit bifurcation between pure OpenAPI wire contracts (`Schemas["..."]`)
 * and UI view models with calculated/derived fields.
 */

import type { Schemas } from "./api-schema";
import type { MoneyValue } from "./types";

/**
 * UI View Model for journal entries.
 * Derives wire fields from JournalEntryResponse and adds optional computed total.
 */
export type JournalEntryViewModel = Omit<
  Schemas["JournalEntryResponse"],
  "source_type" | "user_id" | "updated_at" | "decision_authority_state"
> &
  Partial<Pick<Schemas["JournalEntryResponse"], "user_id" | "updated_at" | "decision_authority_state">> & {
    source_type: string;
    total_amount?: MoneyValue;
  };

/**
 * Normalizer mapping JournalEntryResponse to JournalEntryViewModel with optional computed total.
 */
export function toJournalEntryViewModel(
  entry: Schemas["JournalEntryResponse"],
  total_amount?: MoneyValue,
): JournalEntryViewModel {
  return {
    ...entry,
    lines: entry.lines ?? [],
    total_amount,
  };
}
