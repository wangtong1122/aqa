# Functional Testing Skill

## Objective
Validate business workflows end-to-end across UI, API, Contract, and Read-Only Database Oracle layers using Equivalence Partitioning, Boundary Value Analysis, and IPO-G Combinatorial Pairwise coverage.

## Procedure
1. Enumerate business features, requirements, and input parameter domains from the Knowledge Graph.
2. Partition each parameter into valid nominal, boundary (min, min-1, max, max+1, zero, negative), and invalid classes.
3. Author Unified Test DSL cases linking explicit `requirements` and `rules` IDs.
4. Define explicit `P0` / `P1` assertions across `API`, `CONTRACT`, `UI`, and `BUSINESS_INVARIANT` layers.
5. Never weaken or remove assertions after compilation (`frozenExpectationHash` is immutable).
