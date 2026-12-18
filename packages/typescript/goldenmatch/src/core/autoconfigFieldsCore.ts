/**
 * autoconfigFieldsCore.ts — the matchkey field decision (`decide_fields`).
 * Edge-safe: no `node:` imports.
 *
 * Migration M4 of `docs/superpowers/specs/2026-12-16-autoconfig-decision-ownership-design.md`:
 * which columns back an exact matchkey, which enter the weighted matchkey, with
 * what scorer, weight and transforms, is owned by `autoconfig-core`
 * (`src/fields.rs`). With the opt-in wasm backend registered
 * (`enableAutoconfigWasm()`), `decideFields` calls it; otherwise it runs
 * `decideFieldsPure`, a port of the same JSON contract pinned to the core by the
 * golden vectors Python emits (`tests/parity/autoconfig-fields-core.parity.test.ts`).
 *
 * The host measures, the core decides. Three facts cross as `need` replies,
 * each answered by `resolveFields` only when a column reaches it:
 *
 * - refdata packs: `surnames` / `given_names` are the TS refdata modules;
 *   `business` and `addresses` answer yes because `legal_form_strip` /
 *   `address_normalize` run on TS (transforms-core through score-wasm, else the
 *   pure port, both with embedded data; AC-4). `industries` answers no until
 *   `naics_normalize` has an owner TS can reach.
 * - the group-attribute demotion and the discriminative veto: both measure
 *   co-agreement over the frame (Python `autoconfig_discriminative.py`), which
 *   has no TS port yet, so TS answers "keep", the same fail-safe Python takes
 *   with no frame.
 *
 * Wire shape is the core's snake_case JSON, so the pure port, the wasm call
 * and the Python reference all speak one format.
 */
import { getAutoconfigWasmBackend } from "./autoconfigWasmBackend.js";
import { isAvailable as givenNamesAvailable } from "./refdata/givenNames.js";
import { isAvailable as surnamesAvailable } from "./refdata/surnames.js";
import { refdataTransformsAvailable } from "./refdata/refdataTransforms.js";

// ---------------------------------------------------------------------------
// Wire types
// ---------------------------------------------------------------------------

export interface FieldColumnJson {
  name: string;
  col_type: string;
  confidence: number;
  null_rate: number;
  cardinality_ratio: number;
  full_cardinality_ratio: number | null;
  avg_len: number;
  sample_values: string[];
}

export interface FieldsKnobsJson {
  noise_aware_scorers: boolean;
  noise_aware_target: string;
  tf_name_weighting: boolean;
}

export interface FieldsInputJson {
  columns: FieldColumnJson[];
  multi_source: boolean;
  knobs: FieldsKnobsJson;
  packs: Record<string, boolean>;
  demote: Record<string, boolean>;
  veto: Record<string, boolean>;
}

export interface ExactFieldJson {
  field: string;
  transforms: string[];
}

export interface WeightedFieldJson {
  field: string | null;
  columns: string[] | null;
  scorer: string;
  weight: number;
  transforms: string[];
  tf: boolean;
}

export interface SkippedExactJson {
  column: string;
  kind: string;
  reason: string;
}

export interface DemoteNeedJson {
  column: string;
  col_type: string;
  is_person_name: boolean;
}

export type FieldsOutputJson =
  | {
      kind: "need";
      packs: string[];
      demote: DemoteNeedJson[];
      veto: string[];
      person_name_basket: string[];
    }
  | {
      kind: "decided";
      exact: ExactFieldJson[];
      weighted: WeightedFieldJson[];
      skipped_exact: SkippedExactJson[];
      demoted_weighted: { column: string; cardinality_ratio: number }[];
      exact_eligible: string[];
      truncation: { before: number; kept: number; dropped: string[] } | null;
      person_name_basket: string[];
    };

/** Python's defaults (`GOLDENMATCH_NOISE_AWARE_*`, `GOLDENMATCH_TF_NAME_WEIGHTING`). */
export const DEFAULT_FIELDS_KNOBS: Readonly<FieldsKnobsJson> = {
  noise_aware_scorers: true,
  noise_aware_target: "jaro_winkler",
  tf_name_weighting: true,
};

// ---------------------------------------------------------------------------
// Tables and patterns (Python `_SCORER_MAP`, refdata `autoconfig_hooks`)
// ---------------------------------------------------------------------------

