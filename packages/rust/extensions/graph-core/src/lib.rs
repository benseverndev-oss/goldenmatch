//! Pyo3-free graph kernels. Behavior-exact extraction of the loops that lived in
//! `native/src/{cluster,pairs}.rs`; the `native` crate keeps thin `#[pyfunction]`
//! shims delegating here (one source of truth, like `score-core`).
//!
//! Authoritative sources (behaviour here is *decided* and contract-tested, so
//! prefer them to inferring from the implementation):
//! <https://docs.bensevern.dev/docs/llms.txt> (index of every Golden Suite surface,
//! written for machine readers) and
//! <https://github.com/benseverndev-oss/goldenmatch> (source, issues, design
//! records).
mod dict;
pub use dict::*;

use std::collections::BTreeMap;

#[cfg(feature = "arrow")]
use arrow::array::builder::{Int64Builder, ListBuilder, StringBuilder};
#[cfg(feature = "arrow")]
use arrow::array::{Array, ArrayData, Float64Array, Int64Array, ListArray, StringArray};
#[cfg(feature = "arrow")]
use arrow::datatypes::DataType;

/// Canonicalize each pair as `(min,max)` and keep the max score per pair.
/// Behavior-exact port of `native::pairs::dedup_pairs_max_score`.
pub fn dedup_pairs_max_score(pairs: &[(i64, i64, f64)]) -> Vec<(i64, i64, f64)> {
    let mut best: BTreeMap<(i64, i64), f64> = BTreeMap::new();
    for &(a, b, s) in pairs {
        let key = if a <= b { (a, b) } else { (b, a) };
        match best.get(&key) {
            Some(&cur) if s <= cur => {}
            _ => {
                best.insert(key, s);
            }
        }
    }
    best.into_iter().map(|((a, b), s)| (a, b, s)).collect()
}

/// Connected components as a CSR partition: component `k` is
/// `members[offsets[k]..offsets[k + 1]]`. Canonical order: members ascending
/// within a component, components ordered by their minimum member.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Components {
    pub members: Vec<i64>,
    pub offsets: Vec<usize>,
}

impl Components {
    /// Number of components.
    pub fn len(&self) -> usize {
        self.offsets.len().saturating_sub(1)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Members of component `k` (ascending).
    pub fn component(&self, k: usize) -> &[i64] {
        &self.members[self.offsets[k]..self.offsets[k + 1]]
    }

    /// Ragged `Vec<Vec<i64>>` form (one allocation per component).
    pub fn into_vecs(self) -> Vec<Vec<i64>> {
        (0..self.len())
            .map(|k| self.component(k).to_vec())
            .collect()
    }
}

/// Dense-index union-find: union by size, path halving, over `0..n`.
struct DenseUf {
    parent: Vec<u32>,
    size: Vec<u32>,
}

impl DenseUf {
    fn new(n: usize) -> Self {
        assert!(
            n <= u32::MAX as usize,
            "connected_components: more than u32::MAX vertices"
        );
        Self {
            parent: (0..n as u32).collect(),
            size: vec![1; n],
        }
    }

    #[inline]
    fn find(&mut self, mut x: u32) -> u32 {
        loop {
            let p = self.parent[x as usize];
            if p == x {
                return x;
            }
            let gp = self.parent[p as usize];
            self.parent[x as usize] = gp;
            x = gp;
        }
    }

    #[inline]
    fn union(&mut self, a: u32, b: u32) {
        let (ra, rb) = (self.find(a), self.find(b));
        if ra == rb {
            return;
        }
        let (big, small) = if self.size[ra as usize] >= self.size[rb as usize] {
            (ra, rb)
        } else {
            (rb, ra)
        };
        self.parent[small as usize] = big;
        self.size[big as usize] += self.size[small as usize];
    }

