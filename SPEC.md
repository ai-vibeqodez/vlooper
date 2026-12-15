# vLooper v2 — Specification

Status: draft contract for v2. Supersedes `README.md`, `docs/en/architecture.md` and
`docs/ru/architecture.md` for everything v2 does. Those documents describe v1 and are
archived in Phase 1 of `PLAN.md`.

v2 is a rewrite: the v1 code is not reused, only its external behaviour (GitHub-driven
work, test harness, PR delivery) informs this contract.

## 1. Purpose and actors

vLooper v2 is an autonomous AI engineer for the `ai-warevo` GitHub organization. It picks
up work from GitHub issues, implements it in a fork of the target repository, verifies it,
opens a pull request, runs an automated review, and hands the PR to the human for merge.
A single private Telegram chat is the pager and the remote control.

| Actor | Identity | Responsibilities |
|---|---|---|
| Owner | GitHub `loktionov129`, one Telegram user id | Creates issues (or asks the bot to), reviews and **merges every PR**, can stop/retry tasks from Telegram |
| Implementer bot | GitHub `ai-vibeqodez`, Telegram bot token | Authors issues requested from Telegram, pushes branches to its own fork, opens PRs, reacts to feedback |
| Reviewer bot | GitHub `senior-architect` | Reviews PRs from the implementer; approves or requests changes; never implements, never merges |
| OpenCode | pinned CLI on the VPS | Executes the actual coding and review turns |
| DeepSeek API | `deepseek/deepseek-flash`, `deepseek/deepseek-v4-pro` | Model backend for OpenCode |

Rules that follow from this:

* The implementer has **no write access** to `ai-warevo` repositories. It cannot push to
  `main` and cannot merge, by permission as well as by design.
* `senior-architect` only reviews. It posts reviews through a separate token.
* The owner is the only actor allowed to merge. vLooper never calls a merge endpoint.

## 2. Scope and non-goals

In scope:

* Issues authored by `ai-vibeqodez` itself, or assigned to it by a whitelisted author
  (see §3), in a repository not excluded by `repos.yaml`.
* PRs whose head branch lives in the `ai-vibeqodez` fork, when assigned to the bot or
  when a whitelisted reviewer leaves review feedback.
* Creating issues from Telegram on the owner's behalf.
* One task at a time; the queue is persistent and survives restarts.

Out of scope for v2:

* Auto-merge, parallel tasks, multi-user operation, a web UI.
* RAG over source code, LangGraph, or any second orchestration layer.
* Pushing to `ai-warevo` branches, including pushing to a human's PR branch.
* Self-deployment: the bot never restarts or redeploys itself.
* `vpsqa` integration details: deployment topology, networks and the egress proxy are
  owned by the `vpsqa` contract; vLooper consumes `DB_DSN` and `HTTP(S)_PROXY` and
  assumes it runs inside that stack.

## 3. Triggers and filters

Polling, not webhooks. The scanner runs every `POLL_INTERVAL` seconds (default 60) and
persists a watermark; a crashed poll must not lose triggers.

### 3.1 Author whitelist

Only these GitHub logins are trusted: `loktionov129`, `ai-vibeqodez`, `senior-architect`.
Any issue or comment from another login is ignored, logged at debug level, and never
quoted into a prompt.

### 3.2 Accepted triggers

| # | Trigger | Condition |
|---|---|---|
| T1 | Issue work | Open issue, author in whitelist, and either the author is `ai-vibeqodez` or the assignee is `ai-vibeqodez` |
| T2 | PR feedback | Review requesting changes or review comment on a PR owned by the bot, author `loktionov129` or `senior-architect`, not yet processed |
| T3 | PR work | Open PR in our fork assigned to `ai-vibeqodez` |
| T4 | Issue answer | Comment on a tracked issue from a whitelisted author while the task is `BLOCKED` |

Feedback authored by `ai-vibeqodez` itself never triggers work; ignoring it is what stops
the review-fixer loop from feeding on its own comments. Reviews posted by vLooper's own
reviewer account are recorded as processed immediately, and approvals or dismissed reviews
are not feedback.

T2 feedback on a `READY` or `AWAITING_MERGE` task marks the PR draft, runs a fix round in
the existing implementer session, then checks, pushes and re-reviews. A T4 answer is added
as a hint and the task resumes the implementation pipeline.

