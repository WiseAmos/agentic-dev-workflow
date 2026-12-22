# agentic-dev-workflow

**A proof-carrying-diff harness for backend code quality.**

Most coding agents optimise for one thing: tests pass. This harness
optimises for tests pass *and* the code is maintainable, secure and
DSA-sane. The deliverable is not just a diff. It is a diff plus proof:
contracts approved before code, deterministic gates after code, and a
proof bundle a human signs off. The builder never approves its own work.

Measured on a frozen 20-task benchmark against Aider and
mini-swe-agent on the same cheap model, the hybrid configuration
reached 17/20 complete and 257/260 hidden tests with **2 gate-blocking
defects**. mini-swe-agent scored 258/260 with 130. That is roughly
**65x fewer gate-blocking defects at nearly the same hidden-test
score**, in 13 minutes instead of 173. Against Aider, tied on hidden
tests at 255/260, our no-reviewers configuration shipped **16x fewer
gate-blocking defects** (1 vs 16) and 12x fewer DSA defects (2 vs 25).

That is the trade this project makes, on purpose: defect quality per
dollar, with receipts.

## Quickstart: dokime

**Dokime** (Greek *dokime*: test, proof, trial) is the one-word front
door, as easy to start as Claude Code. Install, type the name in any
directory, describe a task. It inspects the workspace first: stack,
git state, tests, contracts and a gate summary if files exist, or an
offer to scaffold if the directory is empty.

```bash
pip install -e .     # from a clone of this repo; zero dependencies
cd /path/to/your/repo
dokime               # inspect, then prompt
dokime "fix the login bug in @auth.py"   # task immediately
dokime --continue    # resume the latest session
dokime --resume      # resume by session id/name
dokime --demo        # full flow, scripted model, no spend
```

A session looks like this (demo mode, real transcript):

```text
$ dokime
dokime  (Greek: test, proof, trial)
proof-carrying diffs: contracts, gates, proof. Builder never self-approves.

/path/to/repo  (42 files)
  stack: Python (30)  |  Python (pyproject)
  git: branch main, 0 changed/untracked file(s)
  tests: 8 test file(s), run with: python3 -m unittest discover -s tests
  contracts: none yet (.workflow/ is created on your first task, or with /init)
  gates (app): PASS, 0 blocking / 3 findings (30 files scanned)
  session: 20261222-120000-chat-a1b2 (untitled), 0 history item(s), 0 call(s), $0.0000

Describe a task (@file mentions work), /help for commands, /new for a fresh chat.
dokime> add a health endpoint

Gate 1: approve this contract before code?
  ## Task
  add a health endpoint
  ...
Approve as you? [Y/n] y
checkpoint saved (42 files); /undo restores it.
building with Claude claude-sonnet-4-5 via Anthropic API (jailed shell loop, gates after)...

Gate 2: approve the proof?
  stage: done  calls: 9  cost: $0.0412
  gates: blocking=0 tier=app; tests: {"exit_code": 0, ...}
changed files (2): app.py, tests/test_app.py
  proof bundle: /path/to/repo/.workflow/proof/proof-bundle.md
Approve as you? (builder cannot self-approve) [Y/n] y
Gate 2 approved. Done. /diff, /undo, /new, or describe the next task.
```

Sessions persist in `.workflow/sessions/` with history, stage, calls
and cost per session, so Ctrl-C is safe and `--continue` picks up
where you left off. Slash commands: `/new`, `/sessions`, `/resume`,
`/rename`, `/history`, `/compact`, `/status`, `/check`, `/diff`,
`/undo` (pre-build checkpoint restore), `/plan` (contract only, no
build), `/orchestration on|off` (v3 challengers, default off),
`/permissions ask|auto` (auto approves Gate 1 only, Gate 2
always asks), `/init`, `/proof`, `/ledger`, `/connect`, `/model`, `/config`,
`/doctor`, `/cost`, `/clear`, `/exit`. `@path` mentions include files
as context. `--stream` streams model output where the adapter
supports it.

### Providers and models: /connect, then /model

Provider connection and model selection are separate, like OpenCode.
`/connect` picks and checks a provider; `/model` picks a model
within it. The choice persists in `~/.config/dokime/config.json`
(provider/model only, never secrets) and in the session. `/doctor`
shows connection status for every provider.