const SCORER_MAP: Readonly<Record<string, readonly [string, number, readonly string[]]>> = {
  email: ["exact", 1.0, ["lowercase", "strip"]],
  phone: ["exact", 0.8, ["digits_only"]],
  zip: ["exact", 0.5, ["strip"]],
  name: ["ensemble", 1.0, ["lowercase", "strip"]],
  address: ["token_sort", 0.8, ["lowercase", "strip"]],
  identifier: ["exact", 1.0, ["strip"]],
  geo: ["exact", 0.3, ["lowercase", "strip"]],
  string: ["token_sort", 0.5, ["lowercase", "strip"]],
};

/** Python `re.IGNORECASE`; `$` there also matches before a final newline. */
function pyRe(pattern: string): RegExp {
  return new RegExp(pattern.replace(/\$/g, "(?=\\n?$)"), "iu");
}

const LAST_NAME_RE = pyRe(
  "(^last.?name|^l.?name|^lname|surname|family.?name|^last$|^surname$|^family$)",
);
const FIRST_NAME_RE = pyRe(
  "(^first.?name|^f.?name|^fname|given.?name|forename|^first$|^given$)",
);
// Python `\b` is a Unicode word boundary; JS `\b` is ASCII-only even with /u,
// so `org\b` / `firm\b` spell it out.
const COMPANY_NAME_RE = pyRe(
  "(company|business(?!.?type)|org(?![\\p{L}\\p{N}_])|organization|firm(?![\\p{L}\\p{N}_])|employer|" +
    "corp.?name|company.?name|legal.?name|entity.?name)",
);
const ADDRESS_RE = pyRe(
  "(address|street|^addr$|addr.?line|line.?1|line.?2|street.?address|mailing.?addr)",
);
const INDUSTRY_RE = pyRe(
  "(^naics$|^sic$|naics.?code|sic.?code|industry.?code|industry.?class|industry$|^industry_|business.?type)",
);
const ORG_ATTR_COLUMN_RE = pyRe(
  "(?:^|[^a-z])(" +
    "company|employer|organi[sz]ation|org|firm|business|corp|" +
    "job|title|role|position|occupation|department|dept|division|team|group|" +
    "category|segment|industry|sector|brand|product" +
    ")(?:[^a-z]|$)",
);
const PERSON_NAME_COLUMN_RE = pyRe(
  "(?:^|[^a-z])(" +
    "first|last|given|family|sur|surname|middle|maiden|forename|fore|" +
    "nick|nickname|preferred|legal|full|display|fname|lname|mname|name|" +
    "person|contact|individual|party|customer|client|member|patient|applicant" +
    ")(?:[^a-z]|$)",
);
const ALPHA_RE = /\p{L}/u;
const DECIMAL_RE = /\p{Nd}/u;
/** CPython `str.isdigit` outside category `Nd` (Unicode 15). */
const EXTRA_DIGITS = new Set(
  "²³¹፩፪፫፬፭፮፯፰፱᧚⁰⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉①②③④⑤⑥⑦⑧⑨⑴⑵⑶⑷⑸⑹⑺⑻⑼⒈⒉⒊⒋⒌⒍⒎⒏⒐⓪⓵⓶⓷⓸⓹⓺⓻⓼⓽⓿❶❷❸❹❺❻❼❽❾➀➁➂➃➄➅➆➇➈➊➋➌➍➎➏➐➑➒𐩀𐩁𐩂𐩃𐹠𐹡𐹢𐹣𐹤𐹥𐹦𐹧𐹨𑁒𑁓𑁔𑁕𑁖𑁗𑁘𑁙𑁚🄀🄁🄂🄃🄄🄅🄆🄇🄈🄉🄊",
);

const isAlpha = (c: string): boolean => ALPHA_RE.test(c);
const isDigit = (c: string): boolean => DECIMAL_RE.test(c) || EXTRA_DIGITS.has(c);

/** `_is_person_name_column` (#858): the org / role check wins. */
export function isPersonNameColumn(column: string): boolean {
  if (ORG_ATTR_COLUMN_RE.test(column)) return false;
  return PERSON_NAME_COLUMN_RE.test(column);
}

/** `_is_short_code` (#491). */
function isShortCode(c: FieldColumnJson): boolean {
  if (!(c.avg_len >= 3 && c.avg_len <= 12)) return false;
  if (c.cardinality_ratio < 0.3) return false;
  if (c.col_type !== "string" && c.col_type !== "identifier") return false;
  const samples = c.sample_values.filter((s) => s.length > 0);
  if (samples.length === 0) return false;
  let codeLike = 0;
  for (const s of samples) {
    const chars = [...s];
    if (chars.some(isAlpha) && chars.some(isDigit)) codeLike++;
  }
  return codeLike >= Math.max(1, Math.floor((samples.length + 1) / 2));
}