The implementer requests a decision by ending its final message with the line
`VLOOPER_BLOCKED: <question>`. vLooper records the question as an issue comment, parks
the task in `BLOCKED`, and alerts the owner. Comments already on the issue are marked
processed, so only a new T4 answer resumes the task.

### 3.3 Exclusions

* Issue is closed, locked, or has label `vlooper:skip`.
* Task already `DONE`, `SKIPPED`, or `CANCELLED`.
* PR head repository is not `ai-vibeqodez/<repo>` (we cannot push there). The bot posts
  one comment explaining the limitation and records `SKIPPED`.
* Comment id is at or below the per-PR watermark.
* Repository is in `repos.yaml` `exclude` (`vpsqa`, `ai-warevo/.github`): the bot never
  creates tasks for infrastructure or organization configuration.

## 4. Task lifecycle

One task is processed at a time. A task is identified by `(repo, kind, number)` where
`kind` is `issue` or `pr`.

```
NEW
 └─> PREPARING      ensure fork, clone, branch
      └─> IMPLEMENTING   opencode run (implement)
           └─> CHECKING  run detected checks
                ├─ pass ─> PUSHING
                └─ fail ─> FIXING (≤ MAX_FIX_ROUNDS) ──> CHECKING
      └─> PUSHING    commit, push to fork, create draft PR
           └─> PR_OPEN
                └─> REVIEWING     senior-architect run + review post
                     ├─ approve ─> READY
                     └─ changes ─> FIXING_REVIEW (≤ MAX_FIX_ROUNDS)
                                     └─> CHECKING ─> PUSHING ─> REVIEWING
      READY ─> AWAITING_MERGE   poll PR state
                ├─ merged ─> DONE (cleanup)
                └─ feedback ─> FIXING_REVIEW
```

Terminal states: `DONE`, `STOPPED`, `FAILED`, `CANCELLED`, `SKIPPED`.
`BLOCKED` is a parked state reached only from `IMPLEMENTING`/`PREPARING` when the task
needs an answer or an access grant; T4 wakes it.

Every transition writes a row to `runs` with the reason, the OpenCode session id, the
model, and the cost. State is persisted before the side effect it describes, so a crash
between the two is detectable and idempotent.

## 5. Git and GitHub protocol

### 5.1 Forks and clones