**Claude Pro/Max subscription:** connect the Claude Code provider.
Dokime invokes your own unmodified `claude` binary in print mode as
the builder, inside the contract, gates, tests and proof flow. You
sign in to Claude Code yourself; dokime never reads, stores or
routes subscription credentials, and strips API keys from the child
environment so subscription login is what gets used. Model choice
is passed to `claude --model`, so you never enter Claude Code just
to switch model. Claude Code has no documented headless
"list models" command, so dokime discovers legitimately: documented
aliases (`default`, `best`, `fable`, `sonnet`, `opus`, `haiku`,
`sonnet[1m]`, `opus[1m]`, `opusplan`, which float to the latest
version inside Claude Code), model names parsed from your installed
binary's `claude --help`, and models already configured in Claude
Code settings files (`model`, `availableModels`, `modelOverrides`).
Settings only, never credentials or account state. Any custom model
string also works: `/model <full-id>` passes verbatim to
`claude --model`, so new models work the day they ship.

```text
dokime> /connect claude-code
connected: Claude Code (Pro/Max subscription), model sonnet
dokime> /model opus
```

```bash
dokime --provider claude-code --model sonnet
dokime --provider claude-code --model opus    # strongest
dokime --provider claude-code --model haiku   # cheaper/faster
```

If `claude` is missing or not signed in, dokime prints guided setup
(install, run `claude`, sign in yourself) and offers fallbacks.
Permission mapping: dokime `ask` becomes Claude Code `acceptEdits`
with a narrow tool allowlist (Gate 1 already approved the contract),
`auto` becomes Claude Code `auto`. Gate 2 is always a human decision
in dokime, never delegated.

**Anthropic API** (pay-as-you-go, separate from a subscription):

```bash
export ANTHROPIC_API_KEY=<redacted>
dokime --provider anthropic --model claude-sonnet-4-5
```

**OpenRouter / OpenAI-compatible / local:** `/connect openrouter`
with `OPENROUTER_API_KEY`, or `/connect openai` with
`OPENAI_API_KEY` or `OPENAI_BASE_URL` (local servers included).
Model lists are fetched live from each provider (Anthropic
`/v1/models`, OpenRouter `/models`, OpenAI-compatible `/models`),
cached for 6 hours (`/model refresh` forces a refetch,
`DOKIME_MODEL_CACHE_TTL` tunes it), with a labelled offline
fallback. `/model list <filter>` searches large catalogs. Invalid
provider/model combinations are rejected with the valid choices
listed, on the CLI and in `/model`; custom model ids are accepted
where the provider supports them. Usage and cost are
tracked per session (`/cost`); for the Claude Code provider the
reported `total_cost_usd` and session id land in the proof bundle.
No config file is required to start; without a provider, dokime
offers demo mode and prints setup.

## Why this exists

AI-written backend code fails in predictable ways. N+1 queries.
Endpoints without ownership checks. Accidental O(n^2) on a hot path.
Swallowed exceptions. A substantial change with no tests executed.
Hidden tests catch some of it. The rest ships, and a human pays for it
later during maintenance, scaling or an incident.

This harness attacks that layer directly:

- **Contracts before code.** Module boundaries, data model and
  indexes, API contracts, auth matrix, scale assumptions, DSA
  complexity budgets, threat model and a locked acceptance checklist
  are written down and approved by a human at Gate 1, before the
  builder writes a line.
- **Deterministic gates after code.** Static checks for secrets,
  dangerous code, maintainability, DSA defects, N+1 queries, unbounded
  loads, error leaks, missing authz evidence and missing tests.
  Critical security and data-loss findings block. They are never
  averaged away by a good score elsewhere.
- **A refusal ledger.** Every rejection is recorded with its category
  and reason. When a defect category repeats, it gets promoted into a
  deterministic gate, so the same class of mistake stops coming back.
- **A jailed shell-loop builder.** The hybrid mode runs the builder in
  a bubblewrap jail: workspace-only writes, no network, bounded steps,
  bounded gate-repair rounds, best-so-far checkpoint and restore.
  Iterative run, probe and fix, inside the contracts and gates.
- **A proof bundle at Gate 2.** Gate results, executed tests, scaling
  evidence, diff stats and the approval record. A human approves the
  proof. The builder cannot self-approve.
