/**
 * Age vs DOB cross-validation profiler.
 * Port of goldencheck/relations/age_validation.py. The per-row scan is the
 * goldencheck-core `age_mismatch` kernel (`checkKernels.ageMismatch`).
 */

import type { TabularData } from "../data.js";
import { isNullish } from "../data.js";
import { type Finding, Severity, makeFinding } from "../types.js";
import type { RelationProfiler } from "../profilers/base.js";
import { ageMismatch } from "../checkKernels.js";

const AGE_EXCLUSIONS = ["stage", "page", "usage", "mileage", "dosage", "voltage"];

function isAgeColumn(name: string): boolean {
  const lower = name.toLowerCase();
  if (!lower.includes("age")) return false;
  return !AGE_EXCLUSIONS.some((exc) => lower.includes(exc));
}

function isDobColumn(name: string): boolean {
  const lower = name.toLowerCase();
  return ["birth", "dob", "born"].some((kw) => lower.includes(kw));
}

const MS_PER_DAY = 86_400_000;
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})/;

/**
 * Days since 1970-01-01 for a DOB value, or null when it is not a date. An ISO
 * `YYYY-MM-DD` prefix is read as that calendar date (Python reads the column
 * with `%Y-%m-%d`); any other `Date`-parseable value uses its UTC day.
 */
function toEpochDays(v: unknown): number | null {
  if (isNullish(v)) return null;
  const s = String(v);
  const m = ISO_DATE.exec(s);
  if (m) {
    const ms = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
  }
  const ms = new Date(s).getTime();
  return Number.isFinite(ms) ? Math.floor(ms / MS_PER_DAY) : null;
}

export class AgeValidationProfiler implements RelationProfiler {
  profile(data: TabularData): Finding[] {
    const findings: Finding[] = [];

    const ageCols = data.columns.filter(isAgeColumn);
    const dobCols = data.columns.filter(isDobColumn);

    if (ageCols.length === 0 || dobCols.length === 0) return findings;

    // Reference date: today's local calendar date, in days since the epoch
    // (Python: `(date.today() - date(1970, 1, 1)).days`).
    const today = new Date();
    const refEpochDays = Math.floor(
      Date.UTC(today.getFullYear(), today.getMonth(), today.getDate()) / MS_PER_DAY,
    );

    for (const ageCol of ageCols) {
      if (!data.isNumeric(ageCol) && data.dtype(ageCol) !== "string") continue;
      const ageVals = data.column(ageCol);
      const n = ageVals.length;
      const actual = new Float64Array(n);
      for (let i = 0; i < n; i++) {
        actual[i] = isNullish(ageVals[i]) ? NaN : Number(ageVals[i]);
      }

      for (const dobCol of dobCols) {
        const dobVals = data.column(dobCol);
        const dobDays = new Int32Array(n);
        const valid = new Uint8Array(n);
        for (let i = 0; i < n; i++) {
          if (!Number.isFinite(actual[i]!)) continue;
          const d = toEpochDays(dobVals[i]);
          if (d === null) continue;
          dobDays[i] = d;
          valid[i] = 1;
        }
        // One kernel call per (age, dob) pair: goldencheck-core `age_mismatch`
        // (wasm when enabled, the pure-TS mirror otherwise).
        const st = ageMismatch(actual, dobDays, valid, refEpochDays);
        const mismatches = st.mismatchCount;
        const sampleAges = st.sampleIndices.map((i) => String(ageVals[i]));

        if (mismatches > 0) {
          findings.push(
            makeFinding({
              severity: Severity.ERROR,
              column: ageCol,
              check: "cross_column",
              message: `${mismatches} row(s) where ${ageCol} doesn't match calculated age from ${dobCol} — values mismatch by more than 2 years`,
              affectedRows: mismatches,
              sampleValues: sampleAges,
              suggestion: `Verify ${ageCol} values against ${dobCol}`,
              confidence: 0.9,
            }),
          );
        }
      }
    }

    return findings;
  }
}
