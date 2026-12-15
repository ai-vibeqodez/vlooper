# vLooper v2 — Implementation Plan

Companion to `SPEC.md`. The spec is the contract; this file is the order of work, the
definition of done for each step, and the checks that prove it. Nothing outside the
current phase is built early.

Rules for every phase:

* one phase = one reviewable change set; no phase leaves `main` unbuildable;
* source files ≤ 300 lines, `mypy --strict`, `ruff` clean, tests green;
* new behaviour ships with the smallest runnable check that would catch its breakage;
* the previous phase's verification commands still pass.

## 0. Target layout

```
SPEC.md  PLAN.md  AGENTS.md  README.md  pyproject.toml  uv.lock  Makefile
repos.yaml
src/vlooper/
  __main__.py          # entrypoint: config, db, health, telegram, worker
  config.py            # pydantic-settings, fail-fast
  db.py                # asyncpg pool, migrations, task/run/comment queries
  models.py            # Task, Run, State, Trigger
  migrations/          # plain SQL, applied at startup
  state.py             # state machine transitions + guards
  failures.py          # provider failure classification and stop reasons
  maintenance.py       # workspace/log retention and disk guard
  github/
    client.py          # thin `gh` wrapper (subprocess, JSON out)
    scanner.py         # T1..T4, watermarks, dedup
    fork.py            # ensure fork, clone, remotes, sync
    pr.py              # draft PR, ready, comments, reviews, merge polling
  agent/
    opencode.py        # subprocess + NDJSON parser + abort
    process.py         # child process group, stderr tail, SIGTERM→SIGKILL
    transcript.py      # streaming zstd NDJSON transcript
    prompts.py         # implement / fix / review templates
    guard.py           # loop and progress detectors
  pipeline/
    task.py            # the per-task orchestrator, failure handling, crash recovery
    blocked.py         # blocking-question parsing and parking an issue task
    execute.py         # agent runs and the check/fix loop
    delivery.py        # workspace prep, push, draft PR, progress comments
    report.py          # sanitised PR body and progress text
    verdict.py         # reviewer JSON answer parsing and formatting
    workspace.py       # clone, branch, rebase, diff, commit
    checks.py          # check-command detection and execution
    reviewer.py        # reviewer run + verdict validation + review post
  telegram/
    bot.py             # aiogram app, auth middleware, dispatch
    commands.py        # command handlers, /new flow
    notify.py          # status card, digests, alerts
    control.py         # pause switch and current-task cancel handle
    views.py           # status, queue, cost, logs and digest text
  http.py              # /health, /metrics
  logging.py           # JSON logs, token redaction
  util.py              # small shared helpers only
tests/                 # unit + fake-backed integration
deploy/
  Dockerfile
  compose.yml
  bootstrap.sh
  .env.example
.github/workflows/     # lint, test, build image on tag
```

## 1. Phase 0 — OpenCode V2 spike (on the target machine)

Goal: prove the OpenCode contract before the orchestrator depends on it.

* Install pinned OpenCode 2.5.1 in a throwaway container; `DEEPSEEK_API_KEY` from env.
* Run a small task with `opencode run --standalone --format json --auto -m deepseek/deepseek-flash#high "..."` in a scratch git repo.
* Verify: NDJSON types, `step-finish` cost/tokens, `-s <id>` continuation, SIGTERM abort,
  exit codes, `--auto` behaviour, `external_directory` deny, `steps` cap.
* Record the exact config keys that work (permissions, agent definition, model variants).

DoD: a written result in this plan's appendix or a short note in the PR: command, event
sample, cost sample, abort behaviour, and the decision V2 (default) or V1 fallback.
Verify: the commands above run from the plan, not from memory.

Status 2026-12-14: **done** on the VPS — result in
[docs/OPENCODE-SPIKE.md](docs/OPENCODE-SPIKE.md). Decision: V2 2.5.1, no V1 fallback.
Verified: model list with key, `#high` variant, NDJSON types, `step_finish` cost/tokens,
`--session` continuity, SIGTERM abort (exit 143, no orphan), `external_directory` deny
under `--auto`, escalation model, config/agent keys. Not exercised: runtime `steps` cap,
`retry` event, `plan` reviewer on a dirty workspace (Phase 3).

## 2. Phase 1 — Skeleton and quality gate

Goal: the repository can be built, run, and checked.

* Archive v1: `git tag v1-final`, push the tag, remove the old `src/`, `tests/`,
  `docs/en|ru`, old workflows; keep nothing half-deleted.
