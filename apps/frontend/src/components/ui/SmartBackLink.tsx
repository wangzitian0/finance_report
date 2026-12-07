"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import type { ReactNode } from "react";
import { ChevronLeft } from "lucide-react";

import {
  ATTENTION_RETURN_HREF,
  ATTENTION_RETURN_LABEL,
  isAttentionOrigin,
} from "@/lib/workflow/attentionNavigation";

export function BackLink({ href = "/upload", children }: { href?: string; children: ReactNode }) {
  const searchParams = useSearchParams();
  const attentionOrigin = isAttentionOrigin(searchParams);
  const rawReturnTo = searchParams?.get("return_to")?.trim() ?? "";
  const safeReturnTo = rawReturnTo.startsWith("/") && !rawReturnTo.startsWith("//") ? rawReturnTo : null;
  const targetHref = attentionOrigin ? ATTENTION_RETURN_HREF : (safeReturnTo ?? href);
  const label = attentionOrigin
    ? ATTENTION_RETURN_LABEL
    : safeReturnTo?.includes("/statements/")
      ? "Back to Statement Review"
      : children;

  return (
    <Link href={targetHref} className="min-h-8 inline-flex items-center gap-1 py-1 text-sm text-muted hover:text-[var(--foreground)]">
      <ChevronLeft className="h-4 w-4" aria-hidden="true" />
      {label}
    </Link>
  );
}

export function AuditBackLink() {
  return <BackLink href="/audit">Back to Audit</BackLink>;
}
