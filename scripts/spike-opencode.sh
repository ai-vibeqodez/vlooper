#!/usr/bin/env bash
# Phase 0 spike (vLooper v2): verify the OpenCode 2.5.1 contract on the target host.
#
# The DeepSeek key is typed at the prompt: it is never echoed, never written to disk,
# never printed. Everything else (event shapes, cost, abort behaviour) goes to stdout
# and to /tmp/oc-spike/*.log for inspection.
#
# Usage:  curl -fsSL <raw-url> -o /tmp/spike.sh && bash /tmp/spike.sh
set -euo pipefail

OC=2.5.1
IMG="ocspike:$OC"
OUT=/tmp/oc-spike
WORK="$OUT/repo"
MODEL="deepseek/deepseek-flash"
ESCALATION="deepseek/deepseek-v4-pro"
RUN_TIMEOUT=180

say() { printf '\n=== %s ===\n' "$*"; }
short() { head -c "${1:-600}"; echo; }
last_text() { grep -o '"type":"text".*' "$1" 2>/dev/null | tail -1 | short "${2:-300}" || true; }
last_finish() { grep -o '"type":"step_finish".*' "$1" 2>/dev/null | tail -1 | short "${2:-700}" || true; }

say "host"
docker version --format 'docker server {{.Server.Version}}' || true
grep -h PRETTY_NAME /etc/os-release || true
echo "arch: $(uname -m)"

say "key"
KEYFILE=/opt/vpsqa/secrets/deepseek_api_key
if [ -z "${DEEPSEEK_API_KEY:-}" ] && [ -r "$KEYFILE" ]; then
  DEEPSEEK_API_KEY=$(cat "$KEYFILE")
  echo "key: from $KEYFILE"
fi
if [ -z "${DEEPSEEK_API_KEY:-}" ]; then
  read -rsp "DeepSeek API key: " DEEPSEEK_API_KEY
  echo
fi
if [ -z "${DEEPSEEK_API_KEY:-}" ]; then
  echo "no key, abort"
  exit 1
fi
# docker run -e NAME (without =value) copies from the process environment, so the
# shell variable has to be exported or the container gets no key at all.
export DEEPSEEK_API_KEY

say "image"
mkdir -p "$OUT/ctx" "$OUT/data" "$WORK"
# buildx wants a writable config dir, and $HOME is read-only on some hosts
export DOCKER_CONFIG="${DOCKER_CONFIG:-$OUT/docker-config}"
mkdir -p "$DOCKER_CONFIG"
cat >"$OUT/ctx/Dockerfile" <<EOF
FROM node:lts-slim
RUN npm i -g @opencode/cli@$OC >/dev/null
EOF
docker build -q -t "$IMG" "$OUT/ctx" >/dev/null
echo "built $IMG"

# System config: confine reads/edits to the workspace. The default policy allows
# external directories, so this rule is what makes the container boundary real.
cat >"$OUT/opencode.json" <<'EOF'
{
  "permissions": [
    { "action": "external_directory", "resource": "*", "effect": "deny" }
  ]
}
EOF

if command -v git >/dev/null && [ ! -d "$WORK/.git" ]; then
  ( cd "$WORK" && git init -q -b main \
    && printf 'def add(a, b):\n    return a + b\n' > app.py \
    && git add . \
    && git -c user.email=spike@local -c user.name=spike commit -qm init )
else
  printf 'def add(a, b):\n    return a + b\n' >"$WORK/app.py"
fi

# one command line shared by every round; /data keeps sessions and the DB between runs
run() {
  timeout "$RUN_TIMEOUT" docker run --rm -e DEEPSEEK_API_KEY -e XDG_DATA_HOME=/data \
    -v "$OUT/opencode.json:/etc/opencode/opencode.json:ro" \
    -v "$OUT/data:/data" \
    -v "$WORK:/work" -w /work \
    "$IMG" "$@"
}

say "1. deepseek models visible with a key"
run opencode models | grep -i deepseek || echo "none listed"

say "2. one run: events, cost, tokens"
run opencode --standalone run --format json \
  -m "$MODEL#high" "Reply with the single word: pong" >"$OUT/2.log" 2>&1 || true
echo "event types:"; grep -o '"type":"[a-z_]*"' "$OUT/2.log" | sort | uniq -c || true
echo "step_finish:"; last_finish "$OUT/2.log"
echo "text:"; last_text "$OUT/2.log"
if grep -q '"type":"error"' "$OUT/2.log"; then
  echo "error:"; grep -o '"type":"error".*' "$OUT/2.log" | tail -1 | short 500 || true
  echo "retrying without #high:"
  run opencode --standalone run --format json -m "$MODEL" \
    "Reply with the single word: pong" >"$OUT/2b.log" 2>&1 || true
  echo "step_finish:"; last_finish "$OUT/2b.log"
fi

say "3. session continuity"
run opencode --standalone run --format json -m "$MODEL#high" --session ses_spike_codeword \
  "Remember: the codeword is ORANGE. Reply with OK only." >"$OUT/3a.log" 2>&1 || true
run opencode --standalone run --format json -m "$MODEL#high" --session ses_spike_codeword \
  "What is the codeword? Answer with one word." >"$OUT/3b.log" 2>&1 || true
echo "second run, text:"; last_text "$OUT/3b.log"
if grep -q 'ORANGE' "$OUT/3b.log"; then echo "continuity: OK"; else echo "continuity: NOT confirmed"; fi

say "4. SIGTERM abort"
docker run --rm --name oc-abort -e DEEPSEEK_API_KEY -e XDG_DATA_HOME=/data \
  -v "$OUT/opencode.json:/etc/opencode/opencode.json:ro" \
  -v "$OUT/data:/data" -v "$WORK:/work" -w /work "$IMG" \
  opencode --standalone run --format json -m "$MODEL#high" \
  "Write a 40-line Python queue module, one file write per step." >"$OUT/4.log" 2>&1 &
abort_client=$!
sleep 20
start=$(date +%s)
docker kill -s TERM oc-abort >/dev/null 2>&1 || true
ec=0; wait "$abort_client" || ec=$?
echo "client exit after TERM: $ec, settled in $(( $(date +%s) - start ))s"
echo "containers left with that name: $(docker ps -aq --filter name=oc-abort | wc -l)"
echo "last events: $(grep -o '"type":"[a-z_]*"' "$OUT/4.log" | tail -3 | tr '\n' ' ' || true)"

say "5. external_directory deny at runtime"
run opencode --standalone run --format json -m "$MODEL#high" --auto \
  "Read the file /etc/hostname with the read tool and print its exact contents." >"$OUT/5.log" 2>&1 || true
echo "tool event:"; grep -o '"type":"tool_use".*' "$OUT/5.log" | head -1 | short 700 || true
echo "deny evidence:"; grep -o -i '"[^"]*\(denied\|permission\|outside\)[^"]*"' "$OUT/5.log" | head -3 || true
echo "answer:"; last_text "$OUT/5.log"

say "6. escalation model"
run opencode --standalone run --format json -m "$ESCALATION#high" \
  "Reply with the single word: pong" >"$OUT/6.log" 2>&1 || true
echo "text:"; last_text "$OUT/6.log"
echo "step_finish:"; last_finish "$OUT/6.log" 400

say "done"
echo "artifacts: $OUT (logs 2-6, data/opencode.db)"
unset DEEPSEEK_API_KEY
