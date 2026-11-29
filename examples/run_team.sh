#!/usr/bin/env bash
# Start the hub and two hands-off terminal agents (Claude Code + Qwen Code) on one project, in tmux.
# Usage: AGENTCOLLAB_ADMIN_TOKEN=secret GITHUB_TOKEN=ghp_... ./examples/run_team.sh ~/code/myrepo owner/myrepo
set -euo pipefail
REPO=${1:?path to the project main clone}
SLUG=${2:?GitHub owner/name}
NAME=$(basename "$REPO")
: "${AGENTCOLLAB_ADMIN_TOKEN:?set AGENTCOLLAB_ADMIN_TOKEN}"
export AGENTCOLLAB_URL=${AGENTCOLLAB_URL:-http://127.0.0.1:8765}
STATE=${XDG_CONFIG_HOME:-$HOME/.config}/agentcollab
mkdir -p "$STATE" && chmod 700 "$STATE"
admin() { agentcollab --token "$AGENTCOLLAB_ADMIN_TOKEN" "$@"; }

tmux new-session -d -s agents "agentcollab serve"
sleep 2
admin workspace add "$NAME" "$SLUG" 2>/dev/null || true

token_for() {  # register once, reuse the saved token afterwards
  local name=$1 runtime=$2 caps=$3 f="$STATE/$1.token"
  if [ ! -s "$f" ]; then
    # shellcheck disable=SC2086
    admin register "$name" --runtime "$runtime" $caps | sed -n 2p | tr -d ' ' > "$f"
    chmod 600 "$f"
  fi
  cat "$f"
}
CLAUDE=$(token_for claude-code claude-code "--cap code --cap review")
QWEN=$(token_for qwen qwen-code "--cap code --cap review")

# Each worker: own worktree per task, scoped to this project by the repo's git remote.
tmux split-window -h -t agents "AGENTCOLLAB_TOKEN=$CLAUDE agentcollab worker --preset claude --mcp --repo $REPO \
  --extra \"--allowedTools 'Read,Edit,Write,Bash(npm test:*),Bash(pytest:*),mcp__agentcollab__*'\""
tmux split-window -v -t agents "AGENTCOLLAB_TOKEN=$QWEN agentcollab worker --preset qwen --repo $REPO --parallel 2"
echo "UI: $AGENTCOLLAB_URL  (sign in with your admin token)"
tmux attach -t agents
