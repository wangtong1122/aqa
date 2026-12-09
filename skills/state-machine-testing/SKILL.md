# State Machine Testing Skill

## Objective
Verify that stateful business workflows (approvals, orders, reconciliation batches, ticket lifecycles) strictly follow modeled state machines and reject illegal or out-of-order transitions.

## Procedure
1. Load `StateMachine` models (`initialState`, `statesJson`, `transitionsJson`, `invariantsJson`).
2. Generate legal transition walks reaching every state and edge.
3. Generate negative illegal-transition probes (e.g. `DRAFT -> CLOSED` skipping `APPROVED`, or re-submitting terminal states).
4. Assert deterministic state invariants and HTTP 4xx rejection on illegal transitions.
