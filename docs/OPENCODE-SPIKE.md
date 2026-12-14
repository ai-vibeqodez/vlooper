# OpenCode V2 contract — Phase 0 spike result

Date: 2026-12-14. Host: Ubuntu 26.04.1 LTS, Docker 29.10.2, x86_64.
Image: `node:lts-slim` + `npm i -g @opencode/cli@2.5.1`.
Script: `scripts/spike-opencode.sh` (branch `spike/opencode-contract`).

Decision: **OpenCode V2 2.5.1 confirmed**; no V1 fallback needed.
The script's first run failed because the shell variable with the key was not exported,
so `docker run -e DEEPSEEK_API_KEY` forwarded nothing (`provider.no-route`); the run below
is with the fix.

## Commands that worked

All commands are `opencode` from the image above, run as root in a container with
`XDG_DATA_HOME=/data` and the system config mounted at `/etc/opencode/opencode.json`.
The DeepSeek key comes from the `DEEPSEEK_API_KEY` environment variable (no `auth login`
step; `opencode auth list` shows `DeepSeek  DEEPSEEK_API_KEY  environment`).

```bash
# a key makes the deepseek provider visible
opencode models
# -> deepseek/deepseek-flash, deepseek/deepseek-v4-pro, opencode/*-free

# one run, machine-readable events; the #high variant is accepted
opencode --standalone run --format json --auto \
  -m deepseek/deepseek-flash#high \
  "Reply with the single word: pong"

# session continuity: the id is chosen by the caller, created if absent
opencode --standalone run --format json \
  -m deepseek/deepseek-flash#high --session ses_spike_codeword \
  "Remember: the codeword is ORANGE. Reply with OK only."
opencode --standalone run --format json \
  -m deepseek/deepseek-flash#high --session ses_spike_codeword \
  "What is the codeword? Answer with one word."
# -> text "ORANGE"

# escalation model
opencode --standalone run --format json \
  -m deepseek/deepseek-v4-pro#high "Reply with the single word: pong"
```

## NDJSON events (observed)

`--format json` writes one JSON object per line to stdout. Event `type` values are
snake_case; top-level fields are `type`, `timestamp` (ms), `sessionID`, `part`.
`part.type` uses hyphens (`step-finish`).

```json
{"type":"step_start","timestamp":1797245945700,"sessionID":"ses_d8bcb3e1affeY0puxyJjOvtj2k","part":{...}}
{"type":"text","timestamp":1797245945729,"sessionID":"ses_d8bcb3e1affeY0puxyJjOvtj2k","part":{"id":"prt_...","messageID":"msg_...","type":"text","text":"pong","time":{"start":...,"end":...}}}
{"type":"tool_use","timestamp":1797245973713,"sessionID":"ses_...","part":{"type":"tool","id":"call_...","tool":"read","state":{"status":"error","input":{"path":"/etc/hostname"},"error":"Permission denied: external_directory"}}}
{"type":"step_finish","timestamp":1797245945732,"sessionID":"ses_d8bcb3e1affeY0puxyJjOvtj2k","part":{"type":"step-finish","reason":"stop","cost":0.00073275,"tokens":{"input":4873,"output":3,"reasoning":0,"cache":{"read":0,"write":0}}}}
```

Observed types: `step_start`, `text`, `tool_use`, `step_finish`, `error`. `retry` is
also part of the CLI event schema but was not triggered. There was no separate
`reasoning` event: reasoning tokens only appear in `tokens.reasoning`.

With a missing or unusable provider the stream ends with
`{"type":"error","error":{"type":"provider.no-route","message":"Model unavailable: deepseek/deepseek-flash"}}`
and the client exits 1. The opencode free-tier models (`opencode/*-free`) hit
`provider.free-limit` 429 quickly; a paid DeepSeek key is required in production.

## Cost samples

| Model | input | output | reasoning | cache read/write | `part.cost` (USD) |
|---|---|---|---|---|---|
| `deepseek-flash#high` | 4873 | 3 | 0 | 0 / 0 | 0.00073275 |
| `deepseek-v4-pro#high` | 4932 | 3 | 0 | 0 / 0 | 0.00326106 |

`cost` is USD and matches the models.dev prices (flash 0.15 in / 0.60 out per M;
v4-pro 0.66 in / 1.98 out per M). Cache read/write were zero in these short runs; the
fields are present and populated by the CLI.

## Abort

`docker kill -s TERM <container>` while a run is in flight: the client exits with 143
(128+SIGTERM) in under a second, the container is gone, no orphan process is left, and
the last events are `text`, `step_finish`, `step_start` — the run was killed mid-step.
SIGTERM to the `docker run` client does not by itself signal the process inside, so the
orchestrator kills the container/process group (Phase 3).

## Configuration

Config source verified: `/etc/opencode/opencode.json` mounted read-only (project-level
`opencode.json` was not picked up in the root container used in Phase 0).

```json
{
  "permissions": [
    { "action": "external_directory", "resource": "*", "effect": "deny" }
  ],
  "agent": {
    "vlooper": {
      "model": "deepseek/deepseek-flash#high",
      "steps": 60,
      "prompt": "You are the implementation agent."
    }
  }
}
```

* `permissions` is an ordered list of `{action, resource, effect: allow|ask|deny}`;
  the last matching entry wins. The built-in default agent starts with an allow-all
  entry, so a deny rule must come after it — verified: the configured
  `external_directory deny` blocks reading `/etc/hostname` at runtime even with `--auto`
  (tool error `Permission denied: external_directory`, the model never saw the file).
* `agent.<name>` accepts `model` (including `provider/model#variant`), `steps` and
  `prompt`; confirmed via `opencode debug agents`. Built-in agents: `build`, `plan`,
  `explore`, `general`, `compaction`, `summary`, `title`.
* `opencode debug config` lists the loaded config sources; `opencode debug agents` shows
  the resolved agent definitions (useful for pinning the JSON spelling in Phase 3).

## Not verified in this spike

* runtime enforcement of the `steps` cap (key accepted; Phase 3 tests the limit);
* the `retry` event shape;
* the built-in `plan` reviewer agent's behaviour on a dirty workspace;
* cache-hit pricing (runs were too short to populate the cache).
