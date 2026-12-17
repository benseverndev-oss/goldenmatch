//! The controller's per-iteration `ComplexityProfile` and its health rollup.
//!
//! Port oracle: `goldenmatch/core/complexity_profile.py`. The host measures
//! every field (block sizes, transitivity, the score histogram's masses); the
//! core only reads them. Maps keep the host's insertion order (`IndexMap`),
//! because several rules pick "the first column that qualifies" and Python
//! iterates dicts in insertion order.
use indexmap::IndexMap;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Health {
    Green,
    Yellow,
    Red,
}

impl Health {
    pub fn rank(self) -> i64 {
        match self {
            Health::Green => 0,
            Health::Yellow => 1,
            Health::Red => 2,
        }
    }
}

fn max_severity(vs: &[Health]) -> Health {
    vs.iter().copied().max().unwrap_or(Health::Green)
}

/// `_GIANT_CLUSTER_FRACTION`
pub const GIANT_CLUSTER_FRACTION: f64 = 0.1;
/// `_GIANT_CLUSTER_MIN_SIZE`
pub const GIANT_CLUSTER_MIN_SIZE: i64 = 10;
/// `_CAP_SATURATION_FRACTION`
pub const CAP_SATURATION_FRACTION: f64 = 0.5;
/// `_MIN_TRANSITIVITY`
pub const MIN_TRANSITIVITY: f64 = 0.85;
const LARGEST_BLOCK_PAIR_SHARE_RED: f64 = 0.10;
const LARGEST_BLOCK_FAIR_SHARE_MULTIPLE: f64 = 4.0;
const MIN_DIP_SUPPORT: i64 = 30;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct DataProfile {
    pub n_rows: i64,
    pub n_cols: i64,
    pub column_types: IndexMap<String, String>,
    pub cardinality_ratio: IndexMap<String, f64>,
    pub null_rate: IndexMap<String, f64>,
    pub n_full_rows: Option<i64>,
}

