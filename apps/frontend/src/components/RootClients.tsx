"use client";

import { Component, type ReactNode, useEffect, useState } from "react";
import { OpenPanelComponent } from "@openpanel/nextjs";
import { useRouter, usePathname } from "next/navigation";
import { isAuthenticated } from "@/lib/auth";

export interface AnalyticsProps {
  /**
   * OpenPanel client id. When empty/undefined the whole component is a
   * complete no-op (renders nothing). This is the safety contract that keeps
   * local/preview-without-config inert until OpenPanel onboarding provides a
   * real client id.
   */
  clientId?: string;
  /**
   * OpenPanel API endpoint. Defaults to the self-hosted instance.
   */
  apiUrl?: string;
  /**
   * OpenPanel SDK script URL. Set to the self-hosted instance's script so the
   * SDK loads from our own origin rather than the OpenPanel cloud default.
   * Left unset → the SDK's built-in default is used.
   */
  scriptUrl?: string;
  /**
   * Logical environment name (e.g. "staging", "production", "branch-main").
   * Tagged onto every tracked event via `deployment_environment` so PV and
   * product events align with backend telemetry across promoted images.
   */
  environment?: string;
}

/**
 * Error boundary that SWALLOWS any mount/render error from its children and
 * renders nothing. Analytics must never affect the app: if OpenPanel's SDK
 * throws on mount/render, the page stays completely unaffected.
 */
class AnalyticsErrorBoundary extends Component<
  { children: ReactNode },
  { hasError: boolean }
> {
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError(): { hasError: boolean } {
    // Swallow the error: flip to a render-nothing state. No rethrow.
    return { hasError: true };
  }

  componentDidCatch(): void {
    // Intentionally empty: do not surface or rethrow analytics failures.
  }

  render(): ReactNode {
    if (this.state.hasError) {
      return null;
    }
    return this.props.children;
  }
}

/**
 * Non-blocking, fail-safe analytics wrapper.
 *
 * Guarantees:
 * 1. Config-gate — renders nothing when `clientId` is empty/unset, so the
 *    feature is a complete no-op until a client id is configured.
 * 2. Error boundary — any mount/render error from OpenPanel is caught and
 *    swallowed (renders null, never rethrows, never user-visible).
 * 3. Relies on the SDK's async script load + sendBeacon — render is never
 *    blocked and no tracking call is awaited on a critical path.
 */
function buildGlobalProperties(environment?: string): Record<string, string> {
  return environment
    ? {
        deployment_environment: environment,
        service: "finance-report-frontend",
        source: "frontend",
      }
    : {
        service: "finance-report-frontend",
        source: "frontend",
      };
}

export function Analytics({ clientId, apiUrl, scriptUrl, environment }: AnalyticsProps) {
  // Normalize once: treat whitespace-only values as unset.
  const id = clientId?.trim();
  const resolvedApiUrl = apiUrl?.trim();
  const resolvedScriptUrl = scriptUrl?.trim() || undefined;
  const resolvedEnvironment = environment?.trim() || undefined;

  useEffect(() => {
    if (!id || !resolvedApiUrl || typeof window === "undefined") {
      return;
    }
    try {
      const op = (window as unknown as { op?: (...args: unknown[]) => void }).op;
      op?.("setGlobalProperties", buildGlobalProperties(resolvedEnvironment));
    } catch {
      // Analytics must never affect page rendering.
    }
  }, [id, resolvedApiUrl, resolvedEnvironment]);

  // Config-gate (defense-in-depth): fail closed when clientId or apiUrl is unset.
  if (!id || !resolvedApiUrl) {
    return null;
  }

  return (
    <AnalyticsErrorBoundary>
      <OpenPanelComponent
        clientId={id}
        apiUrl={resolvedApiUrl}
        scriptUrl={resolvedScriptUrl}
        trackScreenViews
        globalProperties={buildGlobalProperties(resolvedEnvironment)}
      />
    </AnalyticsErrorBoundary>
  );
}

const PUBLIC_PATHS = ["/login"];
const AUTH_SESSION_KEY = "finance_user_id";

function isPublicPath(pathname: string) {
    return PUBLIC_PATHS.some((path) => pathname === path || pathname.startsWith(path + "/"));
}

export function AuthGuard({ children }: { children: React.ReactNode }) {
    const router = useRouter();
    const pathname = usePathname();
    const [authorized, setAuthorized] = useState(false);

    useEffect(() => {
        // Check if path is public
        if (isPublicPath(pathname)) {
            setAuthorized(true);
            return;
        }

        // Check auth
        if (!isAuthenticated()) {
            setAuthorized(false);
            router.push("/login");
        } else {
            setAuthorized(true);
        }
    }, [pathname, router]);

    useEffect(() => {
        const handleStorageChange = (e: StorageEvent) => {
            if (e.key !== AUTH_SESSION_KEY) return;

            if (e.newValue === null && !isPublicPath(pathname)) {
                setAuthorized(false);
                router.push("/login");
            } else if (e.newValue !== null && pathname === "/login") {
                router.push("/");
            }
        };

        window.addEventListener("storage", handleStorageChange);
        return () => window.removeEventListener("storage", handleStorageChange);
    }, [pathname, router]);

    if (!authorized && !isPublicPath(pathname)) {
        return (
            <div className="min-h-screen bg-[var(--background)] flex items-center justify-center">
                <div className="animate-pulse space-y-4 w-full max-w-md px-4">
                    <div className="h-8 bg-[var(--background-muted)] rounded w-3/4" />
                    <div className="h-4 bg-[var(--background-muted)] rounded w-full" />
                    <div className="h-4 bg-[var(--background-muted)] rounded w-5/6" />
                    <div className="h-32 bg-[var(--background-muted)] rounded w-full" />
                </div>
            </div>
        );
    }

    return <>{children}</>;
}
