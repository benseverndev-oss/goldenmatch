#!/usr/bin/env node
/**
 * bench_default_routing.mjs — cost of the batteries default (goldenflow-core via
 * the embedded wasm) against the pure-TS default it replaced, on the BUILT
 * package (`pnpm build` first). Every sample is a FRESH node process, so cold
 * import and the first call's lazy wasm compile are measured, not hidden by a
 * warm module cache.
 *
 *   node scripts/bench_default_routing.mjs [runs=7] [zeroConfigRows=10000,100000] [values=10000,1000000] [transforms=phone_digits,date_iso8601,soundex,extract_year]
 *
 * `GOLDENFLOW_BENCH_BEFORE=<path/to/index.js>` replaces the `before` arm with
 * another build's batteries entry (e.g. a saved copy of dist/ from the base
 * commit), so a kernel-marshaling change is measured before/after on the same
 * harness. Transforms: phone_digits, date_iso8601, soundex, extract_year,
 * null_standardize, strip_titles.
 *
 * Arms:
 *   before  dist/core/index.js  the pure-TS path (the old `goldenflow` entry was
 *                               exactly `export * from "./core/index.js"`)
 *   after   dist/index.js       the batteries entry, kernel registered at import
 *
 * Per arm and process: cold import ms; a zero-config `transformDf` over a
 * person-ish table (name / email / phone / date / zip / state columns) at each
 * zeroConfigRows size; and single-transform configs (phone_digits,
 * date_iso8601, soundex, extract_year) over one column at each `values` size.
 * Each workload reports its first call (includes the wasm compile in `after`)
 * and the median of 3 warm calls, plus a hash of the output rows + manifest
 * minus wall-clock fields. Prints medians across processes and fails if the two
 * arms' outputs differ. Fixtures are integer-built (no RNG, no strftime).
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const dist = resolve(dirname(fileURLToPath(import.meta.url)), "../dist");
const RUNS = Number(process.argv[2] ?? 7);
const ZC = (process.argv[3] ?? "10000,100000").split(",").map(Number);
const VALS = (process.argv[4] ?? "10000,1000000").split(",").map(Number);
const SINGLE = (process.argv[5] ?? "phone_digits,date_iso8601,soundex,extract_year").split(",");
const BEFORE = process.env.GOLDENFLOW_BENCH_BEFORE;

const child = (entry) => `
const { createHash } = await import("node:crypto");
const CLOCK = new Set(["timestamp", "createdAt", "created_at", "elapsed", "elapsedMs", "durationMs", "startedAt", "finishedAt"]);
const hash = (r) => createHash("sha256").update(JSON.stringify(r, (k, v) => (CLOCK.has(k) ? undefined : v))).digest("hex").slice(0, 16);
const first = ["John", "jon ", "JANE", "Ana", "Jos\\u00e9", "Robert", "bob", "Maria", "Mr. Lee", "N/A"];
const last = ["Smith", "Doe", "O'Brien", "Garcia", "Lee", "Brown", "Nguyen"];
const pad = (n, w) => String(n).padStart(w, "0");
function phone(i) {
  const a = 200 + (i % 800), b = 100 + ((i * 7) % 900), c = (i * 13) % 10000;
  return ["(" + a + ") " + b + "-" + pad(c, 4), a + "." + b + "." + pad(c, 4), "+1 " + a + " " + b + " " + pad(c, 4), a + "-" + b + "-" + pad(c, 4)][i % 4];
}
function date(i) {
  const y = 1931 + (i % 90), m = 1 + (i % 12), d = 1 + ((i * 3) % 28);
  return [m + "/" + d + "/" + y, y + "-" + pad(m, 2) + "-" + pad(d, 2), pad(d, 2) + "." + pad(m, 2) + "." + y, "Jan " + d + ", " + y, ""][i % 5];
}
function rows(n) {
  const out = [];
  for (let i = 0; i < n; i++) {
    out.push({
      first_name: first[i % first.length], last_name: last[(i * 7) % last.length],
      email: (i % 3 === 0 ? " " : "") + first[i % 8].trim().toLowerCase() + "." + last[i % 7] + i + "@Example.COM",
      phone: phone(i), signup_date: date(i), zip: pad(1000 + (i % 99000), 5), state: ["ma", "Texas", "CA", "new york"][i % 4],
    });
  }
  return out;
}
const t0 = performance.now();
const m = await import(${JSON.stringify(entry)});
const importMs = performance.now() - t0;
const out = { importMs, enabled: m.isWasmEnabled() };
function time(label, fn) {
  let t = performance.now();
  const r = fn();
  out["first:" + label] = performance.now() - t;
  const warm = [];
  for (let i = 0; i < 3; i++) { t = performance.now(); fn(); warm.push(performance.now() - t); }
  warm.sort((a, b) => a - b);
  out["warm:" + label] = warm[1];
  out["hash:" + label] = hash({ rows: r.rows, records: r.manifest.records });
}
for (const n of ${JSON.stringify(ZC)}) {
  const data = rows(n);
  time("zeroconfig" + n, () => new m.TransformEngine().transformDf(data));
}
for (const n of ${JSON.stringify(VALS)}) {
  const ph = [], dt = [], nm = [], nl = [], ti = [];
  const sentinel = ["N/A", " null ", "", "-", "None", "nan"];
  const titles = ["Mr. ", "dr ", "Mrs ", "", "Prof. ", "", ""];
  for (let i = 0; i < n; i++) {
    ph.push({ v: phone(i) }); dt.push({ v: date(i) }); nm.push({ v: last[i % 7] + first[i % 8].trim() });
    nl.push({ v: i % 5 === 0 ? sentinel[i % 6] : first[i % first.length] + " " + last[i % 7] });
    ti.push({ v: titles[i % 7] + first[i % 8].trim() + " " + last[(i * 3) % 7] + " " });
  }
  const cols = { phone_digits: ph, date_iso8601: dt, soundex: nm, extract_year: dt, null_standardize: nl, strip_titles: ti };
  for (const t of ${JSON.stringify(SINGLE)}) {
    const eng = new m.TransformEngine({ transforms: [{ column: "v", ops: [t] }] });
    time(t + n, () => eng.transformDf(cols[t]));
  }
}
process.stdout.write(JSON.stringify(out));
`;

const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
const arms = { before: BEFORE ?? `${dist}/core/index.js`, after: `${dist}/index.js` };
const res = { before: [], after: [] };
for (let i = 0; i < RUNS; i++) {
  for (const [arm, entry] of Object.entries(arms)) {
    const r = spawnSync(process.execPath, ["--input-type=module", "-e", child(entry)], {
      encoding: "utf8",
      maxBuffer: 1 << 26,
    });
    if (r.status !== 0) throw new Error(`${arm}: ${r.stderr}`);
    res[arm].push(JSON.parse(r.stdout));
  }
}
const labels = [
  ...ZC.map((n) => "zeroconfig" + n),
  ...VALS.flatMap((n) => SINGLE.map((t) => t + n)),
];
console.log(`node ${process.version}, ${RUNS} fresh processes per arm, medians in ms`);
const imp = (arm) => median(res[arm].map((x) => x.importMs)).toFixed(1);
console.log(`cold import: before ${imp("before")}  after ${imp("after")}`);
console.log(["workload", "before first", "after first", "before warm", "after warm", "warm delta"].join("\t"));
let same = true;
for (const l of labels) {
  const g = (arm, k) => median(res[arm].map((x) => x[k + ":" + l]));
  const bw = g("before", "warm"), aw = g("after", "warm");
  const pct = (((aw - bw) / bw) * 100).toFixed(1);
  const hs = new Set([...res.before, ...res.after].map((x) => x["hash:" + l]));
  if (hs.size !== 1) same = false;
  console.log(
    [l, g("before", "first").toFixed(1), g("after", "first").toFixed(1), bw.toFixed(1), aw.toFixed(1), `${pct}%`, hs.size === 1 ? "identical" : "OUTPUT DIFFERS"].join("\t"),
  );
}
if (res.before[0].enabled !== (BEFORE !== undefined) || res.after[0].enabled !== true) throw new Error("arms are not what they claim");
process.exit(same ? 0 : 1);
