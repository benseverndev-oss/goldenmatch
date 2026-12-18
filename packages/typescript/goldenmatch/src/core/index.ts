/**
 * index.ts — Core public API surface for GoldenMatch-JS.
 * Re-exports everything from core modules.
 *
 * Edge-safe: no `node:` imports.
 */

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type {
  Row,
  ColumnValue,
  PairKey,
  MatchkeyConfig,
  ExactMatchkey,
  WeightedMatchkey,
  ProbabilisticMatchkey,
  MakeMatchkeyConfigInput,
  MatchkeyField,
  NegativeEvidenceField,
  BlockingConfig,
  BlockingKeyConfig,
  SortKeyField,
  CanopyConfig,
  GoldenRulesConfig,
  GoldenFieldRule,
  StandardizationConfig,
  ValidationRuleConfig,
  ValidationConfig,
  QualityConfig,
  TransformConfig,
  BudgetConfig,
  LLMScorerConfig,
  DomainConfig,
  InputFileConfig,
  InputConfig,
  OutputConfig,
  GoldenMatchConfig,
  ScoredPair,
  ClusterInfo,
  DedupeStats,
  DedupeResult,
  MatchResult,
  FieldProvenance,
  ClusterProvenance,
  BlockResult,
} from "./types.js";

export {
  VALID_SCORERS,
  VALID_TRANSFORMS,
  VALID_STRATEGIES,
  VALID_STANDARDIZERS,
  makeMatchkeyField,
  makeNegativeEvidenceField,
  makeMatchkeyConfig,
} from "./types.js";

export {
  applyNegativeEvidence,
  applyNegativeEvidenceToExactPairs,
  promoteNegativeEvidence,
  pickScorerForColumn,
} from "./autoconfigNegativeEvidence.js";

export {
  makeBlockingConfig,
  makeGoldenRulesConfig,
  makeConfig,
  makeScoredPair,
  getMatchkeys,
} from "./types.js";

// ---------------------------------------------------------------------------
// Data layer
// ---------------------------------------------------------------------------

export { TabularData, isNullish, toColumnValue } from "./data.js";

// ---------------------------------------------------------------------------
// Transforms
// ---------------------------------------------------------------------------

export { applyTransform, applyTransforms, soundex, metaphone } from "./transforms.js";
// Canonical record fingerprint — cross-surface stable record-id hash (byte
// parity with Python record_fingerprint + the native C ABI + the SQL UDFs).
export { recordFingerprint } from "./record-fingerprint.js";

// ---------------------------------------------------------------------------
// Scoring
// ---------------------------------------------------------------------------

export {
  scoreField,
  scorePair,
  findExactMatches,
  findFuzzyMatches,
  scoreBlocksSequential,
  jaro,
  jaroWinkler,
  levenshteinDistance,
  levenshteinSimilarity,
  indelDistance,
  indelSimilarity,
  tokenSortRatio,
  soundexMatch,
  diceCoefficient,
  jaccardSimilarity,
  qgramScore,
  phashSimilarity,
  radialSimilarity,
  audioFpSimilarity,
  deriveInitialism,
  initialismMatch,
  aliasMatch,
  ensembleScore,
  scoreMatrix,
  asString,
  setSyncEmbedder,
  getSyncEmbedder,
  cosineSimilarity,
} from "./scorer.js";
export type { SyncTextEmbedder } from "./scorer.js";

export { enableWasm, disableWasm, WASM_COVERED_SCORERS } from "./wasm/index.js";
export type { ScorerBackend, EnableWasmOptions } from "./wasm/index.js";

// ---------------------------------------------------------------------------
// Matchkey
// ---------------------------------------------------------------------------

export {
  computeMatchkeyValue,
  computeMatchkeys,
  addRowIds,
  addSourceColumn,
} from "./matchkey.js";

// ---------------------------------------------------------------------------
// Standardization
// ---------------------------------------------------------------------------

export { applyStandardizer, applyStandardization } from "./standardize.js";

// ---------------------------------------------------------------------------
// Blocking
// ---------------------------------------------------------------------------