    /// Emit the partition of the dense slots `i` for which `value(i)` is
    /// `Some(id)`, scanning slots in ascending order. Callers lay slots out in
    /// ascending id order, so the scan yields the canonical CSR order.
    fn emit(mut self, value: impl Fn(usize) -> Option<i64>) -> Components {
        let n = self.parent.len();
        const NONE: u32 = u32::MAX;
        // Pass 1: number components by first (= minimum) member; count sizes.
        let mut comp_of_root = vec![NONE; n];
        let mut comp_of_slot = vec![NONE; n];
        let mut counts: Vec<usize> = Vec::new();
        for (i, slot_comp) in comp_of_slot.iter_mut().enumerate() {
            if value(i).is_none() {
                continue;
            }
            let r = self.find(i as u32) as usize;
            let mut c = comp_of_root[r];
            if c == NONE {
                c = counts.len() as u32;
                comp_of_root[r] = c;
                counts.push(0);
            }
            counts[c as usize] += 1;
            *slot_comp = c;
        }
        // Pass 2: prefix-sum offsets, scatter members (ascending within each).
        let mut offsets = Vec::with_capacity(counts.len() + 1);
        let mut acc = 0usize;
        offsets.push(0);
        for &k in &counts {
            acc += k;
            offsets.push(acc);
        }
        let mut cursor: Vec<usize> = offsets[..counts.len()].to_vec();
        let mut members = vec![0i64; acc];
        for (i, &c) in comp_of_slot.iter().enumerate() {
            if c == NONE {
                continue;
            }
            let slot = &mut cursor[c as usize];
            members[*slot] = value(i).unwrap();
            *slot += 1;
        }
        Components { members, offsets }
    }
}

/// Core over an abstract id source: `n_ids` universe ids via `id_at`, `n_edges`
/// edges via `edge_at`. Vertices are the universe ∪ edge endpoints.
///
/// Ids are remapped once onto dense slots `0..n` laid out in ASCENDING id order:
/// when the id range is compact (span ≤ 2·inputs + 1024, the common case of
/// 0-based row positions) the slot is simply `id - min` (a presence bitmap marks
/// the real vertices); otherwise the distinct ids are sorted once and edges are
/// mapped by binary search. Union-find then runs over plain `Vec<u32>`.
fn components_by(
    n_ids: usize,
    id_at: impl Fn(usize) -> i64,
    n_edges: usize,
    edge_at: impl Fn(usize) -> (i64, i64),
) -> Components {
    let total = n_ids + 2 * n_edges;
    if total == 0 {
        return Components {
            members: Vec::new(),
            offsets: vec![0],
        };
    }
    let (mut lo, mut hi) = (i64::MAX, i64::MIN);
    for i in 0..n_ids {
        let v = id_at(i);
        lo = lo.min(v);
        hi = hi.max(v);
    }
    for e in 0..n_edges {
        let (a, b) = edge_at(e);
        lo = lo.min(a.min(b));
        hi = hi.max(a.max(b));
    }
    let span = (hi as i128 - lo as i128 + 1) as u128;
    if span <= (2 * total as u128 + 1024) && span <= u32::MAX as u128 {
        // Compact range: slot = id - lo.
        let span = span as usize;
        let mut present = vec![false; span];
        for i in 0..n_ids {
            present[(id_at(i) - lo) as usize] = true;
        }
        let mut uf = DenseUf::new(span);
        for e in 0..n_edges {
            let (a, b) = edge_at(e);
            let (sa, sb) = ((a - lo) as usize, (b - lo) as usize);
            present[sa] = true;
            present[sb] = true;
            uf.union(sa as u32, sb as u32);
        }
        uf.emit(|i| {
            if present[i] {
                Some(lo + i as i64)
            } else {
                None
            }
        })
    } else {
        // Sparse range: sort the distinct ids once, binary-search edge endpoints.
        let mut keys: Vec<i64> = Vec::with_capacity(total);
        keys.extend((0..n_ids).map(&id_at));
        for e in 0..n_edges {
            let (a, b) = edge_at(e);
            keys.push(a);
            keys.push(b);
        }
        keys.sort_unstable();
        keys.dedup();
        let slot = |v: i64| keys.binary_search(&v).expect("endpoint interned") as u32;
        let mut uf = DenseUf::new(keys.len());
        for e in 0..n_edges {
            let (a, b) = edge_at(e);
            uf.union(slot(a), slot(b));
        }
        uf.emit(|i| Some(keys[i]))
    }
}

/// Connected components over `all_ids` ∪ edge endpoints, as a canonical CSR
/// partition (see [`Components`]). Duplicate edges and self-loops are harmless;
/// duplicate ids in `all_ids` collapse.
pub fn connected_components_csr(edges: &[(i64, i64, f64)], all_ids: &[i64]) -> Components {
    components_by(
        all_ids.len(),
        |i| all_ids[i],
        edges.len(),
        |e| (edges[e].0, edges[e].1),
    )
}

/// [`connected_components_csr`] over `i32` endpoint columns + `i32` universe
/// (the wasm boundary's shape), without materializing `(i64, i64, f64)` tuples.
/// Edges are `(edges_a[i], edges_b[i])` for `i < min(len_a, len_b)`.
pub fn connected_components_csr_i32(
    edges_a: &[i32],
    edges_b: &[i32],
    all_ids: &[i32],
) -> Components {
    let n = edges_a.len().min(edges_b.len());
    components_by(
        all_ids.len(),
        |i| all_ids[i] as i64,
        n,
        |e| (edges_a[e] as i64, edges_b[e] as i64),
    )
}

/// Connected components over `all_ids` ∪ edge endpoints. Dense-index union-find
/// (union by size + path halving over `Vec<u32>`, ids remapped once to ascending
/// dense slots); replaces the earlier `HashMap` parent table. Output is
/// CANONICAL: members ascending within each component, components ordered by
/// their minimum member (the old kernel returned HashMap order, which every
/// caller re-sorted into exactly this). Component membership is independent of
/// union strategy, so the partition is identical to the Python union-by-rank.
pub fn connected_components(edges: &[(i64, i64, f64)], all_ids: &[i64]) -> Vec<Vec<i64>> {
    connected_components_csr(edges, all_ids).into_vecs()
}

/// Deterministic label-propagation communities over `all_ids` ∪ edge endpoints.
///
/// Each id starts in its own community. Repeatedly, in ASCENDING id order, each
/// id adopts the most frequent label among its (set) neighbors — ties broken by
/// the smallest label; a node with no neighbors keeps its own. Updates are
/// applied in place (asynchronous), so the processed/unprocessed split is fixed
/// by ascending id, making the result independent of input edge/id order. The
/// sweep repeats until a full pass makes no change or `max_iters` is hit (the
/// hard termination backstop). Adjacency is a SET — duplicate edges collapse and
/// self-loops `(a,a)` are ignored (a node never votes for its own label). Edge
/// weight is ignored (unweighted LP). Returns communities sorted by minimum id,
/// each member list sorted ascending; singletons included (parity with
/// `connected_components`).
///
/// Label propagation is intentionally a modest first kernel: on small or densely
/// connected graphs it tends to merge across bridges (community ≈ connected
/// component). A modularity-optimal method (Leiden) behind the same return shape
/// is the future quality upgrade.
pub fn label_propagation_communities(
    edges: &[(i64, i64, f64)],
    all_ids: &[i64],
    max_iters: u32,
) -> Vec<Vec<i64>> {
    use std::collections::BTreeSet;

    // Set adjacency over the id universe ∪ edge endpoints; drop self-loops.
    let mut adj: BTreeMap<i64, BTreeSet<i64>> = BTreeMap::new();
    for &id in all_ids {
        adj.entry(id).or_default();
    }
    for &(a, b, _s) in edges {
        adj.entry(a).or_default();
        adj.entry(b).or_default();
        if a != b {
            adj.get_mut(&a).unwrap().insert(b);
            adj.get_mut(&b).unwrap().insert(a);
        }
    }

    // Each node starts as its own label. BTreeMap keys are ascending.
    let nodes: Vec<i64> = adj.keys().copied().collect();
    let mut label: BTreeMap<i64, i64> = nodes.iter().map(|&id| (id, id)).collect();

    for _ in 0..max_iters {
        let mut changed = false;
        for &v in &nodes {
            let neighbors = &adj[&v];
            if neighbors.is_empty() {
                continue; // no neighbors → keep own label
            }
            // Tally neighbor labels (current/in-place values).
            let mut freq: BTreeMap<i64, usize> = BTreeMap::new();
            for &u in neighbors {
                *freq.entry(label[&u]).or_insert(0) += 1;
            }
            // Most frequent; ascending-label iteration + strict `>` keeps the
            // SMALLEST label among those tied for the max count.
            let mut best_label = v;
            let mut best_count = 0usize;
            for (&lab, &cnt) in &freq {
                if cnt > best_count {
                    best_count = cnt;
                    best_label = lab;
                }
            }
            if best_label != label[&v] {
                label.insert(v, best_label);
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }

    // Group by final label; members ascending (nodes iterated ascending).
    let mut groups: BTreeMap<i64, Vec<i64>> = BTreeMap::new();
    for &v in &nodes {
        groups.entry(label[&v]).or_default().push(v);
    }
    let mut out: Vec<Vec<i64>> = groups.into_values().collect();
    out.sort_by_key(|c| c[0]); // c[0] is the min member (ascending push order)
    out
}

/// Arrow columnar dedup over int64 id columns + float64 score. Validates types,
/// reads the columns, runs `dedup_pairs_max_score`, returns three Arrow arrays.
#[cfg(feature = "arrow")]
pub fn dedup_pairs_arrow_data(
    id_a: ArrayData,
    id_b: ArrayData,
    score: ArrayData,
) -> Result<(ArrayData, ArrayData, ArrayData), String> {
    if id_a.data_type() != &DataType::Int64 {
        return Err(format!(
            "dedup_pairs_arrow_data: id_a column must be Int64, got {:?}",
            id_a.data_type()
        ));
    }
    if id_b.data_type() != &DataType::Int64 {
        return Err(format!(
            "dedup_pairs_arrow_data: id_b column must be Int64, got {:?}",
            id_b.data_type()
        ));
    }
    if score.data_type() != &DataType::Float64 {
        return Err(format!(
            "dedup_pairs_arrow_data: score column must be Float64, got {:?}",
            score.data_type()
        ));
    }
    if id_a.len() != id_b.len() || id_a.len() != score.len() {
        return Err(format!(
            "dedup_pairs_arrow_data: column length mismatch (id_a={}, id_b={}, score={})",
            id_a.len(),
            id_b.len(),
            score.len()
        ));
    }
    let id_a = Int64Array::from(id_a);
    let id_b = Int64Array::from(id_b);
    let score = Float64Array::from(score);
    let mut pairs: Vec<(i64, i64, f64)> = Vec::with_capacity(id_a.len());
    for i in 0..id_a.len() {
        if id_a.is_null(i) || id_b.is_null(i) || score.is_null(i) {
            continue;
        }
        pairs.push((id_a.value(i), id_b.value(i), score.value(i)));
    }
    let deduped = dedup_pairs_max_score(&pairs);
    let mut out_a = Vec::with_capacity(deduped.len());
    let mut out_b = Vec::with_capacity(deduped.len());
    let mut out_s = Vec::with_capacity(deduped.len());
    for (a, b, s) in deduped {
        out_a.push(a);
        out_b.push(b);
        out_s.push(s);
    }
    Ok((
        Int64Array::from(out_a).to_data(),
        Int64Array::from(out_b).to_data(),
        Float64Array::from(out_s).to_data(),
    ))
}

/// String-id dedup: id columns are Utf8 (StringArray). Builds a first-seen Dict,
/// runs the i64 kernel, maps the deduped pairs back to the original strings.
#[cfg(feature = "arrow")]
pub fn dedup_pairs_arrow_data_utf8(
    id_a: ArrayData,
    id_b: ArrayData,
    score: ArrayData,
) -> Result<(ArrayData, ArrayData, ArrayData), String> {
    if id_a.data_type() != &DataType::Utf8 {
        return Err(format!(
            "dedup_pairs_arrow_data_utf8: id_a column must be Utf8, got {:?}",
            id_a.data_type()
        ));
    }
    if id_b.data_type() != &DataType::Utf8 {
        return Err(format!(
            "dedup_pairs_arrow_data_utf8: id_b column must be Utf8, got {:?}",
            id_b.data_type()
        ));
    }
    if score.data_type() != &DataType::Float64 {
        return Err(format!(
            "dedup_pairs_arrow_data_utf8: score column must be Float64, got {:?}",
            score.data_type()
        ));
    }
    if id_a.len() != id_b.len() || id_a.len() != score.len() {
        return Err(format!(
            "dedup_pairs_arrow_data_utf8: column length mismatch (id_a={}, id_b={}, score={})",
            id_a.len(),
            id_b.len(),
            score.len()
        ));
    }
    let id_a = StringArray::from(id_a);
    let id_b = StringArray::from(id_b);
    let score = Float64Array::from(score);
    let mut dict = Dict::new();
    let mut pairs: Vec<(i64, i64, f64)> = Vec::with_capacity(id_a.len());
    for i in 0..id_a.len() {
        if id_a.is_null(i) || id_b.is_null(i) || score.is_null(i) {
            continue;
        }
        let a = dict.intern(id_a.value(i));
        let b = dict.intern(id_b.value(i));
        pairs.push((a, b, score.value(i)));
    }
    let deduped = dedup_pairs_max_score(&pairs);
    let mut out_a: Vec<&str> = Vec::with_capacity(deduped.len());
    let mut out_b: Vec<&str> = Vec::with_capacity(deduped.len());
    let mut out_s: Vec<f64> = Vec::with_capacity(deduped.len());
    for (a, b, s) in &deduped {
        let sa = dict
            .resolve(*a)
            .ok_or_else(|| format!("dedup_pairs_arrow_data_utf8: unresolved interned id {a}"))?;
        let sb = dict
            .resolve(*b)
            .ok_or_else(|| format!("dedup_pairs_arrow_data_utf8: unresolved interned id {b}"))?;
        out_a.push(sa);
        out_b.push(sb);
        out_s.push(*s);
    }
    Ok((
        StringArray::from(out_a).to_data(),
        StringArray::from(out_b).to_data(),
        Float64Array::from(out_s).to_data(),
    ))
}

/// Arrow columnar connected components. Edge columns int64/int64/float64 + an
/// int64 `all_ids` universe column. Returns ONE Arrow `List<Int64>` array: one
/// list element per component, each a sorted list of member ids.
#[cfg(feature = "arrow")]
pub fn connected_components_arrow_data(
    id_a: ArrayData,
    id_b: ArrayData,
    score: ArrayData,
    all_ids: ArrayData,
) -> Result<ArrayData, String> {
    if id_a.data_type() != &DataType::Int64 {
        return Err(format!(
            "connected_components_arrow_data: id_a column must be Int64, got {:?}",
            id_a.data_type()
        ));
    }
    if id_b.data_type() != &DataType::Int64 {
        return Err(format!(
            "connected_components_arrow_data: id_b column must be Int64, got {:?}",
            id_b.data_type()
        ));
    }
    if score.data_type() != &DataType::Float64 {
        return Err(format!(
            "connected_components_arrow_data: score column must be Float64, got {:?}",
            score.data_type()
        ));
    }
    if all_ids.data_type() != &DataType::Int64 {
        return Err(format!(
            "connected_components_arrow_data: all_ids column must be Int64, got {:?}",
            all_ids.data_type()
        ));
    }
    if id_a.len() != id_b.len() || id_a.len() != score.len() {
        return Err(format!(
            "connected_components_arrow_data: edge column length mismatch (id_a={}, id_b={}, score={})",
            id_a.len(),
            id_b.len(),
            score.len()
        ));
    }
    let id_a = Int64Array::from(id_a);
    let id_b = Int64Array::from(id_b);
    let score = Float64Array::from(score);
    let all_ids = Int64Array::from(all_ids);
    let mut edges: Vec<(i64, i64, f64)> = Vec::with_capacity(id_a.len());
    for i in 0..id_a.len() {
        if id_a.is_null(i) || id_b.is_null(i) || score.is_null(i) {
            continue;
        }
        edges.push((id_a.value(i), id_b.value(i), score.value(i)));
    }
    let mut ids: Vec<i64> = Vec::with_capacity(all_ids.len());
    for i in 0..all_ids.len() {
        if all_ids.is_null(i) {
            continue;
        }
        ids.push(all_ids.value(i));
    }
    let mut comps = connected_components(&edges, &ids);
    for c in comps.iter_mut() {
        c.sort_unstable();
    }
    let mut builder = ListBuilder::new(Int64Builder::new());
    for comp in &comps {
        for &member in comp {
            builder.values().append_value(member);
        }
        builder.append(true);
    }
    let list: ListArray = builder.finish();
    Ok(list.to_data())
}

/// String-id connected components. Edge + universe columns are Utf8. Interns via
/// a first-seen Dict, runs the i64 kernel, maps members back to strings, sorts
/// each component by the original string ascending, returns a `List<Utf8>`.
#[cfg(feature = "arrow")]
pub fn connected_components_arrow_data_utf8(
    id_a: ArrayData,
    id_b: ArrayData,
    score: ArrayData,
    all_ids: ArrayData,
) -> Result<ArrayData, String> {
    if id_a.data_type() != &DataType::Utf8 {
        return Err(format!(
            "connected_components_arrow_data_utf8: id_a column must be Utf8, got {:?}",
            id_a.data_type()
        ));
    }
    if id_b.data_type() != &DataType::Utf8 {
        return Err(format!(
            "connected_components_arrow_data_utf8: id_b column must be Utf8, got {:?}",
            id_b.data_type()
        ));
    }
    if score.data_type() != &DataType::Float64 {
        return Err(format!(
            "connected_components_arrow_data_utf8: score column must be Float64, got {:?}",
            score.data_type()
        ));
    }
    if all_ids.data_type() != &DataType::Utf8 {
        return Err(format!(
            "connected_components_arrow_data_utf8: all_ids column must be Utf8, got {:?}",
            all_ids.data_type()
        ));
    }
    if id_a.len() != id_b.len() || id_a.len() != score.len() {
        return Err(format!(
            "connected_components_arrow_data_utf8: edge column length mismatch (id_a={}, id_b={}, score={})",
            id_a.len(),
            id_b.len(),
            score.len()
        ));
    }
    let id_a = StringArray::from(id_a);
    let id_b = StringArray::from(id_b);
    let score = Float64Array::from(score);
    let all_ids = StringArray::from(all_ids);
    let mut dict = Dict::new();
    let mut edges: Vec<(i64, i64, f64)> = Vec::with_capacity(id_a.len());
    for i in 0..id_a.len() {
        if id_a.is_null(i) || id_b.is_null(i) || score.is_null(i) {
            continue;
        }
        let a = dict.intern(id_a.value(i));
        let b = dict.intern(id_b.value(i));
        edges.push((a, b, score.value(i)));
    }
    let mut ids: Vec<i64> = Vec::with_capacity(all_ids.len());
    for i in 0..all_ids.len() {
        if all_ids.is_null(i) {
            continue;
        }
        ids.push(dict.intern(all_ids.value(i)));
    }
    let comps = connected_components(&edges, &ids);
    let mut builder = ListBuilder::new(StringBuilder::new());
    for comp in &comps {
        let mut members: Vec<&str> = Vec::with_capacity(comp.len());
        for &id in comp {
            let s = dict.resolve(id).ok_or_else(|| {
                format!("connected_components_arrow_data_utf8: unresolved interned id {id}")
            })?;
            members.push(s);
        }
        members.sort_unstable();
        for m in members {
            builder.values().append_value(m);
        }
        builder.append(true);
    }
    let list: ListArray = builder.finish();
    Ok(list.to_data())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dedup_keeps_max_and_canonicalizes() {
        let got = dedup_pairs_max_score(&[(2, 1, 0.5), (1, 2, 0.9), (3, 3, 0.1)]);
        assert_eq!(got, vec![(1, 2, 0.9), (3, 3, 0.1)]);
    }

    #[test]
    fn cc_groups_transitive_and_includes_singletons() {
        let comps = connected_components(&[(1, 2, 0.9), (2, 3, 0.8)], &[1, 2, 3, 4]);
        let mut sorted: Vec<Vec<i64>> = comps
            .iter()
            .map(|c| {
                let mut v = c.clone();
                v.sort();
                v
            })
            .collect();
        sorted.sort();
        assert_eq!(sorted, vec![vec![1, 2, 3], vec![4]]);
    }

    /// The pre-dense kernel (HashMap parent table, naive union), kept as the
    /// oracle: the dense kernel must produce its partition, canonicalized.
    fn reference_components(edges: &[(i64, i64, f64)], all_ids: &[i64]) -> Vec<Vec<i64>> {
        use std::collections::HashMap;
        fn find(parent: &mut HashMap<i64, i64>, x: i64) -> i64 {
            let mut r = x;
            while parent[&r] != r {
                r = parent[&r];
            }
            r
        }
        let mut parent: HashMap<i64, i64> = HashMap::new();
        for &id in all_ids {
            parent.entry(id).or_insert(id);
        }
        for &(a, b, _) in edges {
            parent.entry(a).or_insert(a);
            parent.entry(b).or_insert(b);
        }
        for &(a, b, _) in edges {
            let (ra, rb) = (find(&mut parent, a), find(&mut parent, b));
            if ra != rb {
                parent.insert(ra, rb);
            }
        }
        let keys: Vec<i64> = parent.keys().copied().collect();
        let mut groups: HashMap<i64, Vec<i64>> = HashMap::new();
        for k in keys {
            let r = find(&mut parent, k);
            groups.entry(r).or_default().push(k);
        }
        let mut out: Vec<Vec<i64>> = groups.into_values().collect();
        for c in out.iter_mut() {
            c.sort_unstable();
        }
        out.sort_by_key(|c| c[0]);
        out
    }

    #[test]
    fn cc_order_is_canonical_on_adversarial_inputs() {
        // Duplicate + reversed edges, self loops, isolated nodes, duplicate
        // universe ids, negative and extreme ids (forces the sparse remap).
        let big = i64::MAX;
        let small = i64::MIN;
        let edges = [
            (9, 3, 0.1),
            (3, 9, 0.2),
            (9, 3, 0.3),
            (7, 7, 0.4),
            (big, -5, 0.5),
            (-5, small, 0.6),
            (1_000_000_000_000, 2, 0.7),
            (2, 2, 0.8),
            (40, 41, 0.9),
        ];
        let all_ids = [41, 0, 9, 0, 6, 1_000_000_000_000, 7, 6];
        let want = vec![
            vec![small, -5, big],
            vec![0],
            vec![2, 1_000_000_000_000],
            vec![3, 9],
            vec![6],
            vec![7],
            vec![40, 41],
        ];
        assert_eq!(connected_components(&edges, &all_ids), want);
        assert_eq!(reference_components(&edges, &all_ids), want);
        // Edge order and universe order do not change the output.
        let mut rev = edges.to_vec();
        rev.reverse();
        let mut ids_rev = all_ids.to_vec();
        ids_rev.reverse();
        assert_eq!(connected_components(&rev, &ids_rev), want);
        // The i32 entry point agrees on the compact (dense-range) path.
        let csr = connected_components_csr_i32(&[5, 1, 1, 3, 3], &[1, 5, 1, 4, 2], &[6, 0, 2]);
        assert_eq!(
            csr.into_vecs(),
            vec![vec![0], vec![1, 5], vec![2, 3, 4], vec![6]]
        );
    }

    #[test]
    fn cc_empty_inputs() {
        assert!(connected_components(&[], &[]).is_empty());
        let csr = connected_components_csr(&[], &[]);
        assert_eq!(csr.len(), 0);
        assert_eq!(csr.offsets, vec![0]);
        assert_eq!(connected_components(&[(4, 4, 0.0)], &[]), vec![vec![4]]);
    }

    #[test]
    fn cc_matches_reference_on_random_graphs_both_remap_paths() {
        // Deterministic LCG; the `scale` multiplier flips compact vs sparse remap.
        let mut seed: u64 = 0x9E37_79B9_7F4A_7C15;
        let mut next = move || {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            seed >> 33
        };
        for case in 0..200 {
            let n = 1 + (next() % 300) as i64;
            let scale: i64 = if case % 2 == 0 { 1 } else { 1_000_003 };
            let offset: i64 = (next() % 1000) as i64 - 500;
            let m = (next() % (2 * n as u64 + 1)) as usize;
            let edges: Vec<(i64, i64, f64)> = (0..m)
                .map(|_| {
                    let a = (next() % (n as u64 + 5)) as i64 * scale + offset;
                    let b = (next() % (n as u64 + 5)) as i64 * scale + offset;
                    (a, b, 0.0)
                })
                .collect();
            let all_ids: Vec<i64> = (0..n)
                .filter(|_| next() % 4 != 0)
                .map(|i| i * scale + offset)
                .collect();
            assert_eq!(
                connected_components(&edges, &all_ids),
                reference_components(&edges, &all_ids),
                "case {case}"
            );
        }
    }

    #[test]
    fn lp_disconnected_components_and_singletons() {
        // two separate triangles + an isolated node 6
        let edges = [
            (0, 1, 1.0),
            (1, 2, 1.0),
            (0, 2, 1.0),
            (3, 4, 1.0),
            (4, 5, 1.0),
            (3, 5, 1.0),
        ];
        let got = label_propagation_communities(&edges, &[0, 1, 2, 3, 4, 5, 6], 100);
        assert_eq!(got, vec![vec![0, 1, 2], vec![3, 4, 5], vec![6]]);
    }

    #[test]
    fn lp_connected_graph_one_community() {
        let got = label_propagation_communities(&[(0, 1, 1.0), (1, 2, 1.0)], &[0, 1, 2], 100);
        assert_eq!(got, vec![vec![0, 1, 2]]);
    }

    #[test]
    fn lp_deterministic_under_input_permutation() {
        let edges_a = [(0, 1, 1.0), (1, 2, 1.0), (3, 4, 1.0)];
        let edges_b = [(4, 3, 1.0), (2, 1, 1.0), (1, 0, 1.0)]; // shuffled + reversed
        let a = label_propagation_communities(&edges_a, &[0, 1, 2, 3, 4], 100);
        let b = label_propagation_communities(&edges_b, &[4, 3, 2, 1, 0], 100);
        assert_eq!(a, b);
    }

    #[test]
    fn lp_dup_edges_and_self_loops_ignored() {
        let plain = label_propagation_communities(&[(0, 1, 1.0), (1, 2, 1.0)], &[0, 1, 2], 100);
        let noisy = label_propagation_communities(
            &[
                (0, 1, 1.0),
                (1, 0, 1.0),
                (1, 2, 1.0),
                (2, 2, 1.0),
                (0, 0, 1.0),
            ],
            &[0, 1, 2],
            100,
        );
        assert_eq!(plain, noisy);
    }

    #[test]
    fn lp_max_iters_cutoff_returns_well_formed_partition() {
        // chain that may need several sweeps; cap at 1 -> still a valid partition
        let got = label_propagation_communities(
            &[(0, 1, 1.0), (1, 2, 1.0), (2, 3, 1.0)],
            &[0, 1, 2, 3],
            1,
        );
        // every id assigned exactly once
        let mut all: Vec<i64> = got.iter().flatten().copied().collect();
        all.sort();
        assert_eq!(all, vec![0, 1, 2, 3]);
    }

    #[cfg(feature = "arrow")]
    use arrow::array::{Array, Float64Array, Int64Array, ListArray, StringArray};

    #[cfg(feature = "arrow")]
    #[test]
    fn dedup_arrow_int64_canonicalizes_and_keeps_max() {
        let id_a = Int64Array::from(vec![2_i64, 1]).to_data();
        let id_b = Int64Array::from(vec![1_i64, 2]).to_data();
        let score = Float64Array::from(vec![0.5_f64, 0.9]).to_data();
        let (out_a, out_b, out_s) = dedup_pairs_arrow_data(id_a, id_b, score).unwrap();
        let a = Int64Array::from(out_a);
        let b = Int64Array::from(out_b);
        let s = Float64Array::from(out_s);
        assert_eq!(a.len(), 1);
        assert_eq!(a.value(0), 1);
        assert_eq!(b.value(0), 2);
        assert!((s.value(0) - 0.9).abs() < 1e-12);
    }

    #[cfg(feature = "arrow")]
    #[test]
    fn dedup_arrow_utf8_maps_back_to_strings() {
        let id_a = StringArray::from(vec!["b", "a"]).to_data();
        let id_b = StringArray::from(vec!["a", "b"]).to_data();
        let score = Float64Array::from(vec![0.5_f64, 0.9]).to_data();
        let (out_a, out_b, out_s) = dedup_pairs_arrow_data_utf8(id_a, id_b, score).unwrap();
        let a = StringArray::from(out_a);
        let b = StringArray::from(out_b);
        let s = Float64Array::from(out_s);
        assert_eq!(a.len(), 1);
        // first-seen intern: "b"=0, "a"=1; canonical (min,max) i64 => (0,1) => ("b","a")
        let pair = (a.value(0), b.value(0));
        assert_eq!(pair, ("b", "a"));
        assert!((s.value(0) - 0.9).abs() < 1e-12);
    }

    #[cfg(feature = "arrow")]
    fn read_list_int64(out: arrow::array::ArrayData) -> Vec<Vec<i64>> {
        let list = ListArray::from(out);
        let mut comps = Vec::new();
        for i in 0..list.len() {
            let vals = list.value(i);
            let int = vals.as_any().downcast_ref::<Int64Array>().unwrap();
            comps.push((0..int.len()).map(|j| int.value(j)).collect());
        }
        comps
    }

    #[cfg(feature = "arrow")]
    fn read_list_utf8(out: arrow::array::ArrayData) -> Vec<Vec<String>> {
        let list = ListArray::from(out);
        let mut comps = Vec::new();
        for i in 0..list.len() {
            let vals = list.value(i);
            let strs = vals.as_any().downcast_ref::<StringArray>().unwrap();
            comps.push((0..strs.len()).map(|j| strs.value(j).to_string()).collect());
        }
        comps
    }

    #[cfg(feature = "arrow")]
    #[test]
    fn cc_arrow_int64_returns_sorted_list() {
        let id_a = Int64Array::from(vec![1_i64, 2]).to_data();
        let id_b = Int64Array::from(vec![2_i64, 3]).to_data();
        let score = Float64Array::from(vec![0.9_f64, 0.8]).to_data();
        let all_ids = Int64Array::from(vec![1_i64, 2, 3, 4]).to_data();
        let out = connected_components_arrow_data(id_a, id_b, score, all_ids).unwrap();
        let mut comps = read_list_int64(out);
        comps.sort();
        assert_eq!(comps, vec![vec![1, 2, 3], vec![4]]);
    }

    #[cfg(feature = "arrow")]
    #[test]
    fn cc_arrow_utf8_returns_sorted_list() {
        let id_a = StringArray::from(vec!["x", "y"]).to_data();
        let id_b = StringArray::from(vec!["y", "z"]).to_data();
        let score = Float64Array::from(vec![0.9_f64, 0.8]).to_data();
        let all_ids = StringArray::from(vec!["x", "y", "z", "w"]).to_data();
        let out = connected_components_arrow_data_utf8(id_a, id_b, score, all_ids).unwrap();
        let mut comps = read_list_utf8(out);
        comps.sort();
        assert_eq!(
            comps,
            vec![
                vec!["w".to_string()],
                vec!["x".to_string(), "y".to_string(), "z".to_string()],
            ]
        );
    }
}
