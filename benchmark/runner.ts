/**
 * 10-Category Seeded-Defect Benchmark Harness (AQA Specification Section 16).
 * Evaluates autonomous QA effectiveness against ground-truth seeded defects across
 * all 10 canonical defect categories using a 4-metric weighted score:
 * 40% detection rate + 25% precision + 20% root-cause localization + 15% repro minimization.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { DEFECT_CATEGORIES, type DefectCategory } from '@aqa/shared-types';

/**
 * Ground-truth specification of a single seeded defect in `seeded-defects.json`.
 */
export interface SeededDefectSpec {
  /** Stable benchmark seed identifier (e.g., `'SEED-01'` through `'SEED-10'`). */
  id: string;
  /** Canonical defect taxonomy category from {@link DEFECT_CATEGORIES}. */
  category: DefectCategory;
  /** Business impact severity level of the injected fault. */
  severity: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
  /** Concise description of the seeded defect scenario. */
  title: string;
  /** Oracle layer expected to surface the failure (e.g., `API`, `DATABASE`, `SECURITY_PERMISSION`). */
  expectedOracleLayer: string;
  /** Ground-truth module token expected in the investigator's localized root cause. */
  suspectedModule: string;
  /** Minimal known step count required to reproduce the seeded fault. */
  minReproSteps: number;
  /** Test design strategies expected to expose this fault class. */
  detectableByStrategies: string[];
}

/**
 * Candidate defect finding emitted by a QA run and scored against the seeded catalog.
 */
export interface DetectedDefectObservation {
  /** Unique identifier of the reported finding in the evaluated run. */
  defectId: string;
  /** Classified defect category string matched against {@link SeededDefectSpec.category}. */
  category: string;
  /** Optional oracle layer that caught the defect; constrains greedy matching when provided. */
  oracleLayer?: string;
  /** Suspected source module or path reported by root-cause localization. */
  suspectedModule?: string;
  /** Step count after delta-debugging reproduction minimization. */
  shrunkStepsCount?: number;
  /** Whether the defect was independently reproduced when no step count was recorded. */
  reproducedVerified?: boolean;
  /** Optional explicit seed ID for instrumented ground-truth runs; bypasses heuristic matching. */
  matchedSeedId?: string;
}

/**
 * Per-category recall and root-cause localization summary across one of the 10 defect categories.
 */
export interface CategoryScore {
  /** Canonical defect category from {@link DEFECT_CATEGORIES}. */
  category: DefectCategory;
  /** Number of ground-truth seeds belonging to this category. */
  seededCount: number;
  /** Number of distinct seeds in this category matched by observations. */
  detectedCount: number;
  /** Category detection recall percentage (`0–100`, rounded to 1 decimal). */
  detectionRate: number;
  /** Count of detected seeds whose suspected module matched ground truth. */
  localizationHits: number;
}

/**
 * Complete weighted evaluation report produced by {@link evaluateBenchmarkSuite}.
 */
export interface BenchmarkEvaluationReport {
  /** Benchmark suite identifier loaded from the catalog JSON. */
  suite: string;
  /** ISO-8601 UTC timestamp of evaluation. */
  evaluatedAt: string;
  /** Total ground-truth defects in the evaluated catalog. */
  totalSeeded: number;
  /** Unique seeded defects successfully matched by observations. */
  truePositives: number;
  /** Observations that matched no seeded defect (penalizing precision). */
  falsePositives: number;
  /** Seeded defects missed entirely by the evaluated observations. */
  falseNegatives: number;
  /** Recall percentage: `(truePositives / totalSeeded) * 100` (40% weight). */
  detectionRate: number;
  /** Precision percentage: `(truePositives / (truePositives + falsePositives)) * 100` (25% weight). */
  precision: number;
  /** False-alarm percentage: `(falsePositives / (truePositives + falsePositives)) * 100`. */
  falsePositiveRate: number;
  /** Share of true positives with accurate module localization (20% weight). */
  localizationAccuracy: number;
  /** Average reproduction minimality ratio across true positives (15% weight). */
  reproMinimizationScore: number;
  /** Weighted composite benchmark score (`0–100`, rounded to 2 decimals). */
  overallScore: number;
  /** `true` when {@link overallScore} meets or exceeds the configured passing threshold. */
  passed: boolean;
  /** Complete 10-category breakdown aligned with {@link DEFECT_CATEGORIES}. */
  categoryBreakdown: CategoryScore[];
}

/**
 * Reads and parses the 10-category seeded-defect ground-truth catalog from disk.
 * @param filePath Optional path override; defaults to sibling `seeded-defects.json`.
 * @returns Suite name and array of ground-truth {@link SeededDefectSpec} entries.
 */
export function loadSeededDefectCatalog(
  filePath: string = join(__dirname, 'seeded-defects.json')
): { suite: string; seededDefects: SeededDefectSpec[] } {
  const raw = JSON.parse(readFileSync(filePath, 'utf-8')) as {
    suite: string;
    seededDefects: SeededDefectSpec[];
  };
  return raw;
}

/**
 * Evaluates detected defect observations against the 10-category seeded benchmark
 * using a fixed weighted formula:
 * `0.40 * detectionRate + 0.25 * precision + 0.20 * localizationAccuracy + 0.15 * reproMinimizationScore`.
 * Prioritizes detection recall while penalizing noisy false alarms, mislocalized root
 * causes, and unshrunk reproduction traces.
 * @param observations Defect findings emitted by the QA system under evaluation.
 * @param catalog Ground-truth seeded defect catalog (defaults to `seeded-defects.json`).
 * @param minPassingScore Minimum composite score (`0–100`) required for `passed: true` (default `70`).
 * @returns Full {@link BenchmarkEvaluationReport} including 10-category breakdown.
 */
