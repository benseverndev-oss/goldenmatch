/**
 * resolve.ts -- map run-local clusters to durable identities.
 *
 * Edge-safe port of the Python `goldenmatch/identity/resolve.py` core
 * (dict/Map path). The create / absorb / merge decision is NOT made here: it
 * comes from identity-core (Rust, via identity-wasm), the same rule Python's
 * native path runs, and there is no TS copy of it. Per cluster this module then
 * upserts nodes + records,
 * records SAME_AS evidence edges, emits an idempotent event log, and (when a
 * weak-confidence threshold is set) flags the bottleneck pair as a
 * `conflicts_with` edge.
 *
 * Parity is structural: entity ids come from `newEntityId()` (UUIDs), so the
 * cross-language fixture compares ResolveSummary counts + the record->entity
 * grouping, not literal ids (see tests/parity/resolve-clusters.test.ts).
 *
 * Deferred vs Python (documented, not ported): the postgres bulk fast-path,
 * the SP-A `cluster_frames` path, the legacy content-hash migration candidate,
 * `controllerSnapshot`, and the batch-fingerprint optimization. Distributed /
 * Ray population stays Python-only by design (see CLAUDE.md).
 */
import { pairKey, parsePairKey } from "../cluster.js";
import { recordFingerprint } from "../record-fingerprint.js";
import { newEntityId } from "./new-entity-id.js";
import type { ClusterInfo, PairKey, Row } from "../types.js";
import type { IdentityStore } from "./types.js";
import {
  getIdentityWasmBackend,
  IdentityWasmRequiredError,
  type IdentityWasmBackend,
} from "../identityWasmBackend.js";

export interface ResolveSummary {
  created: number;
  absorbedRecords: number;
  merged: number;
  split: number;
  edgesAdded: number;
  eventsEmitted: number;
  recordsUpserted: number;
  conflictsFlagged: number;
  // semantic-graph: entity-to-entity relationship edges written this run. The TS
  // port does not run the relationship post-pass (Python-only), so it stays 0 --
  // present for cross-language ResolveSummary parity.
  relationshipsAdded: number;
  relationshipsDeleted: number;
  deterministicMerged: number;
}

export interface ResolveOptions {
  readonly clusters: ReadonlyMap<number, ClusterInfo>;
  readonly rows: readonly Row[];
  readonly store: IdentityStore;
  readonly runName?: string;
  readonly matchkeyName?: string | null;
  readonly dataset?: string | null;
  readonly sourcePkCol?: string | null;
  readonly emitSingletons?: boolean;
  readonly weakConfidenceThreshold?: number;
  /** Who made the change, stamped on every event and edge (Python's `actor`). */
  readonly actor?: string;
}

function emptySummary(): ResolveSummary {
  return {
    created: 0,
    absorbedRecords: 0,
    merged: 0,
    split: 0,
    edgesAdded: 0,
    eventsEmitted: 0,
    recordsUpserted: 0,
    conflictsFlagged: 0,
    relationshipsAdded: 0,
    relationshipsDeleted: 0,
    deterministicMerged: 0,
  };
}

function payloadOf(row: Row): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(row)) {
    if (!k.startsWith("__")) out[k] = v;
  }
  return out;
}

/** Most-complete rollup: per column, the longest non-empty string value. */
function goldenFromMembers(
  rows: readonly Row[],
  rowIdToIndex: ReadonlyMap<number, number>,
  members: readonly number[],
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const cols = new Set<string>();
  const memberRows: Row[] = [];
  for (const m of members) {
    const idx = rowIdToIndex.get(m);
    if (idx === undefined) continue;
    const r = rows[idx]!;
    memberRows.push(r);
    for (const k of Object.keys(r)) if (!k.startsWith("__")) cols.add(k);
  }
  for (const col of cols) {
    let best: unknown;
    let bestLen = -1;
    for (const r of memberRows) {
      const v = (r as Record<string, unknown>)[col];
      if (v === null || v === undefined || v === "") continue;
      const len = String(v).length;
      if (len > bestLen) {
        bestLen = len;
        best = v;
      }
    }
    if (bestLen >= 0) out[col] = best;
  }
  return out;
}

/** One cluster's decision, in record and entity ids. */
interface ClusterDecision {
  action: "create" | "absorb" | "merge";
  /** The absorbing entity or merge winner; null for create. */
  entity: string | null;
  /** Merged-away entities, best-ranked first. */
  losers: string[];
  /** The cluster's record ids, in member order. */
  recordIds: string[];
  /** Records this run created, merged or newly absorbed. */
  changed: Set<string>;
  /** The same, in member order (one absorbed_record event each). */
  changedInOrder: string[];
}

