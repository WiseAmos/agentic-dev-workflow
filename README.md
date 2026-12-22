# agentic-dev-workflow

A small, model-agnostic workflow pack for coding agents, built around one
idea: the deliverable is not just code, it is code plus proof. Contracts
before code, deterministic gates after code, two human approval points,
and a written record of every rejection so the same defect class does not
keep coming back.

The focus is backend quality: maintainable, scalable, secure code with
sound data structures and algorithms, judged against a real project that
has to be maintained. Frontend style is per-project and set by the user.
There is no house style.

## Status: work in progress, published early

This is published before its own publish gate was met, at the owner's
direction, so the work and the numbers are out in the open. The gate we
set ourselves was: beat named baselines on a frozen task set, same model
and budget, with held-out tasks, ablations and real human minutes
counted. That gate is **not met yet**. In particular:

- External baselines (Aider, mini-swe-agent) have now been run on the
  same frozen development set, same model and scoring. They raise the
  bar: mini-swe-agent beats us on completion and hidden tests, Aider
  ties our quality cheaper. Our edge is defect counts. OpenHands and
  Cline have not been run.
- Human gate minutes in the benchmark are simulated estimates, not real.
- The fresh held-out set is small (n=4).
- Quality beats the floor, efficiency does not. See the table below.

Nothing here claims to be the best anything. It is an experiment with
receipts.

## How it works

```
Intake (user style and product input)
  -> Architecture contract: module boundaries, data model and indexes,
     API contracts, auth matrix, scale assumptions, DSA complexity
     budgets, threat model, locked acceptance checklist
  -> GATE 1: a human approves the contracts before any code
  -> Builder works in small slices with a diff-size cap
  -> Deterministic gates + test discovery + optional reviewers
  -> Bounded repair with best-so-far checkpoint and restore
  -> Proof bundle: gate results, tests, scaling evidence, diff, approvals
  -> GATE 2: a human approves the proof. The builder cannot self-approve
  -> Rejections go to the refusal ledger. A defect category that repeats
     is promoted into a deterministic gate
```

An extra human gate is added only when a decision is ambiguous or risky.

## Quickstart

Zero runtime dependencies. Python 3.10+ standard library only.

```bash
python3 -m workflow init /path/to/your/repo
# fill in the .workflow/ contracts, get Gate 1 approval
python3 -m workflow check /path/to/your/repo --tier production
python3 -m workflow check fixtures/sloppy --tier production   # demo: BLOCKED
python3 -m workflow check fixtures/clean  --tier production   # demo: PASS
python3 -m workflow scale --python mymodule:hot_path \
  --ns 1000,10000,100000 --budget 'O(n log n)'
python3 -m workflow ledger add --target /path/to/repo --category idor \
  --rejected 'endpoint without ownership check' \
  --why 'user A could read user B' --gate authz-tests
python3 -m workflow proof /path/to/your/repo --tier production \
  --test-cmd 'python3 -m unittest discover -s tests' --builder agent-x
python3 -m unittest discover -s tests -v
```

Risk tiers: `landing` blocks on critical findings only, `app` on
critical and high, `production` on critical, high and medium. A landing
page should not pay the same cost as an auth system.

## Gates

The gates are static heuristics plus required evidence. They are not a
pentest, a type checker or a load test, and the output says so. They
catch known defect classes cheaply and demand proof for the rest:

- Secrets and dangerous code: hardcoded secrets, eval/exec, shell=True,
  string-built SQL, unsafe deserialisation, debug leftovers.
- Maintainability: oversized files and functions, complexity estimates,
  TODOs without an issue reference, duplicated blocks, swallowed
  exceptions, dead-code hints.
- DSA: nested loops over the same collection, linear search inside a
  loop, sort-in-loop, unbounded loads, recursion without a visible base
  case. Each finding names the structure that belongs there (set, map,
  heap, index, pagination) and how to prove it with the scale command.
- Backend and scale: N+1 queries, SELECT without LIMIT, unbounded
  fetchall, missing index hints, error responses leaking internals.
- Security evidence: endpoints without authz/IDOR tests, auth endpoints
  without visible rate limiting, input without visible validation.
- Missing tests: a substantial change with no tests executed blocks.

Known limits: regex and AST heuristics miss dynamic dispatch, ORM
generated queries, JS/TS dataflow and anything that needs runtime
behaviour. False positives happen. That is why the workflow also wants
locked acceptance tests and a human gate. Gates are the floor, not the
proof.

One exclusion worth stating: when scanning a parent repo, the gates skip
bundled fixtures and benchmark task data (starters and hidden tests),
because those contain intentional defects. Scanning such a directory
directly still works.

## DSA philosophy

