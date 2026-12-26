// What an account is, in the words a person uses (#3508). The ledger package owns the vocabulary
// (`AccountNature`) and the account type of each nature; a tooling test keeps the two equal.
import type { Account } from "@/lib/types";

export type AccountNature = NonNullable<Account["nature"]>;

/** Natures that only the system sets. A person never chooses one. */
type SystemNature = "cash_in_transit" | "opening_balance" | "unexplained_gap" | "valuation_reserve";
type PersonNature = Exclude<AccountNature, SystemNature>;

const PERSON_NATURES: Record<PersonNature, { type: Account["type"]; label: string }> = {
  cash: { type: "ASSET", label: "Bank account or cash" },
  listed_security: { type: "ASSET", label: "Shares, ETFs or bonds" },
  fund: { type: "ASSET", label: "Investment fund" },
  restricted_compensation: { type: "ASSET", label: "Shares or options from your employer" },
  property: { type: "ASSET", label: "Property you use yourself" },
  investment_property: { type: "ASSET", label: "Property you rent out or hold to sell" },
  retirement_and_insurance: { type: "ASSET", label: "Retirement savings or insurance with cash value" },
  receivable: { type: "ASSET", label: "Money someone owes you" },
  other_asset: { type: "ASSET", label: "Something else you own" },
  tax_receivable: { type: "ASSET", label: "Tax refund due to you" },
  credit_card: { type: "LIABILITY", label: "Credit card" },
  loan: { type: "LIABILITY", label: "Loan, not for a home" },
  mortgage: { type: "LIABILITY", label: "Home loan (mortgage)" },
  tax_payable: { type: "LIABILITY", label: "Tax you owe" },
  other_liability: { type: "LIABILITY", label: "Something else you owe" },
  owner_equity: { type: "EQUITY", label: "Your own capital" },
  operating_income: { type: "INCOME", label: "Salary and other everyday income" },
  interest_income: { type: "INCOME", label: "Interest earned" },
  dividend_income: { type: "INCOME", label: "Dividends" },
  investment_gain: { type: "INCOME", label: "Gains on investments" },
  fx_gain: { type: "INCOME", label: "Gains from currency exchange" },
  operating_expense: { type: "EXPENSE", label: "Everyday spending" },
  interest_expense: { type: "EXPENSE", label: "Interest paid" },
  investment_fee: { type: "EXPENSE", label: "Investment fees" },
  withholding_tax: { type: "EXPENSE", label: "Tax withheld from investment income" },
  investment_loss: { type: "EXPENSE", label: "Losses on investments" },
  fx_loss: { type: "EXPENSE", label: "Losses from currency exchange" },
};

const SYSTEM_NATURES: Record<SystemNature, string> = {
  cash_in_transit: "Money on its way between accounts",
  opening_balance: "Opening balances",
  unexplained_gap: "Unexplained statement differences",
  valuation_reserve: "Revaluation reserve",
};

export function natureOptions(type: Account["type"]): { value: PersonNature; label: string }[] {
  return (Object.keys(PERSON_NATURES) as PersonNature[])
    .filter((value) => PERSON_NATURES[value].type === type)
    .map((value) => ({ value, label: PERSON_NATURES[value].label }));
}

/** The label of a nature that only the system sets, or `null` for a nature that a person may choose. */
export function systemNatureLabel(nature: AccountNature | null | undefined): string | null {
  return nature && nature in SYSTEM_NATURES ? SYSTEM_NATURES[nature as SystemNature] : null;
}

/** Neither a person nor the program knows what the account holds: only then is the person asked. */
export function isUnclassified(account: Pick<Account, "nature" | "suggested_nature">): boolean {
  return !account.nature && !account.suggested_nature;
}

/** The nature in effect, as a choice: what a person said, else what the program knows, else nothing. */
export function preselectedNature(account: Pick<Account, "type" | "nature" | "suggested_nature">): PersonNature | "" {
  const candidate = account.nature ?? account.suggested_nature;
  return natureOptions(account.type).find((option) => option.value === candidate)?.value ?? "";
}
