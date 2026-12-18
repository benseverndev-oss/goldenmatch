/**
 * Domain feature extraction: TS == Python, through score-core's kernel and
 * through the pure port.
 *
 * `fixtures/domain-extract/domain_extract.json` is emitted from the pure-Python
 * reference by `packages/python/goldenmatch/scripts/emit_domain_extract_vectors.py`
 * (score-core's `tests/domain_golden.rs` replays the same file in Rust). Every
 * case runs twice: with the score-wasm backend registered (the batteries
 * default; kernel calls counted, so a silent fallback fails) and with it cleared
 * (the lean-core pure port). The conformance datasets check the full host path,
 * `extractDomainFeatures` over rows with Python's detected plan, down to the
 * profile auto-config reads for each extracted column.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  biblioTitleKey,
  extractBiblioFeaturesPure,
  extractDomainColumns,
  extractDomainFeatures,
  extractProductFeatures,
  extractSoftwareFeaturesPure,
  normalizeModel,
  detectProductSubdomainFromSample,
  profileExtractedColumns,
  type DomainExtractKind,
} from "../../src/core/domainExtract.js";
import {
  getDomainExtractBackend,
  setDomainExtractBackend,
  type DomainExtractBackend,
} from "../../src/core/domainExtractBackend.js";
import { disableScoreWasm, domainExtractWasmBackend } from "../../src/core/scoreWasm.js";
import { extractFeatures } from "../../src/core/domain.js";
import type { Row } from "../../src/core/types.js";

const here = dirname(fileURLToPath(import.meta.url));
type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
const V: Json = JSON.parse(
  readFileSync(join(here, "fixtures/domain-extract/domain_extract.json"), "utf8"),
);
const conformance = (id: string): Json =>
  JSON.parse(readFileSync(join(here, `fixtures/autoconfig-conformance/${id}.json`), "utf8"));

const calls = { extract: 0, subdomain: 0 };
const counting: DomainExtractBackend = {
  extract(kind, texts) {
    calls.extract += 1;
    return domainExtractWasmBackend.extract(kind, texts);
  },
  detectProductSubdomain(sample) {
    calls.subdomain += 1;
    return domainExtractWasmBackend.detectProductSubdomain(sample);
  },
};

const MODES = [
  { name: "kernel", on: () => setDomainExtractBackend(counting) },
  { name: "pure", on: () => setDomainExtractBackend(null) },
] as const;

afterEach(() => {
  disableScoreWasm();
  calls.extract = 0;
  calls.subdomain = 0;
});

describe("row extractors match the Python reference", () => {
  const rows: Json[] = V.texts;
  it("covers the corpus", () => expect(rows.length).toBeGreaterThan(900));
  it("product, model_norm, software, biblio", () => {
    const bad: string[] = [];
    for (const r of rows) {
      const t: string = r.text;
      const p = extractProductFeatures(t);
      const ep = r.product;
      const got = {
        brand: p.brand, model: p.model, sku: p.sku, color: p.color,
        specs: p.specs.map(([k, v]) => [k, v]), confidence: p.confidence,
      };
      if (JSON.stringify(got) !== JSON.stringify(ep)) bad.push(`product ${JSON.stringify(t)}`);
      if (normalizeModel(p.model ?? p.sku) !== r.model_norm) bad.push(`model_norm ${JSON.stringify(t)}`);
      const s = extractSoftwareFeaturesPure(t);
      const es = r.software;
      const sg = {
        confidence: s.confidence, edition: s.edition, is_upgrade: s.isUpgrade,
        name_normalized: s.nameNormalized, part_number: s.partNumber,
        platform: s.platform, version: s.version,
      };
      for (const k of Object.keys(sg) as (keyof typeof sg)[]) {
        if (sg[k] !== es[k]) bad.push(`software.${k} ${JSON.stringify(t)}: ${sg[k]} vs ${es[k]}`);
      }
      const b = extractBiblioFeaturesPure(t);
      if (b.year !== r.biblio.year || b.doi !== r.biblio.doi || b.titleKey !== r.biblio.title_key) {
        bad.push(`biblio ${JSON.stringify(t)}`);
      }
      expect(biblioTitleKey(t)).toBe(b.titleKey);
    }
    expect(bad).toEqual([]);
  });
});

for (const mode of MODES) {
  describe(`column extraction (${mode.name})`, () => {
    it("matches every column vector", () => {
      mode.on();
      for (const c of V.columns as Json[]) {
        const got = extractDomainColumns(c.kind as DomainExtractKind, c.texts);
        for (const [name, vals] of Object.entries(got.columns)) expect(vals, name).toEqual(c.columns[name]);
        expect(got.confidence).toEqual(c.columns.__extract_confidence__ ?? null);
      }
      expect(calls.extract).toBe(mode.name === "kernel" ? 3 : 0);
    });

    it("matches the data-driven product subdomain", () => {
      mode.on();
      for (const c of V.subdomain as Json[]) {
        expect(detectProductSubdomainFromSample(c.sample), JSON.stringify(c.sample)).toBe(c.expected);
      }
      expect(calls.subdomain).toBe(mode.name === "kernel" ? V.subdomain.length : 0);
    });

    for (const ds of V.datasets as Json[]) {
      it(`${ds.id}: same __ columns and profiles as Python`, () => {
        mode.on();
        const raw = conformance(ds.id);
        const cols = Object.keys(raw.columns);
        const rows: Row[] = Array.from({ length: raw.n_rows }, (_, i) =>
          Object.fromEntries([["__row_id__", i], ...cols.map((c) => [c, raw.columns[c][i]])]),
        );
        const r = extractDomainFeatures(rows, {
          name: ds.plan.name,
          textColumns: ds.plan.text_columns,
          subdomain: ds.plan.subdomain,
        });
        expect(r.extractedColumns).toEqual(ds.extracted);
        expect(r.subdomain).toBe(ds.resolved_subdomain);
        for (const c of ds.extracted as string[]) {
          expect(r.rows.map((row) => row[c]), c).toEqual(ds.columns[c]);
        }
        expect(r.lowConfidenceIds).toEqual(ds.low_confidence_ids);
        const prof = profileExtractedColumns(r.rows, r.extractedColumns).map((p) => ({
          name: p.name, null_count: p.nullCount, n_unique: p.nUnique,
          null_rate: p.nullRate, cardinality_ratio: p.cardinalityRatio,
        }));
        expect(prof).toEqual(ds.profiles);
        expect(calls.extract).toBe(mode.name === "kernel" ? 1 : 0);
      });
    }
  });
}

describe("wiring", () => {
  it("enableScoreWasm registers the domain kernel and disableScoreWasm clears it", async () => {
    const { enableScoreWasm } = await import("../../src/core/scoreWasm.js");
    enableScoreWasm();
    expect(getDomainExtractBackend()).toBe(domainExtractWasmBackend);
    disableScoreWasm();
    expect(getDomainExtractBackend()).toBeNull();
  });

  it("a text holding NUL takes the pure port with the same output", () => {
    setDomainExtractBackend(counting);
    const texts = ["Sony\u0000DSC-T77 black", "Sony DSC-T77 black"];
    const got = extractDomainColumns("electronics", texts);
    expect(calls.extract).toBe(0);
    setDomainExtractBackend(null);
    expect(extractDomainColumns("electronics", texts)).toEqual(got);
  });

  it("extractFeatures follows Python extract_features (subdomain from the data)", () => {
    setDomainExtractBackend(counting);
    const rows: Row[] = [
      { title: "Adobe Photoshop CS3 Upgrade for Windows", price: "1" },
      { title: "Microsoft Office 2007 Standard Edition license", price: "2" },
    ];
    const out = extractFeatures(rows, {
      name: "product", confidence: 0.9, textColumns: ["title"], featureColumns: [],
    });
    expect(calls.subdomain).toBe(1);
    expect(out.rows[0]!["__sw_version__"]).toBe("cs3");
    expect(out.rows[1]!["__sw_edition__"]).toBe("standard");
    expect(Object.keys(out.rows[0]!)).toContain("__extract_confidence__");
  });
});