export {
  buildBlocks,
  buildBlocksAsync,
  buildStaticBlocks,
  buildMultiPassBlocks,
  buildAdaptiveBlocks,
  selectBestBlockingKey,
} from "./blocker.js";

// ---------------------------------------------------------------------------
// Embedding + ANN + Cross-encoder
// ---------------------------------------------------------------------------

export { Embedder, getEmbedder, EmbedderError } from "./embedder.js";
export type {
  EmbedderOptions,
  EmbeddingResult,
  EmbedderProvider,
} from "./embedder.js";
export {
  ANNBlocker,
  HNSWANNBlocker,
  createANNBlocker,
  buildANNBlocks,
  buildANNPairBlocks,
  cosineSim,
  euclideanDist,
} from "./ann-blocker.js";
export type {
  ANNBlockerOptions,
  ANNBlockerBase,
  BuildANNOptions,
  HNSWOptions,
  HNSWModule,
  HNSWIndexLike,
  CreateANNBlockerOptions,
} from "./ann-blocker.js";
export {
  rerankTopPairs,
  rerankPair,
  CrossEncoderHttpError,
  CrossEncoderModel,
  _resetCrossEncoderModelCache,
} from "./cross-encoder.js";
export type {
  CrossEncoderOptions,
  CrossEncoderProvider,
  CrossEncoderReranker,
  CrossEncoderModelOptions,
} from "./cross-encoder.js";

// ---------------------------------------------------------------------------
// Clustering
// ---------------------------------------------------------------------------

export {
  UnionFind,
  buildClusters,
  buildMst,
  splitOversizedCluster,
  computeClusterConfidence,
  addToCluster,
  unmergeRecord,
  unmergeCluster,
  pairKey,
  parsePairKey,
  getClusterPairScores,
} from "./cluster.js";
export type { BuildClustersOptions, SplitTies } from "./cluster.js";

// ---------------------------------------------------------------------------
// Golden records
// ---------------------------------------------------------------------------

export {
  mergeField,
  buildGoldenRecord,
  buildGoldenRecordWithProvenance,
} from "./golden.js";

// ---------------------------------------------------------------------------
// Pipeline
// ---------------------------------------------------------------------------

export { runDedupePipeline, runMatchPipeline } from "./pipeline.js";

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

export { dedupe, match, scoreStrings, scorePairRecord, AutoConfigFailedError } from "./api.js";
export { MissingColumnsError, getRequiredColumns } from "./requiredColumns.js";

// Output contract (ADR 0071): run summaries and notices, rendered from the
// catalog shared with the Python package.
export {
  renderSummaryText,
  renderTemplate,
  formatNotice,
  formatError,
  SUMMARY_SCHEMA,
} from "./outputContract.js";
export type { Notice, ContractError, RunSummary } from "./outputContract.js";
export {
  RunContext,
  setOutput,
  dedupeSummary,
  matchSummary,
  buildSummary,
  describeOutputs,
  renderNoticeText,
  logWarn,
} from "./outputRun.js";
export type { SummaryOptions, OutputOptions } from "./outputRun.js";

// ---------------------------------------------------------------------------
// Config
// ---------------------------------------------------------------------------

export { parseConfig, parseConfigYaml, configToYaml } from "./config/loader.js";

// ---------------------------------------------------------------------------
// Config: Splink -> GoldenMatch converter
// ---------------------------------------------------------------------------

export {
  recognizeLevel,
  ConversionReport,
  SplinkConversionError,
  convertComparison,
  convertBlocking,
  detectTrained,
  importEm,
  convertScalars,
  fromSplink,
} from "./config/from-splink.js";
export type {
  Severity as SplinkFindingSeverity,
  LevelKind as SplinkLevelKind,
  RecognizedLevel,
  ConversionFinding,
  ImportEmComparison,
  ScalarKwargs,
  SplinkConversion,
} from "./config/from-splink.js";

// ---------------------------------------------------------------------------
// LLM
// ---------------------------------------------------------------------------

export { BudgetTracker, countTokensApprox } from "./llm/budget.js";
export type { BudgetSnapshot } from "./llm/budget.js";
export { llmScorePairs, scoreStringsWithLlm } from "./llm/scorer.js";
export type { LLMScoreResult } from "./llm/scorer.js";
export { llmClusterPairs } from "./llm/cluster.js";
export { whyForCorrection, llmExplainPair } from "./llm/explain.js";
export type { WhyOptions, WhyInput } from "./llm/explain.js";

