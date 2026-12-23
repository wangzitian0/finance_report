import Link from "next/link";

/** The accounts that nobody has classified, so whether they are cash is open. Nothing when there are none. */
export function UnconfirmedCashAccounts({ names }: { names?: readonly string[] }) {
  if (!names?.length) return null;
  return (
    <p className="mt-2 text-xs text-[var(--warning)]">
      It is not confirmed which of these accounts are cash: {names.join(", ")}.{" "}
      <Link href="/settings?tab=accounts" className="underline">Set their nature</Link>
    </p>
  );
}