- **Two human gates, no more.** Gate 1 on contracts, Gate 2 on proof.
  An extra gate appears only when a decision is ambiguous or risky.
- **No house style.** Frontend and design direction are per-project
  and set by the user at intake. The harness enforces quality, not
  taste.

Backend quality is the main bar: how the code holds up in a real
project that has to be maintained, scaled and secured. Frontend checks
are secondary and per-project.

## CLI reference

Zero runtime dependencies. Python 3.10+ standard library only.
Clone the repo and run from its root:

```bash
# See the gates work, no setup needed:
python3 -m workflow check fixtures/sloppy --tier production   # BLOCKED
python3 -m workflow check fixtures/clean  --tier production   # PASS

# Scaffold contracts into your repo, then fill them in:
python3 -m workflow init /path/to/your/repo
# Get Gate 1 approval on the .workflow/ contracts, then build.

# Gate your code. Risk tiers: landing, app, production.
python3 -m workflow check /path/to/your/repo --tier production

# Prove a hot path meets its declared complexity budget.
# The target is a module:function that takes n:
python3 -m workflow scale --python mymodule:hot_path \
  --ns 1000,10000,100000 --budget 'O(n log n)'

# Record a rejection so the defect class gets gated next time:
python3 -m workflow ledger add --target /path/to/your/repo \
  --category idor \
  --rejected 'endpoint without ownership check' \
  --why 'user A could read user B' --gate authz-tests

# Generate the Gate 2 proof bundle:
python3 -m workflow proof /path/to/your/repo --tier production \
  --test-cmd 'python3 -m unittest discover -s tests' --builder agent-x

# Run this project's own test suite (164 tests):
python3 -m unittest discover -s tests
```

Risk tiers scale the cost to the risk: `landing` blocks on critical
findings only, `app` on critical and high, `production` on critical,
high and medium. A landing page should not pay the same cost as an
auth system.

## How it works

```
Intake (user style and product input, per project)
  -> Architecture contract: boundaries, data model, API, auth matrix,
     scale assumptions, DSA budgets, threat model, acceptance list
  -> GATE 1: human approves contracts before any code
  -> Builder: small slices with a diff cap, or the jailed shell loop
  -> Deterministic gates + test discovery
  -> Bounded repair, best-so-far checkpoint and restore
  -> Proof bundle: gates, tests, scaling evidence, diff, approvals
  -> GATE 2: human approves the proof. Builder cannot self-approve
  -> Rejections enter the refusal ledger. Repeats become gates.
```

The runner persists state across processes, so a run survives timeouts
and restarts: `run`, `approve`, `reject`, `resume`, `status`. Model
adapters are provider-agnostic; the benchmark below used a cheap
OpenRouter model, and the workflow itself does not care which model
builds, because the gates and proof do not trust the builder.

## The gates

Gates are static heuristics plus required evidence. They are not a
pentest, a type checker or a load test, and the output says so. They
catch known defect classes cheaply and demand proof for the rest:

- **Secrets and dangerous code:** hardcoded secrets, eval/exec,
  shell=True, string-built SQL, unsafe deserialisation, debug
  leftovers.
- **Maintainability:** oversized files and functions, complexity
  estimates, TODOs without an issue reference, duplicated blocks,
  swallowed exceptions, dead-code hints.
- **DSA:** nested loops over the same collection, linear search inside
  a loop, sort-in-loop, unbounded loads, recursion without a visible
  base case. Each finding names the structure that belongs there (set,
  map, heap, index, pagination) and how to prove it with the scale
  command.
- **Backend and scale:** N+1 queries, SELECT without LIMIT, unbounded
  fetchall, missing index hints, error responses leaking internals.
- **Security evidence:** endpoints without authz/IDOR tests, auth
  endpoints without visible rate limiting, input without visible
  validation.
- **Missing tests:** a substantial change with no tests executed
  blocks. Shipping unexecuted code is a defect, not a shortcut.

Known limits, stated plainly: regex and AST heuristics miss dynamic
dispatch, ORM-generated queries, JS/TS dataflow and anything that
needs runtime behaviour. False positives happen. That is exactly why
the workflow pairs gates with locked acceptance tests and human
approval. Gates are the floor, not the proof.

One exclusion worth stating: when scanning a parent repo, the gates
skip bundled fixtures and benchmark task data (starters and hidden
tests), because those contain intentional defects. Scanning such a
directory directly still works.