// ---------------------------------------------------------------------------
// Explain
// ---------------------------------------------------------------------------

export { explainPair, explainCluster } from "./explain.js";
export type { PairExplanation, ClusterExplanation } from "./explain.js";

// ---------------------------------------------------------------------------
// Probabilistic (Fellegi-Sunter)
// ---------------------------------------------------------------------------

export {
  buildComparisonVector,
  neFired,
  fsWeightRange,
  trainEM,
  scoreProbabilistic,
  scoreProbabilisticPair,
  trainEMContinuous,
  scoreProbabilisticContinuous,
  continuousScores,
  emResultToJson,
  emResultFromJson,
  validateEmResultFor,
  trainingConfigManifest,
  FSModelMismatchError,
  NegativeEvidenceUnsupportedError,
  EM_RESULT_SCHEMA_VERSION,
} from "./probabilistic.js";
export type { EMResult, EMOptions, ContinuousEMResult } from "./probabilistic.js";

// ---------------------------------------------------------------------------
// Evaluation
// ---------------------------------------------------------------------------

export { evaluatePairs, evaluateClusters, loadGroundTruthPairs } from "./evaluate.js";
export type { EvalResult } from "./evaluate.js";

// ---------------------------------------------------------------------------
// Streaming / match-one
// ---------------------------------------------------------------------------

export { StreamProcessor } from "./streaming.js";
export { matchOne, findExactMatchesOne } from "./match-one.js";

// ---------------------------------------------------------------------------
// Cluster comparison + sensitivity
// ---------------------------------------------------------------------------

export { compareClusters, ccmsSummary, parseClustersJson } from "./compare-clusters.js";
export type { CCMSResult, ClusterMembers } from "./compare-clusters.js";
export { runSensitivity, stabilityReport } from "./sensitivity.js";
export type { SweepParam, SweepPoint, SensitivityResult } from "./sensitivity.js";
export { runSensitivitySweep, sweepStabilityReport } from "./sensitivity.js";
export type { SweepSpec, SweepPointResult, SweepResult } from "./sensitivity.js";
export { runIncremental } from "./incremental.js";
export type { IncrementalMatch, IncrementalResult } from "./incremental.js";

// ---------------------------------------------------------------------------
// Quality, autofix, validation, profiling, ingest
// ---------------------------------------------------------------------------

export { scanQuality, runQualityCheck } from "./quality.js";
export type { QualityFinding } from "./quality.js";
export { autoFixRows } from "./autofix.js";
export type { AutoFixLog } from "./autofix.js";
export { validateRows } from "./validate.js";
export type { ValidationRule, ValidationReport } from "./validate.js";
export { profileRows } from "./profiler.js";
export type { ColumnProfile, DatasetProfile } from "./profiler.js";
export { applyColumnMap, validateColumns, concatRows } from "./ingest.js";

// ---------------------------------------------------------------------------
// Review queue, autoconfig, domain, lineage, learned blocking, graph ER
// ---------------------------------------------------------------------------

