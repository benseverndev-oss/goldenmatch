/**
 * column.ts — route one column's string cells through a column kernel crossing
 * (`FlowWasmBackend.*Column`), keeping every non-string cell in its slot.
 * Shared by the transforms that cross the boundary once per column instead of
 * once per value (phone_digits, strip_titles, null_standardize). Edge-safe.
 */
import type { ColumnValue } from "../types.js";

/** The string cells of `values` and their slots. `idx` is `null` when every
 * cell is a string (the usual case), so the column crosses as-is. */
function stringCells(values: readonly ColumnValue[]): { strs: string[]; idx: number[] | null } {
  let allStrings = true;
  for (const v of values) {
    if (typeof v !== "string") {
      allStrings = false;
      break;
    }
  }
  if (allStrings) return { strs: values as string[], idx: null };
  const idx: number[] = [];
  const strs: string[] = [];
  values.forEach((v, i) => {
    if (typeof v === "string") {
      idx.push(i);
      strs.push(v);
    }
  });
  return { strs, idx };
}

/** Map the string cells through a string-to-string column kernel. `null` when
 * the kernel declined (a value contains NUL); the caller then runs per value. */
export function mapStringColumn(
  values: readonly ColumnValue[],
  kernel: (strs: string[]) => string[] | null,
): ColumnValue[] | null {
  const { strs, idx } = stringCells(values);
  const res = kernel(strs);
  if (res === null || res.length !== strs.length) return null;
  if (idx === null) return res;
  const out = values.slice();
  for (let k = 0; k < idx.length; k++) out[idx[k]!] = res[k]!;
  return out;
}

/** Null out the string cells a mask kernel flags (`1`); every other cell keeps
 * its own value. `null` when the kernel declined. */
export function nullMaskedColumn(
  values: readonly ColumnValue[],
  kernel: (strs: string[]) => Uint8Array | null,
): ColumnValue[] | null {
  const { strs, idx } = stringCells(values);
  const mask = kernel(strs);
  if (mask === null || mask.length !== strs.length) return null;
  const out = values.slice();
  for (let k = 0; k < mask.length; k++) {
    if (mask[k] === 1) out[idx === null ? k : idx[k]!] = null;
  }
  return out;
}
