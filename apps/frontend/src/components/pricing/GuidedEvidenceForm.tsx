"use client";

import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/ui";
import { useToast } from "@/components/ui/Toast";
import { apiOperation } from "@/lib/api";
import { formatCurrencyLocale } from "@/lib/audit/money";
import { formatDateDisplay, formatDateInput } from "@/lib/date";
import type {
  ManualValuationBasis,
  ManualValuationComponentType,
  ManualValuationSnapshot,
} from "@/lib/types";

export type EvidenceSourceClass = "esop_rsu_plan" | "property_statement" | "liability_statement";

interface SourceClassConfig {
  value: EvidenceSourceClass;
  label: string;
  componentType: ManualValuationComponentType;
  hint: string;
  defaultBasis: ManualValuationBasis;
}

export const SOURCE_CLASS_CONFIGS: SourceClassConfig[] = [
  { value: "esop_rsu_plan", label: "ESOP / RSU plan", componentType: "rsu", hint: "Restricted equity awards — grant or vesting statements.", defaultBasis: "employer_grant_document" },
  { value: "property_statement", label: "Property statement", componentType: "property_value", hint: "Real estate valuations or appraisals.", defaultBasis: "market_appraisal" },
  { value: "liability_statement", label: "Liability statement", componentType: "other_liability", hint: "Loans, mortgages, or other outstanding balances.", defaultBasis: "bank_statement" },
];

export const VALUATION_BASIS_OPTIONS: Array<{ value: ManualValuationBasis; label: string }> = [
  { value: "market_appraisal", label: "Market appraisal" },
  { value: "broker_statement", label: "Broker statement" },
  { value: "employer_grant_document", label: "Employer grant document" },
  { value: "bank_statement", label: "Bank statement" },
  { value: "government_statement", label: "Government statement" },
  { value: "insurer_statement", label: "Insurer statement" },
  { value: "self_estimate", label: "Self estimate" },
];

function configForSourceClass(value: EvidenceSourceClass): SourceClassConfig {
  return SOURCE_CLASS_CONFIGS.find((config) => config.value === value) ?? SOURCE_CLASS_CONFIGS[0];
}

