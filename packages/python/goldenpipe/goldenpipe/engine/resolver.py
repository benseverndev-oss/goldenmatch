"""Pipeline resolver -- dependency-DAG planner (spec §3.1). Config-order-authoritative
with a virtual `df` seed, `needs` + guarded sole-producer edges, stable Kahn sort."""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any

from goldenpipe.engine.registry import StageRegistry
from goldenpipe.models.config import PipelineConfig, StageSpec


class WiringError(Exception):
    """A consumed artifact no stage (nor the `df` seed) produces (spec: MissingProducer).
    Name retained for back-compat with existing `except WiringError` sites. Carries
    optional structured attrs for the parity helper; `str(e)` still works."""

    def __init__(self, message: str, *, stage: str | None = None, artifact: str | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.artifact = artifact
        self.missing = artifact  # legacy alias (old attr name)


class AmbiguousProducerError(Exception):
    def __init__(self, artifact: str, producers: list[str]) -> None:
        super().__init__(f"Artifact '{artifact}' has ambiguous producers: {producers}")
        self.artifact = artifact
        self.producers = producers


class CycleError(Exception):
    def __init__(self, stages: list[str]) -> None:
        super().__init__(f"Dependency cycle among stages: {stages}")
        self.stages = stages


class UnknownNeedError(Exception):
    def __init__(self, stage: str, needs: list[str]) -> None:
        super().__init__(f"Stage '{stage}' needs unknown stage(s): {needs}")
        self.stage = stage
        self.needs = needs


@dataclass
class PlannedStage:
    """A resolved stage ready for execution."""
    name: str
    stage: Any
    spec: StageSpec
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionPlan:
    """Ordered list of stages to execute."""
    stages: list[PlannedStage] = field(default_factory=list)


@dataclass
class _Node:
    pname: str
    use: str
    produces: list[str]
    consumes: list[str]
    needs: list[str]
    planned: PlannedStage


class Resolver:
    """Builds and validates an ExecutionPlan from config + registry (DAG contract)."""

    @staticmethod
    def resolve(config: PipelineConfig, registry: StageRegistry) -> ExecutionPlan:
        # 1. Build the ordered node list (load prepended; KeyError on bad `use`).
        nodes: list[_Node] = []
        has_load = True
        try:
            load = registry.get("load")
        except KeyError:
            has_load = False
        if has_load:
            nodes.append(_Node(
                pname="load", use="load", produces=list(load.info.produces), consumes=[],
                needs=[], planned=PlannedStage(name="load", stage=load, spec=StageSpec(use="load")),
            ))
        for raw in config.stages:
            spec = StageSpec(use=raw) if isinstance(raw, str) else raw
            stage_obj = registry.get(spec.use)  # KeyError -> unknown_stage (mapped by the shim)
            pname = spec.name or stage_obj.info.name
            nodes.append(_Node(
                pname=pname, use=spec.use,
                produces=list(stage_obj.info.produces), consumes=list(stage_obj.info.consumes),
                needs=list(spec.needs),
                planned=PlannedStage(name=pname, stage=stage_obj, spec=spec, config=spec.config),
            ))
        # The kernel (goldenpipe-core) orders and validates when the binding is
        # present; the steps below are the pure-Python fallback it is held to.
        kernel_order = _kernel_order(config, registry, nodes)
        if kernel_order is not None:
            return ExecutionPlan(stages=[nodes[i].planned for i in kernel_order])

        n = len(nodes)
        seed_df = not has_load

        def key_to_idx(k: str) -> int | None:
            for idx, nd in enumerate(nodes):
                if nd.use == k:
                    return idx
            return None

        edges: set[tuple[int, int]] = set()

        # 2. needs edges (reported before missing/ambiguous).
        for i, nd in enumerate(nodes):
            for need in nd.needs:
                j = key_to_idx(need)
                if j is None:
                    raise UnknownNeedError(nd.pname, [need])
                edges.add((j, i))  # self-edge -> Cycle in step 4

        # 3. Guarded sole-producer edges. First violation (by index, then consumes order) wins.
        def produced_before(i: int, x: str) -> bool:
            if seed_df and x == "df":
                return True
            return any(x in nodes[j].produces for j in range(i))

        for i in range(n):
            for dep in nodes[i].consumes:
                if produced_before(i, dep):
                    continue
                later = [j for j in range(i + 1, n) if dep in nodes[j].produces]
                if len(later) == 0:
                    raise WiringError(
                        f"Stage '{nodes[i].pname}' consumes '{dep}' but no prior stage produces it.",
                        stage=nodes[i].pname, artifact=dep,
                    )
                if len(later) == 1:
                    edges.add((later[0], i))
                else:
                    # pinned by ANY must-precede edge (needs OR an earlier-consumes sole-producer
                    # edge): exactly one -> deterministic binding; else AmbiguousProducer.
                    pinned = sum(1 for j in later if (j, i) in edges)
                    if pinned != 1:
                        raise AmbiguousProducerError(dep, [nodes[j].use for j in later])

        # 4. Stable Kahn topo-sort keyed by config index (min-heap).
        indeg = [0] * n
        adj: list[list[int]] = [[] for _ in range(n)]
        for a, b in edges:
            if a == b:
                indeg[b] += 1  # self-edge -> stuck node, reported by the ascending-index fall-through
                continue
            adj[a].append(b)
            indeg[b] += 1
        heap = [i for i in range(n) if indeg[i] == 0]
        heapq.heapify(heap)
        order: list[int] = []
        while heap:
            u = heapq.heappop(heap)
            order.append(u)
            for v in adj[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    heapq.heappush(heap, v)
        if len(order) != n:
            raise CycleError([nodes[i].pname for i in range(n) if indeg[i] > 0])

        # 5. Emit in sorted order.
        return ExecutionPlan(stages=[nodes[i].planned for i in order])


def _kernel_order(
    config: PipelineConfig, registry: StageRegistry, nodes: list[_Node],
) -> list[int] | None:
    """Ask goldenpipe-core for the execution order, as indices into ``nodes``.

    Raises the same planner errors the Python steps do. ``None`` means "run the
    Python steps": no kernel, a config that is not JSON-safe, or an answer that
    does not map back onto ``nodes`` unambiguously.
    """
    from goldenpipe.core._planner_kernel import UNAVAILABLE, call, kernel

    if kernel("resolve_json") is None:
        return None
    try:
        payload = {
            "config": config.model_dump(mode="json"),
            "stages": [
                {"key": key, "name": info.name,
                 "produces": list(info.produces), "consumes": list(info.consumes)}
                for key, info in registry.list_all().items()
            ],
        }
    except Exception:  # noqa: BLE001 - a non-JSON stage config: Python plans it
        return None
    out = call("resolve_json", payload)
    if out is UNAVAILABLE:
        return None
    err = out.get("err")
    if err is not None:
        kind = err.get("kind")
        if kind == "missing_producer":
            raise WiringError(
                f"Stage '{err['stage']}' consumes '{err['artifact']}' but no prior stage produces it.",
                stage=err["stage"], artifact=err["artifact"],
            )
        if kind == "ambiguous_producer":
            raise AmbiguousProducerError(err["artifact"], list(err["producers"]))
        if kind == "cycle":
            raise CycleError(list(err["stages"]))
        if kind == "unknown_need":
            raise UnknownNeedError(err["stage"], list(err["needs"]))
        return None  # unknown_stage cannot happen (step 1 already looked each up)
    return _map_back(out["ok"]["stages"], nodes)


def _map_back(planned: list[dict[str, Any]], nodes: list[_Node]) -> list[int] | None:
    """Indices of ``nodes`` in the kernel's order, matched on planned name + use.

    Two nodes can share a name and use (the same stage listed twice, unnamed).
    They are interchangeable only when their specs are equal too; otherwise this
    returns ``None`` and the Python steps plan it.
    """
    if len(planned) != len(nodes):
        return None
    used = [False] * len(nodes)
    order: list[int] = []
    for p in planned:
        cands = [i for i, nd in enumerate(nodes)
                 if not used[i] and nd.pname == p["name"] and nd.use == p["use"]]
        if not cands:
            return None
        if len(cands) > 1:
            first = nodes[cands[0]].planned.spec
            if any(nodes[i].planned.spec != first for i in cands[1:]):
                return None
        used[cands[0]] = True
        order.append(cands[0])
    return order