/**
 * Python `f"{x:.{prec}f}"`: correctly rounded with ties to even on the exact
 * binary value. JS `toFixed` rounds exact ties up, so a tie is detected on the
 * exact value (a double is m * 2^e) and settled to even.
 */
export function pyFixed(x: number, prec: number): string {
  const s = x.toFixed(prec);
  if (!Number.isFinite(x) || Math.abs(x) >= 1e21) return s;
  const view = new DataView(new ArrayBuffer(8));
  view.setFloat64(0, Math.abs(x));
  const bits = view.getBigUint64(0);
  const expBits = Number((bits >> 52n) & 0x7ffn);
  let mant = bits & ((1n << 52n) - 1n);
  if (expBits === 0) {
    if (mant === 0n) return s;
  } else {
    mant |= 1n << 52n;
  }
  const e = (expBits === 0 ? 1 : expBits) - 1075;
  if (e >= 0) return s; // an integer: no tie
  const num = mant * 10n ** BigInt(prec);
  const den = 1n << BigInt(-e);
  const rem = num % den;
  if (rem * 2n !== den) return s;
  let n = num / den; // the floor; a tie rounds to the even neighbour
  if (n % 2n === 1n) n += 1n;
  const digits = n.toString().padStart(prec + 1, "0");
  const whole = digits.slice(0, digits.length - prec);
  const frac = digits.slice(digits.length - prec);
  return `${x < 0 ? "-" : ""}${whole}${prec > 0 ? `.${frac}` : ""}`;
}

// ---------------------------------------------------------------------------
// decide_fields (pure-TS port of the core)
// ---------------------------------------------------------------------------

const STRING_SIM_SCORERS = new Set([
  "jaro_winkler",
  "levenshtein",
  "token_sort",
  "ensemble",
  "dice",
  "jaccard",
]);
const MAX_FUZZY_FIELDS = 5;

class Missing {
  constructor(
    readonly kind: "pack" | "demote" | "veto",
    readonly what: string,
  ) {}
}

function refine(
  input: FieldsInputJson,
  name: string,
  scorer: string,
  transforms: readonly string[],
  colType: string,
): [string, string[]] {
  const pack = (p: string): boolean => {
    if (!(p in input.packs)) throw new Missing("pack", p);
    return input.packs[p] === true;
  };
  let outScorer = scorer;
  const out = [...transforms];
  if (STRING_SIM_SCORERS.has(scorer) && (colType === "name" || colType === "multi_name")) {
    if (LAST_NAME_RE.test(name) && pack("surnames")) {
      outScorer = "name_freq_weighted_jw";
    } else if (FIRST_NAME_RE.test(name) && pack("given_names")) {
      outScorer = "given_name_aliased_jw";
    }
  }
  const prepend = (t: string) => {
    if (!out.includes(t)) out.unshift(t);
  };
  if (
    ["name", "multi_name", "description", "string"].includes(colType) &&
    COMPANY_NAME_RE.test(name) &&
    pack("business")
  ) {
    prepend("legal_form_strip");
  }
  if (["address", "string"].includes(colType) && ADDRESS_RE.test(name) && pack("addresses")) {
    prepend("address_normalize");
  }
  if (
    ["identifier", "numeric", "string", "description"].includes(colType) &&
    INDUSTRY_RE.test(name) &&
    pack("industries")
  ) {
    prepend("naics_normalize");
  }
  return [outScorer, out];
}

type Verdict =
  | { kind: "exact"; out: ExactFieldJson }
  | { kind: "weighted" | "description"; out: WeightedFieldJson }
  | { kind: "skip"; out: SkippedExactJson | null }
  | { kind: "demoted_weighted"; out: { column: string; cardinality_ratio: number } };

