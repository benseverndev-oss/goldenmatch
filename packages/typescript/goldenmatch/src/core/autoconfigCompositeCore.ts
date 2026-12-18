/**
 * autoconfigCompositeCore.ts — the composite identity matchkeys (migration M5).
 * Edge-safe: no `node:` imports.
 *
 * Python's `build_matchkeys` ORs in composite exact matchkeys after its
 * single-field exact keys, and the decision is owned by `autoconfig-core`
 * (`src/composite.rs`, `decide_composite_matchkeys`):
 *
 * - `exact_identity`: the two highest-cardinality `name` columns plus every
 *   `date` / `year` column (null rate under 0.3), lowercased and stripped, when
 *   both exist.
 * - `phonetic_identity`: the same names with `soundex`, anchored on the date
 *   columns that are specific (#510): at least 150 distinct values on the rows
 *   auto-config sees, or a cardinality ratio of at least 0.2 with no rows.
 * - `exact_identity_name`: the two highest-cardinality columns whose NAME says
 *   person name (`classifyByName`), plus the dates, when that set differs from
 *   the cardinality pick.
 *
 * With the opt-in wasm backend registered (`enableAutoconfigWasm()`, D4) the
 * decision runs in the core; otherwise the pure-TS port below runs. Both are
 * pinned to the pure-Python reference by the core's golden vectors
 * (`tests/parity/autoconfig-composite-core.parity.test.ts`).
 *
 * The host measures, the core decides: the only fact read from the rows is
 * each date column's distinct count (nulls count as one value, Polars
 * `n_unique` semantics), which crosses as `anchor_n_unique`.
 */
import type { MatchkeyConfig, Row } from "./types.js";
import { makeMatchkeyConfig, makeMatchkeyField } from "./types.js";
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { classifyByName } from "./classifyByName.js";

/** One column, in the core's `CompositeColumn` wire shape (snake_case). */
export interface CompositeColumn {
  name: string;
  col_type: string;
  null_rate: number;
  cardinality_ratio: number;
  anchor_n_unique: number | null;
}

export interface CompositeMatchkeyOut {
  name: string;
  type: string;
  fields: { field: string; transforms: string[] }[];
}

/** Kernel calls made in this process (the parity test asserts they move). */
export const compositeCoreCalls = { decideCompositeMatchkeys: 0 };

export function resetCompositeCoreCalls(): void {
  compositeCoreCalls.decideCompositeMatchkeys = 0;
}

const MAX_NULL_RATE = 0.3;
const ANCHOR_MIN_DISTINCT = 150;
const ANCHOR_MIN_RATIO = 0.2;
const LS = ["lowercase", "strip"];
const LSS = ["lowercase", "strip", "soundex"];

/** Python `sorted(..., key=cardinality_ratio, reverse=True)[:2]` (stable). */
function topTwo(cols: CompositeColumn[]): CompositeColumn[] {
  return cols
    .map((c, i) => [c, i] as const)
    .sort(([a, ia], [b, ib]) =>
      b.cardinality_ratio > a.cardinality_ratio
        ? 1
        : b.cardinality_ratio < a.cardinality_ratio
          ? -1
          : ia - ib,
    )
    .slice(0, 2)
    .map(([c]) => c);
}

function anchorSpecific(c: CompositeColumn): boolean {
  return c.anchor_n_unique !== null
    ? c.anchor_n_unique >= ANCHOR_MIN_DISTINCT
    : c.cardinality_ratio >= ANCHOR_MIN_RATIO;
}

const fieldsOf = (cols: CompositeColumn[], transforms: string[]) =>
  cols.map((c) => ({ field: c.name, transforms: [...transforms] }));

/** Pure-TS port of `decide_composite_matchkeys` (the npm default path). */
export function decideCompositeMatchkeysPure(
  columns: readonly CompositeColumn[],
): CompositeMatchkeyOut[] {
  const lowNull = columns.filter((c) => c.null_rate < MAX_NULL_RATE);
  const names = topTwo(lowNull.filter((c) => c.col_type === "name"));
  const dates = lowNull.filter((c) => c.col_type === "year" || c.col_type === "date");
  const out: CompositeMatchkeyOut[] = [];
  if (names.length > 0 && dates.length > 0) {
    out.push({
      name: "exact_identity",
      type: "exact",
      fields: fieldsOf([...names, ...dates], LS),
    });
    const anchors = dates.filter(anchorSpecific);
    if (anchors.length > 0) {
      out.push({
        name: "phonetic_identity",
        type: "exact",
        fields: [...fieldsOf(names, LSS), ...fieldsOf(anchors, LS)],
      });
    }
  }
  const patternNames = topTwo(lowNull.filter((c) => classifyByName(c.name) === "name"));
  const key = (cs: CompositeColumn[]) => cs.map((c) => c.name).sort().join("\u0000");
  if (dates.length > 0 && patternNames.length > 0 && key(patternNames) !== key(names)) {
    out.push({
      name: "exact_identity_name",
      type: "exact",
      fields: fieldsOf([...patternNames, ...dates], LS),
    });
  }
  return out;
}

/**
 * The decision, through the wasm core when the opt-in backend is registered
 * (and carries the M5 entry), else the pure-TS port.
 */
export function decideCompositeMatchkeys(
  columns: readonly CompositeColumn[],
): CompositeMatchkeyOut[] {
  const backend = getAutoconfigWasmBackend();
  const finite = columns.every(
    (c) => Number.isFinite(c.null_rate) && Number.isFinite(c.cardinality_ratio),
  );
  if (backend?.decideCompositeMatchkeysJson && finite) {
    compositeCoreCalls.decideCompositeMatchkeys += 1;
    return JSON.parse(
      backend.decideCompositeMatchkeysJson(JSON.stringify({ columns })),
    ) as CompositeMatchkeyOut[];
  }
  return decideCompositeMatchkeysPure(columns);
}

/** Host measurement: distinct values of a column, nulls counted as one value. */
export function columnNUnique(rows: readonly Row[], column: string): number {
  const seen = new Set<string>();
  let sawNull = false;
  for (const r of rows) {
    const v = (r as Record<string, unknown>)[column];
    if (v === null || v === undefined) sawNull = true;
    else seen.add(String(v));
  }
  return seen.size + (sawNull ? 1 : 0);
}

/** Build the composite matchkeys for profiled columns, as TS `MatchkeyConfig`s. */
export function buildCompositeMatchkeys(
  columns: readonly Omit<CompositeColumn, "anchor_n_unique">[],
  rows: readonly Row[] | null,
): MatchkeyConfig[] {
  const withAnchors: CompositeColumn[] = columns.map((c) => ({
    ...c,
    anchor_n_unique:
      rows !== null && (c.col_type === "date" || c.col_type === "year")
        ? columnNUnique(rows, c.name)
        : null,
  }));
  return decideCompositeMatchkeys(withAnchors).map((mk) =>
    makeMatchkeyConfig({
      name: mk.name,
      type: "exact",
      fields: mk.fields.map((f) =>
        // TS stamps scorer/weight on exact fields (see buildExactMatchkeys).
        makeMatchkeyField({ field: f.field, transforms: [...f.transforms], scorer: "exact", weight: 1.0 }),
      ),
    }),
  );
}
