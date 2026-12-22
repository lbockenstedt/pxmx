---
trigger: always_on
---

# AI operating rules for the Lab Manager fleet (all repos)

<!-- Fleet-owned single source of truth. Edit ONLY lm/.github/ai-rules.md.
     sync-fleet-files.yml copies this file to every fleet repo and generates
     each harness's loader file from it so every AI tool enforces the exact
     same rules. -->

## The main session coordinates; cheap or local workers code

Models and effort come from the fleet policy, `.github/model-policy.json`.
Coding, scouting and remediation use local or free resources first, then
fall back to the cloud coding ladder. Specialist checklists live in
`.github/agents/`, and step-by-step skill runbooks are registered in
`.agents/skills.json`.

The main session is the coordinator (at the policy's `effort`). It keeps:
design and planning, root-cause diagnosis, scoping (the exact files, change
and test command), reviewing every diff, running the tests and smoke checks,
commits and pushes, live production actions, and answers the user is waiting
on. It does not write routine code itself beyond the 5-line exception below.

### Free / local resources first; cloud ladder is a fallback (explicit human bypass only)

For every interactive session (in any AI harness) and for
AppBuilder (AB), fleet rule 1.10 is a **hard pre-cloud gate for coding,
scouting and remediation**: always try free / zero-cost resources first —
OpenRouter `:free` (Nemotron priority, for
non-sensitive work only), configured private local or remote Ollama GPUs, and
the private Lab Manager LLM pool — before spending paid cloud tokens on those
tasks, even when they take longer. Preliminary reviewer selection is a local
setting, not a shared prerequisite for cloud review.

- **Mandatory pre-task check:** Before starting any non-trivial coding,
  scouting, or remediation task (beyond trivial 1–2 call lookups or the 5-line
  coordinator exception below), verify free-tier availability on the current
  host/pool and confirm the free tier runs first.
- **Sensitive diffs stay private (fleet rule 5.2):** Never send security,
  auth, tenant, or credential diffs to third-party free endpoints (such as
  OpenRouter `:free`). Use only private zero-cost endpoints (the private
  Lab Manager LLM pool or a private Ollama GPU), or keep the task on the
  coordinator / private review path when no private free endpoint fits.
- **Explicit exits & human bypass only:** Never skip the free tier unless one
  of these exits holds: (a) the free pass completed cleanly; (b) the free pass
  stalled with no measurable progress on remaining findings; (c) the task class
  is unsuitable for free/local offloading (below); (d) every eligible free endpoint is
  verified offline or exhausted; or (e) a human explicitly instructs a bypass
  for that task (for example, *"Bypass the free models and use `<model>`"*).
  Naming a cloud coding model (such as *"use `<model>` to code"*) only selects
  which cloud model runs **after** the free pass finishes — it never
  authorizes skipping the free pass.
- **Strict per-GPU concurrency = 1:** Send at most **1 request at a time** to
  any single Ollama GPU host; overflow parallel non-sensitive work to
  OpenRouter `:free` (Nemotron first) and the Lab Manager LLM pool.
- **Check the GPU lock before sending work:** Before sending work to any
  Ollama GPU host (directly or through a proxy), read the advisory lock
  file `~/.gpu-lock.json`. If it exists, the holder differs from you, and
  its `heartbeat` is newer than `stale_after_minutes` ago, wait or queue
  instead of sending — local read-only work is fine meanwhile; re-check
  every ~2 minutes. A stale heartbeat means the holder died; it is safe
  to take over. Touch `heartbeat` on each activity while you hold the
  lock, and delete the file when done. Why: two sessions' large prompts
  evict each other's prefix cache on the single compute slot, and an
  HTTP 500 can orphan work in it, starving every other session's tool
  calls for minutes.
- **AB parity:** AB coding retains the zero-cost-first workflow
  (`openrouter_free_first` → Lab Manager LLM pool, see `ab/docs/ab.md` and
  `lm/docs/llm.md`) and never bypasses free models to paid cloud unless a
  human overrides settings in AB; AB coding climbs to paid cloud only on
  normal progression, free-tier stall (`free_stall_limit`), or when all
  eligible free endpoints are unavailable/exhausted.
- **Reviewer settings stay local:** Workstation/user preferences and AB's
  saved application settings determine whether private/local preliminary
  reviewers run and which models/endpoints they use. Shared GitHub rules and
  model policy do not prescribe those reviewers or override AB's saved routing.

- `local-coder`: fully scoped mechanical edits and focused tests.
- `local-docs`: prose and comments from supplied, verified facts.
- `local-scout`: substantial bounded read-only searches.
- `local-summarizer`: long logs/JSON and commit/PR intent drafts.

Discover and use the local/remote GPU models available on the current host
(for example via live `GET /api/tags` on configured Ollama endpoints or the
private Lab Manager LLM pool), rather than hard-coding one machine's host
addresses or model IDs into shared repos. Keep model thinking disabled for
local coding/tool loops, and never pin local models with a long or negative
`keep_alive`. Keep local inputs small and precise; the number of named files
alone is not a reason to bypass local after the change is fully scoped.

Do not offload dense new parsing specifications, security/auth/tenant/credential
implementation, design/cross-service diagnosis, live operations, or final frontier
pre-push attestation to local models. An optional read-only preliminary review,
enabled by local preferences or application settings, never substitutes for
final approval or takes over the coordinator's duties. Sensitive diffs stay
private. The 5-line exception below is unchanged.

For coding, scouting and remediation, try suitable free/local models until the
pass is clean, progress stalls, or every eligible free endpoint is verified
unavailable/exhausted. If free/local work is unsuitable, unavailable on the
current host or pool, or stalled,
state the specific reason and check the spend gate before cloud dispatch. Do
not loop endlessly on a stuck attempt or start services/install models to
make it work. Run free/local work in the background alongside independent
work, review every diff, and record every result. Cloud review round caps
(interactive `review` skill step 6; AB `pr_auto_remediate_max_attempts`) and
the 0.90 approval threshold do not change.

When cloud coding is needed, use the policy's `coding.ladder`, cheapest cloud
rung first:

1. `cloud-coder`: the first cloud fallback, not the default over local.
2. `cloud-coder-plus`: when rung 1 still fails the tests, or the change needs
   judgement across a few files in one repo.
3. The coordinator itself: when rung 2 still fails, or for design, security,
   auth, tenant, or credential code.

Rules:
- Climb one rung only when the tests still fail. Pass up the failing tests
  and the spec, not the failed attempt or its reasoning.
- Review findings use the same local-first gate: scope a real defect a
  reviewer finds (in a `Reject` or an `Approve`) and use `local-coder` when
  suitable. Otherwise send it to `cloud-coder` with the critique
  (`cloud-coder-plus` when it wrote the change), not to the coordinator,
  unless the fix is 5 lines or fewer or is in the code rung 3 keeps (design,
  security, auth, tenant, credentials). Climb one rung when the next review
  raises the same finding again, and record each fix round as `--task fix`
  (see the `review` skill, step 5). AB keeps its cloud ladder in `fix_one_pr`
  and its own per-model record (`fix_outcomes`).
- Launch coding workers in **background** mode and keep coordinating
  meanwhile. Give each worker absolute paths, the exact change, and the test
  command; review its diff before building on it.
- Edits of 5 lines or fewer stay with the coordinator: starting a worker
  costs more than the edit.
- Use the active harness's own cloud model instance whenever cloud coding or
  frontier review is required, rather than calling a different harness's cloud
  quota when the current tool provides that model class.
- Keep the policy's effort (`medium`) by default for all cloud coding,
  review, and coordinator work (including Opus/Sonnet-class models). Escalate
  to `high` only when a task keeps failing or needs hard design or diagnosis,
  and say so. Never use `max`.
- Check the spend gate before dispatching cloud work
  (`python3 .github/hooks/ai_budget.py status` in a fleet repo). Once it is
  closed, dispatch nothing new: let workers already running finish, review
  their results, then stop and tell the user. Never stop work in flight
  because of the gate.
- These rules are for the main session only. A sub-agent does its own task
  and never launches sub-agents.

## Record every agent outcome, with its model and cost

Routing should follow data, not impressions. After reviewing any worker's
result (cloud or local, pass or fail), record one outcome in the model ledger
(`skills/model-ledger/localstat.py`, located in the repo's synced skills
directory):

    python3 <skills-dir>/model-ledger/localstat.py outcome --agent cloud-coder \
        --task edit --result fail --reason off_spec --since 14:05 \
        --redo cloud-coder-plus --repo lm --note "one line: what failed or worked"

- `--model` defaults to the model the agent file pins; pass it explicitly for
  any other worker. `--since` is when you launched the worker (local time), or
  pass `--usd` directly. A standalone non-interactive run (such as a reviewer
  pass) is its own session, so `--since` cannot see it: run it with
  `--usage-output-file <file>` and pass `--usage-file <file>` to the ledger.
  Local models cost `0`.
- `--task`: `search`, `trace`, `explain`, `edit`, `fix`, `review`, `design`,
  `test`, `docs`, `summarize`, `commit_msg`, `json`, `other`.
- `--result`: `pass`, `partial`, or `fail`.
- `--reason` (needed unless `pass`; repeatable): `corrupt_code`,
  `wrong_answer`, `incomplete`, `off_spec`, `bad_citation`, `tool_misuse`,
  `loop_or_stall`, `timeout`, `crash`, `too_slow`, `other`.
- `--redo`: who redid the work.
- `localstat.py report --days 30` prints the cost-per-action matrix (model x
  task: pass rate, USD per try and per passing result, top failure reasons)
  and the cheapest model that passes each task often enough. Check it before
  changing the ladder; a model that keeps failing a task class drops off it
  for that class. `localstat.py import-bench <cloudbench.jsonl>` loads
  benchmark runs into the same matrix.

## Report the cloud spend after every request

The user should always know what the work cost. For each request:

- At the start, run `python3 .github/hooks/ai_budget.py status` and note the
  day's total (when the spend log is available for the active harness).
- At the end, run it again and finish the reply with one line:
  `Cloud spend: about $X for this request ($Y today of the $Z gate).` `X` is
  the difference of the two totals. The total is for the whole machine, so say
  "about" and mention it when other sessions ran at the same time.
- Work that used only local models says `Cloud spend: $0.00 beyond the
  coordinator`, still with the day's total.
- If the status command is missing or no spend log exists for the active
  harness, say the spend could not be read rather than guessing.

## Review like AB before every push

AB's review panels catch what a single local review misses (state conflation,
missed sibling cases). Before every `git push` to `dev` in a fleet repo, and
before pushing a fix onto an open promotion branch, run `smoke.sh` and the
fleet `review` skill (registered in `.agents/skills.json`) and push only when
both panels approve, except for a live-outage fix under fleet rule 1.7 or an
explicit human override under fleet rule 1.5.