function decideColumn(input: FieldsInputJson, c: FieldColumnJson): Verdict {
  const ct = c.col_type;
  const name = c.name;
  if (ct === "numeric" || ct === "date" || ct === "year") return { kind: "skip", out: null };
  if (ct === "description" || ct === "multi_name") {
    return {
      kind: ct === "description" ? "description" : "weighted",
      out: {
        field: name,
        columns: null,
        scorer: "token_sort",
        weight: ct === "description" ? 1.5 : 1.0,
        transforms: ["lowercase", "strip"],
        tf: false,
      },
    };
  }
  const info = SCORER_MAP[ct];
  if (info === undefined) return { kind: "skip", out: null };
  const [baseScorer, weight, baseTransforms] = info;
  let [scorer, transforms] = refine(input, name, baseScorer, baseTransforms, ct);

  if ((scorer === "token_sort" || scorer === "ensemble") && isShortCode(c)) scorer = "qgram";
  if (
    input.knobs.noise_aware_scorers &&
    (ct === "address" || ct === "string") &&
    scorer === "token_sort"
  ) {
    scorer = input.knobs.noise_aware_target;
  }
  const exact = scorer === "exact";
  const skip = (kind: string, reason: string): Verdict => ({
    kind: "skip",
    out: { column: name, kind, reason },
  });

  if (exact) {
    if (!(name in input.demote)) throw new Missing("demote", name);
    if (input.demote[name] === true) {
      return skip(
        "group_attribute",
        "group-attribute: the different people sharing its value do not " +
          "co-agree on the person name -- a shared group/list/facility " +
          "value, not an identity claim",
      );
    }
  }
  if (input.multi_source && exact && ct === "phone") {
    return skip(
      "multi_source_phone",
      "multi-source: phone is a blocking signal, not an identity claim",
    );
  }
  if (exact && (ct === "zip" || ct === "geo")) {
    return skip("blocking_signal", `col_type=${ct} is a blocking signal, not an identity claim`);
  }
  const card = c.cardinality_ratio;
  const floor = ct === "phone" ? 0.3 : 0.5; // `exact_matchkey_floor` (S3)
  if (exact && card > 0 && card < floor) {
    return skip(
      "cardinality_floor",
      `cardinality_ratio=${pyFixed(card, 4)} < ${pyFixed(floor, 2)} ` +
        `(col_type=${ct}) -- lacks identifier-level uniqueness`,
    );
  }
  const full = c.full_cardinality_ratio;
  const surrogate = full !== null ? full >= 1.0 : card >= 1.0;
  if (exact && surrogate) {
    const measured =
      full !== null
        ? `full-frame cardinality_ratio=${pyFixed(full, 4)}`
        : `sampled cardinality_ratio=${pyFixed(card, 4)}`;
    return skip(
      "surrogate",
      `${measured} >= 1.0 -- perfectly-unique surrogate key, no shared identity to match`,
    );
  }
  if (exact) {
    if (!(name in input.veto)) throw new Missing("veto", name);
    if (input.veto[name] === true) {
      return skip(
        "veto",
        "discriminative-power veto: shared-value records do not co-agree on identity fields",
      );
    }
  }
  if (
    input.multi_source &&
    !exact &&
    ct === "name" &&
    card > 0 &&
    card < 0.5 &&
    !isPersonNameColumn(name)
  ) {
    return { kind: "demoted_weighted", out: { column: name, cardinality_ratio: card } };
  }
  if (exact) return { kind: "exact", out: { field: name, transforms } };
  return {
    kind: "weighted",
    out: {
      field: name,
      columns: null,
      scorer,
      weight,
      transforms,
      tf: scorer === "name_freq_weighted_jw" && input.knobs.tf_name_weighting,
    },
  };
}