const ACTIONS = [null, "create", "absorb", "merge"] as const;

/**
 * Decide every cluster with identity-core. Record and entity ids stay here; the
 * core gets identity-core's integer encoding. An entity the store has no node for
 * ages as younger than every real one, tied with any other such entity.
 */
async function decideAll(
  backend: IdentityWasmBackend,
  clusters: readonly (readonly number[])[],
  rowIdToRecId: ReadonlyMap<number, string>,
  ownerOf: ReadonlyMap<string, string>,
  store: IdentityStore,
  emitSingletons: boolean,
): Promise<(ClusterDecision | null)[]> {
  const offsets = [0];
  const owner: number[] = [];
  const ownedRecord: number[] = [];
  const entities = new Map<string, number>();
  const ownedRecords = new Map<string, number>();
  for (const members of clusters) {
    for (const m of members) {
      const rid = rowIdToRecId.get(m);
      if (rid === undefined) {
        owner.push(-2);
        ownedRecord.push(-1);
        continue;
      }
      const eid = ownerOf.get(rid);
      if (eid === undefined) {
        owner.push(-1);
        ownedRecord.push(-1);
        continue;
      }
      if (!entities.has(eid)) entities.set(eid, entities.size);
      if (!ownedRecords.has(rid)) ownedRecords.set(rid, ownedRecords.size);
      owner.push(entities.get(eid)!);
      ownedRecord.push(ownedRecords.get(rid)!);
    }
    offsets.push(owner.length);
  }

  const names = [...entities.keys()];
  const ages: number[] = [];
  for (const eid of names) {
    const node = await store.getIdentity(eid);
    ages.push(node ? node.createdAt.getTime() : Number.POSITIVE_INFINITY);
  }
  const distinct = [...new Set(ages)].sort((x, y) => x - y);
  const rankOf = new Map(distinct.map((age, i) => [age, i]));
  const ranks = Uint32Array.from(ages, (age) => rankOf.get(age)!);

  const d = backend.decideClusters(
    Uint32Array.from(offsets),
    Int32Array.from(owner),
    Int32Array.from(ownedRecord),
    ranks,
    emitSingletons,
  );
  return clusters.map((members, c) => {
    const action = ACTIONS[d.action[c]!];
    if (action === null || action === undefined) return null;
    const lo = offsets[c]!;
    const recordIds: string[] = [];
    const changedInOrder: string[] = [];
    members.forEach((m, i) => {
      const rid = rowIdToRecId.get(m);
      if (rid === undefined) return;
      recordIds.push(rid);
      if (d.changed[lo + i]) changedInOrder.push(rid);
    });
    const e = d.entity[c]!;
    return {
      action,
      entity: e >= 0 ? names[e]! : null,
      losers: d.losers.slice(d.loserOffsets[c]!, d.loserOffsets[c + 1]!).map((x) => names[x]!),
      recordIds,
      changed: new Set(changedInOrder),
      changedInOrder,
    };
  });
}

