// Pure-TS fallback for infermap-core::linear_sum_assignment (see hungarian.ts).
// Its own module so the public barrel never exports it.
import type { AssignmentPair } from "./hungarian.js";

/**
 * Pure-TS fallback: the O(n^3) shortest-path Hungarian, a line-for-line mirror
 * of infermap-core::linear_sum_assignment. Kept out of the public barrel
 * (core/index.ts re-exports hungarian.ts, not this file); the parity tests
 * import it directly.
 */
export function linearSumAssignmentPure(costMatrix: number[][]): AssignmentPair[] {
  const rows = costMatrix.length;
  if (rows === 0) return [];
  const cols = costMatrix[0]!.length;
  if (cols === 0) return [];

  const n = Math.max(rows, cols);
  // Big-M must dominate any real assignment (so padded slots are only taken
  // when forced by the rectangular shape) but stay small enough to preserve
  // double precision during potential updates. 1e18 is too large: 1e18 + 10
  // rounds back to 1e18 and breaks the algorithm. Compute from input scale.
  let maxAbs = 0;
  for (let i = 0; i < rows; i++) {
    const row = costMatrix[i]!;
    for (let j = 0; j < cols; j++) {
      const v = row[j]!;
      if (Number.isFinite(v)) {
        const a = Math.abs(v);
        if (a > maxAbs) maxAbs = a;
      }
    }
  }
  const INF = (maxAbs + 1) * (n + 1) * 4 + 1;

  const c: number[][] = Array.from({ length: n }, (_, i) =>
    Array.from({ length: n }, (_, j) => {
      if (i < rows && j < cols) {
        const row = costMatrix[i]!;
        const v = row[j]!;
        return Number.isFinite(v) ? v : INF;
      }
      return INF;
    })
  );

  // Standard O(n^3) Hungarian with potentials (Kuhn-Munkres, "Jonker-Volgenant-lite").
  // Reference: competitive-programming handbooks; this is the shortest-path variant.
  const u = new Array<number>(n + 1).fill(0);
  const v = new Array<number>(n + 1).fill(0);
  const p = new Array<number>(n + 1).fill(0); // p[j] = row assigned to col j (1-indexed)
  const way = new Array<number>(n + 1).fill(0);

  for (let i = 1; i <= n; i++) {
    p[0] = i;
    let j0 = 0;
    const minv = new Array<number>(n + 1).fill(Infinity);
    const used = new Array<boolean>(n + 1).fill(false);
    do {
      used[j0] = true;
      const i0 = p[j0]!;
      let delta = Infinity;
      let j1 = 0;
      for (let j = 1; j <= n; j++) {
        if (!used[j]) {
          const cur = c[i0 - 1]![j - 1]! - u[i0]! - v[j]!;
          if (cur < minv[j]!) {
            minv[j] = cur;
            way[j] = j0;
          }
          if (minv[j]! < delta) {
            delta = minv[j]!;
            j1 = j;
          }
        }
      }
      for (let j = 0; j <= n; j++) {
        if (used[j]) {
          u[p[j]!] = u[p[j]!]! + delta;
          v[j] = v[j]! - delta;
        } else {
          minv[j] = minv[j]! - delta;
        }
      }
      j0 = j1;
    } while (p[j0] !== 0);
    do {
      const j1 = way[j0]!;
      p[j0] = p[j1]!;
      j0 = j1;
    } while (j0 !== 0);
  }

  // p[j] = row assigned to col j (1-indexed, 0 = dummy)
  const pairs: AssignmentPair[] = [];
  for (let j = 1; j <= n; j++) {
    const i = p[j]! - 1;
    const jj = j - 1;
    if (i >= 0 && i < rows && jj < cols) {
      const cost = costMatrix[i]![jj]!;
      if (Number.isFinite(cost)) {
        pairs.push({ row: i, col: jj, cost });
      }
    }
  }
  pairs.sort((a, b) => a.row - b.row || a.col - b.col);
  return pairs;
}