## DSA philosophy

Every hot path declares a complexity budget in the architecture
contract: expected input size, time and space target, the structure
chosen and why. The simplest structure that meets the budget wins.
Accidental O(n^2) and clever DSA with no scale reason are both
defects. Proof is a scaling benchmark, measured growth exponent
against the declared budget, not a comment claiming O(n).

## Benchmark

Frozen comparison, run 22 Dec 2026. Same model and budget for every
system: qwen/qwen4-35b-a3b via OpenRouter ($0.02/M input, $0.15/M
output, reasoning disabled), a deliberately cheap model. Development
set: 20 tasks (bugfix, feature, greenfield, DSA, security, refactor,
longitudinal, scale), 260 hidden tests, scored by the same evaluator
for every system. Every attempt counts, including failures and
timeouts. Total project spend across all runs: $1.76 of a $2.00 cap.

| system | complete | hidden | calls | cost | wall-min | gate-blocking | DSA defects |
|---|---:|---:|---:|---:|---:|---:|---:|
| floor (our layers off) | 15/20 | 239 | 22 | $0.037 | 8.1 | 12 | 21 |
| ours, no reviewers | 15/20 | 255/260 | 46 | $0.089 | 17.0 | 1 | 2 |
| Aider 0.86.2 | 15/20 | 255/260 | 59 | $0.036 | 10.1 | 16 | 25 |
| mini-swe-agent 3.1.0 | 18/20 | 258/260 | 378 steps (~455 API) | ~$0.17 | 173.4 | 130 | 17 |
| **hybrid shell loop + gates** | **17/20** | **257/260** | 171 | $0.098 | 13.0 | **2** | **6** |

Fresh held-out set, 8 tasks and 103 hidden tests, untouched before
the run:

| system | complete | hidden | calls | cost | gate-blocking | DSA defects |
|---|---:|---:|---:|---:|---:|---:|
| hybrid shell loop + gates | 6/8 | 98/103 | 77 | $0.067 | 0 | 1 |
| ours, no reviewers | 6/8 | 98/103 | 23 | $0.056 | 2 | 2 |
| Aider 0.86.2 | 4/8 | 94/103 | 24 | $0.014 | 1 | 4 |

What the numbers support:

- **Defect quality is the edge.** Near-identical hidden-test scores,
  a fraction of the gate-blocking and DSA defects. That is the layer
  hidden tests do not measure and production feels.
- **The gates earn their cost.** Against our own floor with every
  layer switched off, hidden tests rose 239 to 255 and gate-blocking
  defects fell 12 to 1.
- **Reviewer agents do not earn theirs.** On this model, advisory
  reviewers produced the same quality at 79 calls that no-reviewers
  reached at 46. They are off by default in the hybrid. We kept the
  deterministic gates and dropped the theatre.
- **The shell loop helps on known-shaped work.** Diagnosis showed our
  dev misses were single edge cases that iterative run, probe and fix
  catches. The hybrid took dev completion 15/20 to 17/20 while keeping
  defects single-digit.

### Caveats, because receipts cut both ways

- **Completion is not best.** mini-swe-agent completed 18/20 to our
  hybrid's 17/20, at roughly 2.7x the calls, 13x the wall time and
  65x the gate-blocking defects. If raw completion at any cost is the
  goal, use that. If the code has to be maintained, read the defect
  column.
- **Cost is not best.** Aider ties our hidden tests cheaper. It also
  ships 16x the gate-blocking defects. Cheap and dirty is a real
  option; it is just not this one.
- **The held-out result is a tie.** On fresh tasks the hybrid matched
  ours-no-reviewers exactly, same misses, at about 3.3x the calls.
  The dev completion gain did not replicate there. We report that
  rather than tuning to the dev set and calling it progress.
- **Human minutes are simulated** (estimate 8 per task, 0 real), the
  sets are small (20 dev, 8 held-out), and only one cheap model has
  been benchmarked. Stronger models may shift every number.
- External arms ran on the development set; no untouched held-out set
  remained for mini-swe-agent. OpenHands and Cline have not been run.

