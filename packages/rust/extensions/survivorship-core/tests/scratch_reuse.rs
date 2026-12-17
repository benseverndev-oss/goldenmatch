//! A reused [`DecideScratch`] decides exactly what a fresh one does.
//!
//! The hot-path callers (native `golden_fused`, `survivorship_decide`, the wasm
//! wrapper) keep one scratch per thread for the whole golden stage, so any state
//! a decision leaves behind -- a tally not cleared, a non-null list not
//! truncated -- would change a LATER cluster's survivor without raising
//! anything. This drives one scratch through thousands of fields of every
//! strategy and of varying sizes (large then small, so a stale tail is there to
//! read) and holds every answer to a fresh-scratch decision.
use goldenmatch_survivorship_core::decide::{
    decide, decide_non_null, decide_non_null_with, decide_with, non_null, ClusterField,
    DecideScratch, Strategy,
};

/// SplitMix64: deterministic, dependency-free.
struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
}

struct Field {
    codes: Vec<i64>,
    lens: Vec<usize>,
    weights: Option<Vec<f64>>,
    sources: Vec<i64>,
    priority: Vec<i64>,
    dates: Vec<i64>,
    date_null: Vec<i64>,
    edges: Vec<(usize, usize, f64)>,
}

fn random_field(rng: &mut Rng, n: usize) -> Field {
    // Few distinct codes so votes tie and tallies collide across fields.
    let distinct = 1 + rng.below(4) as i64;
    let codes: Vec<i64> = (0..n)
        .map(|_| {
            if rng.below(5) == 0 {
                -1
            } else {
                rng.below(distinct as u64) as i64
            }
        })
        .collect();
    let lens = (0..n).map(|_| rng.below(4) as usize).collect();
    let weights = (rng.below(2) == 0).then(|| (0..n).map(|_| rng.below(3) as f64 / 2.0).collect());
    let sources = (0..n).map(|_| rng.below(4) as i64 - 1).collect();
    let priority = (0..rng.below(4)).map(|_| rng.below(4) as i64 - 1).collect();
    let dates = (0..n).map(|_| rng.below(3) as i64).collect();
    let date_null = (0..n).map(|_| i64::from(rng.below(4) == 0)).collect();
    let edges = (0..rng.below(2 * n as u64 + 1))
        .map(|_| {
            (
                rng.below(n as u64) as usize,
                rng.below(n as u64) as usize,
                rng.below(5) as f64 / 4.0,
            )
        })
        .collect();
    Field {
        codes,
        lens,
        weights,
        sources,
        priority,
        dates,
        date_null,
        edges,
    }
}

fn view(f: &Field) -> ClusterField<'_, impl Fn(usize) -> usize + '_> {
    ClusterField {
        codes: &f.codes,
        char_len: move |l: usize| f.lens[l],
        weights: f.weights.as_deref(),
        sources: &f.sources,
        priority: &f.priority,
        dates: &f.dates,
        date_null: &f.date_null,
        edges: &f.edges,
    }
}

#[test]
fn reused_scratch_matches_fresh_across_sizes() {
    let mut rng = Rng(0x5EED);
    let mut scratch = DecideScratch::new();
    let mut decided = 0usize;
    let mut contested = 0usize;
    for round in 0..4000 {
        // Sawtooth sizes: a big field, then smaller ones that a stale tail of
        // the big one's buffers would corrupt.
        let n = match round % 4 {
            0 => 24 + rng.below(16) as usize,
            _ => 1 + rng.below(8) as usize,
        };
        let f = random_field(&mut rng, n);
        let field = view(&f);
        for s in Strategy::ALL {
            let want = decide(s, &field);
            let got = decide_with(s, &field, &mut scratch);
            assert_eq!(got, want, "round {round} {s:?} codes {:?}", f.codes);
            let nn = non_null(&f.codes);
            assert_eq!(
                decide_non_null_with(s, &field, &nn, &mut scratch),
                decide_non_null(s, &field, &nn),
                "round {round} {s:?} (non-null entry)"
            );
            decided += 1;
            if want.1 < 1.0 && want.1 > 0.0 {
                contested += 1;
            }
        }
    }
    assert_eq!(decided, 4000 * Strategy::ALL.len());
    // The fields must really disagree, or every strategy short-circuits and the
    // scratch is never touched.
    assert!(
        contested > decided / 4,
        "only {contested} contested decisions"
    );
}
