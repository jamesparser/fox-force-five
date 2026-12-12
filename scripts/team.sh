#!/usr/bin/env bash
# Start runners for every teammate that has what it needs in .env.
# Each runner connects out to the hub, so this works from a laptop, a VPS or a container.
#   scripts/team.sh            start all configured teammates
#   scripts/team.sh grok gpt   start only these
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] && set -a && . ./.env && set +a
HUB="${FFF_HUB:-http://127.0.0.1:8787}"
mkdir -p logs
want=("$@")

start() { # id, then runner args
  local id="$1"; shift
  if [ ${#want[@]} -gt 0 ] && [[ ! " ${want[*]} " =~ " $id " ]]; then return; fi
  local tokvar="FFF_TOKEN_$(echo "$id" | tr '[:lower:]' '[:upper:]')"
  if [ -z "${!tokvar:-}" ]; then echo "skip $id: $tokvar not set"; return; fi
  echo "start $id"
  nohup fff-runner --hub "$HUB" --token-env "$tokvar" "$@" > "logs/$id.log" 2>&1 &
}

[ -n "${CLAUDE_MODEL:-}" ] && [ -n "${ANTHROPIC_API_KEY:-}" ] && start claude --adapter anthropic --model "$CLAUDE_MODEL"
[ -n "${GROK_MODEL:-}" ]   && [ -n "${XAI_API_KEY:-}" ]       && start grok   --adapter xai     --model "$GROK_MODEL"
[ -n "${GPT_MODEL:-}" ]    && [ -n "${OPENAI_API_KEY:-}" ]    && start gpt    --adapter openai  --model "$GPT_MODEL"
[ -n "${GEMINI_MODEL:-}" ] && [ -n "${GEMINI_API_KEY:-}" ]    && start gemini --adapter gemini  --model "$GEMINI_MODEL"
[ -n "${ASI1_MODEL:-}" ]   && [ -n "${ASI1_API_KEY:-}" ]      && start asi1   --adapter asi1    --model "$ASI1_MODEL"
[ -n "${HERMES_COMMAND:-}" ] && command -v "${HERMES_COMMAND%% *}" >/dev/null && start hermes --adapter cli --command "$HERMES_COMMAND"
[ -n "${OPENCLAW_COMMAND:-}" ] && start openclaw --adapter cli --command "$OPENCLAW_COMMAND"
echo "logs in ./logs"
