# Permission & Tenant Isolation Testing Skill

## Objective
Guarantee zero vertical privilege escalation and zero horizontal cross-tenant data leakage across both UI routes and backend APIs.

## Procedure
1. Build an Actor x Resource x Action permission matrix from `PermissionPolicy` models and `TargetProfile.actors`.
2. Verify every `DENY` cell returns HTTP 401/403 (never 200 with leaked rows).
3. Compare resource ID sets returned to Tenant A vs Tenant B and enforce strict set disjointness.
4. Confirm direct API requests fail even when UI elements are bypassed.