export { ReviewQueue, gatePairs } from "./review-queue.js";
export type { ReviewItem, GatedResult } from "./review-queue.js";
export { autoConfigureRows, autoConfigureRowsIterate } from "./autoconfig.js";
export type { AutoconfigOptions } from "./autoconfig.js";
export {
  AutoConfigController,
  ConfigValidationError as ControllerConfigValidationError,
  makeControllerBudget,
  getLastControllerRun,
  planExecution,
} from "./autoconfigController.js";
export type {
  ControllerBudget,
  ControllerOptions,
  ControllerRunResult,
} from "./autoconfigController.js";
// ── Controller v3 planner + tuners + memory (gap 4) ───────────────────────
export { applyPlannerRules } from "./autoconfigPlanner.js";
export type {
  PlannerRule,
  PlannerPredicate,
  PlannerAction,
  PlannerContext,
} from "./autoconfigPlanner.js";
export {
  DEFAULT_PLANNER_RULES,
  autoChunkSize,
} from "./autoconfigPlannerRules.js";
export { makeExecutionPlan } from "./executionPlan.js";
export type {
  ExecutionPlan,
  BackendName,
  ClusteringStrategy,
  SpillThreshold,
} from "./executionPlan.js";
export { makeRuntimeProfile } from "./runtimeProfile.js";
export type { RuntimeProfile } from "./runtimeProfile.js";
export {
  tuneNeField,
  tuneFieldStrategy,
  tuneDecisionThreshold,
} from "./autoconfigTuners.js";
export type {
  NETuning,
  StrategyTuning,
  ThresholdSuggestion,
  ThresholdTunerOptions,
} from "./autoconfigTuners.js";
export { AutoConfigMemory, profileSignature } from "./autoconfigMemory.js";
export {
  HeuristicRefitPolicy,
  createDefaultPolicy,
} from "./autoconfigPolicy.js";
export type {
  RefitPolicy,
  Rule,
  RuleContext,
  RuleOutcome,
} from "./autoconfigPolicy.js";
export {
  RunHistory,
  RED_PROFILE,
} from "./autoconfigHistory.js";
export type {
  PolicyDecision,
  ErrorRecord,
  HistoryEntry,
} from "./autoconfigHistory.js";
export {
  HealthVerdict,
  StopReason,
  makeComplexityProfile,
  makeDataProfile,
  makeBlockingProfile,
  makeScoringProfile,
  makeClusterProfile,
  makeProfileMeta,
  makeDomainProfile as makeComplexityDomainProfile,
  makeMatchkeyProfile,
  complexityHealth,
  computeDataProfile,
  normalizedSignalVector,
} from "./complexityProfile.js";
export type {
  ComplexityProfile,
  DataProfile,
  DomainProfile as ComplexityDomainProfile,
  MatchkeyProfile,
  BlockingProfile,
  ScoringProfile,
  ClusterProfile,
  ProfileMeta,
  IndicatorsProfile,
  ColumnPrior,
  SparsityVerdict,
  CollisionSignal,
} from "./complexityProfile.js";
export {
  DEFAULT_RULES_V1_7_V1_8,
  ruleBlockingSingletonTrap,
  ruleBlockingTooCoarse,
  ruleBlockingKeySwap,
  ruleLowReductionRatio,
  ruleLowTransitivity,
  ruleNoMatches,
  ruleUnimodalScoring,
} from "./autoconfigRules.js";
export {
  detectDomain,
  extractFeatures,
  extractSoftwareFeatures,
  extractBiblioFeatures,
  detectProductSubdomain,
} from "./domain.js";
export type {
  DomainProfile,
  SoftwareExtractionResult,
  BiblioFeatures,
} from "./domain.js";
export {
  DOMAIN_KIND_COLUMNS,
  extractDomainColumns,
  extractDomainColumnsPure,
  extractDomainFeatures,
  extractProductFeatures,
  normalizeModel,
  detectProductSubdomainFromSample,
  profileExtractedColumns,
} from "./domainExtract.js";
export type {
  DomainExtractKind,
  DomainColumns,
  DomainExtractionPlan,
  DomainExtractionResult,
  ExtractedColumnProfile,
  ProductFeatures,
} from "./domainExtract.js";
export { buildLineage, lineageToJson, lineageFromJson } from "./lineage.js";
export type { LineageEdge, LineageBundle } from "./lineage.js";
export { learnBlockingRules, applyLearnedBlocks } from "./learned-blocking.js";
export type { LearnedPredicate, LearnedRules } from "./learned-blocking.js";
export { runGraphER } from "./graph-er.js";
export type { TableSchema, Relationship, GraphERResult } from "./graph-er.js";

// ---------------------------------------------------------------------------
// MinHash / LSH sketch kernel (#1081) + LSH near-dup blocker
// ---------------------------------------------------------------------------

export {
  baseHash,
  splitmix64,
  shingle,
  signature,
  estimateJaccard,
  bandHashes,
  optimalBands,
  sketchBandHashes,
} from "./sketch.js";
export { MinHashLSHBlocker } from "./lshBlocker.js";
export type { MinHashLSHConfig } from "./lshBlocker.js";

