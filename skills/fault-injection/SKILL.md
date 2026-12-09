# Fault Injection & Concurrency Resilience Skill

## Objective
Validate system stability, idempotency, and graceful degradation under concurrent load bursts, timeouts, and transient upstream failures.

## Procedure
1. Verify compile & runtime policy allows concurrency/fault tests on the target environment.
2. Execute `parallel` branches targeting idempotent endpoints or shared resources.
3. Assert deterministic invariants: zero duplicate side-effects, zero 500 cascades, clean error envelopes.
