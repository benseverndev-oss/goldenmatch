//! Replays `tests/golden/domain_extract.json`, emitted from the pure-Python
//! reference by `packages/python/goldenmatch/scripts/emit_domain_extract_vectors.py`:
//! every row extractor, the column extraction per kind, the data-driven product
//! subdomain and the two conformance datasets must match Python exactly.
use goldenmatch_score_core::domain::{
    biblio_title_key, detect_product_subdomain, extract_biblio_features, extract_domain_columns,
    extract_product_features, extract_software_features, normalize_model, DomainKind,
};
use serde_json::Value;

fn vectors() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/tests/golden/domain_extract.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).expect("read vectors")).expect("parse")
}

fn opt(v: &Value) -> Option<String> {
    v.as_str().map(str::to_string)
}

#[test]
fn row_extractors_match_python() {
    let doc = vectors();
    let rows = doc["texts"].as_array().unwrap();
    assert!(rows.len() > 900);
    let mut failures = Vec::new();
    for row in rows {
        let text = row["text"].as_str().unwrap();
        let p = extract_product_features(text);
        let ep = &row["product"];
        let specs: Vec<(String, String)> = p
            .specs
            .iter()
            .map(|(k, v)| (k.to_string(), v.clone()))
            .collect();
        let especs: Vec<(String, String)> = ep["specs"]
            .as_array()
            .unwrap()
            .iter()
            .map(|kv| {
                (
                    kv[0].as_str().unwrap().into(),
                    kv[1].as_str().unwrap().into(),
                )
            })
            .collect();
        if p.brand != opt(&ep["brand"])
            || p.model != opt(&ep["model"])
            || p.sku != opt(&ep["sku"])
            || p.color != opt(&ep["color"])
            || specs != especs
            || p.confidence != ep["confidence"].as_f64().unwrap()
        {
            failures.push(format!("product {text:?}: {p:?} vs {ep}"));
        }
        let model = p.model.clone().or(p.sku.clone());
        if model.as_deref().and_then(normalize_model) != opt(&row["model_norm"]) {
            failures.push(format!("model_norm {text:?}"));
        }
        let s = extract_software_features(text);
        let es = &row["software"];
        if s.name_normalized != opt(&es["name_normalized"])
            || s.version != opt(&es["version"])
            || s.edition != opt(&es["edition"])
            || s.platform != opt(&es["platform"])
            || s.part_number != opt(&es["part_number"])
            || s.is_upgrade != es["is_upgrade"].as_bool().unwrap()
            || s.confidence != es["confidence"].as_f64().unwrap()
        {
            failures.push(format!("software {text:?}: {s:?} vs {es}"));
        }
        let b = extract_biblio_features(text);
        let eb = &row["biblio"];
        if b.year != opt(&eb["year"])
            || b.doi != opt(&eb["doi"])
            || b.title_key != opt(&eb["title_key"])
        {
            failures.push(format!("biblio {text:?}: {b:?} vs {eb}"));
        }
        assert_eq!(biblio_title_key(text), b.title_key);
    }
    assert!(
        failures.is_empty(),
        "{} mismatches:\n{}",
        failures.len(),
        failures.join("\n")
    );
}

fn check_columns(kind: DomainKind, texts: &[&str], expected: &Value) {
    let got = extract_domain_columns(kind, texts);
    for (i, name) in kind.text_columns().iter().enumerate() {
        let exp: Vec<Option<String>> = expected[*name]
            .as_array()
            .unwrap()
            .iter()
            .map(opt)
            .collect();
        assert_eq!(got.text[i], exp, "column {name}");
    }
    match (&got.confidence, expected.get("__extract_confidence__")) {
        (Some(c), Some(e)) => {
            let e: Vec<f64> = e
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_f64().unwrap())
                .collect();
            assert_eq!(c, &e);
        }
        (None, None) => {}
        other => panic!("confidence presence differs: {other:?}"),
    }
}

#[test]
fn column_extraction_matches_python() {
    let doc = vectors();
    for case in doc["columns"].as_array().unwrap() {
        let kind = DomainKind::parse(case["kind"].as_str().unwrap()).unwrap();
        let texts: Vec<&str> = case["texts"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        check_columns(kind, &texts, &case["columns"]);
    }
}

#[test]
fn product_subdomain_matches_python() {
    let doc = vectors();
    for case in doc["subdomain"].as_array().unwrap() {
        let sample: Vec<&str> = case["sample"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(
            detect_product_subdomain(&sample),
            case["expected"].as_str().unwrap(),
            "{sample:?}"
        );
    }
}

#[test]
fn conformance_datasets_match_python() {
    let doc = vectors();
    let fixtures = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../typescript/goldenmatch/tests/parity/fixtures/autoconfig-conformance/"
    );
    for ds in doc["datasets"].as_array().unwrap() {
        let id = ds["id"].as_str().unwrap();
        let raw: Value = serde_json::from_str(
            &std::fs::read_to_string(format!("{fixtures}{id}.json")).expect("conformance fixture"),
        )
        .unwrap();
        let col = ds["plan"]["text_columns"][0].as_str().unwrap();
        let texts: Vec<&str> = raw["columns"][col]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap_or(""))
            .collect();
        let kind = match ds["plan"]["name"].as_str().unwrap() {
            "bibliographic" => DomainKind::Bibliographic,
            _ => DomainKind::parse(ds["resolved_subdomain"].as_str().unwrap()).unwrap(),
        };
        check_columns(kind, &texts, &ds["columns"]);
    }
}