impl DataProfile {
    pub fn effective_n_rows(&self) -> i64 {
        self.n_full_rows.unwrap_or(self.n_rows)
    }
    pub fn health(&self) -> Health {
        if self.n_rows == 0 {
            Health::Red
        } else if self.n_cols == 1 {
            Health::Yellow
        } else {
            Health::Green
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct DomainProfile {
    pub confidence: f64,
    pub derived_columns: Vec<String>,
}

impl DomainProfile {
    pub fn health(&self) -> Health {
        if self.confidence < 0.3 && !self.derived_columns.is_empty() {
            Health::Yellow
        } else {
            Health::Green
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct FieldStats {
    pub post_transform_cardinality_ratio: f64,
    pub sample_n_rows: Option<i64>,
    pub singleton_count: Option<i64>,
    pub doubleton_count: Option<i64>,
}

impl FieldStats {
    /// Chao1 full-data cardinality (`FieldStats.estimated_full_cardinality`).
    pub fn estimated_full_cardinality(&self, n_full_rows: i64) -> f64 {
        let (Some(sample), Some(f1), Some(f2)) = (
            self.sample_n_rows,
            self.singleton_count,
            self.doubleton_count,
        ) else {
            return self.post_transform_cardinality_ratio;
        };
        if sample <= 0 || n_full_rows <= 0 {
            return self.post_transform_cardinality_ratio;
        }
        // int() truncates toward zero.
        let s_sample = (self.post_transform_cardinality_ratio * sample as f64).trunc();
        let est = s_sample + (f1 * f1) as f64 / (2 * (f2 + 1)) as f64;
        f64::min(1.0, est / n_full_rows as f64)
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct MatchkeyProfile {
    pub per_field: IndexMap<String, FieldStats>,
}

impl MatchkeyProfile {
    pub fn health(&self, n_full_rows: Option<i64>) -> Health {
        let mut vs = Vec::new();
        for fs in self.per_field.values() {
            if fs.post_transform_cardinality_ratio == 0.0 {
                vs.push(Health::Red);
                continue;
            }
            let eff = match n_full_rows {
                Some(n) => fs.estimated_full_cardinality(n),
                None => fs.post_transform_cardinality_ratio,
            };
            if eff > 0.95 {
                vs.push(Health::Yellow);
            }
        }
        max_severity(&vs)
    }
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct BlockingProfile {
    pub n_blocks: i64,
    pub total_comparisons: i64,
    pub reduction_ratio: f64,
    pub block_sizes_p50: i64,
    pub block_sizes_p99: i64,
    pub block_sizes_max: i64,
    pub singleton_block_count: i64,
    #[serde(default = "default_true")]
    pub measured: bool,
}

impl Default for BlockingProfile {
    fn default() -> Self {
        Self {
            n_blocks: 0,
            total_comparisons: 0,
            reduction_ratio: 0.0,
            block_sizes_p50: 0,
            block_sizes_p99: 0,
            block_sizes_max: 0,
            singleton_block_count: 0,
            measured: true,
        }
    }
}

impl BlockingProfile {
    pub fn largest_block_pair_share(&self) -> f64 {
        if self.total_comparisons <= 0 || self.block_sizes_max < 2 {
            return 0.0;
        }
        let biggest = self.block_sizes_max * (self.block_sizes_max - 1) / 2;
        biggest as f64 / self.total_comparisons as f64
    }

    pub fn red_reason(&self) -> Option<&'static str> {
        if !self.measured {
            return None;
        }
        if self.n_blocks == 0 {
            return Some("blocking_no_blocks");
        }
        let skew_bar = f64::max(
            LARGEST_BLOCK_PAIR_SHARE_RED,
            LARGEST_BLOCK_FAIR_SHARE_MULTIPLE / self.n_blocks as f64,
        );
        if self.largest_block_pair_share() > skew_bar {
            return Some("blocking_skewed");
        }
        if self.reduction_ratio < 0.5 {
            return Some("blocking_too_coarse");
        }
        None
    }

    pub fn health(&self) -> Health {
        if !self.measured {
            return Health::Green;
        }
        if self.red_reason().is_some() {
            return Health::Red;
        }
        if self.singleton_block_count as f64 / self.n_blocks as f64 > 0.5 {
            return Health::Yellow;
        }
        Health::Green
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ScoringProfile {
    pub n_pairs_scored: i64,
    pub candidates_compared: i64,
    pub candidates_counted: bool,
    pub dip_statistic: f64,
    pub mass_above_threshold: f64,
    pub mass_in_borderline: f64,
    pub random_pair_above_threshold_rate: Option<f64>,
    pub admitted_fraction: Option<f64>,
}

impl ScoringProfile {
    pub fn red_reason(&self) -> Option<&'static str> {
        if self.candidates_compared == 0 && self.n_pairs_scored == 0 {
            return Some("scoring_no_candidates");
        }
        if self.mass_above_threshold == 0.0 {
            return Some("scoring_nothing_above_threshold");
        }
        if self.dip_statistic < 0.005 && self.n_pairs_scored >= MIN_DIP_SUPPORT {
            return Some("scoring_unimodal");
        }
        None
    }

    pub fn health(&self) -> Health {
        if self.red_reason().is_some() {
            return Health::Red;
        }
        let tail = self.admitted_fraction.unwrap_or(self.mass_above_threshold);
        if self.mass_in_borderline > 0.3 && self.mass_in_borderline > tail {
            return Health::Yellow;
        }
        Health::Green
    }
}

fn default_one() -> f64 {
    1.0
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ClusterProfile {
    pub n_clusters: i64,
    pub cluster_size_max: i64,
    #[serde(default = "default_one")]
    pub transitivity_rate: f64,
    pub oversized_cluster_count: i64,
    pub bridge_edge_count: i64,
    pub max_cluster_size: i64,
}

impl Default for ClusterProfile {
    fn default() -> Self {
        Self {
            n_clusters: 0,
            cluster_size_max: 0,
            transitivity_rate: 1.0,
            oversized_cluster_count: 0,
            bridge_edge_count: 0,
            max_cluster_size: 0,
        }
    }
}

impl ClusterProfile {
    pub fn red_reason(&self, n_rows: i64) -> Option<&'static str> {
        if self.max_cluster_size > 0
            && self.cluster_size_max as f64
                >= CAP_SATURATION_FRACTION * self.max_cluster_size as f64
        {
            return Some("cluster_giant");
        }
        if n_rows > 0
            && self.cluster_size_max as f64 > GIANT_CLUSTER_FRACTION * n_rows as f64
            && self.cluster_size_max >= GIANT_CLUSTER_MIN_SIZE
        {
            return Some("cluster_giant");
        }
        if self.transitivity_rate < MIN_TRANSITIVITY {
            return Some("cluster_low_transitivity");
        }
        None
    }

    pub fn health(&self, n_rows: i64) -> Health {
        if self.red_reason(n_rows).is_some() {
            return Health::Red;
        }
        if self.oversized_cluster_count > 0 {
            return Health::Yellow;
        }
        Health::Green
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ZeroLabelProfile {
    pub overall_confidence: f64,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct ComplexityProfile {
    pub data: DataProfile,
    pub domain: DomainProfile,
    pub matchkey: MatchkeyProfile,
    pub blocking: BlockingProfile,
    pub scoring: ScoringProfile,
    pub cluster: ClusterProfile,
    pub zero_label: Option<ZeroLabelProfile>,
}

impl ComplexityProfile {
    /// `ComplexityProfile.scoring_health` (#2988).
    pub fn scoring_health(&self) -> Health {
        let reason = self.scoring.red_reason();
        if matches!(
            reason,
            Some("scoring_no_candidates") | Some("scoring_nothing_above_threshold")
        ) && self.cluster.cluster_size_max >= 2
        {
            return Health::Green;
        }
        self.scoring.health()
    }

    /// `ComplexityProfile.health`: the worst of the six sub-verdicts.
    pub fn health(&self) -> Health {
        max_severity(&[
            self.data.health(),
            self.domain.health(),
            self.matchkey.health(Some(self.data.effective_n_rows())),
            self.blocking.health(),
            self.scoring_health(),
            self.cluster.health(self.data.n_rows),
        ])
    }

    /// `normalized_signal_vector`: the convergence-distance signals.
    pub fn normalized_signal_vector(&self) -> [f64; 8] {
        let n = self.data.n_rows.max(1) as f64;
        [
            self.blocking.reduction_ratio.min(1.0),
            (self.blocking.block_sizes_p99 as f64 / n).min(1.0),
            (self.scoring.dip_statistic / 0.1).min(1.0),
            self.scoring.mass_above_threshold,
            self.scoring.mass_in_borderline,
            self.cluster.transitivity_rate,
            (self.cluster.cluster_size_max as f64 / n).min(1.0),
            if self.cluster.n_clusters > 0 {
                1.0
            } else {
                0.0
            },
        ]
    }

    /// `_read_metric`: a dotted numeric path into the profile, or None.
    pub fn read_metric(&self, dotted: &str) -> Option<f64> {
        let v = serde_json::to_value(self).ok()?;
        let mut node = &v;
        for part in dotted.split('.') {
            node = node.get(part)?;
            if node.is_null() {
                return None;
            }
        }
        match node {
            serde_json::Value::Number(n) => n.as_f64(),
            serde_json::Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
            _ => None,
        }
    }
}
