/**
 * Identity conformance suite, TypeScript runner.
 *
 * Replays each language-neutral scenario in `fixtures/identity/conformance/`
 * (written by Python's `scripts/emit_identity_conformance.py`) against a fresh
 * store and compares the normalized state with the scenario's `expect`. The
 * normalization matches Python's `goldenmatch.identity._conformance.snapshot`:
 * entities relabeled E1, E2... in audit-log order, timestamps and database ids
 * dropped, floats rounded to 6 places. Design:
 * docs/superpowers/specs/2026-12-15-identity-transition-core-design.md §4.
 *
 * A scenario TS deliberately does not support carries `"ts": {"not_ported": ...}`.
 * Those are run as expected failures, so a scenario that starts passing fails the
 * suite until its declaration is removed.
 */
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { pairKey } from "../../src/core/cluster.js";
import { sealAuditLog, verifyAuditChain } from "../../src/core/identity/audit.js";
import { InMemoryIdentityStore } from "../../src/core/identity/in-memory-store.js";
import { mediateConflict } from "../../src/core/identity/mediation.js";
import { claimRecord, manualMerge, manualSplit } from "../../src/core/identity/query.js";
import { resolveClusters } from "../../src/core/identity/resolve.js";
import type { EdgeKind, IdentityStore } from "../../src/core/identity/types.js";
import type { ClusterInfo, PairKey, Row } from "../../src/core/types.js";
import { SqliteIdentityStore } from "../../src/node/identity/sqlite-store.js";
import { enableIdentityWasm } from "../../src/core/identityWasm.js";

// resolveClusters decides through identity-core (the same Rust rule Python's
// native path runs); there is no TS fallback.
enableIdentityWasm();

const DIR = join(__dirname, "fixtures", "identity", "conformance");

interface ClusterSpec {
  members: number[];
  confidence?: number;
  pair_scores?: [number, number, number][];
  bottleneck_pair?: [number, number];
}
interface ResolveOptions {
  source_pk_col?: string | null;
  source?: string;
  dataset?: string;
  matchkey_name?: string;
  emit_singletons?: boolean;
  weak_confidence_threshold?: number;
  deterministic_merge_keys?: string[];
  field_strategies?: Record<string, unknown>;
}
// One op of a scenario. Ops name entities by label ("E1") and events by
// audit-log position, both resolved against the store as it stands then.
type Op = { op: string; [key: string]: unknown };
interface Scenario {
  scenario: string;
  rule: string;
  ops: Op[];
  ts?: { not_ported: string };
  expect: { summaries: unknown[]; state: unknown };
}

const VOLATILE = new Set([
  "recorded_at", "created_at", "updated_at", "first_seen_at", "last_seen_at",
  "event_id", "edge_id", "seal_id", "entry_hash", "at",
  "root_hash", "prev_root", "prev_seal_id",
]);
const EVENT_ID_KEYS = new Set(["previous_claim_id", "last_event_id"]);
const EVENT_ID_LIST_KEYS = new Set(["content_mismatches"]);
const MEDIATION_PREFIX = "mediation:";
const EDGE_KINDS: EdgeKind[] = [
  "same_as", "possible_same_as", "conflicts_with", "derived_from", "mediation_verdict",
];

