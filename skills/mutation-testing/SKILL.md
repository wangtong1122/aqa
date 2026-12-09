# Business Mutation Self-Evaluation Skill

## Objective
Audit the quality of AQA's own test suite and Oracles by measuring whether business-semantic mutations are caught (killed) or slip through (survived).

## Procedure
1. Select business-semantic mutation operators: permission-guard bypass, boundary off-by-one, numeric sign flip, stale cache / silent empty 200.
2. Execute the compiled test suite against mutated Oracle/response simulations.
3. Persist `MutationRun` metrics (`totalMutants`, `killedMutants`, `survivedMutants`, `mutationScore`).
4. Report surviving mutants as actionable blind spots in `CoverageSnapshot` and release gates.
