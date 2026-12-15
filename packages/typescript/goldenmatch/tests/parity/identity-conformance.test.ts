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
import { InMemoryIdentityStore } from "../../src/core/identity/in-memory-store.js";
import { resolveClusters } from "../../src/core/identity/resolve.js";
import type { EdgeKind, IdentityStore } from "../../src/core/identity/types.js";
import type { ClusterInfo, PairKey, Row } from "../../src/core/types.js";
import { SqliteIdentityStore } from "../../src/node/identity/sqlite-store.js";

const DIR = join(__dirname, "fixtures", "identity", "conformance");

interface ClusterSpec {
  members: number[];
  confidence?: number;
  pair_scores?: [number, number, number][];
  bottleneck_pair?: [number, number];
}
interface ResolveOp {
  op: "resolve";
  run: string;
  rows: Record<string, unknown>[];
  clusters: ClusterSpec[];
  options: {
    source_pk_col?: string | null;
    source?: string;
    dataset?: string;
    matchkey_name?: string;
    emit_singletons?: boolean;
    weak_confidence_threshold?: number;
  };
}
interface Scenario {
  scenario: string;
  rule: string;
  ops: ResolveOp[];
  ts?: { not_ported: string };
  expect: { summaries: Record<string, number>[]; state: unknown };
}

const VOLATILE = new Set([
  "recorded_at", "created_at", "updated_at", "first_seen_at", "last_seen_at",
  "event_id", "edge_id", "seal_id", "entry_hash",
  "recordedAt", "createdAt", "updatedAt", "firstSeenAt", "lastSeenAt",
  "eventId", "edgeId", "sealId", "entryHash",
]);
const EDGE_KINDS: EdgeKind[] = [
  "same_as", "possible_same_as", "conflicts_with", "derived_from", "mediation_verdict",
];

async function applyResolve(store: IdentityStore, op: ResolveOp): Promise<Record<string, number>> {
  const opts = op.options ?? {};
  const source = opts.source ?? "s";
  const rows: Row[] = op.rows.map((r, i) => ({ ...r, __row_id__: i, __source__: source }));
  const clusters = new Map<number, ClusterInfo>();
  op.clusters.forEach((c, cid) => {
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
    } as ClusterInfo);
  });
  const s = await resolveClusters({
    clusters,
    rows,
    store,
    runName: op.run,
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

/** Python's `snapshot`, in TypeScript. Keys are snake_case to match the fixture. */
async function snapshot(store: IdentityStore): Promise<unknown> {
  const events = await store.exportAuditLog();
  const nodes = new Map<string, Awaited<ReturnType<IdentityStore["listIdentities"]>>[number]>();
  for (let offset = 0; ; offset += 1000) {
    const page = await store.listIdentities({ limit: 1000, offset });
    for (const n of page) nodes.set(n.entityId, n);
    if (page.length < 1000) break;
  }
  const records = new Map<string, string[]>();
  for (const eid of nodes.keys()) {
    records.set(eid, (await store.getRecordsForEntity(eid)).map((r) => r.recordId).sort());
  }

  const labels = new Map<string, string>();
  for (const ev of events) if (!labels.has(ev.entityId)) labels.set(ev.entityId, `E${labels.size + 1}`);
  const unseen = [...nodes.keys()].filter((e) => !labels.has(e));
  unseen.sort((x, y) => {
    const kx = `${records.get(x)?.[0] ?? ""}\u0000${x}`;
    const ky = `${records.get(y)?.[0] ?? ""}\u0000${y}`;
    return kx < ky ? -1 : kx > ky ? 1 : 0;
  });
  for (const e of unseen) labels.set(e, `E${labels.size + 1}`);

  const norm = (v: unknown): unknown => {
    if (typeof v === "string") return labels.get(v) ?? v;
    if (typeof v === "number") return Number.isInteger(v) ? v : Math.round(v * 1e6) / 1e6;
    if (Array.isArray(v)) return v.map(norm);
    if (v instanceof Date) return v;
    if (v !== null && typeof v === "object") {
      const out: Record<string, unknown> = {};
      for (const [k, x] of Object.entries(v)) {
        if (VOLATILE.has(k)) continue;
        out[String(norm(k))] = norm(x);
      }
      return out;
    }
    return v ?? null;
  };

  const entities: Record<string, unknown> = {};
  for (const [eid, n] of nodes) {
    entities[labels.get(eid)!] = {
      status: n.status,
      merged_into: norm(n.mergedInto ?? null),
      records: records.get(eid) ?? [],
      golden_record: norm(n.goldenRecord ?? null),
    };
  }

  const edges: unknown[][] = [];
  for (const kind of EDGE_KINDS) {
    for (const e of await store.edgesByKind(kind)) {
      edges.push([
        labels.get(e.entityId) ?? e.entityId, e.recordAId, e.recordBId, e.kind,
        e.runName ?? null, norm(e.score ?? null), norm(e.negativeEvidence ?? null),
      ]);
    }
  }
  const key = (r: unknown[]) => r.map((x) => (x === null ? "None" : typeof x === "object" ? JSON.stringify(x) : String(x)));
  edges.sort((a, b) => {
    const ka = key(a), kb = key(b);
    for (let i = 0; i < ka.length; i++) if (ka[i] !== kb[i]) return ka[i]! < kb[i]! ? -1 : 1;
    return 0;
  });

  return {
    entities,
    events: events.map((ev) => [
      labels.get(ev.entityId) ?? ev.entityId, ev.kind, ev.runName ?? null, ev.actor ?? null,
      norm(ev.payload ?? null),
    ]),
    edges,
  };
}

async function run(scenario: Scenario, store: IdentityStore) {
  if (scenario.ops.length === 0) throw new Error(`${scenario.scenario} has no ops`);
  const summaries = [];
  for (const op of scenario.ops) {
    if (op.op !== "resolve") throw new Error(`unknown conformance op ${String(op.op)}`);
    summaries.push(await applyResolve(store, op));
  }
  return { summaries, state: await snapshot(store) };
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
