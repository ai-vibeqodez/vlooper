# vLooper v2

Autonomous AI engineer for the `ai-warevo` GitHub organization. It watches issues and pull
requests, implements the work with OpenCode in a fork, runs local checks, opens a draft pull
request, gets an automated review, and hands the PR to the owner for merge. Telegram is the
pager and the remote control.

v2 is a rewrite. The v1 tree is preserved in history under the `v1-final` tag.

## Contract and plan

* [SPEC.md](SPEC.md) — the contract: actors, triggers, task lifecycle, GitHub protocol,
  OpenCode invocation, checks, guards, storage, Telegram, security.
* [PLAN.md](PLAN.md) — phase order, definition of done and verification for each phase.
* [docs/OPENCODE-SPIKE.md](docs/OPENCODE-SPIKE.md) — Phase 0 spike: verified OpenCode V2
  2.5.1 CLI, event stream, cost and config behaviour.
* [AGENTS.md](AGENTS.md) — engineering rules for this repository.

## Status

Phase 0 (OpenCode spike) is done. Phase 1 adds the skeleton: quality gate, configuration,
JSON logging with redaction, PostgreSQL migrations, `/health` and `/metrics`, a Docker image
and a local Compose stack. The GitHub layer, OpenCode runner, pipeline, review loop and
Telegram interface are later phases.

## Development

Requirements: `uv` and Docker with Compose, Python 3.12 (`.python-version`).

```bash
make db-up    # local Postgres on 127.0.0.1:5433: vlooper_db + vlooper_test
make ci       # ruff, mypy, pytest (migration test uses VLOOPER_TEST_DB_DSN)
make up       # build and start Postgres + vlooper on 127.0.0.1:8090
curl http://127.0.0.1:8090/health
curl http://127.0.0.1:8090/metrics
make down
```

`make ci` defaults to the local test database
`postgresql://vlooper:vlooper@127.0.0.1:5433/vlooper_test`; set `VLOOPER_TEST_DB_DSN` to
override it. The test refuses to run against a database whose name does not end in `_test`.

Configuration comes from the environment; missing required values fail at startup. Phase 1
only consumes `DB_DSN` (required), `HTTP_PORT` and `LOG_LEVEL`. The complete
environment of the final release is listed in [.env.example](.env.example); each phase adds
the fields it needs.

## Deployment

Production runs inside the `vpsqa` stack: it receives `DB_DSN`, `HTTP(S)_PROXY` and all
secrets from the vpsqa Ansible vault. Those values are never committed here and never
sent to the agent. See [SPEC.md](SPEC.md) §12, §14 and §17.