export async function resolveClusters(
  opts: ResolveOptions,
): Promise<ResolveSummary> {
  const {
    clusters,
    rows,
    store,
    runName = "",
    matchkeyName = null,
    dataset = null,
    sourcePkCol = null,
    emitSingletons = true,
    weakConfidenceThreshold = 0.6,
    actor = "pipeline",
  } = opts;

  const summary = emptySummary();
  if (rows.length === 0) return summary;

  // 1. row_id -> record_id / source / payload.
  const rowIdToIndex = new Map<number, number>();
  const rowIdToRecId = new Map<number, string>();
  const rowIdToSource = new Map<number, string>();
  const rowIdToPk = new Map<number, string>();
  const rowIdToPayload = new Map<number, Record<string, unknown>>();

  for (let i = 0; i < rows.length; i++) {
    const row = rows[i]!;
    const rawRid = (row as Record<string, unknown>)["__row_id__"];
    if (rawRid === null || rawRid === undefined) continue;
    const rid = Number(rawRid);
    const source = String(
      (row as Record<string, unknown>)["__source__"] ?? "dataframe",
    );
    const payload = payloadOf(row);
    let recId: string;
    let pk: string;
    const pkVal =
      sourcePkCol != null ? (row as Record<string, unknown>)[sourcePkCol] : undefined;
    if (sourcePkCol != null && pkVal !== null && pkVal !== undefined) {
      pk = String(pkVal);
      recId = `${source}:${pk}`;
    } else {
      // The canonical cross-surface content id, as Python's
      // `_record_id_candidates`: "<source>:h1:<first 12 hex of the fingerprint>".
      // It used to be the bare 64-hex fingerprint, so a no-PK record got a
      // different id here than in Python and their identity DBs disagreed.
      const fingerprint = await recordFingerprint({ ...payload, __source__: source });
      recId = `${source}:h1:${fingerprint.slice(0, 12)}`;
      pk = recId.slice(source.length + 1);
    }
    rowIdToIndex.set(rid, i);
    rowIdToRecId.set(rid, recId);
    rowIdToSource.set(rid, source);
    rowIdToPk.set(rid, pk);
    rowIdToPayload.set(rid, payload);
  }

  // 2. Pre-flight: which record_ids already map to an entity.
  const allRecIds = [...new Set(rowIdToRecId.values())];
  const existingById = await store.lookupEntityIds(allRecIds);

  // 3. Decide every cluster through identity-core (the one owner of the
  // create / absorb / merge rule; there is no TS copy), then write the clusters
  // in ascending cluster_id order (matches Python). Decisions read only the
  // pre-flight ownership and ages, never what this run has written, so they can
  // all be made before the first write.
  const backend = getIdentityWasmBackend();
  if (backend === null) throw new IdentityWasmRequiredError();
  const preflight = new Map(existingById);
  const clusterIds = [...clusters.keys()].sort((a, b) => a - b);
  const decisions = await decideAll(
    backend,
    clusterIds.map((id) => clusters.get(id)!.members),
    rowIdToRecId,
    preflight,
    store,
    emitSingletons,
  );
  for (let ci = 0; ci < clusterIds.length; ci++) {
    const decision = decisions[ci];
    if (decision === null || decision === undefined) continue;
    const clusterId = clusterIds[ci]!;
    const info = clusters.get(clusterId)!;
    const members = info.members;
    const size = members.length;
    const recordIds = decision.recordIds;
    const confidence = info.confidence ?? null;
    const golden = goldenFromMembers(rows, rowIdToIndex, members);
    const now = new Date();
    let entityId: string;
    // Evidence is written only for a run that created, merged, or absorbed at
    // least one new record, and only for pairs touching a record it changed
    // (#2197).
    const changedRecords = decision.changed;
    const structuralChange = changedRecords.size > 0;
    const mergedLosers = decision.losers;

    if (decision.action === "create") {
      entityId = newEntityId();
      await store.upsertIdentity({
        entityId,
        status: "active",
        mergedInto: null,
        goldenRecord: golden,
        confidence,
        dataset,
        createdAt: now,
        updatedAt: now,
      });
      if (!(await store.hasRunEvent(entityId, runName, "created"))) {
        await store.emitEvent({
          eventId: null,
          entityId,
          kind: "created",
          payload: { cluster_id: clusterId, member_count: size, record_ids: recordIds },
          runName,
          dataset,
          recordedAt: now,
          actor,
          trust: confidence,
        });
        summary.eventsEmitted += 1;
      }
      summary.created += 1;
    } else if (decision.action === "absorb") {
      entityId = decision.entity!;
      const node = await store.getIdentity(entityId);
      await store.upsertIdentity({
        entityId,
        status: node?.status ?? "active",
        mergedInto: node?.mergedInto ?? null,
        goldenRecord: golden,
        confidence,
        dataset,
        createdAt: node?.createdAt ?? now,
        updatedAt: now,
      });
      for (const rid of decision.changedInOrder) {
        await store.emitEvent({
          eventId: null,
          entityId,
          kind: "absorbed_record",
          payload: { record_id: rid, cluster_id: clusterId },
          runName,
          dataset,
          recordedAt: now,
          actor,
          trust: confidence,
        });
        summary.eventsEmitted += 1;
        summary.absorbedRecords += 1;
      }
    } else {
      // merge: identity-core ranked the winner (most records, then oldest, then
      // first met) and the losers.
      const winner = decision.entity!;
      const losers = decision.losers;
      entityId = winner;
      const winnerNode = await store.getIdentity(winner);
      await store.upsertIdentity({
        entityId: winner,
        status: "active",
        mergedInto: null,
        goldenRecord: golden,
        confidence,
        dataset,
        createdAt: winnerNode?.createdAt ?? now,
        updatedAt: now,
      });
      await store.emitEvent({
        eventId: null,
        entityId: winner,
        kind: "merged_with",
        payload: { absorbed: losers, cluster_id: clusterId, member_count: size },
        runName,
        dataset,
        recordedAt: now,
        actor,
        trust: confidence,
      });
      summary.eventsEmitted += 1;
      for (const loser of losers) {
        await store.retireIdentity(loser, winner);
        await store.emitEvent({
          eventId: null,
          entityId: loser,
          kind: "merged_with",
          payload: { merged_into: winner },
          runName,
          dataset,
          recordedAt: now,
          actor,
          trust: confidence,
        });
        summary.eventsEmitted += 1;
      }
      summary.merged += 1;

      // Reassign loser records to the winner before re-upserting cluster rows.
      const loserSet = new Set(losers);
      for (const rid of new Set(recordIds)) {
        const oldEid = preflight.get(rid);
        if (oldEid !== undefined && loserSet.has(oldEid)) {
          const rec = await store.getRecord(rid);
          if (rec) {
            await store.upsertRecord({ ...rec, entityId: winner, lastSeenAt: new Date() });
          }
        }
      }
    }

    // 3c. Upsert all cluster records under the chosen entity.
    for (const m of members) {
      const rid = rowIdToRecId.get(m);
      if (rid === undefined) continue;
      await store.upsertRecord({
        recordId: rid,
        source: rowIdToSource.get(m)!,
        sourcePk: rowIdToPk.get(m)!,
        recordHash: "",
        entityId,
        payload: rowIdToPayload.get(m) ?? null,
        dataset,
        firstSeenAt: now,
        lastSeenAt: now,
      });
      summary.recordsUpserted += 1;
      existingById.set(rid, entityId);
    }

    // 3d. SAME_AS evidence edges for the scored within-cluster pairs this run
    // changed (#2197: an unchanged cluster re-observed writes nothing).
    for (const [pk, score] of structuralChange ? info.pairScores : new Map<PairKey, number>()) {
      const [a, b] = parsePairKey(pk);
      const ra = rowIdToRecId.get(a);
      const rb = rowIdToRecId.get(b);
      if (!ra || !rb) continue;
      if (!changedRecords.has(ra) && !changedRecords.has(rb)) continue;
      await store.addEdge({
        edgeId: null,
        entityId,
        recordAId: ra,
        recordBId: rb,
        kind: "same_as",
        score,
        matchkeyName,
        fieldScores: null,
        negativeEvidence: null,
        controllerSnapshot: null,
        runName,
        dataset,
        recordedAt: now,
        actor,
        trust: score,
      });
      summary.edgesAdded += 1;
    }

    // 3e. Weak-bottleneck conflict edge (v2.1).
    if (
      structuralChange &&
      weakConfidenceThreshold > 0 &&
      confidence !== null &&
      confidence < weakConfidenceThreshold &&
      info.bottleneckPair
    ) {
      const [ba, bb] = info.bottleneckPair;
      const ra = rowIdToRecId.get(ba);
      const rb = rowIdToRecId.get(bb);
      const bScore = info.pairScores.get(pairKey(ba, bb)) ?? null;
      if (ra && rb) {
        await store.addEdge({
          edgeId: null,
          entityId,
          recordAId: ra,
          recordBId: rb,
          kind: "conflicts_with",
          score: bScore,
          matchkeyName,
          fieldScores: null,
          negativeEvidence: {
            reason: "weak_cluster_bottleneck",
            cluster_confidence: confidence,
            threshold: weakConfidenceThreshold,
          },
          controllerSnapshot: null,
          runName,
          dataset,
          recordedAt: now,
          actor,
          trust: bScore,
        });
        summary.conflictsFlagged += 1;
      }
    }

    // 3f. A merge carries each loser's conflicts_with edges forward onto the
    // winner, so a steward re-verifies them after the merge (Python v2.1).
    for (const loser of mergedLosers) {
      for (const prior of await store.edgesForEntity(loser)) {
        if (prior.kind !== "conflicts_with") continue;
        await store.addEdge({
          edgeId: null,
          entityId,
          recordAId: prior.recordAId,
          recordBId: prior.recordBId,
          kind: "conflicts_with",
          score: prior.score,
          matchkeyName: prior.matchkeyName,
          fieldScores: null,
          negativeEvidence: {
            reason: "carried_forward_from_merge",
            from_entity: loser,
            original_run: prior.runName,
          },
          controllerSnapshot: null,
          runName,
          dataset,
          recordedAt: now,
          actor,
          trust: prior.score,
        });
        summary.conflictsFlagged += 1;
      }
    }
  }

  return summary;
}