Failure log, short version, because a harness that hides its failures
is marketing: reviewers inventing critical findings on correct code;
a missing-tests gate blocking 46 rounds because builders wrote
pytest-style tests and pytest was not installed, so nothing executed;
a checkpoint rule that restored a round scoring 0/12 on hidden
security tests; fence-path parsing silently writing code to the wrong
file; pagination heuristics false-positiving on helper-built queries;
an early configuration on a weaker builder scoring below the floor
(38% vs 47% hidden). Each fix was general, regression-tested and
rerun. Current state: 164/164 tests, and this repo passes its own
production-tier gates with 0 blocking findings.

### Hybrid-v2: edge probes + tournament escalation (benchmarked, did not win)

Built after the held-out tie, aimed at the single-edge-case misses
both configurations shared. Design is escalation-only so cost stays
reasonable:

- **Edge probes (1 extra model call per task).** An adversary that
  has not seen the implementation writes adversarial tests from the
  brief/contracts and starter API surface only (boundaries, empty,
  duplicates, authz/IDOR, pagination, overflow, idempotency, error
  shapes), run jailed from a separate `_probes/` directory. A probe
  may force repair only if it cites a verbatim brief/contract clause
  (deterministic substring check, not model grading); uncited,
  misquoted, unsafe or assert-free probes are Gate 2 advisory only
  and never trigger repair. Probe repair is bounded (1 round x 4
  steps, best-so-far restore on degradation); passing cited probes
  ship as `tests/test_probes.py`.
- **Tournament escalation (failure-only).** Only when blocking
  findings, unexecuted tests or cited probe failures remain: two
  parallel attempts in separate workspaces (minimal-diff from the
  incumbent vs rewrite-from-contract from the starter), winner chosen
  deterministically by tests + cited-probe passes + findings + calls
  against the incumbent, never self-graded. Losers are discarded;
  their calls and cost are counted. A clean first pass never pays
  for a tournament, and it is skipped when budget headroom is small.
- **Ablation flags:** `--hybrid-v2`, `--probes`, `--tournament`,
  `--no-probes`, `--no-tournament` on `bench/run_hybrid.py`.

Second fresh held-out set (suite-v6, 8 tasks, 100 hidden tests,
untouched before the run; same model, same scoring, every attempt
counted). Hybrid-v2 was frozen and run first, comparators after on
the same set:

| system | complete | hidden | calls | cost | $/completed | $/hidden test | gate-blocking | DSA |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| hybrid shell loop + gates | 6/8 | 97/100 | 91 | $0.075 | $0.0126 | $0.00078 | 0 | 0 |
| hybrid-v2 (+ probes/tournament) | 5/8 | 95/100 | 119 | $0.104 | $0.0207 | $0.00109 | 1 | 0 |
| ours, no reviewers | 3/8 | 92/100 | 20 | $0.049 | $0.0163 | $0.00053 | 1 | 0 |
| Aider 0.86.2 | 3/8 | 85/100 | 24 | $0.016 | $0.0052 | $0.00018 | 3 | 2 |

**Hybrid-v2 did not earn its cost on this set.** It completed fewer
tasks and passed fewer hidden tests than plain hybrid at 1.3x the
calls and 1.4x the cost, so cost per completed task was 1.6x worse.
Diagnosis from the run records: the cited-clause guard was too
strict in practice. Of 82 probes, only 2 cited a clause verbatim
enough to be repair-forcing (1 passed, 1 repair round used); 80 were
advisory-only, and 14 advisory probes failed, including on tasks
that then missed hidden tests, without being allowed to force a
repair. The tournament triggered on 2/8 tasks and produced no
completion gain. The mechanism is kept behind its flag, off by
default, because the idea is not disproven, only this guard
threshold on this model and set. Fixing it means loosening citation
matching without letting invented requirements force repairs, then
proving it on another fresh set. Until then, plain hybrid is the
recommended configuration: best completion and hidden tests here,
zero gate-blocking or DSA defects, and the cheapest cost per
completed task of our configurations. Aider remains cheapest per
hidden test and worst on defects. One set of 8 tasks is small;
treat the ranking as evidence, not proof.

### V3 orchestration: one writer, read-only challengers (benchmarked, did not win)

Proper orchestration instead of a longer hardcoded filter list,
built from the evidence that peer-agent debate and parallel writers
lose while deterministic verification wins. All levers default OFF.
Fresh held-out suite-v7 (8 tasks, 103 hidden, same model/scoring,
freeze recorded before runs) verdict below: plain hybrid won, so
plain hybrid remains the recommended configuration:

