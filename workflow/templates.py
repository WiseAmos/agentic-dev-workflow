"""Short, fillable contract + prompt templates. No essay slop."""

INTAKE = """# Intake — user input drives style (no house style)
Status: DRAFT — human approval required (Gate 1). Change to APPROVED when signed off.

## Product
- What / for whom:
- Must do (top 3):
- Must never do:

## Style (per-project, heavily user-input)
- References liked (link + what exactly you like):
- References hated (link + what to avoid):
- Audience / tone / density:
- Brand constraints (colours, type, logo, existing design system):
- Must-never elements (e.g. purple gradients, stock hero, three-card rows):

## Constraints
- Stack / existing repo:
- Risk tier: landing | app | production
- Real users / PII / payments? Scale guess (users, req/s, data size):
- Deadline / budget / model limits:
"""

ARCHITECTURE = """# Architecture contract — approve before code (Gate 1)
Status: DRAFT — human approval required. Change to APPROVED when signed off.

## Boundaries
- Modules and responsibilities (what each must never do):

## Data
- Entities, ownership, uniqueness, delete policy:
- Indexes (for every filtered/sorted column):
- Migration + rollback plan; expected volume/growth:

## API
- Endpoints, input validation, stable error shape:
- Pagination on every list; idempotency for unsafe ops:

## Auth matrix (every endpoint maps to a row)
| Role | Resource | Action | Own data only? |
|---|---|---|---|

## Scale + DSA budgets (hot paths)
| Hot path | Expected n | Time budget | Space budget | Structure chosen + why | Proof (scaling bench) |
|---|---|---|---|---|---|
| e.g. search users | 100k | O(log n) | O(n) | DB index, not in-memory scan | scale cmd |
- Simplest structure meeting budget wins. Clever DSA without a scale reason is slop.
- Caches: size bound + invalidation. Recursion: depth bound or iterative.

## Failure modes
- Partial failure / retries / duplicate delivery / dependency down:
- Transactions and consistency boundaries:

## Threat model (top abuse cases + mitigation)
- IDOR, injection, SSRF, upload abuse, privilege escalation, rate abuse:

## Observability
- Structured logs, metrics, audit trail; no secrets/PII in logs:
"""

ACCEPTANCE = """# Acceptance checklist — locked before implementation
Status: DRAFT — human approval required (Gate 1). Change to APPROVED when signed off.
Tests are written from this list, blind to implementation. Editing after
seeing output = new version, recorded in the proof bundle.

- [ ] Behaviour:
- [ ] Edge cases (empty, duplicates, extremes, adversarial ordering):
- [ ] Authz: role x resource x action, incl. IDOR attempts:
- [ ] Security: validation, injection, rate limits, error leakage:
- [ ] Scale/DSA: hot paths meet declared complexity budget (scaling bench):
- [ ] Maintainability: small slices (<~200-line diffs), no duplication, docs match:
- [ ] Frontend (if any): user design contract, no clipping at 360/768/1280/1920:
"""

PROMPTS = {
    "planner": """# Planner (model-agnostic)
Read intake + architecture contract + refusal ledger first.
Output: slice plan (<~200-line diffs), each slice with acceptance tests,
DSA budget per hot path, authz rows touched, risks/ambiguities priced.
STOP at Gate 1: human approves spec/architecture/design contract before code.
Ask, don't assume, when ambiguity changes product, data model or auth.
""",
    "builder": """# Builder
Implement one approved slice at a time. Locked acceptance tests first.
Simplest data structure meeting the declared complexity budget; justify any
nested loop, linear search in a loop, unbounded load or N+1 — or remove it.
Parameterised queries, validated inputs, authz on every endpoint, paginated
lists, generic error responses. Run gates + tests; attach proof bundle.
You may NOT approve your own work (Gate 2 is human/independent).
""",
    "reviewer": """# Independent reviewer (not the builder)
Review diff against contracts + acceptance checklist, not vibes.
Check: regressions, duplication, complexity/coupling, DSA budgets actually met
(scaling evidence, not claims), migration/rollback, docs accuracy.
Reject with ledger entries: category, what, why, gate that catches it next time.
""",
    "adversarial": """# Adversarial security reviewer (not the builder)
Try to break it: auth bypass, IDOR (user A reads user B), injection, SSRF,
upload abuse, privilege escalation, rate abuse, secret/error leakage.
Every finding: severity, reproduction, fix, ledger category.
Critical/high findings block merge; they are not averaged away.
""",
}

CONTRACTS = {
    "intake.md": INTAKE,
    "architecture-contract.md": ARCHITECTURE,
    "acceptance-checklist.md": ACCEPTANCE,
}
