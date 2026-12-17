//! Kernel-only cost of `decide`: a fresh scratch per call (what every caller
//! did before `DecideScratch`, one heap allocation per non-null list and per
//! vote tally) against one reused scratch. 20k clusters of 2 to 6 members x
//! four rules (most_complete, majority_vote, first_non_null, weighted
//! majority_vote), the shape of the TS and Python golden-stage benches.
//!
//!   cargo run --release --example bench_decide
use std::hint::black_box;
use std::time::Instant;

use goldenmatch_survivorship_core::decide::{decide, decide_with, ClusterField, DecideScratch};
use goldenmatch_survivorship_core::Strategy;

fn main() {
    let mut s: u64 = 7;
    let mut next = |n: u64| {
        s = s
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        (s >> 33) % n
    };
    struct Field {
        strategy: Strategy,
        codes: Vec<i64>,
        lens: Vec<usize>,
        weights: Option<Vec<f64>>,
    }
    let rules = [
        Strategy::MostComplete,
        Strategy::MajorityVote,
        Strategy::FirstNonNull,
        Strategy::MajorityVote,
    ];
    let mut fields = Vec::new();
    for _ in 0..20_000 {
        let n = 2 + next(5) as usize;
        for (k, &strategy) in rules.iter().enumerate() {
            let codes: Vec<i64> = (0..n)
                .map(|_| if next(7) == 0 { -1 } else { next(3) as i64 })
                .collect();
            let lens = codes.iter().map(|&c| 4 + c.max(0) as usize).collect();
            let weights = (k == 3).then(|| (0..n).map(|_| 0.5 + next(50) as f64 / 100.0).collect());
            fields.push(Field {
                strategy,
                codes,
                lens,
                weights,
            });
        }
    }
    let run = |reuse: bool| {
        let mut scratch = DecideScratch::new();
        let t0 = Instant::now();
        let mut acc = 0.0;
        for f in &fields {
            let field = ClusterField {
                codes: &f.codes,
                char_len: |l: usize| f.lens[l],
                weights: f.weights.as_deref(),
                sources: &[],
                priority: &[],
                dates: &[],
                date_null: &[],
                edges: &[],
            };
            let (i, c) = if reuse {
                decide_with(f.strategy, &field, &mut scratch)
            } else {
                decide(f.strategy, &field)
            };
            acc += i as f64 + c;
        }
        black_box(acc);
        t0.elapsed().as_secs_f64() * 1e3
    };
    let median = |mut v: Vec<f64>| {
        v.sort_by(f64::total_cmp);
        v[v.len() / 2]
    };
    let (mut fresh, mut reused) = (Vec::new(), Vec::new());
    for _ in 0..31 {
        fresh.push(run(false));
        reused.push(run(true));
    }
    println!(
        "{} decisions: fresh scratch per call {:.2} ms, reused scratch {:.2} ms (medians of 31)",
        fields.len(),
        median(fresh),
        median(reused)
    );
}