- **Typed blackboard** (`.workflow/blackboard.jsonl`): append-only
  contract/claim/finding/verdict/evidence/decision entries with
  author, phase, parents and workspace snapshot hash. Retraction and
  supersession are new entries, never mutation; filtered views blind
  challengers to each other's claims.
- **Fresh-context verifier** (1 model call): sees brief, contracts,
  changed files and gate/test summary, never builder messages or
  trace. A finding forces bounded repair (1 round x 4 steps,
  best-so-far restore) only with a verbatim cited clause AND a
  runnable `test_repro_*` reproduction that fails jailed; everything
  else is Gate 2 advisory, and a passing repro refutes the claim.
  Precision stats (claims/verified/advisory/refuted) are recorded.
- **External tools**: ruff/mypy/semgrep/bandit/eslint/tsc orchestrated
  host-side when installed and applicable, detect-and-skip recorded,
  findings normalised to gate shape (high/critical block, rest
  advisory). Semgrep needs a local config; network rules are never
  fetched. Dormant on hosts with none installed, and says so.
- **Mutation evidence**: stdlib AST mutants (compare/constant/bool/
  operator/return-None, capped at 12) run against the shipped tests
  jailed in temp copies; survivors are advisory Gate 2 evidence.
- **Flags:** `--orchestration`, `--blackboard`, `--verifier`,
  `--external-tools`, `--mutation` and `--no-*` variants on
  `bench/run_hybrid.py` (arm names like `hybrid-orchestration`,
  `hybrid-verifier`); `/orchestration on|off` in the TUI.

| system | complete | hidden | calls | cost | $/completed | gate-blocking | DSA |
|---|---:|---:|---:|---:|---:|---:|---:|
| **plain hybrid** | **8/8** | **103/103** | 109 | $0.087 | $0.0109 | 1 | 1 |
| orchestration (blackboard+verifier+external+mutation) | 7/8 | 102/103 | 97 | $0.069 | $0.0099 | 2 | 1 |
| verifier only | 6/8 | 100/103 | 99 | $0.052 | $0.0086 | 0 | 1 |
| Aider 0.86.2 | 5/8 | 86/103 | 24 | $0.013 | $0.0027 | 1 | 3 |

**Orchestration did not earn default-on.** Plain hybrid completed
everything on this set; orchestration and verifier-only completed
less, though both were cheaper per completed task and verifier-only
shipped zero gate-blocking defects. Diagnosis: verifier precision
was low on this cheap model (orchestration arm 22 claims, 0 verified,
16 refuted by passing reproductions, 6 advisory), so the
evidence-only guard correctly prevented reviewer churn but also
meant the verifier added almost no repair value; mutation ran
96 mutants, 72 killed, 24 survived as advisory; external tools were
dormant (0 of 6 installed on the bench host, recorded, not a silent
pass); blackboard recorded 142 entries. Arms are separate builder
runs, so builder variance is a confound on 8 tasks. Levers stay
behind flags, off by default, for stronger models and hosts with
real SAST/typecheck tools installed, where the evidence says they
should matter more. That is a hypothesis, not a claim.

### Dokime vs Claude Code alone: not yet proven, benchmark ready

The obvious question: is Dokime actually better than just using
Claude Code, or is it an extra layer with no use? Honest answer:
**not yet proven.** Every number above is a cheap model. No real
Claude Code / Max run has been benchmarked head-to-head, and cheap
models produce exactly the basic defects our gates catch, so the
defect edge may shrink or vanish against Claude.

So the comparison is pre-registered and ready to run, decision rule
fixed before any result exists: Claude Code alone (brief only, print
mode) vs Dokime+Claude (contract, gates/tests, bounded repair,
proof), optionally Dokime+orchestration, same model alias, same
fresh tasks, same 40-turn / 15-minute budget per task, hidden tests
never visible to either arm, every attempt counted, blind human
review minutes measured. "Better helper" requires a quality win
(hidden tests, completion, defects, security) without unreasonable
wall, reported-cost or human burden; missing human review means
inconclusive, not a win.

Run it on a machine where `claude` is installed and signed in (the
runner never reads credentials and strips API keys from the child
environment, so subscription sign-in is used):

