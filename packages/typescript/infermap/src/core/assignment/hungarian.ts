// Vendored Hungarian / Kuhn-Munkres optimal assignment.
//
// We MINIMIZE a cost matrix. Callers that have a score matrix (higher = better)
// should pass cost = 1 - score, matching the Python infermap convention.
//
// Supports rectangular matrices by padding with a large cost. The returned
// assignment drops any rows/cols whose match touches a padded slot.
//
// Complexity: O(n^3) where n = max(rows, cols).
//
// Deterministic tie-breaking: the algorithm iterates rows/cols in index order,
// so among equally-optimal assignments the shortest-path augmentation always
// makes the same choice (the JV index-order-scan result, not a true
// lexicographic minimum).
//
// Owner: infermap-core::linear_sum_assignment (Rust). When the opt-in WASM
// backend is enabled (enableInfermapWasm), linearSumAssignment routes there;
// the pure-TS port (hungarian-pure.ts) is the classified fallback, conformance-tested against
// the shared oracle assignment_parity.json (the same file the Python pure port
// and the Rust kernel are pinned to) and against the kernel on tie-heavy random
// matrices (tests/parity/infermap-wasm.parity.test.ts).
import { getInfermapBackend } from "../wasm/backend.js";
import { linearSumAssignmentPure } from "./hungarian-pure.js";

export interface AssignmentPair {
  row: number;
  col: number;
  cost: number;
}

// Grow-only scratch buffer for packing the cost matrix: one Float64Array reused
// across calls instead of a fresh 8*rows*cols allocation each time. wasm-bindgen
// copies the view into wasm memory, so reuse is safe.
let _packBuf = new Float64Array(0);

/**
 * Solve the rectangular linear sum assignment problem.
 * Returns one pair per min(rows, cols), minimizing total cost.
 *
 * Routes to the Rust kernel when the WASM backend is enabled, else runs the
 * pure-TS fallback. Both return the same pairs (see the module header).
 */
export function linearSumAssignment(costMatrix: number[][]): AssignmentPair[] {
  const backend = getInfermapBackend();
  if (!backend) return linearSumAssignmentPure(costMatrix);

  const rows = costMatrix.length;
  if (rows === 0) return [];
  const cols = costMatrix[0]!.length;
  if (cols === 0) return [];

  const size = rows * cols;
  if (_packBuf.length < size) _packBuf = new Float64Array(size);
  const flat = _packBuf.subarray(0, size);
  for (let i = 0; i < rows; i++) {
    const row = costMatrix[i]!;
    const base = i * cols;
    // A ragged short row reads `undefined`; NaN keeps it forbidden in the
    // kernel exactly as the pure port's Number.isFinite check does.
    for (let j = 0; j < cols; j++) flat[base + j] = row[j] ?? Number.NaN;
  }
  const out = backend.linearSumAssignment(flat, rows, cols);
  const pairs: AssignmentPair[] = new Array(out.length >> 1);
  for (let k = 0; k < pairs.length; k++) {
    const row = out[2 * k]!;
    const col = out[2 * k + 1]!;
    pairs[k] = { row, col, cost: costMatrix[row]![col]! };
  }
  return pairs;
}

/**
 * Convenience: optimal assignment on a score matrix (higher = better),
 * matching Python infermap.assignment.optimal_assign. Filters by min_confidence
 * and rounds scores to 4 decimal places for parity with scipy output.
 */
export interface ScoreAssignment {
  sourceIdx: number;
  targetIdx: number;
  score: number;
}

export function optimalAssign(
  scoreMatrix: number[][],
  minConfidence = 0.2
): ScoreAssignment[] {
  if (scoreMatrix.length === 0) return [];
  const cols = scoreMatrix[0]?.length ?? 0;
  if (cols === 0) return [];

  const costMatrix = scoreMatrix.map((row) => row.map((s) => 1 - s));
  const pairs = linearSumAssignment(costMatrix);
  const out: ScoreAssignment[] = [];
  for (const { row, col } of pairs) {
    const score = scoreMatrix[row]![col]!;
    if (score >= minConfidence) {
      out.push({
        sourceIdx: row,
        targetIdx: col,
        score: Math.round(score * 10000) / 10000,
      });
    }
  }
  return out;
}