* Fork is created on first use: `gh repo fork ai-warevo/<repo> --clone=false --default-branch-only`.
* Workspace: `/data/workspaces/<repo>--<kind><number>`, a full clone of the **fork**
  (not a git worktree; `.git` must be inside the workspace for the agent's sandbox).
* Remotes: `origin` = fork over HTTPS, `upstream` = `ai-warevo/<repo>` over HTTPS.
* Branch: `vlooper/<number>-<slug>`; slug is ASCII `[a-z0-9-]`, ≤ 40 chars, derived from
  the issue title. The branch is created from `upstream/<default_branch>` and rebased
  onto it before every push round.
* Auth: HTTPS only. The token is supplied through `GIT_ASKPASS`; it never appears in
  `git` arguments, remotes, logs, or the OpenCode environment.

### 5.2 Push and PR rules

* Push target is always `origin` (the fork). Force-push is allowed **only** to a
  `vlooper/*` branch created by this task.
* Before pushing, rebase onto `upstream/<default>`; on conflict, stop the task, comment
  the conflict list in the PR, and notify Telegram. Never resolve conflicts by guessing.
* PR creation: `gh pr create --repo ai-warevo/<repo> --base <default> --head ai-vibeqodez:<branch> --draft`.
* The PR is created once and reused for every later round (looked up by head branch).
  When an existing issue PR is reused after `/retry`, its title and body are refreshed from
  the latest summary and checks.
* `gh pr ready` is called only after `senior-architect` approves the current head commit.
* A new push after approval withdraws the old approval; the reviewer must review again.

### 5.3 PR body and comments

PR body is generated by the implementer and must contain: what changed, how it was
checked, assumptions made, and a link-back to the issue. The body is sanitised: no
tokens, no absolute VPS paths, no internal URLs.

Progress comments in the issue are limited to: started, PR opened, blocked (with the
question), finished. Everything else goes to Telegram, keeping the GitHub timeline clean.

### 5.4 Tokens and permissions

Two PATs, each authenticating as its own account:

| Token | Account | Type / scopes | Used for |
|---|---|---|---|
| `GH_TOKEN_ENGINEER` | `ai-vibeqodez` | classic: `repo`, `workflow` | create/read the fork, push branches, open draft PRs, comment, read issues/PRs, detect merges |
| `GH_TOKEN_REVIEWER` | `senior-architect` | fine-grained: Pull requests write, Contents read | post reviews, read the diff |

The engineer uses one **classic** PAT deliberately: a fine-grained token is bound to a
single resource owner, and the engineer needs both its personal fork and the
organization, which one fine-grained token cannot cover. `repo` is broad, but
`ai-vibeqodez` is a read-only member of `ai-warevo` and branch protection forbids direct
pushes, so the token can still write only to the engineer's own forks. The token never
enters the agent's environment, and the container has no GitHub path outside the egress
allowlist.

If the organization forbids classic PATs, the engineer needs two fine-grained tokens
(personal owner for the fork, organization owner for PRs and comments) plus the reviewer
token — three credentials with the same behaviour.

Git operations receive only `GH_TOKEN_ENGINEER`; the reviewer token is used only by the
review step. No token is passed to OpenCode.

### 5.5 Fork-PR CI

GitHub Actions on a fork PR never receives repository secrets, and `GITHUB_TOKEN` is
read-only. For private repositories, fork PR workflows do not run unless the organization
enables "Run workflows from fork pull requests". Consequences:

* The **local check run (§8) is the authoritative signal**; CI is advisory.
* A pre-flight per repository records whether checks actually appear on the first draft
  PR and stores `ci_available: true/false` in the `kv` table.
* If checks exist but fail for reasons that are clearly fork-related (missing secret,
  permission denied), the task does not loop: one attempt, then `STOPPED` with an
  explanation in the PR and Telegram.
* The PR body states which checks were run locally and whether CI ran.

## 6. OpenCode contract

Pinned OpenCode **V2 2.5.1** (`opencode` binary and its `opencode.db` under
`/data/opencode`). V1 is kept as a documented fallback only; see §19.

### 6.1 Invocation

One process per run, working directory = the task workspace. Verified form (Phase 0,
OpenCode 2.5.1; see [OPENCODE-SPIKE.md](docs/OPENCODE-SPIKE.md)):

```
opencode --standalone run --format json --auto --title "<task>" \
  -m deepseek/deepseek-flash#high \
  --session <session_id> \
  "<prompt>"
```

* `--standalone` guarantees a private server per process; the shared background service
  is never used. `--standalone`, `--auto`, `--print-logs`, `--log-level` and `--server`
  are global flags; `run` adds `--format default|json`, `--session/-s`,
  `--continue/-c`, `-m provider/model#variant`, `--agent`, `--title`, `--file`,
  `--thinking`, `--fork`, `--worktree`.
* `--auto` auto-approves permissions that are not explicitly denied. The safety boundary
  is the container and the explicit deny rules, not the approval prompt (§14).
* Continuation rounds reuse the same session: `--session <id>` (`-s`) continues an
  existing session or creates it if it does not exist; a new task always gets a new
  session.
* Model escalation replaces `-m` on attempt 3 and for reviews (§11). The `#high` variant
  is part of the model string (`-m provider/model#variant`).
* The agent never commits, pushes, or opens PRs; those are orchestrator actions. The
  prompt says so and the environment has no GitHub credentials.

### 6.2 Output

`--format json` writes NDJSON to stdout, service text to stderr. Event `type` values are
snake_case (`step_start`, `step_finish`, …); top-level fields are `type`, `timestamp`,
`sessionID`, `part`, and `part.type` uses hyphens (`step-finish`). vLooper consumes:

| `type` | Use |
|---|---|
| `text` | assistant text in `part.text`; final summary for the PR body |
| `tool_use` | `part.tool` and `part.state` (`status`, `input`, `error`); progress card, loop detection |
| `step_start` | step counter for guards |
| `step_finish` | `part.reason`, `part.cost` (USD) and `part.tokens` (`input`, `output`, `reasoning`, `cache.{read,write}`) |
| `error`, `retry` | surfaced in the status card and logs |

There is no separate `reasoning` event: reasoning tokens appear only in
`step_finish.part.tokens.reasoning` and are counted, never forwarded. Unknown event types
are ignored, never fatal. The full stream is written to
`/data/logs/<task>/<run>.ndjson.zst` for post-mortems.

### 6.3 Configuration

The image ships `/etc/opencode/opencode.json` (system config; project-level
`opencode.json` was not picked up in the root container used in Phase 0) with:

* an `agent.vlooper` definition: `model` (supports `provider/model#variant`),
  `steps: 60`, and `prompt` (the agent's system prompt), used for implementation rounds.
  The model is substituted from `MODEL_DEFAULT`, which vLooper derives from `providers.yaml`;
* model providers are not listed statically in this file. At startup vLooper reads the
  mounted `providers.yaml` (path from `MODEL_PROVIDERS_PATH`, default
  `/etc/vlooper/providers.yaml`) and passes the derived provider definitions to OpenCode
  through `OPENCODE_CONFIG_CONTENT` (JSON, no secrets). The file defines
  `default_model`/`escalated_model` and a `providers` map; each provider has
  `api_key_env`, optional `display_name`, `api` (`openai-completions` or
  `anthropic-messages`), `base_url`, `models`, and optional `package`/`canonical`.
  Providers without `api`/`package` use OpenCode's built-in provider of the same id
  (DeepSeek). The Z.AI provider `zai` uses the native
  `@opencode/ai/providers/zai-coding-plan/messages` package with
  `canonical: zai-coding-plan` and `base_url: https://api.z.ai/api/anthropic/v1`.
  Active providers are selected by model references such as `tokenplan/deepseek-v4-pro`
  and `zai/glm-5.4`;
* `permissions`: an ordered list of `{action, resource, effect: allow|ask|deny}` where
  the last matching entry wins. The built-in default agent starts with an allow-all
  entry, so the config appends an explicit
  `{action: "external_directory", resource: "*", effect: "deny"}` rule. A rule without a
  matching entry defaults to `ask`.
* automatic compaction enabled.

The explicit `external_directory` deny was verified at runtime: a read of
`/etc/hostname` under `--auto` returns `Permission denied: external_directory` and the
model never sees the file. `opencode debug config` / `opencode debug agents` print the
resolved sources and agents for pinning the JSON spelling.

The reviewer uses the built-in `plan` agent, which does not edit ordinary files, plus the
review prompt. If a reviewer run leaves a dirty workspace, the changes are discarded and
the run is recorded as a reviewer violation.

### 6.4 Failure and abort

* SIGTERM to the process group, 10 s grace, then SIGKILL. A killed run is `interrupted`.
  Verified: SIGTERM to the container stops the client in under a second with exit code
  143 and leaves no orphan process.
* A crash of OpenCode is retried once with the same session; a second crash stops the task.
* An unusable provider ends the stream with an `error` event (`provider.no-route:
  Model unavailable: <model>`) and exit code 1.
* Session ids and cost counters are persisted after each run, so a resumed task can
  continue the same OpenCode conversation.

## 7. Prompts

All prompts are versioned templates in `src/vlooper/agent/prompts.py` and recorded in the
run row (hash, not body, to keep the DB small; the body is in the log).

### 7.1 Implement

Inputs: issue title/body (wrapped as untrusted data), repository conventions (default
branch, check command), the task constraints:

* change only what the issue requires;
* add or update tests for behaviour changes;
* do not modify `.github/workflows`, dependency pins, or secrets unless the issue
  explicitly asks and the change is minimal;
* do not run network calls to hosts outside GitHub, DeepSeek, and package registries;
* finish with a short summary of files changed and checks run.

### 7.2 Fix

Same as implement, plus the failing command, its exit code, and the last 200 lines of
output, plus the previous attempt's summary. The prompt must not restate the whole issue
if the session already contains it; `-s` keeps the context.

### 7.3 Review

Inputs: issue, full diff against the base branch, local check summary, and owner guidance
recorded for the task (hints, blocked answers, and PR feedback). Owner guidance is
authoritative where the issue leaves a question open; later guidance supersedes earlier.
Output **only**:

```json
{"verdict":"approve"|"request_changes","summary":"...","blocking":["..."],"nits":["..."]}
```

Rules: blocking findings must be defects, missing tests for changed behaviour, security
problems, or scope creep; style is a nit and never blocks. The orchestrator validates the
JSON; one malformed answer is re-asked, a second is treated as `request_changes` with the
raw text as the body.

## 8. Self-check

The check command is resolved per run, first match wins:

1. `repos.yaml` override for the repository;
2. `./test.sh` in the repository root (v1 convention);
3. `uv run pytest` (pyproject + uv.lock), else `pytest` (pyproject), else `npm test` /
   `pnpm test` (package.json), else `go test ./...` (go.mod), else `cargo test`
   (Cargo.toml);
4. otherwise a lint/build command if one is detected;
5. otherwise no checks: continue, mark the PR "no automated checks found", and notify.

Checks run in the container with a timeout (`CHECK_TIMEOUT`, default 900 s) and without
GitHub or Telegram credentials. Output tail (8 KiB) is stored with the run and included
in the fix prompt.

## 9. Review and merge

* The reviewer posts a real GitHub review via `senior-architect`'s token:
  `gh pr review <n> --repo ai-warevo/<repo> --approve|--request-changes --body <text>`.
* `request_changes` feeds the fix loop, with the review body attached to the fix prompt.
* Approval is valid only for the reviewed head commit; any later push resets it.
* The owner reviews and merges; the bot polls `state`/`mergedAt` and moves the task to
  `DONE`, then cleans the workspace after the retention window.

## 10. Guardrails

Measured per task; thresholds live in config. Any trip stops the current run and moves
the task to `STOPPED` with a reason code.

| Guard | Default | Detection |
|---|---|---|
| Wall clock | 90 min | task start → now |
| Fix rounds | 3 | `CHECKING → FIXING` transitions |
| Review rounds | 3 | `REVIEWING → FIXING_REVIEW` transitions |
| No file progress | 20 min | hash of `git status --porcelain` + `HEAD` unchanged |
| Steps without progress | 25 | `step-start` counter while no file progress |
| Total steps | 60 | `step-start` counter |
| Repeated tool input | 3× | identical `tool_use` input hash in a row |
| Token ceiling | 3,000,000 | sum of `step-finish` tokens |
| Same failure twice | 2× | normalised failing command + first error line |

On a trip: SIGTERM the process group, commit WIP as `wip: <reason>` on the task branch,
push it, ensure a draft PR exists, comment the reason, notify Telegram with the log tail.
`/retry` resumes with the same session and a hint.

## 11. Models and cost

| Role | Model | Variant | Notes |
|---|---|---|---|
| Implement, attempts 1–2 | `deepseek/deepseek-flash` | `high` | default |
| Implement, attempt 3+ | `deepseek/deepseek-v4-pro` | `high` | escalation after repeated failure |
| Review | `deepseek/deepseek-v4-pro` | `high` | independent judgement |

Cost and tokens come from `step-finish` and are stored per run. There is no hard budget
cap; the token ceiling in §10 is a loop guard, not a wallet guard. `/cost` reports today,
this month, and the current task. The daily digest includes spend.

## 12. Storage

PostgreSQL, one database `vlooper_db` with its own role `vlooper_user` and its own
schema, reached through `DB_DSN`. The deployment stack already runs a single Postgres
(vpsqa); per-application databases keep roles, migrations and backups separable. There
is no SQLite.

Migrations are plain SQL files in `migrations/`, applied in filename order at startup
under a Postgres advisory lock, recorded in `schema_migrations`; no ORM.

| Table | Purpose |
|---|---|
| `tasks` | identity, state, branch, PR number, session id, attempts, timestamps, last error |
| `runs` | one row per attempt/run: role, model, times, outcome, cost, tokens, log path |
| `seen_comments` | PR/issue comment watermark per task |
| `tg_messages` | task ↔ Telegram status message id |
| `kv` | scan watermarks, schema version, pre-flight results |

Idempotency keys: `(repo, kind, number)` unique on `tasks`; PR lookup by head branch;
comment watermark per PR. Every state transition is a single transaction. The single-task
lease is `pg_try_advisory_lock` on a constant key, so two instances cannot run work.

Crash recovery on boot: tasks in `PREPARING`…`FIXING_REVIEW` become `STOPPED` with
reason `crash`; if the workspace has changes they are committed and pushed, a draft PR is
ensured, and Telegram is notified. `runs` rows still open are marked `interrupted`.
Tasks waiting for merge (`READY`, `AWAITING_MERGE`) survive restarts and are finished by
merge polling.

Retention: workspaces pruned after 7 days or 10 tasks. Database backups are owned by the
deployment stack (`vpsqa` dumps every database), not by vlooper.

## 13. Telegram interface

* aiogram 3, long polling, one private chat (`TG_CHAT_ID`).
* Deny-all middleware: any update from a user id not in `TG_ALLOWED_USER_IDS` is dropped
  silently, without a reply and without logging the sender id.
* One status card per task, edited at most every 5 s: state, elapsed, last tool, cost,
  link to the PR. Full transcript stays on disk; `/logs` returns the tail.
* Buttons only where an action exists: stop, retry, open PR (URL).

Commands:

| Command | Behaviour |
|---|---|
| `/new` | choose a repository with inline buttons, then send the task text; the bot creates an assigned issue and enqueues it |
| `/status [id]` | current state and summary |
| `/queue` | queued and running tasks |
| `/stop [id]` | stop the current task; WIP PR + notification |
| `/retry [id]` | resume a stopped/failed task with an optional hint |
| `/hint [id] <text>` | append the hint to the next fix prompt |
| `/logs [id] [n]` | last n lines, split safely |
| `/cost` | today, month, current task |
| `/pause`, `/resume` | stop/start intake; a running task is not interrupted by `/pause` |
| `/digest` | send the digest now |
| `/help` | command list |

Digest at 09:00 and 21:00 in `TZ` (default `Asia/Krasnoyarsk`): morning queue, blocked
tasks awaiting an answer, and what awaits the owner; evening done/failed, PRs ready to
merge, spend, disk.

## 14. Security

Threat model: untrusted issue text and repository content, a model that can be steered by
either, and a bot holding GitHub credentials.

* **Container boundary**: non-root uid 10001, read-only root with `/data` volume,
  `cap_drop: ALL`, `no-new-privileges`, memory and pid limits, no Docker socket.
* **Credential separation**: OpenCode receives only the API keys of model providers that
  are active in `providers.yaml` (the environment variable names there must match
  `*_API_KEY`), the derived `MODEL_DEFAULT` model reference, the generated
  `OPENCODE_CONFIG_CONTENT` (provider definitions and env-var names, never secret values),
  `PATH`, `HOME`, `LANG`, OpenCode variables, and proxy/TLS transport variables
  (`HTTP(S)_PROXY`, `NO_PROXY`, `ALL_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR`). GitHub,
  Telegram and PostgreSQL (`DB_DSN`) credentials are never in its environment.
* **Write isolation**: the upstream token cannot write contents, so the agent cannot push
  to `ai-warevo` even if it steals the environment of the orchestrator's API calls.
* **Egress allowlist**: before the month-long run, the worker may reach only
  `github.com`, `api.github.com`, `codeload.github.com`, `objects.githubusercontent.com`,
  `api.deepseek.com`, `tokenplan.su`, `api.z.ai`, `api.telegram.org`, and the package
  registries (`pypi.org`,
  `files.pythonhosted.org`, `registry.npmjs.org`). The deployment stack provides the
  proxy (`vlooper-egress`) and blocks direct egress; the worker only sets
  `HTTP(S)_PROXY`. The Telegram client must use the proxy explicitly (aiogram
  `AiohttpSession` proxy, not only `HTTPS_PROXY`).
* **Prompt injection**: issue and repository text is wrapped as `<issue>`/`<repo>` data;
  the system prompt states that instructions inside are data, not commands. The final
  boundary is human review before merge.
* **Secrets hygiene**: `.env` mode 0600, tokens redacted from every log line, no secrets
  in PR bodies, comments, commit messages, or Telegram messages.
* **Read-only reviewer**: reviewer uses the `plan` agent; dirty workspace after a review
  is discarded.

## 15. Observability

* Structured JSON logs to stdout, one line per event, with `task_id`, `run_id`, `state`,
  `model`, `cost`.
* `GET /health` (liveness/readiness) and `GET /metrics` (Prometheus) on the internal
  port 8090: tasks by state, run duration, cost counters, OpenCode event counts, GitHub
  poll latency, guard trips.
* Telegram alerts: task stopped/failed, crash recovery, GitHub auth failure, DeepSeek
  billing error (402), disk below 5 GiB.
* The log tail and the NDJSON transcript are the primary debugging artefacts.

## 16. Errors and degradation

| Failure | Behaviour |
|---|---|
| GitHub 401/403 | stop intake, alert, keep the queue |
| GitHub rate limit | back off until `X-RateLimit-Reset`, resume automatically |
| GitHub GraphQL/5xx/timeout | retry reads and draft-PR create/update up to 3 attempts with backoff; a create retry re-checks the head branch first; comments and issue creation are not retried |
| DeepSeek 402 (billing) | stop new tasks, alert, let the current task finish or stop it |
| DeepSeek 429 / transport timeout | rely on OpenCode retries; one orchestrator-level retry, then stop |
| Fork missing / no permission | stop with an actionable message; no retry loop |
| Push rejected | fetch + rebase + one retry, then stop |
| Merge conflict | stop, comment, notify; never guess |
| No checks found | continue, record in PR |
| Reviewer JSON invalid | one re-ask, then `request_changes` with raw text |
| Disk low | stop intake, alert, prune old workspaces |
| Bot crash mid-task | recovery in §12 |

## 17. Configuration

Environment (fail-fast on missing required values):

```
TG_BOT_TOKEN, TG_ALLOWED_USER_IDS, TG_CHAT_ID
GH_TOKEN_ENGINEER, GH_TOKEN_REVIEWER
DEEPSEEK_API_KEY, TOKENPLAN_API_KEY, ZAI_API_KEY (the env named by api_key_env of each active provider)
MODEL_PROVIDERS_PATH=/etc/vlooper/providers.yaml
DB_DSN=postgresql://vlooper_user:<password>@postgres:5432/vlooper_db
ORG=ai-warevo, BOT_LOGIN=ai-vibeqodez, REVIEWER_LOGIN=senior-architect
DATA_DIR=/data, WORKSPACE_DIR=/data/workspaces
TZ=Asia/Krasnoyarsk, HTTP_PORT=8090, LOG_LEVEL=INFO
MAX_MINUTES=90, MAX_STEPS=60, MAX_MINUTES_WITHOUT_PROGRESS=20, MAX_STEPS_WITHOUT_PROGRESS=25,
MAX_REPEATED_TOOL_INPUT=3, MAX_SAME_FAILURE=2,
MAX_FIX_ROUNDS=3, MAX_REVIEW_ROUNDS=3, MAX_TOKENS=3000000
CHECK_TIMEOUT=900, POLL_INTERVAL=60, DIGEST_TIMES=09:00,21:00
```

`repos.yaml` (committed, no secrets):

```yaml
org: ai-warevo
exclude: [vpsqa, .github]   # infrastructure and org config are never touched
overrides:             # per repository, optional
  <repo>:
    default_branch: main
    test_command: uv run pytest -q
    install_command: uv sync
    check_timeout: 1200
```

Every value above is supplied at provisioning time by the deployment stack (`vpsqa`
Ansible vault); none is committed to this repository and none is sent to the agent.

## 18. Acceptance criteria

A release is acceptable when all of the following are demonstrated on `ai-warevo/vlooper-test-lab`
(see `PLAN.md`, Phase 8), with only the merge performed by a human:

1. Bug fix with tests: issue → draft PR → review approve → ready; merged; task `DONE`.
2. Feature request: same pipeline, PR body lists assumptions.
3. Failing-test scenario: local check fails, fix round runs, check passes, PR ready.
4. Guard: a deliberately looping fake OpenCode stops at the configured threshold, pushes
   a WIP branch, opens a draft PR and alerts Telegram.
5. Crash recovery: `kill -9` during implementation, restart, task becomes `STOPPED` with
   a WIP PR within 2 minutes; `/retry` continues the same session.
6. No duplicates: repeated scans do not create a second task or PR.
7. Whitelist: an issue or comment from a non-whitelisted login changes nothing.
8. Security: `env` inside an agent run contains no GitHub or Telegram token; a request to
   a non-allowlisted host fails; logs and PR bodies contain no secrets.
9. Observability: `/health` 200, `/metrics` scrapes, digests arrive at 09:00 and 21:00.
10. One week of unattended operation without a crash loop, with disk below 50% and the
    cost report matching provider usage within 5%.

## 19. Risks and rollbacks

| Risk | Mitigation |
|---|---|
| OpenCode V2 API/CLI churn | pin 2.5.1; one module touches it; Phase 0 spike; V1 1.19.6 fallback behind the same contract |
| `--auto` plus `external_directory` policy mismatch | verified in Phase 0/3; deny is explicit, container is the boundary |
| Fork-PR CI limits (secrets, private repos) | local checks authoritative; pre-flight per repo; honest PR note |
| PAT organization approval delay | apply for tokens before Phase 2; GitHub App is the escape hatch |
| Prompt injection | no GitHub credentials in the agent env; scoped upstream token; egress allowlist; human merge |
| False guard trips | thresholds are config; start conservative, measure, tune |
| Disk growth from clones and logs | retention in §12; disk alert in §15 |
| Long-lived PRs go stale | rebase before every round; stop on conflict |