Every hot path declares a complexity budget in the architecture contract:
expected input size, time and space target, the structure chosen and why.
The simplest structure that meets the budget wins. Accidental O(n^2) and
clever DSA with no scale reason are both defects. Proof is a scaling
benchmark (measured growth exponent against the declared budget), not a
comment claiming O(n).

## Benchmark results so far

Frozen comparison, run 22 Dec 2026. Model: qwen/qwen4-35b-a3b via
OpenRouter ($0.02/M input, $0.15/M output, reasoning disabled), same
model and budget for every system. Development set: 20 tasks
(bugfix, feature, greenfield, DSA, security, refactor, longitudinal,
scale), 260 hidden tests. Scored spend: $0.62 internal + $0.21 external baselines.
Human minutes simulated (estimate 8 per task, 0 real).

| system | complete | hidden | calls | cost | wall-min | gate-blocking | DSA defects |
|---|---:|---:|---:|---:|---:|---:|---:|
| floor (layers off) | 15/20 | 239 | 22 | $0.037 | 8.1 | 12 | 21 |
| ours | 15/20 | 255/260 | 79 | $0.092 | 19.7 | 1 | 5 |
| ours, no reviewers | 15/20 | 255/260 | 46 | $0.089 | 17.0 | 1 | 2 |
| Aider 0.86.2 (external) | 15/20 | 255/260 | 59 | $0.036 | 10.1 | 16 | 25 |
| mini-swe-agent 3.1.0 (external) | 18/20 | 258/260 | 378 steps (~455 API) | ~$0.17 | 173.4 | 130 | 17 |
| hybrid shell loop + gates | 17/20 | 257/260 | 171 | $0.098 | 13.0 | 2 | 6 |

Fresh held-out set (4 tasks, untouched before the run, small-n):
floor 43/44 hidden, 3/4 complete, 4 calls; ours 44/44, 4/4, 15 calls;
ours with no reviewers 43/44, 3/4, 10 calls.

Hybrid iteration: we borrowed mini-swe-agent's jailed shell loop
(bubblewrap, workspace-only writes, no network, 12 builder steps plus
bounded gate-repair) inside our contracts and gates. On the dev set it
reached 17/20 and 257/260 with single-digit defects, far below mini's
calls, wall time and defect counts. On a fresh held-out set (8 tasks,
103 hidden tests, untouched) it tied ours with no reviewers exactly:
both 6/8 complete, 98/103 hidden, identical misses, hybrid at 77 calls
vs 23, defects 0/1 vs 2/2. Aider on the same held-out set: 4/8,
94/103, 24 calls, $0.014, defects 1/4. So the dev completion gain did
not replicate. The shell loop buys defect discipline and dev-set
completion, not held-out completion, and it costs about 3x the calls.
Total project spend so far: $1.15.

Reading it plainly:

- Quality and defect counts beat the floor. Completion only ties.
- Against external harnesses: Aider ties our completion and hidden
  tests at lower cost but with far worse defect counts (16 gate-blocking
  and 25 DSA vs our 1 and 2 without reviewers). mini-swe-agent beats us
  on completion (18/20 vs 15/20) and hidden tests (258 vs 255) at
  roughly 8x the API calls and 10x the wall time, with 130
  gate-blocking defects. External arms are development-set only; no
  untouched held-out set remained for them.
- Efficiency loses: roughly 2.4x the cost and wall time for the gain.
- Reviewer agents do not earn their cost on this model. Same quality
  without them, at 46 calls instead of 79. They are advisory by default
  now, and the data says even that may be generous.
- Earlier runs on a weaker builder model were worse than the floor
  (38% vs 47% hidden tests). The workflow is not magic; a weak builder
  plus noisy reviewers churns correct code.

Failure log, short version: reviewers inventing critical findings on
correct code; a missing-tests gate blocking 46 rounds because builders
wrote pytest-style tests and pytest was not installed, so nothing
executed; a checkpoint rule that restored a round scoring 0/12 on hidden
security tests; fence-path parsing silently writing code to the wrong
file; pagination heuristics false-positiving on helper-built queries.
Each fix was general, regression-tested, and rerun. Tests: 93/93.

Benchmark task suites (briefs, starters, hidden tests) are not in this
repo. Publishing hidden tests would burn the held-out sets, so the
scoring code is here and the task data stays private while further
held-out comparisons are planned.

## Layout

```
workflow/    CLI and runner: init, check, proof, ledger, scale, prompts,
             run/approve/reject/resume/status, gates, model adapters,
             jailed file tools
fixtures/    deliberately sloppy and clean backend fixtures
bench/       benchmark scoring code and publish-gate logic
tests/       unit tests (75)
```

## Licence

MIT. See LICENSE.