/** camelCase keys -> snake_case, recursively: TS results in the fixture's wire form. */
function snake(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(snake);
  if (v !== null && typeof v === "object" && !(v instanceof Date)) {
    return Object.fromEntries(
      Object.entries(v).map(([k, x]) => [k.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`), snake(x)]),
    );
  }
  return v;
}

async function applyResolve(store: IdentityStore, op: Op): Promise<Record<string, number>> {
  const opts = (op.options ?? {}) as ResolveOptions;
  if (opts.deterministic_merge_keys !== undefined || opts.field_strategies !== undefined) {
    throw new Error("resolveClusters has no deterministic_merge_keys / field_strategies");
  }
  const source = opts.source ?? "s";
  const rows: Row[] = (op.rows as Record<string, unknown>[]).map((r, i) => ({
    ...r, __row_id__: i, __source__: source,
  }));
  const clusters = new Map<number, ClusterInfo>();
  (op.clusters as ClusterSpec[]).forEach((c, cid) => {
    const scores = new Map<PairKey, number>();
    for (const [a, b, s] of c.pair_scores ?? []) scores.set(pairKey(a, b), s);
    clusters.set(cid, {
      members: c.members,
      size: c.members.length,
      oversized: false,
      pairScores: scores,
      confidence: c.confidence ?? 1,
      bottleneckPair: c.bottleneck_pair ?? null,
      clusterQuality: "strong",
    });
  });
  const s = await resolveClusters({
    clusters,
    rows,
    store,
    runName: op.run as string,
    matchkeyName: opts.matchkey_name ?? "identity",
    dataset: opts.dataset ?? null,
    sourcePkCol: opts.source_pk_col === undefined ? null : opts.source_pk_col,
    emitSingletons: opts.emit_singletons ?? true,
    weakConfidenceThreshold: opts.weak_confidence_threshold ?? 0.6,
  });
  return {
    created: s.created,
    absorbed_records: s.absorbedRecords,
    merged: s.merged,
    split: s.split,
    edges_added: s.edgesAdded,
    events_emitted: s.eventsEmitted,
    records_upserted: s.recordsUpserted,
    conflicts_flagged: s.conflictsFlagged,
    relationships_added: s.relationshipsAdded,
    relationships_deleted: s.relationshipsDeleted,
    deterministic_merged: s.deterministicMerged,
  };
}

async function entity(store: IdentityStore, label: unknown): Promise<string> {
  for (const [eid, l] of await labelsOf(store)) if (l === label) return eid;
  throw new Error(`no entity labeled ${String(label)} in the store`);
}

const OPS: Record<string, (store: IdentityStore, op: Op) => Promise<unknown>> = {
  resolve: applyResolve,
  manual_merge: async (store, op) => manualMerge(
    store, await entity(store, op.keep), await entity(store, op.absorb),
    { ...(op.reason ? { reason: op.reason as string } : {}), ...(op.actor ? { actor: op.actor as string } : {}) },
  ),
  manual_split: async (store, op) => manualSplit(
    store, await entity(store, op.entity), op.records as string[],
    { ...(op.reason ? { reason: op.reason as string } : {}), ...(op.actor ? { actor: op.actor as string } : {}) },
  ),
  claim: async (store, op) => claimRecord(
    store, await entity(store, op.entity), op.record as string,
    { ...(op.reason ? { reason: op.reason as string } : {}), ...(op.actor ? { actor: op.actor as string } : {}) },
  ),
  mediate: async (store, op) => mediateConflict(
    store, op.record_a as string, op.record_b as string, op.resolution as string,
    {
      ...(op.steward ? { steward: op.steward as string } : {}),
      ...(op.reason ? { reason: op.reason as string } : {}),
      apply: (op.apply as boolean | undefined) ?? true,
    },
  ),
  seal: async (store, op) => sealAuditLog(store, { actor: (op.actor as string | undefined) ?? null }),
  verify: async (store) => verifyAuditChain(store),
  add_edge: async (store, op) => {
    await store.addEdge({
      edgeId: null,
      entityId: await entity(store, op.entity),
      recordAId: op.record_a as string,
      recordBId: op.record_b as string,
      kind: op.kind as EdgeKind,
      score: (op.score as number | undefined) ?? null,
      matchkeyName: null,
      fieldScores: null,
      negativeEvidence: null,
      controllerSnapshot: null,
      runName: op.run as string,
      dataset: null,
      recordedAt: new Date(),
    });
    return {};
  },
};

async function allNodes(store: IdentityStore) {
  const nodes = new Map<string, Awaited<ReturnType<IdentityStore["listIdentities"]>>[number]>();
  for (let offset = 0; ; offset += 1000) {
    const page = await store.listIdentities({ limit: 1000, offset });
    for (const n of page) nodes.set(n.entityId, n);
    if (page.length < 1000) return nodes;
  }
}

/** Entity id -> `E<n>`: audit-log order, then unlogged entities by first record. */
async function labelsOf(store: IdentityStore): Promise<Map<string, string>> {
  const labels = new Map<string, string>();
  for (const ev of await store.exportAuditLog()) {
    if (!labels.has(ev.entityId)) labels.set(ev.entityId, `E${labels.size + 1}`);
  }
  const first = new Map<string, string>();
  for (const eid of (await allNodes(store)).keys()) {
    if (labels.has(eid)) continue;
    const recs = (await store.getRecordsForEntity(eid)).map((r) => r.recordId).sort();
    first.set(eid, recs[0] ?? "");
  }
  const unseen = [...first.keys()].sort((x, y) => {
    const kx = `${first.get(x)}\u0000${x}`, ky = `${first.get(y)}\u0000${y}`;
    return kx < ky ? -1 : kx > ky ? 1 : 0;
  });
  for (const e of unseen) labels.set(e, `E${labels.size + 1}`);
  return labels;
}

/** Python's `_normalizer`, in TypeScript. Takes snake_case input. */
async function normalizer(store: IdentityStore): Promise<(v: unknown, key?: string) => unknown> {
  const labels = await labelsOf(store);
  const events = await store.exportAuditLog();
  const positions = new Map<unknown, string>(events.map((ev, i) => [ev.eventId, `#${i}`]));
  const mediationRuns = new Map<string, string>();
  const runNames: (string | null | undefined)[] = events.map((ev) => ev.runName);
  for (const kind of EDGE_KINDS) for (const e of await store.edgesByKind(kind)) runNames.push(e.runName);
  for (const rn of runNames) {
    if (rn && rn.startsWith(MEDIATION_PREFIX) && !mediationRuns.has(rn)) {
      mediationRuns.set(rn, `mediation#${mediationRuns.size + 1}`);
    }
  }
  const norm = (v: unknown, key?: string): unknown => {
    if (key !== undefined && EVENT_ID_KEYS.has(key) && v !== null && v !== undefined) {
      return positions.get(v) ?? "#?";
    }
    if (key !== undefined && EVENT_ID_LIST_KEYS.has(key) && Array.isArray(v)) {
      return v.map((x) => positions.get(x) ?? "#?");
    }
    if (typeof v === "string") return labels.get(v) ?? mediationRuns.get(v) ?? v;
    if (typeof v === "number") return Number.isInteger(v) ? v : Math.round(v * 1e6) / 1e6;
    if (Array.isArray(v)) return v.map((x) => norm(x));
    if (v instanceof Date) return v;
    if (v !== null && typeof v === "object") {
      const out: Record<string, unknown> = {};
      for (const [k, x] of Object.entries(v)) {
        if (VOLATILE.has(k)) continue;
        out[String(norm(k))] = norm(x, k);
      }
      return out;
    }
    return v ?? null;
  };
  return norm;
}

/** Python's `snapshot`, in TypeScript. Keys are snake_case to match the fixture. */
async function snapshot(store: IdentityStore): Promise<unknown> {
  const events = await store.exportAuditLog();
  const nodes = await allNodes(store);
  const labels = await labelsOf(store);
  const norm = await normalizer(store);

  const entities: Record<string, unknown> = {};
  for (const [eid, n] of nodes) {
    entities[labels.get(eid)!] = {
      status: n.status,
      merged_into: norm(n.mergedInto ?? null),
      records: (await store.getRecordsForEntity(eid)).map((r) => r.recordId).sort(),
      golden_record: norm(n.goldenRecord ?? null),
    };
  }

  const edges: unknown[][] = [];
  for (const kind of EDGE_KINDS) {
    for (const e of await store.edgesByKind(kind)) {
      edges.push([
        labels.get(e.entityId) ?? e.entityId, e.recordAId, e.recordBId, e.kind,
        norm(e.runName ?? null), norm(e.score ?? null), norm(e.negativeEvidence ?? null),
        e.actor ?? null, norm(e.trust ?? null),
      ]);
    }
  }
  const key = (r: unknown[]) => r.map((x) => (x === null ? "None" : typeof x === "object" ? JSON.stringify(x) : String(x)));
  edges.sort((a, b) => {
    const ka = key(a), kb = key(b);
    for (let i = 0; i < ka.length; i++) if (ka[i] !== kb[i]) return ka[i]! < kb[i]! ? -1 : 1;
    return 0;
  });

  const claim = (ev: (typeof events)[number]) => {
    const out: Record<string, unknown> = {};
    if (ev.trust !== null && ev.trust !== undefined) out.trust = ev.trust;
    if (ev.claimType) out.claim_type = ev.claimType;
    if (ev.evidenceRef) out.evidence_ref = ev.evidenceRef;
    if (ev.previousClaimId !== null && ev.previousClaimId !== undefined) out.previous_claim_id = ev.previousClaimId;
    return norm(out);
  };

  return {
    entities,
    events: events.map((ev) => [
      labels.get(ev.entityId) ?? ev.entityId, ev.kind, norm(ev.runName ?? null), ev.actor ?? null,
      norm(ev.payload ?? null), claim(ev),
    ]),
    edges,
  };
}

async function run(scenario: Scenario, store: IdentityStore) {
  if (scenario.ops.length === 0) throw new Error(`${scenario.scenario} has no ops`);
  const results: unknown[] = [];
  for (const op of scenario.ops) {
    const handler = OPS[op.op];
    if (handler === undefined) throw new Error(`no TypeScript handler for op ${op.op}`);
    results.push(snake(await handler(store, op)));
  }
  const norm = await normalizer(store);
  return { summaries: results.map((r) => norm(r)), state: await snapshot(store) };
}

const index = JSON.parse(readFileSync(join(DIR, "index.json"), "utf8")) as { scenarios: string[] };
const load = (name: string) => JSON.parse(readFileSync(join(DIR, `${name}.json`), "utf8")) as Scenario;

it("the index lists every scenario file, and there are enough to mean something", () => {
  const onDisk = readdirSync(DIR).filter((f) => f.endsWith(".json") && f !== "index.json").map((f) => f.slice(0, -5));
  expect(index.scenarios.length).toBeGreaterThanOrEqual(12);
  expect(new Set(onDisk)).toEqual(new Set(index.scenarios));
});

const backends: [string, () => Promise<{ store: IdentityStore; done: () => Promise<void> }>][] = [
  ["in-memory", async () => ({ store: new InMemoryIdentityStore(), done: async () => {} })],
  ["sqlite", async () => {
    const dir = mkdtempSync(join(tmpdir(), "gm-conformance-"));
    const store = await SqliteIdentityStore.open({ path: join(dir, "identity.db") });
    return { store, done: async () => { await store.close(); rmSync(dir, { recursive: true, force: true }); } };
  }],
];

for (const [backend, open] of backends) {
  describe(`identity conformance (${backend})`, () => {
    for (const name of index.scenarios) {
      const scenario = load(name);
      const check = async () => {
        const { store, done } = await open();
        try {
          const actual = await run(scenario, store);
          expect(actual.summaries, `${name}: summaries`).toEqual(scenario.expect.summaries);
          expect(actual.state, `${name}: ${scenario.rule}`).toEqual(scenario.expect.state);
        } finally {
          await done();
        }
      };
      if (scenario.ts?.not_ported) it.fails(`${name} (not ported: ${scenario.ts.not_ported})`, check);
      else it(name, check);
    }
  });
}
