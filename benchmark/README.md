# AQA Seeded-Defect Benchmark Harness

Evaluates autonomous QA effectiveness across all **10 canonical defect categories** (`FUNCTIONAL`, `BUSINESS_RULE_VIOLATION`, `DATA_INTEGRITY`, `API_CONTRACT`, `UI_UX`, `SECURITY_PERMISSION`, `CONCURRENCY_RACE`, `PERFORMANCE_RELIABILITY`, `INFRA_ENVIRONMENT`, `AI_HALLUCINATION_DRIFT`).

## Metrics Scored
- **Detection Rate (40%)**: Share of seeded defects detected with matching category & oracle layer.
- **Precision (25%)**: True positives vs. false alarms.
- **Root-Cause Localization Accuracy (20%)**: Whether suspected code/module matches ground truth.
- **Repro Minimization Score (15%)**: Ratio of minimal steps to delta-debugged shrunk reproduction DSL.

## Running
```bash
cd /Users/sunset/Work/projects/aiagent/data-agent/qaq
npx tsx benchmark/runner.ts
```