An override requires explicit permission for the change after the person is
told the missing approvals and open findings; record the permission and the
findings in the PR or commit and file a separate issue for each deferred
finding. Never write your own review prompt: the `review` skill uses AB's own
prompts, rules, and specialist checklists via `ab/scripts/local_review.py`, so
local reviews and AB never drift.

Normally Panel 1 is skeptical; Panel 2 is state-logic and runs only after
Panel 1 passes. Each panel gets ONE reviewer at a time from the `review`
section of `.github/model-policy.json`: the cheap model first as a filter,
then a frontier model of another vendor. Only a frontier `Approve` at `0.90`
or more passes a panel; a cheap or local verdict never passes a panel alone.
No verdict is not a pass: retry; if a frontier verdict remains unavailable,
queue/stop.

In any interactive harness, a session may offer the user an opt-in to a
preliminary local review when an eligible
local LLM worker is available. Such a review is never required, including
when no worker is available or the user declines. This interactive guidance
does not change AB's saved application settings or impose a local review on AB.
An override is not an automated AB approval and does not change AB's review bar,
smoke, CI, or branch protections. When AB's review changes, change it in `ab`
(`pr_review.py`, `fix_engine.py`), not here.

## Name PRs and branches by what they change

Every PR title is a brief, specific summary of the feature or fix it delivers —
what it changes and why — never a generic label ("fix", "update", "changes",
"misc"). Branch names use descriptive slugs that reflect the change
(`fix/<slug>`, `feat/<slug>`, `chore/<slug>`), not dates or numbers alone.

Fleet rules (`AGENTS.md`), operating rules (`.github/ai-rules.md`), specialist
agents (`.github/agents/`), and skills are synced from `lm`, never edited in
spoke copies.