/** Pure-TS `decide_fields`: the lean-core fallback, pinned to the core. */
export function decideFieldsPure(input: FieldsInputJson): FieldsOutputJson {
  const needPacks: string[] = [];
  const needDemote: DemoteNeedJson[] = [];
  const needVeto: string[] = [];
  const exact: ExactFieldJson[] = [];
  let weighted: WeightedFieldJson[] = [];
  const description: string[] = [];
  const skipped: SkippedExactJson[] = [];
  const demoted: { column: string; cardinality_ratio: number }[] = [];

  for (const c of input.columns) {
    let v: Verdict;
    try {
      v = decideColumn(input, c);
    } catch (e) {
      if (!(e instanceof Missing)) throw e;
      if (e.kind === "pack") {
        if (!needPacks.includes(e.what)) needPacks.push(e.what);
      } else if (e.kind === "demote") {
        if (!needDemote.some((d) => d.column === e.what)) {
          needDemote.push({
            column: e.what,
            col_type: c.col_type,
            is_person_name: isPersonNameColumn(e.what),
          });
        }
      } else if (!needVeto.includes(e.what)) {
        needVeto.push(e.what);
      }
      continue;
    }
    switch (v.kind) {
      case "exact":
        exact.push(v.out);
        break;
      case "weighted":
        weighted.push(v.out);
        break;
      case "description":
        weighted.push(v.out);
        description.push(c.name);
        break;
      case "demoted_weighted":
        demoted.push(v.out);
        break;
      case "skip":
        if (v.out !== null) skipped.push(v.out);
        break;
    }
  }

  const basket = input.columns
    .filter((c) => (c.col_type === "name" || c.col_type === "multi_name") && isPersonNameColumn(c.name))
    .map((c) => c.name);
  if (needPacks.length > 0 || needDemote.length > 0 || needVeto.length > 0) {
    return {
      kind: "need",
      packs: needPacks,
      demote: needDemote,
      veto: needVeto,
      person_name_basket: basket,
    };
  }

  const exactEligible = input.columns
    .filter((c) => !["numeric", "date", "description"].includes(c.col_type))
    .filter((c) => SCORER_MAP[c.col_type]?.[0] === "exact")
    .map((c) => c.name);
  if (description.length > 0) {
    weighted.push({
      field: null,
      columns: description,
      scorer: "record_embedding",
      weight: 1.0,
      transforms: [],
      tf: false,
    });
  }

  const lookup = new Map<string, FieldColumnJson>();
  for (const c of input.columns) lookup.set(c.name, c);

  let truncation: { before: number; kept: number; dropped: string[] } | null = null;
  if (weighted.length > MAX_FUZZY_FIELDS) {
    const utility = (f: WeightedFieldJson): number => {
      const p = f.field ? lookup.get(f.field) : undefined;
      if (p === undefined) return f.weight || 0;
      return p.cardinality_ratio * (1 - p.null_rate) * Math.min(p.avg_len / 20, 1.0);
    };
    const before = weighted.length;
    // Array.prototype.sort is stable: ties keep their order, as Python's
    // `sort(reverse=True)` does.
    const keyed = weighted.map((f) => [utility(f), f] as const);
    keyed.sort((a, b) => (b[0] > a[0] ? 1 : b[0] < a[0] ? -1 : 0));
    weighted = keyed.map(([, f]) => f);
    const dropped = weighted
      .slice(MAX_FUZZY_FIELDS)
      .map((f) => f.field)
      .filter((f): f is string => !!f);
    weighted = weighted.slice(0, MAX_FUZZY_FIELDS);
    truncation = { before, kept: MAX_FUZZY_FIELDS, dropped };
  }

  for (const f of weighted) {
    if (f.field === null) continue;
    const p = lookup.get(f.field);
    if (p !== undefined && p.confidence < 0.5 && (f.weight || 0) > 0.3) f.weight = 0.3;
  }

  return {
    kind: "decided",
    exact,
    weighted,
    skipped_exact: skipped,
    demoted_weighted: demoted,
    exact_eligible: exactEligible,
    truncation,
    person_name_basket: basket,
  };
}

// ---------------------------------------------------------------------------
// Router + host loop
// ---------------------------------------------------------------------------

let _coreCalls = 0;

/** Calls that reached the shared core (wasm) in this process. Test-only probe. */
export function fieldsCoreCallCount(): number {
  return _coreCalls;
}

/** One `decide_fields` call: the wasm core when registered, else the pure port. */
export function decideFields(input: FieldsInputJson): FieldsOutputJson {
  const backend = getAutoconfigWasmBackend();
  if (backend?.decideFieldsJson !== undefined) {
    _coreCalls++;
    return JSON.parse(backend.decideFieldsJson(JSON.stringify(input))) as FieldsOutputJson;
  }
  return decideFieldsPure(input);
}

/** Pack availability on the TS host (see the module header, AC-4). */
function packAvailable(pack: string): boolean {
  if (pack === "surnames") return surnamesAvailable();
  if (pack === "given_names") return givenNamesAvailable();
  if (pack === "business" || pack === "addresses") return refdataTransformsAvailable();
  return false;
}

/**
 * Run `decide_fields` to a decision, answering each `need` from the TS host.
 * Settles in at most four calls (each answer only reveals facts further down
 * the same column's checks); the cap is a guard.
 */
export function resolveFields(
  columns: readonly FieldColumnJson[],
  options: { multiSource?: boolean; knobs?: FieldsKnobsJson } = {},
): Extract<FieldsOutputJson, { kind: "decided" }> {
  const input: FieldsInputJson = {
    columns: columns.map((c) => ({ ...c, sample_values: [...c.sample_values] })),
    multi_source: options.multiSource ?? false,
    knobs: { ...(options.knobs ?? DEFAULT_FIELDS_KNOBS) },
    packs: {},
    demote: {},
    veto: {},
  };
  for (let round = 0; round < 8; round++) {
    const out = decideFields(input);
    if (out.kind === "decided") return out;
    for (const p of out.packs) input.packs[p] = packAvailable(p);
    // No TS port of the co-agreement measurement yet: keep (Python's fail-safe).
    for (const d of out.demote) input.demote[d.column] = false;
    for (const col of out.veto) input.veto[col] = false;
  }
  throw new Error("autoconfig decide_fields did not settle");
}