function sha256HexFallback(bytes: Uint8Array): string {
  const k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const bitLen = bytes.length * 8;
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
  const padded = new Uint8Array(paddedLen);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(paddedLen - 4, bitLen >>> 0, false);
  view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
  const w = new Uint32Array(64);
  const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));
  for (let i = 0; i < paddedLen; i += 64) {
    for (let t = 0; t < 16; t++) w[t] = view.getUint32(i + t * 4, false);
    for (let t = 16; t < 64; t++) {
      const s0 = rotr(w[t - 15], 7) ^ rotr(w[t - 15], 18) ^ (w[t - 15] >>> 3);
      const s1 = rotr(w[t - 2], 17) ^ rotr(w[t - 2], 19) ^ (w[t - 2] >>> 10);
      w[t] = (w[t - 16] + s0 + w[t - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, hh] = h;
    for (let t = 0; t < 64; t++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (hh + S1 + ch + k[t] + w[t]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      hh = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
    h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
  }
  return h.map((v) => v.toString(16).padStart(8, "0")).join("");
}

async function computeFileSha256(file: File): Promise<string> {
  const buf = typeof file.arrayBuffer === "function" ? await file.arrayBuffer() : await new Response(file).arrayBuffer();
  if (typeof globalThis.crypto?.subtle?.digest === "function") {
    const hashBuffer = await globalThis.crypto.subtle.digest("SHA-256", buf);
    return Array.from(new Uint8Array(hashBuffer)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  return sha256HexFallback(new Uint8Array(buf));
}

interface EvidenceFormState {
  source_class: EvidenceSourceClass;
  value: string;
  currency: string;
  as_of_date: string;
  valuation_basis: ManualValuationBasis | "";
  source_label: string;
  source_anchor: string;
  notes: string;
  evidence_sha256?: string;
}

function initialFormState(): EvidenceFormState {
  const defaultClass = SOURCE_CLASS_CONFIGS[0];
  return {
    source_class: defaultClass.value,
    value: "",
    currency: "SGD",
    as_of_date: formatDateInput(new Date()),
    valuation_basis: defaultClass.defaultBasis,
    source_label: "",
    source_anchor: "",
    notes: "",
    evidence_sha256: "",
  };
}

interface FieldErrors {
  value?: string;
  as_of_date?: string;
  valuation_basis?: string;
  source_label?: string;
}

const DECIMAL_STRING_PATTERN = /^-?\d+(\.\d+)?$/;

function isPositiveDecimalString(raw: string): boolean {
  const trimmed = raw.trim();
  return DECIMAL_STRING_PATTERN.test(trimmed) && !trimmed.startsWith("-") && /[1-9]/.test(trimmed);
}

export function validateEvidenceForm(state: EvidenceFormState): { errors: FieldErrors; blockers: string[] } {
  const errors: FieldErrors = {};
  const blockers: string[] = [];
  if (!isPositiveDecimalString(state.value)) {
    errors.value = "Enter a positive numeric amount";
    blockers.push("missing_value");
  }
  if (!state.as_of_date) {
    errors.as_of_date = "As-of date is required";
    blockers.push("missing_as_of_date");
  }
  if (!state.valuation_basis) {
    errors.valuation_basis = "Valuation basis is required";
    blockers.push("missing_valuation_basis");
  }
  if (!state.source_label.trim()) {
    errors.source_label = "Source label is required";
    blockers.push("missing_source_label");
  }
  return { errors, blockers };
}

export default function GuidedEvidenceForm({ initialSourceClass }: { initialSourceClass?: EvidenceSourceClass }) {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [form, setForm] = useState<EvidenceFormState>(() => {
    const base = initialFormState();
    if (!initialSourceClass) return base;
    const config = configForSourceClass(initialSourceClass);
    return { ...base, source_class: config.value, valuation_basis: config.defaultBasis };
  });
  const [submitted, setSubmitted] = useState(false);

  const { errors, blockers } = useMemo(() => validateEvidenceForm(form), [form]);
  const activeConfig = configForSourceClass(form.source_class);

  const { data: snapshotData } = useQuery({
    queryKey: ["valuation-snapshots", "guided-evidence"],
    queryFn: () => apiOperation("list_manual_valuations_pricing_manual_valuations_get", { query: { limit: 10 } }),
  });

  const recentEvidence: ManualValuationSnapshot[] = snapshotData?.items ?? [];

  const createMutation = useMutation({
    mutationFn: () => {
      const sourceLabel = form.source_anchor.trim()
        ? `${form.source_label.trim()} (${form.source_anchor.trim()})`
        : form.source_label.trim();
      return apiOperation("create_manual_valuation_pricing_manual_valuations_post", {
        body: {
          component_type: activeConfig.componentType,
          as_of_date: form.as_of_date,
          value: form.value.trim(),
          currency: form.currency,
          source: sourceLabel,
          valuation_basis: form.valuation_basis || null,
          notes: form.notes.trim() || null,
          ...(form.evidence_sha256 ? { evidence_sha256: form.evidence_sha256 } : {}),
        },
      });
    },
    onSuccess: () => {
      showToast("Evidence saved", "success");
      setSubmitted(false);
      setForm((current) => ({
        ...initialFormState(),
        source_class: current.source_class,
        currency: current.currency,
        valuation_basis: configForSourceClass(current.source_class).defaultBasis,
      }));
      queryClient.invalidateQueries({ queryKey: ["valuation-snapshots"] });
    },
    onError: (err: Error) => {
      showToast(`Failed to save evidence: ${err.message}`, "error");
    },
  });

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    if (blockers.length > 0) return;
    createMutation.mutate();
  };

  const showError = (field: keyof FieldErrors): string | undefined => (submitted ? errors[field] : undefined);

  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <form className="card p-5 grid gap-4" aria-label="Guided evidence form" onSubmit={handleSubmit} noValidate>
        <div>
          <div className="flex items-center gap-2">
            <h2 className="font-semibold">Guided evidence intake</h2>
            <Badge variant="warning" data-testid="manual-trusted-badge">Manual-trusted</Badge>
          </div>
          <p className="text-xs text-muted mt-1">
            Structured evidence with a source anchor. Manually entered values are labelled manual-trusted in reports and the traceability appendix.
          </p>
        </div>

        <div className="grid gap-1">
          <label htmlFor="evidence-source-class" className="text-xs font-medium text-muted">Source class</label>
          <select
            id="evidence-source-class"
            className="input"
            value={form.source_class}
            onChange={(e) => {
              const next = e.target.value as EvidenceSourceClass;
              setForm((c) => ({ ...c, source_class: next, valuation_basis: configForSourceClass(next).defaultBasis }));
            }}
          >
            {SOURCE_CLASS_CONFIGS.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
          </select>
          <p className="text-xs text-muted">{activeConfig.hint}</p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div className="grid gap-1">
            <label htmlFor="evidence-value" className="text-xs font-medium text-muted">Value / amount</label>
            <input
              id="evidence-value"
              inputMode="decimal"
              className="input"
              value={form.value}
              onChange={(e) => setForm((c) => ({ ...c, value: e.target.value }))}
              aria-invalid={Boolean(showError("value"))}
            />
            {showError("value") && <p className="text-xs text-[var(--error)]" role="alert">{errors.value}</p>}
          </div>
          <div className="grid gap-1">
            <label htmlFor="evidence-currency" className="text-xs font-medium text-muted">Currency</label>
            <input
              id="evidence-currency"
              className="input uppercase"
              maxLength={3}
              value={form.currency}
              onChange={(e) => setForm((c) => ({ ...c, currency: e.target.value.toUpperCase() }))}
            />
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div className="grid gap-1">
            <label htmlFor="evidence-as-of" className="text-xs font-medium text-muted">As-of date</label>
            <input
              id="evidence-as-of"
              type="date"
              className="input"
              value={form.as_of_date}
              onChange={(e) => setForm((c) => ({ ...c, as_of_date: e.target.value }))}
              aria-invalid={Boolean(showError("as_of_date"))}
            />
            {showError("as_of_date") && <p className="text-xs text-[var(--error)]" role="alert">{errors.as_of_date}</p>}
          </div>
          <div className="grid gap-1">
            <label htmlFor="evidence-basis" className="text-xs font-medium text-muted">Valuation basis</label>
            <select
              id="evidence-basis"
              className="input"
              value={form.valuation_basis}
              onChange={(e) => setForm((c) => ({ ...c, valuation_basis: e.target.value as ManualValuationBasis | "" }))}
              aria-invalid={Boolean(showError("valuation_basis"))}
            >
              <option value="">Select a basis…</option>
              {VALUATION_BASIS_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
            {showError("valuation_basis") && <p className="text-xs text-[var(--error)]" role="alert">{errors.valuation_basis}</p>}
          </div>
        </div>

        <div className="grid gap-1">
          <label htmlFor="evidence-source-label" className="text-xs font-medium text-muted">Source label</label>
          <input
            id="evidence-source-label"
            className="input"
            placeholder="e.g. Acme RSU grant 2026"
            value={form.source_label}
            onChange={(e) => setForm((c) => ({ ...c, source_label: e.target.value }))}
            aria-invalid={Boolean(showError("source_label"))}
          />
          {showError("source_label") && <p className="text-xs text-[var(--error)]" role="alert">{errors.source_label}</p>}
        </div>

        <div className="grid gap-1">
          <label htmlFor="evidence-source-anchor" className="text-xs font-medium text-muted">Source anchor (optional)</label>
          <input
            id="evidence-source-anchor"
            className="input"
            placeholder="Document reference, page, or URL"
            value={form.source_anchor}
            onChange={(e) => setForm((c) => ({ ...c, source_anchor: e.target.value }))}
          />
        </div>

        <div className="grid gap-1">
          <label htmlFor="evidence-file-upload" className="text-xs font-medium text-muted">Appraisal PDF or image (optional)</label>
          <input
            id="evidence-file-upload"
            data-testid="evidence-file-upload"
            type="file"
            accept="application/pdf,image/*"
            className="input text-xs"
            onChange={async (e) => {
              const file = e.target.files?.[0];
              if (!file) {
                setForm((c) => ({ ...c, evidence_sha256: "" }));
                return;
              }
              const digest = await computeFileSha256(file);
              setForm((c) => ({
                ...c,
                source_anchor: c.source_anchor.trim() ? c.source_anchor : file.name,
                evidence_sha256: digest,
              }));
            }}
          />
          {form.evidence_sha256 && (
            <p className="text-[11px] font-mono text-muted break-all" data-testid="evidence-sha256-preview">
              SHA-256: {form.evidence_sha256}
            </p>
          )}
        </div>

        <div className="grid gap-1">
          <label htmlFor="evidence-notes" className="text-xs font-medium text-muted">Notes (optional)</label>
          <input
            id="evidence-notes"
            className="input"
            value={form.notes}
            onChange={(e) => setForm((c) => ({ ...c, notes: e.target.value }))}
          />
        </div>

        {submitted && blockers.length > 0 && (
          <div className="alert-error" role="alert" data-testid="evidence-readiness-blocker">
            Resolve the highlighted fields before saving. Missing a valuation basis or as-of date blocks report readiness.
          </div>
        )}

        <button type="submit" className="btn-primary" disabled={createMutation.isPending}>
          {createMutation.isPending ? "Saving…" : "Save evidence"}
        </button>
      </form>

      <div className="card p-5" data-testid="recent-evidence-panel">
        <p className="text-xs text-muted uppercase tracking-wide">Recent evidence</p>
        <h2 className="font-semibold mt-1 mb-4">Manually entered records</h2>
        {recentEvidence.length ? (
          <ul className="divide-y divide-[var(--border)]">
            {recentEvidence.map((snapshot) => (
              <li key={snapshot.id} className="py-3 flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="font-medium">{snapshot.source}</span>
                    <Badge variant="warning">Manual-trusted</Badge>
                  </div>
                  <p className="text-xs text-muted mt-0.5">
                    {formatDateDisplay(snapshot.as_of_date)}
                    {snapshot.valuation_basis ? ` · ${snapshot.valuation_basis.replace(/_/g, " ")}` : ""}
                  </p>
                </div>
                <div className="text-right font-semibold">{formatCurrencyLocale(snapshot.value, snapshot.currency)}</div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-sm text-muted">No evidence recorded yet.</p>
        )}
      </div>
    </div>
  );
}
