"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import NatureSelect from "@/components/accounts/NatureSelect";
import { Alert, Badge, Button } from "@/components/ui";
import { DetailDialog } from "@/components/ui/Overlay";
import { useToast } from "@/components/ui/Toast";
import { type AccountNature, preselectedNature } from "@/lib/accountNature";
import { apiOperation } from "@/lib/api";
import { Account } from "@/lib/types";

const PAGE_SIZE = 500;

const countOf = (count: number) => `${count} ${count === 1 ? "account" : "accounts"}`;

/** Every account without a confirmed nature. The list is paged, so one page may not hold them all. */
async function loadUnclassifiedAccounts(): Promise<Account[]> {
  const found: Account[] = [];
  for (let offset = 0; ; offset += PAGE_SIZE) {
    const page = await apiOperation("list_accounts_accounts_get", { query: { limit: PAGE_SIZE, offset } });
    found.push(...page.items.filter((account) => !account.nature && !account.is_system));
    if (offset + PAGE_SIZE >= page.total) return found;
  }
}

/** Says how many accounts nobody has classified, and confirms many of them at once. */
export default function UnclassifiedAccounts() {
  const [isReviewing, setIsReviewing] = useState(false);
  const { data: accounts, isError, refetch } = useQuery({
    // Under "accounts", so that every change of an account refreshes this list too.
    queryKey: ["accounts", "unclassified"],
    queryFn: loadUnclassifiedAccounts,
  });

  if (!accounts) {
    if (!isError) return <p role="status" className="mb-4 text-sm text-muted">Checking for unclassified accounts…</p>;
    return (
      <Alert variant="warning" className="mb-4">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <span>Couldn&apos;t check for unclassified accounts.</span>
          <Button variant="secondary" onClick={() => refetch()} className="shrink-0">Retry account check</Button>
        </div>
      </Alert>
    );
  }
  if (accounts.length === 0 && !isReviewing) return null;

  return (
    <>
      {accounts.length > 0 && (
        <Alert variant="info" className="mb-4">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <p className="font-medium">{countOf(accounts.length)} {accounts.length === 1 ? "is" : "are"} unclassified.</p>
              <p className="text-sm">Say what each one is, for example a bank account, a credit card or a loan.</p>
            </div>
            <Button onClick={() => setIsReviewing(true)} className="shrink-0">
              Review {countOf(accounts.length)}
            </Button>
          </div>
        </Alert>
      )}
      {isReviewing && <ConfirmNaturesDialog accounts={accounts} onClose={() => setIsReviewing(false)} />}
    </>
  );
}

function ConfirmNaturesDialog({ accounts, onClose }: { accounts: Account[]; onClose: () => void }) {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [changed, setChanged] = useState<Record<string, AccountNature | "">>({});
  const [failures, setFailures] = useState<Record<string, string>>({});
  const [summary, setSummary] = useState<string | null>(null);
  const [isSaving, setIsSaving] = useState(false);

  const choiceOf = (account: Account) => changed[account.id] ?? preselectedNature(account);
  const chosen = accounts.flatMap((account) => {
    const nature = choiceOf(account);
    return nature ? [{ id: account.id, nature }] : [];
  });

  const confirmChosen = async () => {
    setIsSaving(true);
    setFailures({});
    setSummary(null);
    const failed: Record<string, string> = {};
    for (const { id, nature } of chosen) {
      try {
        await apiOperation("update_account_accounts__account_id__put", { path: { account_id: id }, body: { nature } });
      } catch (err) {
        failed[id] = err instanceof Error ? err.message : "Could not save";
      }
    }
    await queryClient.invalidateQueries({ queryKey: ["accounts"] });
    setIsSaving(false);

    const failedCount = Object.keys(failed).length;
    const savedCount = chosen.length - failedCount;
    if (failedCount === 0) {
      showToast(`${countOf(savedCount)} confirmed`, "success");
      onClose();
      return;
    }
    setFailures(failed);
    setSummary(`${savedCount} confirmed, ${failedCount} not saved. Check the errors and try again.`);
  };

  return (
    <DetailDialog isOpen onClose={onClose} title="What are these accounts?" maxWidth="max-w-2xl">
      {accounts.length === 0 ? (
        <p className="text-sm text-muted">Every account is classified.</p>
      ) : (
        <div className="space-y-4">
          <p className="text-sm text-muted">
            Check each suggestion. Nothing is saved until you confirm. Accounts left at &quot;Not sure yet&quot; stay
            unclassified.
          </p>
          {summary && <Alert variant="error">{summary}</Alert>}
          <ul className="divide-y divide-[var(--border)]">
            {accounts.map((account) => (
              <li key={account.id} className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0 flex-1">
                  <p className="break-words font-medium">{account.name}</p>
                  <div className="flex flex-wrap items-center gap-2 text-xs text-muted">
                    <Badge variant="muted">{account.type}</Badge>
                    <span>{account.currency}</span>
                    {!account.is_active && <span>Inactive</span>}
                    {account.suggested_nature && <span>Suggested</span>}
                  </div>
                </div>
                <div className="w-full sm:w-72">
                  <NatureSelect
                    accountType={account.type}
                    aria-label={`What is ${account.name}?`}
                    value={choiceOf(account)}
                    disabled={isSaving}
                    onChange={(event) =>
                      setChanged((current) => ({ ...current, [account.id]: event.target.value as AccountNature | "" }))
                    }
                  />
                  {failures[account.id] && <p className="mt-1 text-sm text-[var(--error)]">{failures[account.id]}</p>}
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="flex gap-3 pt-4">
        <button type="button" onClick={onClose} className="btn-secondary flex-1">Close</button>
        {accounts.length > 0 && (
          <Button onClick={confirmChosen} disabled={isSaving || chosen.length === 0} className="flex-1">
            {isSaving ? "Saving..." : `Confirm ${countOf(chosen.length)}`}
          </Button>
        )}
      </div>
    </DetailDialog>
  );
}