```bash
python3 bench/run_claude_bench.py \
    --manifest /path/to/suite-v8/manifest.json \
    --out ~/claude-bench-out --model sonnet
# interrupted? same command plus --resume
# plan only, no Claude invocation, no writes: add --dry-run
```

Then blind-review the anonymised packets in `OUT/review-packets/`,
fill `OUT/review.csv`, re-run with `--report-only`, and send back
`OUT/REPORT.md`, `OUT/report.json` and `OUT/runs.json`. Until that
report exists, Dokime's claim against Claude Code alone is a
hypothesis, and this README will keep saying so.

### Proxy: stronger builder, plain loop vs Dokime (not Claude Code)

No Claude account access right now, so the Claude Code head-to-head
above stays ready and unrun. As a labelled proxy, we ran a stronger
builder than the cheap qwen model: anthropic/claude-haiku-5.5 via
OpenRouter ($0.10/$0.50 per M, verified from the model list), fresh
held-out set of 4 tasks / 62 hidden tests, same model, same
24-step budget and scoring per arm, every attempt counted. This is
an API model in our shell loop, **not Claude Code**, and says
nothing about Claude Code itself.

| arm | complete | hidden | calls | cost | wall-min | gate-blocking | DSA |
|---|---:|---:|---:|---:|---:|---:|---:|
| plain shell loop (no contracts/gates/repair) | 4/4 | 62/62 | 19 | $0.038 | 3.2 | 1 | 4 |
| Dokime hybrid (contracts+gates+repair) | 4/4 | 62/62 | 18 | $0.038 | 2.6 | **0** | **3** |
| Dokime orchestration (challengers on) | 4/4 | 62/62 | 33 | $0.070 | 4.6 | 0 | 4 |

Reading, plainly: the stronger builder left almost no headroom.
Plain loop already passed every hidden test; Dokime matched it at
the same cost with slightly fewer defects (0 gate-blocking vs 1,
DSA 3 vs 4), which on 4 tasks is a hint, not proof. Orchestration
verifier precision improved on the stronger model (9 claims, 3
verified, 2 refuted, vs 0 verified on cheap qwen) but cost 1.9x
the hybrid for no hidden-test gain, so it stays off by default.
Total project spend after this run: $1.76 of the $2.00 cap.

Benchmark task suites (briefs, starters, hidden tests) are not in this
repo. Publishing hidden tests would burn the held-out sets. The
scoring code is here; the task data stays private while further
held-out comparisons are planned.

## Roadmap

- **Escalation-only shell loop.** Run the cheap configuration first,
  escalate to the shell loop only on gate or test failure. The
  held-out tie says the loop should be spent where it is needed, not
  everywhere. Needs a fresh held-out set to prove.
- **Longitudinal rounds.** Follow-up changes and bugfixes on each
  system's own codebase by a fresh agent, measuring regressions and
  diff size. Maintainability is a claim about round two, not round
  one.
- **Attack and scale rounds.** Auth bypass, IDOR, injection and
  secret-leakage attempts against produced code, plus 10x and 100x
  data and concurrent load on hot paths.
- **More models, more baselines.** A stronger builder model, and
  OpenHands as a third external arm, under the same frozen protocol.

## Layout

```
workflow/    dokime terminal UI (inspect, sessions, slash commands),
             CLI and runner: init, check, proof, ledger, scale,
             prompts, run/approve/reject/resume/status, gates,
             model adapters + dynamic model catalogs (Claude Code,
             Anthropic, OpenRouter, OpenAI-compatible),
             jailed file tools, shell jail, hybrid, hybrid-v2
fixtures/    deliberately sloppy and clean backend fixtures
bench/       benchmark scoring code and publish-gate logic
tests/       unit tests (164)
```

## Contributing

Issues and pull requests are welcome. Two house rules, both enforced
by the project on itself:

1. Run the gates on your change: `python3 -m workflow check .
   --tier production` must pass with 0 blocking findings, and
   `python3 -m unittest discover -s tests` must stay green.
2. Claims need receipts. A performance or quality claim in code, docs
   or a pull request states its evidence: model, budget, task count
   and what was not tested. Unproven claims do not merge.

New gate ideas are especially welcome, ideally with a fixture that
fails before and passes after, plus a regression test.

## Licence

MIT. See LICENSE. Use it, fork it, build on it.
