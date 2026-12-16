/**
 * Sequence gap detection profiler — detects gaps in sequential integer columns.
 * Port of goldencheck/profilers/sequence_detection.py. The gap signals come
 * from the goldencheck-core `sequence_analysis` kernel (`checkKernels`).
 */

import type { TabularData } from "../data.js";
import { type Finding, Severity, makeFinding } from "../types.js";
import type { Profiler } from "./base.js";
import { sequenceAnalysis } from "../checkKernels.js";

const SEQUENTIAL_THRESHOLD = 0.9;

export class SequenceDetectionProfiler implements Profiler {
  profile(data: TabularData, column: string): Finding[] {
    const findings: Finding[] = [];

    const dt = data.dtype(column);
    if (dt !== "integer") return findings;

    const nums = data.numericValues(column).filter(Number.isInteger);
    // One kernel call for the column (goldencheck-core `sequence_analysis`):
    // wasm when enabled, the pure-TS mirror otherwise.
    const st = sequenceAnalysis(Float64Array.from(nums));
    if (st === null || st.nDiffs === 0) return findings;

    const sequentialRatio = st.unitDiffCount / st.nDiffs;
    const positiveRatio = st.positiveDiffCount / st.nDiffs;

    const isTightSequential = sequentialRatio >= SEQUENTIAL_THRESHOLD;
    const isSortedSequential = positiveRatio >= SEQUENTIAL_THRESHOLD && st.isSorted;

    if (!isTightSequential && !isSortedSequential) return findings;

    const colMin = st.min;
    const colMax = st.max;
    // gapCount is 0 when max - min + 1 <= count (no gaps to report).
    if (st.gapCount === 0) return findings;

    const sampleGaps = st.gapSample;
    findings.push(
      makeFinding({
        severity: Severity.WARNING,
        column,
        check: "sequence_detection",
        message: `Sequence gap detected in column '${column}': ${st.gapCount} missing value(s) in range [${colMin}, ${colMax}]. Gap positions (sample): ${JSON.stringify(sampleGaps)}`,
        affectedRows: st.gapCount,
        sampleValues: sampleGaps.map(String),
        suggestion: "Investigate whether the missing sequence numbers indicate deleted or skipped records",
        confidence: 0.7,
      }),
    );

    return findings;
  }
}