export function evaluateBenchmarkSuite(
  observations: DetectedDefectObservation[],
  catalog = loadSeededDefectCatalog(),
  minPassingScore = 70
): BenchmarkEvaluationReport {
  // Track unique matched seed IDs so duplicate observations cannot inflate true positives.
  const matchedSeeds = new Set<string>();
  let localizationHits = 0;
  let reproScoreSum = 0;
  let falsePositives = 0;

  for (const obs of observations) {
    // Prefer explicit `matchedSeedId` for instrumented evaluations; otherwise greedily
    // claim the first unmatched seed matching category and (if supplied) oracle layer.
    const seed =
      (obs.matchedSeedId
        ? catalog.seededDefects.find((s) => s.id === obs.matchedSeedId)
        : undefined) ??
      catalog.seededDefects.find(
        (s) =>
          !matchedSeeds.has(s.id) &&
          s.category === obs.category &&
          (!obs.oracleLayer || s.expectedOracleLayer === obs.oracleLayer)
      );

    // Unmatched findings count as false positives to penalize noisy detectors in precision.
    if (!seed) {
      falsePositives += 1;
      continue;
    }

    // Score localization and repro minimization only on the first match per seed.
    if (!matchedSeeds.has(seed.id)) {
      matchedSeeds.add(seed.id);
      // Substring match accepts full file paths or qualified names containing the ground-truth module.
      if (obs.suspectedModule && obs.suspectedModule.includes(seed.suspectedModule)) {
        localizationHits += 1;
      }
      if (obs.shrunkStepsCount && obs.shrunkStepsCount > 0) {
        // Cap ratio at 1.0 so shorter-than-expected repros cannot exceed 100% credit.
        const ratio = Math.min(1, seed.minReproSteps / obs.shrunkStepsCount);
        reproScoreSum += ratio;
      } else if (obs.reproducedVerified) {
        // Award 80% partial credit when reproduction is verified without a shrunk step count.
        reproScoreSum += 0.8;
      }
    }
  }

  const totalSeeded = catalog.seededDefects.length;
  const truePositives = matchedSeeds.size;
  const falseNegatives = Math.max(0, totalSeeded - truePositives);
  const detectionRate = totalSeeded > 0 ? (truePositives / totalSeeded) * 100 : 0;
  // Treat zero observations as 100% precision / 0% FPR so recall (0%) carries the penalty cleanly.
  const precision =
    truePositives + falsePositives > 0
      ? (truePositives / (truePositives + falsePositives)) * 100
      : 100;
  const falsePositiveRate =
    truePositives + falsePositives > 0
      ? (falsePositives / (truePositives + falsePositives)) * 100
      : 0;
  const localizationAccuracy =
    truePositives > 0 ? (localizationHits / truePositives) * 100 : 0;
  const reproMinimizationScore =
    truePositives > 0 ? (reproScoreSum / truePositives) * 100 : 0;

  // Weighted composite formula aligned with AQA Section 16: recall 40%, precision 25%, localization 20%, repro 15%.
  const overallScore = Number(
    (
      0.4 * detectionRate +
      0.25 * precision +
      0.2 * localizationAccuracy +
      0.15 * reproMinimizationScore
    ).toFixed(2)
  );

  // Iterate canonical DEFECT_CATEGORIES so all 10 categories always appear in reports even if zero-seeded.
  const categoryBreakdown: CategoryScore[] = DEFECT_CATEGORIES.map((category) => {
    const seedsInCat = catalog.seededDefects.filter((s) => s.category === category);
    const detectedInCat = seedsInCat.filter((s) => matchedSeeds.has(s.id));
    const locInCat = detectedInCat.filter((s) =>
      observations.some(
        (o) =>
          (o.matchedSeedId === s.id || o.category === s.category) &&
          o.suspectedModule?.includes(s.suspectedModule)
      )
    );
    return {
      category,
      seededCount: seedsInCat.length,
      detectedCount: detectedInCat.length,
      detectionRate:
        seedsInCat.length > 0
          ? Number(((detectedInCat.length / seedsInCat.length) * 100).toFixed(1))
          : 0,
      localizationHits: locInCat.length,
    };
  });

  return {
    suite: catalog.suite,
    evaluatedAt: new Date().toISOString(),
    totalSeeded,
    truePositives,
    falsePositives,
    falseNegatives,
    detectionRate: Number(detectionRate.toFixed(2)),
    precision: Number(precision.toFixed(2)),
    falsePositiveRate: Number(falsePositiveRate.toFixed(2)),
    localizationAccuracy: Number(localizationAccuracy.toFixed(2)),
    reproMinimizationScore: Number(reproMinimizationScore.toFixed(2)),
    overallScore,
    passed: overallScore >= minPassingScore,
    categoryBreakdown,
  };
}

// CLI smoke-test entrypoint (`npx tsx benchmark/runner.ts`): synthesizes an ideal 10/10
// baseline observation set to verify catalog integrity and print the canonical JSON report.
if (require.main === module) {
  const catalog = loadSeededDefectCatalog();
  const baselineObservations: DetectedDefectObservation[] = catalog.seededDefects.map(
    (seed) => ({
      defectId: `obs-${seed.id}`,
      matchedSeedId: seed.id,
      category: seed.category,
      oracleLayer: seed.expectedOracleLayer,
      suspectedModule: seed.suspectedModule,
      shrunkStepsCount: seed.minReproSteps,
      reproducedVerified: true,
    })
  );
  const report = evaluateBenchmarkSuite(baselineObservations, catalog);
  console.log(JSON.stringify(report, null, 2));
}
