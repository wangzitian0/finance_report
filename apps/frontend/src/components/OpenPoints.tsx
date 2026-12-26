"use client";

import Link from "next/link";
import { ArrowRight, Bell } from "lucide-react";

import { useOpenPoints } from "@/hooks/useOpenPoints";
import { NEEDS_YOU_HREF, withAttentionSource } from "@/lib/attentionNavigation";
import { countLabel } from "@/lib/statusLabels";
import type { OpenPoint } from "@/lib/types";

/** "1 point is open" / "3 points are open". */
export function openPointsTitle(count: number): string {
  return `${countLabel(count, "point")} ${count === 1 ? "is" : "are"} open`;
}

/**
 * The open points as the server lists them. Each row leads to where the person acts. A page that is about something
 * else shows the `first` ones, and a link to all of them.
 */
export function OpenPointList({ points, first }: { points: readonly OpenPoint[]; first?: number }) {
  return (
    <ul className="divide-y divide-[var(--border)]">
      {points.slice(0, first).map((point, index) => (
        <li key={`${index} ${point.says}`}>
          <Link href={withAttentionSource(point.href)} className="flex items-center justify-between gap-3 px-4 py-2.5 text-sm transition-colors hover:bg-[var(--background-muted)]/50">
            <span className="min-w-0 break-words">{point.says}</span>
            <ArrowRight className="h-4 w-4 flex-shrink-0 text-muted" aria-hidden="true" />
          </Link>
        </li>
      ))}
      {first !== undefined && points.length > first && (
        <li>
          <Link href={NEEDS_YOU_HREF} className="block px-4 py-2.5 text-sm underline">Show all {points.length} open points</Link>
        </li>
      )}
    </ul>
  );
}

/** The bell of the shell: the number of open points. It leads to /audit, Needs you. */
export function OpenPointsBell() {
  const count = useOpenPoints().data?.total ?? 0;
  const label = count > 0 ? openPointsTitle(count) : "Nothing is open";
  return (
    <div className="flex h-11 items-center justify-end px-2">
      <Link href={NEEDS_YOU_HREF} data-testid="open-points-bell" aria-label={label} title={label} className={`relative inline-flex h-9 w-9 items-center justify-center rounded-md border transition-colors ${count > 0 ? "border-status-warning bg-status-warning-muted text-status-warning" : "border-border text-muted hover:bg-surface-muted hover:text-content"}`}>
        <Bell className="h-4 w-4" aria-hidden="true" />
        {count > 0 && <span data-testid="bell-count" className="absolute -right-1 -top-1 inline-flex min-w-[1.25rem] items-center justify-center rounded-full bg-status-error px-1 text-[0.6875rem] font-semibold leading-5 text-content-inverse">{count}</span>}
      </Link>
    </div>
  );
}
