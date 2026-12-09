# Consistency Testing Skill

## Objective
Detect silent business logic defects where HTTP 200 is returned but data across UI, API, Cache, and Database disagrees or violates domain formulas.

## Procedure
1. Extract numeric invariants and cross-layer entity relationships from `BusinessRule` (`EXPECTED` side).
2. Execute paired queries across API + Read-Only DB Oracle (and UI summary where applicable).
3. Assert exact decimal tolerances, set-cardinality invariants, and Expected-vs-Actual drift checks.
4. Return `INCONCLUSIVE` if any required oracle data source is missing instead of falsely passing.
