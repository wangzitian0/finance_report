"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import { FRAMEWORK_LABELS } from "@/components/reports/package/shared";
import { useToast } from "@/components/ui/Toast";
import { REPORTING_STANDARD_QUERY_KEY, useReportingStandard } from "@/hooks/useReportingStandard";
import { apiOperation } from "@/lib/api";
import type { PersonalReportingFrameworkId } from "@/lib/types";

/** Chooses the standard that the report package and the cash-flow statement follow. A choice saves at once. */
export function ReportingStandardPanel() {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const { standard, loading } = useReportingStandard();
  const save = useMutation({
    mutationFn: (next: PersonalReportingFrameworkId) =>
      apiOperation("update_reporting_standard_users_me_settings_reporting_standard_put", {
        body: { reporting_standard: next },
      }),
    onSuccess: async (saved) => {
      queryClient.setQueryData(REPORTING_STANDARD_QUERY_KEY, saved);
      // Every report follows the standard. Drop the previews so that none shows under the new label.
      queryClient.removeQueries({ queryKey: ["report-package", "framework"] });
      await queryClient.invalidateQueries();
      showToast("Reporting standard saved", "success");
    },
  });

  return (
    <div className="px-6 pb-6 max-w-3xl">
      {save.error && <div role="alert" className="mb-4 alert-error">{save.error.message}</div>}
      <div className="card p-5">
        <label htmlFor="reporting-standard" className="block font-medium">Reporting standard</label>
        <p className="text-sm text-muted">
          Sets the lines of the report package and the activity of each cash movement, for example where interest paid goes.
        </p>
        <select
          id="reporting-standard"
          className="input mt-3 w-48"
          value={standard ?? ""}
          disabled={loading || standard === null || save.isPending}
          onChange={(event) => save.mutate(event.target.value as PersonalReportingFrameworkId)}
        >
          {standard === null && <option value="">{loading ? "Loading..." : "Not available"}</option>}
          {Object.entries(FRAMEWORK_LABELS).map(([id, label]) => (
            <option key={id} value={id}>{label}</option>
          ))}
        </select>
      </div>
    </div>
  );
}