// SimHash / LSH sketch kernel (#1082) — semantic near-dup over dense embeddings.
export { simhashSignature, simhashBandHashes } from "./simhash.js";

// ---------------------------------------------------------------------------
// Memory (learning corrections)
// ---------------------------------------------------------------------------

export * from "./memory/index.js";
export * from "./identity/index.js";
export * from "./semantic/index.js";

// ---------------------------------------------------------------------------
// Agent decision core (AgentSession + strategy + skill registry)
// ---------------------------------------------------------------------------

export * from "./agent/index.js";

// ---------------------------------------------------------------------------
// PPRL (Privacy-Preserving Record Linkage)
// ---------------------------------------------------------------------------

export {
  runPPRL,
  autoConfigurePPRL,
  computeBloomFilters,
  linkTrustedThirdParty,
  linkSMC,
} from "./pprl/protocol.js";
export type {
  PPRLConfig,
  PPRLResult,
  PPRLMatch,
  PPRLClusterMember,
} from "./pprl/protocol.js";

// ---------------------------------------------------------------------------
// Auto-config verification (preflight + postflight)
// ---------------------------------------------------------------------------

export {
  preflight,
  postflight,
  makePreflightReport,
  stripConventionPrivate,
  ConfigValidationError,
} from "./autoconfigVerify.js";
export type {
  PreflightCheckName,
  Severity,
  PreflightFinding,
  PreflightReport,
  PostflightSignals,
  ScoreHistogram,
  BlockSizePercentiles,
  ClusterSizePercentiles,
  OversizedCluster,
  PostflightAdjustment,
  PostflightReport,
} from "./autoconfigVerify.js";

// ── Config-edit lever vocabulary (Wave 4 parity: core/config_edits.py) ──────
export {
  ThresholdShift,
  ScorerSwap,
  BlockingStrategyEdit,
  WeightShift,
  MatchkeyTypeSwap,
  BlockingKeyEdit,
  editFromSpec,
  parseLlmEdits,
  foldEdits,
  VALID_BLOCKING_STRATEGIES,
  type ConfigEdit,
} from "./config-edits.js";

// ── Config optimizer (Wave 4 parity: core/config_optimizer.py) ──────────────
export {
  optimizeConfig,
  GridProposer,
  CoordinateDescentProposer,
  thresholdVariants,
  bestValidTrial,
  formatOptimizeReport,
  DEFAULT_THRESHOLD_OFFSETS,
  type OptimizerTrial,
  type OptimizeResult,
  type OptimizeOptions,
  type Proposer,
  type SearchState,
  type ScoreFn,
} from "./config-optimizer.js";


// v0.11.0 (#208): predefined golden-strategy plugin port.
export type {
  GoldenStrategyMergeOpts,
  GoldenStrategyPlugin,
  GoldenStrategyResult,
} from "./plugins/base.js";
export {
  AGGREGATION_BUILTINS,
  AgreementRateStrategy,
  CountDistinctStrategy,
  CountNonNullStrategy,
} from "./plugins/builtin/aggregation.js";
export {
  BUSINESS_BUILTINS,
  EnumCanonicalStrategy,
  FreshnessWithMaxAgeStrategy,
  LifecycleStageStrategy,
  RegexValidatedStrategy,
  SystemOfRecordStrategy,
  WeightedByRecencyStrategy,
} from "./plugins/builtin/business.js";
export {
  BooleanNormalizeStrategy,
  ConcatUniqueStrategy,
  EmailNormalizeStrategy,
  FORMAT_BUILTINS,
  PhoneDigitsOnlyStrategy,
  ShortestValueStrategy,
  UrlCanonicalStrategy,
  WhitespaceNormalizeStrategy,
} from "./plugins/builtin/format.js";
export {
  NUMERIC_BUILTINS,
  NumericMaxStrategy,
  NumericMeanStrategy,
  NumericMedianStrategy,
  NumericMinStrategy,
  NumericSumStrategy,
  NumericWeightedAverageStrategy,
} from "./plugins/builtin/numeric.js";
export type { PluginType } from "./plugins/registry.js";
export { BUILTIN_PLUGINS, PluginRegistry } from "./plugins/registry.js";