* New `pyproject.toml` (Python 3.12, uv), `Makefile` (`lint`, `type`, `test`, `ci`),
  CI workflows (ruff, mypy, pytest), `.env.example`.
* `config.py` with required-value fail-fast; `logging.py` with JSON + redaction;
  `db.py` (asyncpg pool) with SQL migrations applied at startup (`migrations/0001_init.sql`,
  `schema_migrations`, advisory-lock guarded); `http.py` with `/health` and `/metrics`;
  `__main__.py` wiring an empty worker loop.
* `deploy/Dockerfile` (python + git + gh + OpenCode + toolchains), `deploy/compose.yml`
  (postgres + vlooper for local development; production uses the vpsqa Postgres through
  `DB_DSN`; one service, internal port 8090, volume `/data`, read-only root, uid 10001).
* `repos.yaml` with the org, `exclude: [vpsqa, .github]`, overrides example; `AGENTS.md` (engineering
  rules for this repo, borrowed in shape from notekeeper's).

DoD: `docker compose up` starts the service; `/health` returns 200; `/metrics` responds;
`make ci` is green; a unit test covers config fail-fast and DB migration idempotency.

Status 2026-12-14: implemented. Verified locally: `make ci` green, Compose stack starts,
`/health` 200, `/metrics` 200, graceful SIGTERM exit 0, image contains OpenCode 2.5.1.
The `v1-final` tag is on the v1 commit; the owner pushes it to `ai-warevo` (the engineer
has no write access there). Awaiting review and merge.

## 3. Phase 2 — GitHub layer

Goal: the bot can observe and act on GitHub with the right credentials.

* `github/client.py`: subprocess `gh` wrapper, JSON output, error mapping, rate-limit
  handling (read `X-RateLimit-Reset`), token selection per call.
* `github/scanner.py`: T1–T4, author whitelist, watermark table, dedup by task identity.
* `github/fork.py`: ensure fork, clone, remotes, fetch, rebase, push, conflict detection.
* `github/pr.py`: draft PR create/lookup by head, comments, review post, `ready`,
  merge polling.
* Pre-flight: on the first task for a repository, record whether fork-PR checks appear;
  store it in `kv`.
* Tests with a fake `gh` executable emitting recorded JSON; no network.

DoD: against the lab repository, a scripted call creates a fork (if missing), a branch,
and a draft PR from `ai-vibeqodez` into `ai-warevo`; a second call reuses the PR; the
reviewer token posts a review. Token absence/push denial is tested as a failure path.

Status 2026-12-14: implemented and merged as PR #35. Fake-`gh`/fake-`git` tests cover the
wrapper, scanner T1–T4, fork/PR operations and failure paths; the engineer-side live smoke
created the fork, pushed a branch and a draft PR on `vlooper-test-lab` and reused the PR on
a second call. The live reviewer-token review is still pending the owner running
`tests/test_github_live.py` with `GH_TOKEN_REVIEWER`.

## 4. Phase 3 — OpenCode runner

Goal: one run of the agent is observable, bounded, and accounted.

* `agent/opencode.py`: build argv from config, filtered env, spawn in a process group,
  stream stdout lines, parse known event types, persist the transcript, expose cost and
  token totals, abort with SIGTERM→SIGKILL.
* `agent/guard.py`: wall clock, step counters, file-progress hash, repeated tool input,
  token ceiling, repeated-failure signature; each returns a reason code.
* `agent/prompts.py`: implement/fix/review templates with untrusted-data wrapping.

DoD: a fake `opencode` script that emits a scripted NDJSON stream drives a run to
completion, to an abort, and to a guard trip; cost/token totals match the stream; the
transcript is on disk; no GitHub/TG token is visible in the child environment (assert in
a test).

Status 2026-12-14: implemented. The runner builds the pinned V2 command, filters the child
environment, streams the redacted `.ndjson.zst` transcript, sums cost/tokens, and aborts
the process group with SIGTERM then SIGKILL. Guards cover wall clock, steps, file
progress, repeated tool input, tokens and repeated failures; prompts wrap issue, repo,
diff and failure text. Fake-`opencode` tests cover completion, provider error, guard
trips, external cancel, SIGKILL escalation and filtered credentials. Verified locally:
`make ci` (50 passed, 2 skipped), Docker image rebuild, and `/health` + `/metrics` HTTP
200. Awaiting review and merge.

## 5. Phase 4 — Task pipeline

Goal: an issue becomes a draft PR without human steps.

* `state.py`: transitions, allowed edges, reason codes, idempotent commit of state.
* `pipeline/workspace.py`: clone, branch from upstream default, rebase, diff,
  commit WIP, cleanup by retention.
* `pipeline/checks.py`: detection order from SPEC §8, timeout, output tail.
* `pipeline/task.py`: the loop PREPARING → IMPLEMENTING → CHECKING → FIXING → PUSHING →
  PR_OPEN, with guards, failure handling, Telegram status callbacks.
* Crash recovery on boot (SPEC §12).
* Single-task lease: `pg_try_advisory_lock` on a constant key plus a heartbeat row.

DoD: on the lab repository, an issue assigned to the bot produces a draft PR with the
implementer's summary; a failing check triggers exactly one fix round in the test; a
simulated crash after `IMPLEMENTING` recovers to `STOPPED` with a WIP PR.

Status 2026-12-14: implemented and merged as PR #37. Fake-`gh`/fake-`opencode` tests
against real local git repositories cover issue → draft PR, failing check → one fix round,
guard trip → WIP draft PR, missing OpenCode → `agent_error`, and crash after `IMPLEMENTING`
→ `STOPPED` with WIP PR and interrupted run rows. The worker scans, recovers and runs queued
tasks under the lease. The live lab DoD run is pending the owner because the agent has no
GitHub tokens.

## 6. Phase 5 — Review loop

Goal: the automated reviewer gates the PR.

* `pipeline/reviewer.py`: run the `plan` agent with the review prompt, validate JSON,
  re-ask once, discard dirty workspace, post review with the reviewer token.
* `REVIEWING` / `FIXING_REVIEW` wiring, review-round cap, approval reset on new pushes.
* `gh pr ready` only after an approve of the current head commit.

DoD: on the lab repository, the reviewer requests changes on a deliberately incomplete
diff, the fixer addresses them, the second review approves, and the PR becomes ready.
A malformed reviewer answer is handled by the documented fallback.

Status 2026-12-14: implemented with fake-`gh`/fake-`opencode` tests: reviewer approves →
ready; request changes → fix → checks → push → second review approves; malformed JSON is
re-asked once and then falls back to `request_changes` with the raw answer; the review-round
cap stops the task; a guard trip during review stops it; a reviewer workspace edit is
discarded and recorded as `reviewer_violation`. The reviewer uses the built-in `plan` agent
and the escalated model, posts with the reviewer token, and only an approval marks the PR
ready. Merge polling is now implemented. Owner feedback (T2) and blocked-answer (T4)
triggers are consumed by the worker: T2 marks the PR draft and runs fix/check/push/review,
T4 adds the answer as a hint and resumes implementation. Reviewer-posted reviews are
marked seen so they never re-enter as feedback; approvals and dismissed reviews are
ignored. Verified locally: 2026-12-15 targeted trigger tests plus the full suite.
The live lab DoD run is pending the owner.
The implementer now reaches `BLOCKED` by ending its final message with
`VLOOPER_BLOCKED: <question>`; vLooper posts the sanitised question on the issue, marks
existing comments processed, alerts Telegram, and keeps the workspace until T4 resumes
it. Verified locally: blocked → T4 → approved PR pipeline test and the full suite.

## 7. Phase 6 — Telegram

Goal: the owner can run and steer everything from a phone.

* aiogram app, deny-all middleware, single chat.
* Command set from SPEC §13, inline repository picker for `/new`, issue creation with
  assignment.
* One status card per task (throttled edit), `/logs` tail, alerts (stopped, failed,
  crash, auth, billing, disk).
* Digest scheduler for 09:00/21:00 `TZ`, on-demand `/digest`.

DoD: from Telegram, a new task is created, tracked, stopped, and retried; a message from
a non-whitelisted id produces no reply and no task; digests arrive on schedule in a
container with `TZ` set.

Status 2026-12-14: implemented with fake `gh` and fake aiogram-boundary tests. Covered:
deny-all middleware for other users and chats; `/new` repository picker, assigned issue
creation and task queueing; `/status`, `/logs`, `/stop`, `/retry`, `/hint`, `/pause`,
`/resume`; status card reuse with 5 s throttling and stop/retry/open-PR buttons; stopped
alerts; hint injection into the next agent prompt; TZ-aware digest scheduling and digest
content. The auth/billing/disk alert triggers belong to the Phase 7 error and disk work;
owner feedback (T2) and T4 are implemented in the worker (2026-12-15). Verified locally:
2026-12-15 targeted trigger tests plus the full suite. The live Telegram DoD run is pending
the owner.

## 8. Phase 7 — Hardening

Goal: safe enough to leave unattended for a month.

* Egress: the worker runs with `HTTP(S)_PROXY` pointing at the stack proxy
  (`vlooper-egress`); direct egress is blocked by the network; verify only the hosts in
  SPEC §14 are reachable through it and nothing else is reachable without it.
* Container limits, log redaction test, token-leak test, reviewer dirty-workspace test.
* Disk guard: prune workspaces, rotate logs, daily DB backup, disk alert.
* Rate-limit and 402/429 paths covered by tests.
* `repos.yaml` defaults finalised.

DoD: an attempted request to a non-allowlisted host fails; `env` in an agent run contains
no GitHub/TG token; a full week of logs fits the volume budget; backup and restore are
demonstrated.

Status 2026-12-14: implemented in code except the infrastructure checks. Added: disk guard
(5 GiB threshold) that blocks intake and alerts; periodic 7-day/10-workspace and 7-day log
retention; one orchestrator-level retry for 429/transport failures; `billing` and
`rate_limit` stop reasons with a billing alert and intake block; GitHub 401/403 intake
block plus alert and rate-limit backoff until reset; local compose memory/pid limits and
explicit proxy variables. 2026-12-15: added limited retry for transient GitHub
GraphQL/5xx/timeout failures on reads and draft-PR create/update, and refresh of a reused
issue PR title/body after `/retry`; comments and issue creation remain non-retrying. The
daily DB backup and restore remain owned by `vpsqa` per SPEC
§12, not vlooper. Existing tests already cover env token filtering, transcript/log
redaction and reviewer dirty-workspace discard. `repos.yaml` already matches SPEC §17.
Verified locally: `make ci` — 147 passed, 2 skipped. Still pending: live egress allowlist,
`env` in a real agent run, a week of logs/disk measurements, and backup/restore on the VPS.
The 402/429/transport classification is text-based; the exact DeepSeek error strings were
not observed in the Phase 0 spike and need confirmation on the first live run.

## 9. Phase 8 — Acceptance

Goal: the criteria in SPEC §18 are demonstrably met.

* `ai-warevo/vlooper-test-lab` with three representative issues: bug + tests, feature, failing test.
* Run the full loop for each; merge the PRs by hand.
* `kill -9` mid-task; restart; `/retry`; verify WIP PR and session continuation.
* Deliberate fake-loop run to trip the guards.
* Whitelist negative test.
* One continuous week unattended; collect cost, disk, incidents; compare cost report to
  the provider dashboard.

DoD: all ten acceptance criteria checked, with evidence in the PR or issue comments.

## 10. Repository reset (inside Phase 1)

* `git tag v1-final` on the current `main`, push the tag; the v1 code stays in history.
* Archive a tarball outside the repository (`/tmp/vlooper-v1.tar.gz`) as requested, then
  remove the v1 tree from the working copy.
* `README.md` is rewritten in Phase 1 to describe v2 and point at `SPEC.md`/`PLAN.md`.

## 11. Prerequisites (owner actions)

* Telegram bot token, the owner's Telegram user id, and the chat id.
* Two GitHub credentials: a classic PAT for `ai-vibeqodez` (`repo`, `workflow`) and a
  fine-grained reviewer PAT for `senior-architect` (Pull requests write, Contents read).
  Classic is required because a fine-grained token covers one resource owner and the
  engineer spans its fork and the organization; if the org forbids classic PATs, the
  engineer needs two fine-grained tokens instead (three credentials in total). Confirm
  `senior-architect` can read the target repositories. Values live only in the `vpsqa`
  Ansible vault on the owner's control machine; they are never committed here and never
  sent to the agent.
* Confirmation that `ai-vibeqodez` is an organization member able to fork private repos,
  or the org forking policy is enabled.
* `ai-warevo/vlooper-test-lab` (already exists) as the E2E lab repository.
* VPS (4 vCPU / 16 GB / 100 GB, Ubuntu 24.04/26.04, Docker, RUB payment, EU location) when Phase 0 moves to the server.
  Phases 0–3 can run on the local machine.

## 12. Risks

See SPEC §19. The two that gate the order: the Phase 0 OpenCode spike decides V2 vs the
V1 fallback, and Phase 2's token/fork pre-flight decides whether local checks can be the
only authoritative gate for a repository.
