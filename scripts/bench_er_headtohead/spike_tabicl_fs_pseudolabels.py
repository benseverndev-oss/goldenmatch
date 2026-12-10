#!/usr/bin/env python3
"""Spike: can TabICLv2, taught only by Fellegi-Sunter's own confident pairs, beat FS?

## The question

FS is unsupervised: EM learns m/u, every candidate pair gets a posterior, and a
link threshold cuts it. Its known failure modes on our panel are a sum of
per-field log-weights that cannot express field interactions (ADRs 0065/0066)
and a cut that lands in the wrong place on some datasets.

TabICLv2 (Qu et al., ICML 2026; BSD-3 code and weights) is a tabular
in-context learner: give it labelled rows, it predicts new rows in one forward
pass. It needs labels and FS has none, so the labels here are FS's OWN
confident decisions:

    posterior >= --hi  ->  pseudo-match
    posterior <= --lo  ->  pseudo-non-match

TabICL sees the RAW per-field similarities (not FS's bucketed levels) for a
balanced sample of those pairs, then scores the pairs FS was unsure about. The
whole pipeline stays zero-label.

## The risk this exists to measure

The context is the easy pairs; the query is the hard ones. TabICL can only learn
what FS's confident tails already know, including their systematic mistakes. So
alongside F1 this reports, per dataset:

* pseudo-label precision (positives) and NPV (negatives) against ground truth;
* covariate shift: standardised mean difference of each feature, context vs band;
* average precision inside the band, FS posterior vs TabICL probability. This
  is threshold-free, so it separates "TabICL ranks the hard pairs better" from
  "TabICL just moved the cut".

## Arms (all scored over the SAME candidate-pair universe)

* ``fs_shipped``      -- the pairs FS actually emitted (bench-dump path).
* ``fs_oracle_cut``   -- FS posterior at the label-chosen best cut. Ceiling for
  any threshold fix; if TabICL can't beat this, it is a calibration lever, not a
  scoring one.
* ``tabicl_band``     -- FS keeps its shipped decision outside the band;
  TabICL decides inside ``lo < posterior < hi``.
* ``tabicl_above_lo`` -- TabICL decides every pair with posterior > lo; the
  confident-negative tail keeps FS's decision (a sample of it is scored to
  report how often TabICL would have flipped one, and how many flips are real).
* ``tabicl_truth_ctx``-- same as tabicl_above_lo but the context is sampled from
  GROUND TRUTH. Upper bound: if only this arm wins, the pseudo-labels are the
  problem, not the model.

Metrics: pairwise P/R/F1 (recall over ALL true pairs, so blocking misses count)
and the same after transitive closure (connected components of predicted edges).
Closure is not the pipeline's clustering (no auto-split), so treat it as a
consistent cross-arm comparison, not a reproduction of dedupe_df output.

## How FS is captured (no product-code change)

``GOLDENMATCH_BENCH_DUMP_PAIRS`` routes the pipeline through its per-block
scoring path. The harness wraps ``probabilistic_block_scorer`` to capture the
exact scoring matchkey, the trained ``EMResult`` and every block frame, then
re-scores every within-block pair with the shipped scalar scorer
(``score_pair_probabilistic``, which includes TF, negative evidence and joint
corrections) under posterior calibration. That is the shipped model, not a
lookalike rebuilt from match weights.

## Running

Heavy: run on the homelab, not a laptop. TabICL pulls in torch, so it is NOT a
goldenmatch dependency; bring it in for the run only:

    uv run --frozen --all-packages --with polars --with tabicl \\
        python scripts/bench_er_headtohead/spike_tabicl_fs_pseudolabels.py \\
        --datasets historical_50k dblp_acm febrl3 dblp_scholar febrl4 \\
        --out tabicl-spike.json --device cpu

Writes JSON to ``--out`` and a markdown table to stdout (and to
GITHUB_STEP_SUMMARY when set). Diagnostic only: never a CI gate.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import datasets as ds_mod  # noqa: E402

DEFAULT_DATASETS = ["historical_50k", "dblp_acm", "febrl3", "dblp_scholar", "febrl4"]

_T0 = time.perf_counter()


def log(msg: str) -> None:
    """Progress line on stderr, so a long run can be followed from its log."""
    print(f"[{time.strftime('%H:%M:%S')} +{time.perf_counter() - _T0:7.0f}s] {msg}",
          file=sys.stderr, flush=True)


# ── ground truth ────────────────────────────────────────────────────────────


def truth_clusters(truth) -> dict[str, object]:
    rid = [str(x) for x in truth.column("record_id").to_pylist()]
    cid = truth.column("cluster_id").to_pylist()
    return dict(zip(rid, cid))


def n_true_pairs(cluster_of: dict[str, object]) -> int:
    sizes = Counter(cluster_of.values())
    return sum(n * (n - 1) // 2 for n in sizes.values())


# ── FS capture ──────────────────────────────────────────────────────────────


@contextlib.contextmanager
def _env(**kv):
    old = {k: os.environ.get(k) for k in kv}
    for k, v in kv.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_fs(records) -> dict:
    """Run the shipped zero-config FS pipeline and capture its scorer inputs."""
    import polars as pl
    from goldenmatch import dedupe_df
    from goldenmatch.core import pipeline as PL
    from goldenmatch.core import probabilistic as P
    from goldenmatch.core.autoconfig import auto_configure_probabilistic_df

    cfg = auto_configure_probabilistic_df(records)
    captured: list[dict] = []
    orig_train = P.load_or_train_em
    orig_acc = PL._accumulate_block_candidate_pairs

    # Two seams every FS scoring route shares (bucket, arrow-stream, external
    # blocks, per-block): EM training, and the bench-dump candidate enumerator,
    # which each route calls once per block when GOLDENMATCH_BENCH_DUMP_PAIRS is
    # set. Training precedes that matchkey's scoring, so blocks attach to the
    # most recently trained matchkey.
    def spy_train(frame, mk, *a, **kw):
        em = orig_train(frame, mk, *a, **kw)
        captured.append({"mk": mk, "em": em, "blocks": []})
        return em

    def spy_acc(block_df, candidate_pairs):
        if captured:
            captured[-1]["blocks"].append(block_df)
        return orig_acc(block_df, candidate_pairs)

    with tempfile.TemporaryDirectory() as dump_dir:
        P.load_or_train_em = spy_train
        PL._accumulate_block_candidate_pairs = spy_acc
        try:
            # Autoconfig memory replays configs across runs; a spike must derive
            # its own (see #3025).
            with _env(GOLDENMATCH_BENCH_DUMP_PAIRS=dump_dir,
                      GOLDENMATCH_AUTOCONFIG_MEMORY="0"):
                res = dedupe_df(records, config=cfg)
        finally:
            P.load_or_train_em = orig_train
            PL._accumulate_block_candidate_pairs = orig_acc
        emitted = pl.read_parquet(Path(dump_dir) / "emitted_pairs.parquet")
        emitted_pairs = set(zip(emitted["a"].to_list(), emitted["b"].to_list()))

    stats = getattr(res, "stats", None) or {}
    return {"cfg": cfg, "captured": captured, "emitted": emitted_pairs,
            "fs_link_thresholds": stats.get("fs_link_thresholds")}


def score_candidates(captured: list[dict], max_pairs: int, seed: int) -> dict:
    """Every within-block pair: shipped FS posterior + raw per-field similarities."""
    from goldenmatch.core import probabilistic as P
    from goldenmatch.core.frame import to_frame
    from goldenmatch.core.scorer import score_field
    from goldenmatch.utils.transforms import apply_transforms

    captured = [c for c in captured if c["blocks"]]
    if not captured:
        raise RuntimeError("no FS-scored blocks captured (no probabilistic matchkey?)")
    # One probabilistic matchkey is the zero-config norm; more would need a
    # per-matchkey feature space. Score with the first, record the rest.
    entry = captured[0]
    mk, em = entry["mk"], entry["em"]
    cols = P._fs_projection_cols(mk)

    lookup: dict[int, dict] = {}
    pair_set: set[tuple[int, int]] = set()
    for block_df in entry["blocks"]:
        frame = to_frame(block_df)
        ids = []
        for row in frame.select_dicts(["__row_id__"] + cols):
            lookup[row["__row_id__"]] = row
            ids.append(row["__row_id__"])
        ids.sort()
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                pair_set.add((ids[i], ids[j]))

    pairs = sorted(pair_set)
    n_candidates = len(pairs)
    sampled = False
    if n_candidates > max_pairs:
        rng = np.random.default_rng(seed)
        keep = np.sort(rng.choice(n_candidates, size=max_pairs, replace=False))
        pairs = [pairs[k] for k in keep]
        sampled = True

    n_fields = len(mk.fields)
    feats = np.full((len(pairs), n_fields), np.nan, dtype=np.float64)
    post = np.empty(len(pairs), dtype=np.float64)
    linear = np.empty(len(pairs), dtype=np.float64)
    unscorable: set[str] = set()
    t0 = time.perf_counter()
    with _env(GOLDENMATCH_FS_CALIBRATED="posterior"):
        for i, (a, b) in enumerate(pairs):
            if i and i % 500_000 == 0:
                log(f"  FS rescore {i:,}/{len(pairs):,}")
            ra, rb = lookup[a], lookup[b]
            post[i] = P.score_pair_probabilistic(ra, rb, mk, em)
            # The shipped score: same model, the pipeline's default (linear)
            # calibration. It is what the emit decision is made on, and unlike
            # the posterior it does not saturate at 1.0, so it ranks.
            with _env(GOLDENMATCH_FS_CALIBRATED="linear"):
                linear[i] = P.score_pair_probabilistic(ra, rb, mk, em)
            # Same per-field computation as P.continuous_scores, one field at a
            # time so a model-backed scorer (no scalar path) leaves NaN in its
            # own column instead of blanking the row.
            for k, f in enumerate(mk.fields):
                va, vb = ra.get(f.field), rb.get(f.field)
                va = None if va is None else str(va)
                vb = None if vb is None else str(vb)
                try:
                    if f.transforms:
                        va = apply_transforms(va, f.transforms)
                        vb = apply_transforms(vb, f.transforms)
                    s = score_field(va, vb, f.scorer)
                except Exception:
                    unscorable.add(f"{f.field}:{f.scorer}")
                    continue
                if s is not None:
                    feats[i, k] = s
    return {
        "pairs": pairs, "post": post, "linear": linear, "feats": feats,
        "field_names": [f"{f.field}:{f.scorer}" for f in mk.fields],
        "n_candidates": n_candidates, "sampled": sampled,
        "unscorable_fields": sorted(unscorable),
        "proportion_matched": float(em.proportion_matched),
        "n_matchkeys_captured": len(captured),
        "fs_rescore_seconds": round(time.perf_counter() - t0, 2),
    }


# ── metrics ─────────────────────────────────────────────────────────────────


def pairwise(pred: np.ndarray, y: np.ndarray, total_true: int) -> dict:
    tp = int((pred & y).sum())
    fp = int((pred & ~y).sum())
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / total_true if total_true else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 4), "recall": round(r, 4), "f1": round(f, 4),
            "n_pred": int(pred.sum())}


def closure(pairs, pred: np.ndarray, rid_of, cluster_of, total_true: int) -> dict:
    parent: dict[int, int] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (a, b), keep in zip(pairs, pred):
        if keep:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb
    comp = defaultdict(list)
    for x in list(parent):
        comp[find(x)].append(x)
    pred_pairs = tp = 0
    for members in comp.values():
        n = len(members)
        pred_pairs += n * (n - 1) // 2
        for c in Counter(cluster_of.get(rid_of(m)) for m in members).values():
            tp += c * (c - 1) // 2
    p = tp / pred_pairs if pred_pairs else 0.0
    r = tp / total_true if total_true else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 4), "recall": round(r, 4), "f1": round(f, 4)}


def average_precision(score: np.ndarray, y: np.ndarray) -> float | None:
    if y.sum() == 0 or y.sum() == len(y):
        return None
    order = np.argsort(-score, kind="mergesort")
    ys = y[order]
    hits = np.cumsum(ys)
    prec = hits / np.arange(1, len(ys) + 1)
    return round(float((prec * ys).sum() / ys.sum()), 4)


def best_cut(post: np.ndarray, y: np.ndarray, total_true: int) -> tuple[float, dict]:
    """Exact F1-optimal cut: sort once, sweep every distinct score."""
    order = np.argsort(-post, kind="mergesort")
    ps, ys = post[order], y[order].astype(np.int64)
    tp = np.cumsum(ys)
    n = np.arange(1, len(ps) + 1)
    # Only positions where the next score differs are realisable cuts.
    last = np.r_[ps[1:] != ps[:-1], True]
    prec = tp / n
    rec = tp / max(total_true, 1)
    f1 = np.where(prec + rec > 0, 2 * prec * rec / np.maximum(prec + rec, 1e-12), 0.0)
    f1 = np.where(last, f1, -1.0)
    k = int(np.argmax(f1))
    t = float(ps[k])
    return t, pairwise(post >= t, y, total_true)


def smd(ctx: np.ndarray, band: np.ndarray, names: list[str]) -> dict:
    out = {}
    for k, name in enumerate(names):
        a, b = ctx[:, k], band[:, k]
        a, b = a[~np.isnan(a)], b[~np.isnan(b)]
        if len(a) < 2 or len(b) < 2:
            continue
        sd = math.sqrt((a.var() + b.var()) / 2) or 1e-9
        out[name] = round(float((b.mean() - a.mean()) / sd), 3)
    return out


# ── TabICL ──────────────────────────────────────────────────────────────────


def balanced_context(pos_idx, neg_idx, n_ctx: int, rng) -> np.ndarray | None:
    k = min(len(pos_idx), len(neg_idx), n_ctx // 2)
    if k < 20:
        return None
    return np.concatenate([rng.choice(pos_idx, k, replace=False),
                           rng.choice(neg_idx, k, replace=False)])


def tabicl_proba(X_ctx, y_ctx, X_q, args) -> tuple[np.ndarray, float]:
    from tabicl import TabICLClassifier

    clf = TabICLClassifier(device=args.device, n_estimators=args.n_estimators,
                           kv_cache=True, random_state=args.seed,
                           n_jobs=args.threads)
    t0 = time.perf_counter()
    clf.fit(X_ctx, y_ctx)
    out = np.empty(len(X_q), dtype=np.float64)
    pos_col = list(clf.classes_).index(1)
    log(f"  TabICL fit on {len(X_ctx):,} context rows: {time.perf_counter() - t0:.1f}s")
    n_batches = -(-len(X_q) // args.predict_batch)
    for b, s in enumerate(range(0, len(X_q), args.predict_batch), 1):
        log(f"  TabICL predict batch {b}/{n_batches}")
        out[s:s + args.predict_batch] = clf.predict_proba(
            X_q[s:s + args.predict_batch])[:, pos_col]
    return out, time.perf_counter() - t0


def prior_shift(p: np.ndarray, prior: float) -> np.ndarray:
    """Context is 1:1; move the odds to the target match rate."""
    prior = min(max(prior, 1e-6), 1 - 1e-6)
    p = np.clip(p, 1e-9, 1 - 1e-9)
    odds = p / (1 - p) * (prior / (1 - prior))
    return odds / (1 + odds)


# ── per-dataset driver ──────────────────────────────────────────────────────


def run_dataset(name: str, args) -> dict:
    rng = np.random.default_rng(args.seed)
    records, truth = ds_mod.load_dataset(name)
    cluster_of = truth_clusters(truth)
    total_true = n_true_pairs(cluster_of)
    rid = [str(x) for x in records.column("record_id").to_pylist()]

    def rid_of(row_id):
        return rid[row_id]

    t0 = time.perf_counter()
    log(f"{name}: {records.num_rows:,} records; running zero-config FS")
    fs = run_fs(records)
    log(f"{name}: FS pipeline done; rescoring candidate pairs")
    fs_seconds = time.perf_counter() - t0
    cand = score_candidates(fs["captured"], args.max_pairs, args.seed)
    pairs, post, X = cand["pairs"], cand["post"], cand["feats"]
    y = np.array([cluster_of.get(rid_of(a)) is not None
                  and cluster_of.get(rid_of(a)) == cluster_of.get(rid_of(b))
                  for a, b in pairs], dtype=bool)
    shipped = np.array([p in fs["emitted"] for p in pairs], dtype=bool)

    out: dict = {
        "dataset": name, "n_records": records.num_rows, "n_true_pairs": total_true,
        "n_candidates": cand["n_candidates"], "n_scored": len(pairs),
        "candidates_sampled": cand["sampled"],
        "blocking_recall": round(int(y.sum()) / total_true, 4) if total_true else None,
        "fields": cand["field_names"], "unscorable_fields": cand["unscorable_fields"],
        "n_matchkeys_captured": cand["n_matchkeys_captured"],
        "fs_link_thresholds": fs["fs_link_thresholds"],
        "fs_pipeline_seconds": round(fs_seconds, 2),
        "fs_rescore_seconds": cand["fs_rescore_seconds"],
        "lo": args.lo, "hi": args.hi, "arms": {},
    }
    if cand["sampled"]:
        out["note"] = ("candidate pairs subsampled; recall is over ALL true pairs, "
                       "so absolute recall is understated equally for every arm")

    def arm(name_, pred, extra=None):
        out["arms"][name_] = {"pairwise": pairwise(pred, y, total_true),
                              "closure": closure(pairs, pred, rid_of, cluster_of,
                                                 total_true), **(extra or {})}

    arm("fs_shipped", shipped)
    cut, _ = best_cut(cand["linear"], y, total_true)
    arm("fs_oracle_cut", cand["linear"] >= cut, {"cut": round(cut, 6)})
    out["mode"] = args.mode
    if args.mode == "rank":
        return run_rank_mode(name, out, arm, pairs, cand["linear"], X, y, shipped,
                             cand["field_names"], rng, args)

    pos_idx = np.flatnonzero(post >= args.hi)
    neg_idx = np.flatnonzero(post <= args.lo)
    band = (post > args.lo) & (post < args.hi)
    pl_ = {
        "n_pseudo_pos": int(len(pos_idx)), "n_pseudo_neg": int(len(neg_idx)),
        "pseudo_pos_precision": round(float(y[pos_idx].mean()), 4) if len(pos_idx) else None,
        "pseudo_neg_npv": round(float(1 - y[neg_idx].mean()), 4) if len(neg_idx) else None,
        "n_band": int(band.sum()),
        "band_true_match_rate": round(float(y[band].mean()), 4) if band.any() else None,
        "band_true_matches_share_of_all": (round(float(y[band].sum() / y.sum()), 4)
                                           if y.sum() else None),
    }
    out["pseudo_labels"] = pl_

    ctx = balanced_context(pos_idx, neg_idx, args.n_ctx, rng)
    if ctx is None:
        out["skipped_tabicl"] = "fewer than 20 pseudo-labels on one side"
        return out
    out["context_size"] = int(len(ctx))
    out["covariate_shift_smd"] = smd(X[ctx], X[band], cand["field_names"])
    y_ctx = (post[ctx] >= args.hi).astype(int)

    # TabICL scores every pair FS put above `lo`. The confident-negative tail
    # (usually >95% of candidates) keeps FS's decision in every TabICL arm;
    # predicting it all on CPU would dominate the run. A uniform sample of the
    # tail is scored instead, to estimate what that choice leaves on the table.
    q_idx = np.flatnonzero(post > args.lo)
    tail = np.flatnonzero(post <= args.lo)
    tail_s = (rng.choice(tail, min(len(tail), args.tail_sample), replace=False)
              if len(tail) else tail)
    score_idx = np.concatenate([q_idx, tail_s])
    out["n_tabicl_scored"] = int(len(score_idx))
    log(f"{name}: {len(pairs):,} candidates, band {int(band.sum()):,}, "
        f"TabICL scores {len(score_idx):,} per arm (2 arms)")

    def run_arm(name_, ctx_idx, y_ctx_, prior):
        log(f"{name}: arm {name_}")
        p, secs = tabicl_proba(X[ctx_idx], y_ctx_, X[score_idx], args)
        p_q, p_tail = p[:len(q_idx)], p[len(q_idx):]
        pred = shipped.copy()
        pred[q_idx] = prior_shift(p_q, prior) >= 0.5
        flips = prior_shift(p_tail, prior) >= 0.5
        arm(name_, pred, {
            "prior": round(prior, 6),
            "tabicl_seconds": round(secs, 2),
            "pairs_per_sec": round(len(score_idx) / secs, 1) if secs else None,
            # Tail pairs TabICL would have called a match, and how many of those
            # are real -- a large real-flip count means the tail cap costs recall.
            "tail_sample": int(len(tail_s)),
            "tail_flip_rate": round(float(flips.mean()), 5) if len(flips) else None,
            "tail_flip_true_rate": (round(float(y[tail_s][flips].mean()), 4)
                                    if flips.any() else None),
        })
        return p_q

    # Label-free prior for the query set: FS's own mean posterior over it.
    p_q = run_arm("tabicl_above_lo", ctx, y_ctx, float(post[q_idx].mean()))

    if band.any():
        in_band = band[q_idx]
        band_pred = shipped.copy()
        band_pred[q_idx[in_band]] = prior_shift(
            p_q[in_band], float(post[band].mean())) >= 0.5
        arm("tabicl_band", band_pred, {"prior": round(float(post[band].mean()), 6)})
        out["band_average_precision"] = {
            "fs_posterior": average_precision(post[band], y[band]),
            "tabicl": average_precision(p_q[in_band], y[band]),
        }

    t_pos, t_neg = np.flatnonzero(y), np.flatnonzero(~y)
    tctx = balanced_context(t_pos, t_neg, args.n_ctx, rng)
    if tctx is not None:
        # Upper bound: true labels for the context and the true query match rate.
        p_t = run_arm("tabicl_truth_ctx", tctx, y[tctx].astype(int),
                      float(y[q_idx].mean()) if len(q_idx) else float(y.mean()))
        if band.any():
            out["band_average_precision"]["tabicl_truth_ctx"] = average_precision(
                p_t[band[q_idx]], y[band])
    return out


def run_rank_mode(name, out, arm, pairs, score, X, y, shipped, field_names, rng,
                  args) -> dict:
    """Pseudo-labels from FS's DECISIONS and ranks, not its posterior.

    The posterior mode failed on historical_50k: FS's posterior is
    overconfident there (pairs at >= 0.99 were 46% real matches), and 0.01/0.99
    left 10.5M pairs "uncertain". Here the band is the K emitted pairs FS
    scored lowest plus the K non-emitted pairs it scored highest, i.e. the
    pairs either side of FS's own cut. Context positives are emitted pairs
    above the band; negatives are half "hard" (the K-pair tier just below the
    band) and half from everything lower.
    """
    order = np.argsort(-score, kind="mergesort")  # best first
    is_emit = shipped[order]
    emit_rank = order[is_emit]          # emitted, best first
    rest_rank = order[~is_emit]         # not emitted, best first
    gap = args.hard_neg_gap
    k = min(args.band_size, len(emit_rank) // 2, len(rest_rank) // (gap + 3))
    if k < 50:
        out["skipped_tabicl"] = f"band too small (k={k})"
        return out
    band_idx = np.concatenate([emit_rank[-k:], rest_rank[:k]])
    core_pos = emit_rank[:-k]
    # Hard negatives start `gap` band-widths below the band: the tier directly
    # under it held 19-22% real matches on historical_50k / dblp_scholar.
    hard_neg = rest_rank[(1 + gap) * k:(2 + gap) * k]
    easy_neg = rest_rank[(2 + gap) * k:]
    n_side = args.n_ctx // 2
    pos_ctx = rng.choice(core_pos, min(n_side, len(core_pos)), replace=False)
    n_hard = min(n_side // 2, len(hard_neg))
    neg_ctx = np.concatenate([
        rng.choice(hard_neg, n_hard, replace=False),
        rng.choice(easy_neg, min(n_side - n_hard, len(easy_neg)), replace=False)])
    ctx = np.concatenate([pos_ctx, neg_ctx])
    y_ctx = np.r_[np.ones(len(pos_ctx), int), np.zeros(len(neg_ctx), int)]

    def prec(idx):
        return round(float(y[idx].mean()), 4) if len(idx) else None

    out["pseudo_labels"] = {
        "band_per_side": int(k), "n_band": int(len(band_idx)),
        "context_pos_precision": prec(pos_ctx),
        "context_hard_neg_npv": (round(1 - float(y[neg_ctx[:n_hard]].mean()), 4)
                                 if n_hard else None),
        "context_easy_neg_npv": round(1 - float(y[neg_ctx[n_hard:]].mean()), 4),
        "band_true_match_rate": prec(band_idx),
        "band_emitted_precision": prec(emit_rank[-k:]),
        "band_rejected_match_rate": prec(rest_rank[:k]),
        "band_true_matches_share_of_all": (round(float(y[band_idx].sum() / y.sum()), 4)
                                           if y.sum() else None),
    }
    out["context_size"] = int(len(ctx))
    out["covariate_shift_smd"] = smd(X[ctx], X[band_idx], field_names)

    # Outside the band FS keeps its decision; a sample of it is scored to see
    # how often TabICL would disagree there, and who would be right.
    outside = np.setdiff1d(np.arange(len(score)), band_idx, assume_unique=False)
    out_s = rng.choice(outside, min(len(outside), args.tail_sample), replace=False)
    score_idx = np.concatenate([band_idx, out_s])
    out["n_tabicl_scored"] = int(len(score_idx))
    log(f"{name}: {len(pairs):,} candidates, {int(shipped.sum()):,} emitted, band "
        f"{len(band_idx):,} ({k:,}/side), TabICL scores {len(score_idx):,} per arm")
    band_ap: dict = {"fs_score": average_precision(score[band_idx], y[band_idx])}
    out["band_average_precision"] = band_ap
    # Per-pair band arrays, so further cut rules can be evaluated offline.
    saved: dict = {"band_idx": band_idx, "y_band": y[band_idx],
                   "fs_score_band": score[band_idx], "shipped_band": shipped[band_idx]}

    def run_arm(name_, ctx_idx, y_ctx_):
        log(f"{name}: arm {name_}")
        p, secs = tabicl_proba(X[ctx_idx], y_ctx_, X[score_idx], args)
        p_band, p_out = p[:len(band_idx)], p[len(band_idx):]
        # FS emitted exactly half the band by construction, so a 1:1 context
        # needs no prior shift: p >= 0.5 is the label-free decision.
        pred = shipped.copy()
        pred[band_idx] = p_band >= 0.5
        dis = (p_out >= 0.5) != shipped[out_s]
        arm(name_, pred, {
            "tabicl_seconds": round(secs, 2),
            "pairs_per_sec": round(len(score_idx) / secs, 1) if secs else None,
            "outside_sample": int(len(out_s)),
            "outside_disagree_rate": round(float(dis.mean()), 5),
            # Of the outside pairs TabICL would flip, how often it is right.
            "outside_disagree_tabicl_right": (
                round(float(((p_out >= 0.5) == y[out_s])[dis].mean()), 4)
                if dis.any() else None),
        })
        band_ap[name_] = average_precision(p_band, y[band_idx])
        saved[f"p_{name_}"] = p_band
        # Label-free cut: FS emitted exactly k of the band's 2k pairs, so keep
        # the k TabICL ranks highest -- FS's count, TabICL's order.
        top = np.argsort(-p_band, kind="mergesort")[:k]
        pred_c = shipped.copy()
        pred_c[band_idx] = False
        pred_c[band_idx[top]] = True
        arm(name_ + "_count_match", pred_c)
        # Ceiling for this arm's ranking: the best cut inside the band, chosen
        # with labels. Separates "ranks badly" from "cut in the wrong place".
        tb, _ = best_cut(p_band, y[band_idx], int(y[band_idx].sum()))
        pred_o = shipped.copy()
        pred_o[band_idx] = p_band >= tb
        arm(name_ + "_oracle_cut", pred_o, {"cut": round(tb, 6)})

    run_arm("tabicl_band", ctx, y_ctx)

    # Upper bound: a context of TRUE labels drawn from outside the band.
    t_pos = np.setdiff1d(np.flatnonzero(y), band_idx)
    t_neg = np.setdiff1d(np.flatnonzero(~y), band_idx)
    tctx = balanced_context(t_pos, t_neg, args.n_ctx, rng)
    if tctx is not None:
        run_arm("tabicl_band_truth_ctx", tctx, y[tctx].astype(int))
    npz = args.out.with_name(f"{args.out.stem}.{name}.band.npz")
    np.savez_compressed(npz, **saved)
    out["band_arrays"] = str(npz)
    return out


# ── report ──────────────────────────────────────────────────────────────────


def render(reports: list[dict]) -> str:
    lines = ["# TabICLv2 on FS pseudo-labels", "",
             "| dataset | arm | P | R | F1 | closure F1 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for r in reports:
        if "error" in r:
            lines.append(f"| {r['dataset']} | error: {r['error']} | | | | |")
            continue
        for name, a in r["arms"].items():
            pw, cl = a["pairwise"], a["closure"]
            lines.append(f"| {r['dataset']} | {name} | {pw['precision']} | "
                         f"{pw['recall']} | {pw['f1']} | {cl['f1']} |")
    lines += ["", "| dataset | pseudo-labels | band average precision |", "| --- | --- | --- |"]
    for r in reports:
        if "error" in r:
            continue
        lines.append(f"| {r['dataset']} | {json.dumps(r.get('pseudo_labels'))} | "
                     f"{json.dumps(r.get('band_average_precision'))} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--datasets", nargs="+", default=DEFAULT_DATASETS)
    ap.add_argument("--out", type=Path, default=Path("tabicl-spike.json"))
    ap.add_argument("--mode", choices=["rank", "posterior"], default="rank",
                    help="rank: band and labels from FS's emit decision and score "
                         "rank (default); posterior: the original 0.01/0.99 cut-offs")
    ap.add_argument("--band-size", type=int, default=100_000,
                    help="rank mode: pairs per side of FS's cut that TabICL decides")
    ap.add_argument("--hard-neg-gap", type=int, default=1,
                    help="rank mode: band-widths skipped below the band before "
                         "sampling hard negatives (0 = the tier directly below)")
    ap.add_argument("--hi", type=float, default=0.99)
    ap.add_argument("--lo", type=float, default=0.01)
    ap.add_argument("--n-ctx", type=int, default=2000)
    ap.add_argument("--max-pairs", type=int, default=20_000_000,
                    help="safety cap on FS-rescored candidates (uniform subsample above it)")
    ap.add_argument("--tail-sample", type=int, default=20_000,
                    help="confident-negative pairs TabICL scores to estimate missed flips")
    ap.add_argument("--n-estimators", type=int, default=8)
    ap.add_argument("--predict-batch", type=int, default=50_000)
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    reports = []
    for name in args.datasets:
        print(f"== {name}", file=sys.stderr, flush=True)
        try:
            reports.append(run_dataset(name, args))
        except Exception as exc:  # one dataset failing must not lose the rest
            reports.append({"dataset": name, "error": f"{type(exc).__name__}: {exc}"})
        args.out.write_text(json.dumps({"args": {k: str(v) for k, v in vars(args).items()},
                                        "reports": reports}, indent=2))
    md = render(reports)
    print(md)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
