/**
 * hartiganDip.ts — Hartigan's dip statistic, the controller's
 * `ScoringProfile.dipStatistic` signal.
 *
 * Line-for-line transcription of Python `goldenmatch/core/_dip.py` (itself a
 * byte-identical port of Hartigan & Hartigan AS 217 as corrected in R
 * `diptest`'s `dip.c`, with `min_is_0 = true`). The controller measures it on
 * the sample's admitted pair scores, as Python's scorer emitter does; the
 * shared core's `scoring_unimodal` verdict and `unimodal_scoring` rule read it.
 * Pinned to Python values by `tests/unit/hartigan-dip.test.ts`.
 *
 * Edge-safe: no `node:` imports.
 */

/** Hartigan's dip of `values`, in `[0, 0.25]`; small means unimodal. Empty,
 *  single-value and all-equal inputs return 0. */
export function hartiganDip(values: readonly number[]): number {
  const xs = [...values].sort((a, b) => a - b);
  const n = xs.length;
  if (n === 0) return 0.0;
  // Carries 2n * dip internally (divided once at the end); min_is_0 floor.
  let dip = 0.0;
  if (n < 2 || xs[n - 1] === xs[0]) return dip / (2 * n);

  const x = [0.0, ...xs]; // x[1..n]
  const mn = new Int32Array(n + 1);
  const mj = new Int32Array(n + 1);
  const gcm = new Int32Array(n + 1);
  const lcm = new Int32Array(n + 1);

  // Convex minorant fit indices.
  mn[1] = 1;
  for (let j = 2; j <= n; j++) {
    mn[j] = j - 1;
    for (;;) {
      const mnj = mn[j]!;
      const mnmnj = mn[mnj]!;
      if (mnj === 1 || (x[j]! - x[mnj]!) * (mnj - mnmnj) < (x[mnj]! - x[mnmnj]!) * (j - mnj)) break;
      mn[j] = mnmnj;
    }
  }
  // Concave majorant fit indices.
  mj[n] = n;
  for (let k = n - 1; k >= 1; k--) {
    mj[k] = k + 1;
    for (;;) {
      const mjk = mj[k]!;
      const mjmjk = mj[mjk]!;
      if (mjk === n || (x[k]! - x[mjk]!) * (mjk - mjmjk) < (x[mjk]! - x[mjmjk]!) * (k - mjk)) break;
      mj[k] = mjmjk;
    }
  }

  let low = 1;
  let high = n;
  for (;;) {
    // GCM change points from HIGH to LOW.
    gcm[1] = high;
    let i = 1;
    while (gcm[i]! > low) {
      gcm[i + 1] = mn[gcm[i]!]!;
      i += 1;
    }
    let ig = i;
    const lGcm = i;
    let ix = ig - 1;

    // LCM change points from LOW to HIGH.
    lcm[1] = low;
    i = 1;
    while (lcm[i]! < high) {
      lcm[i + 1] = mj[lcm[i]!]!;
      i += 1;
    }
    let ih = i;
    const lLcm = i;
    let iv = 2;

    // Largest distance between the GCM and the LCM.
    let d = 0.0;
    if (lGcm !== 2 || lLcm !== 2) {
      for (;;) {
        const gcmix = gcm[ix]!;
        const lcmiv = lcm[iv]!;
        if (gcmix > lcmiv) {
          const gcmi1 = gcm[ix + 1]!;
          const dx =
            lcmiv - gcmi1 + 1 - ((x[lcmiv]! - x[gcmi1]!) * (gcmix - gcmi1)) / (x[gcmix]! - x[gcmi1]!);
          iv += 1;
          if (dx >= d) {
            d = dx;
            ig = ix + 1;
            ih = iv - 1;
          }
        } else {
          const lcmiv1 = lcm[iv - 1]!;
          const dx =
            ((x[gcmix]! - x[lcmiv1]!) * (lcmiv - lcmiv1)) / (x[lcmiv]! - x[lcmiv1]!) - (gcmix - lcmiv1 - 1);
          ix -= 1;
          if (dx >= d) {
            d = dx;
            ig = ix + 1;
            ih = iv;
          }
        }
        if (ix < 1) ix = 1;
        if (iv > lLcm) iv = lLcm;
        if (gcm[ix] === lcm[iv]) break;
      }
    } else {
      d = 0.0;
    }

    if (d < dip) break;

    // Dip for the convex minorant.
    let dipL = 0.0;
    for (let j = ig; j < lGcm; j++) {
      let maxT = 1.0;
      const jb = gcm[j + 1]!;
      const je = gcm[j]!;
      if (je - jb > 1 && x[je] !== x[jb]) {
        const c = (je - jb) / (x[je]! - x[jb]!);
        for (let jj = jb; jj <= je; jj++) {
          const t = jj - jb + 1 - (x[jj]! - x[jb]!) * c;
          if (maxT < t) maxT = t;
        }
      }
      if (dipL < maxT) dipL = maxT;
    }

    // Dip for the concave majorant.
    let dipU = 0.0;
    for (let j = ih; j < lLcm; j++) {
      let maxT = 1.0;
      const jb = lcm[j]!;
      const je = lcm[j + 1]!;
      if (je - jb > 1 && x[je] !== x[jb]) {
        const c = (je - jb) / (x[je]! - x[jb]!);
        for (let jj = jb; jj <= je; jj++) {
          const t = (x[jj]! - x[jb]!) * c - (jj - jb - 1);
          if (maxT < t) maxT = t;
        }
      }
      if (dipU < maxT) dipU = maxT;
    }

    const dipnew = dipU > dipL ? dipU : dipL;
    if (dip < dipnew) dip = dipnew;

    if (low === gcm[ig] && high === lcm[ih]) break;
    low = gcm[ig]!;
    high = lcm[ih]!;
  }
  return dip / (2 * n);
}
