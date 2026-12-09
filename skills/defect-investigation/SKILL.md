# Defect Investigation & Homologous Risk Skill

## Objective
Turn every test failure into a verified, reproducible, minimal 18-field Defect record backed by concrete evidence, root cause localization, a permanent regression case, and a cross-project homologous risk scan.

## Procedure
1. Deduplicate failure by deterministic fingerprint (`category + route/endpoint + oracleLayer + errorSignature`).
2. Shrink failing step sequence via delta debugging while verifying failure still reproduces.
3. Attach redacted API traces, screenshots, DB diffs, and Knowledge Graph suspected code locations.
4. Generate a permanent regression `TestCase` and scan homologous modules using the 10-category `DefectPattern` library.
