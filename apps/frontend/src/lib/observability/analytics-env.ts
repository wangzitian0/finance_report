/**
 * C5 (Infra-014): page-view analytics must be configured in deployed, non-preview
 * environments (staging/production). A missing client id there means analytics is
 * silently off — a misconfiguration the app surfaces (server log → observability backend) instead
 * of failing silently, but never by throwing (that would break SSR). Preview
 * (branch-* / preview hosts) and local intentionally have no OpenPanel, so they stay silent.
 *
 * Kept in a plain module (not layout.tsx) because Next.js forbids arbitrary
 * exports from a Layout file.
 */
export function analyticsClientIdMissingInDeployedEnv(
  clientId: string | undefined,
  appUrl: string | undefined,
  environment?: string | undefined,
): boolean {
  if (clientId && clientId.trim()) return false;
  const env = (environment ?? "").trim().toLowerCase();
  if (env === "preview" || env.startsWith("branch-") || env.startsWith("commit-")) {
    return false;
  }
  const url = (appUrl ?? "").trim().toLowerCase();
  if (!url.startsWith("https://") || url.includes("localhost")) return false;
  try {
    const hostname = new URL(url).hostname;
    if (hostname.startsWith("preview") || hostname.includes("-branch-") || hostname.includes(".preview.")) {
      return false;
    }
  } catch {
    return false;
  }
  return true;
}
