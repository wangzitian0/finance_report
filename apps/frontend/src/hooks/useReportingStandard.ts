import { useApiQuery } from "@/hooks/useApiQuery";
import type { PersonalReportingFrameworkId } from "@/lib/types";

export const REPORTING_STANDARD_QUERY_KEY = ["user-settings", "reporting-standard"] as const;

/** The one reporting standard of the user. `null` while it loads, or when it cannot be read. */
export function useReportingStandard(): { standard: PersonalReportingFrameworkId | null; loading: boolean } {
  const query = useApiQuery(
    REPORTING_STANDARD_QUERY_KEY,
    "get_reporting_standard_users_me_settings_reporting_standard_get",
    {},
  );
  return { standard: query.data?.reporting_standard ?? null, loading: query.isLoading };
}
