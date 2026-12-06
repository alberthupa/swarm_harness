#!/usr/bin/env bash
# Peer review of the Swarm Harness project notes using hc and a shared blackboard.
#
# Usage: ./swarm-debate.sh
#   env:  NUDGE_MIN=2       minutes between reminders while review is pending
#         POLL_SEC=10       supervisor poll interval (seconds)
#         CLAUDE_MODEL     override Claude model (default: claude-opus-5-5)
#         CLAUDE_EFFORT    override Claude effort (default: max)
#         CODEX_MODEL      override Codex model (default: gpt-6.2-sol)
#         CODEX_EFFORT     override Codex effort (default: xhigh)
#         AGY_MODEL       override AGY model (default: gemini-4-neon-high)
#         OPENCODE_MODEL  override OpenCode model (default: openrouter/~deepseek/deepseek-flash-latest)
#
# Input:  init_description.md and notes_on_implementation.md next to this script
# Output: swarm-harness-project.md, published only after unanimous review
# Review history and unpublished drafts: runs/<id>/
# Watch: hc attach <agent>-<id> (agents: ada bo di ev)
# Claude can require one-time workspace trust before it processes the initial prompt.
set -euo pipefail

NUDGE_MIN=${NUDGE_MIN:-2}
POLL_SEC=${POLL_SEC:-10}
HERE=$(cd "$(dirname "$0")" && pwd)
OUTPUT="$HERE/swarm-harness-project.md"
SOURCES=(init_description.md notes_on_implementation.md)
AGENTS=(ada bo di ev)

if (( $# > 0 )); then
  echo "Usage: $0 (runs until all agents approve the same project document)" >&2
  exit 2
fi
for source in "${SOURCES[@]}"; do
  if [ ! -f "$HERE/$source" ]; then
    echo "Missing project note: $HERE/$source" >&2
    exit 1
  fi
done
if [ -e "$OUTPUT" ] || [ -L "$OUTPUT" ]; then
  echo "Project document already exists: $OUTPUT" >&2
  exit 1
fi

mkdir -p "$HERE/runs"
ID=$(date +%Y%m%d-%H%M%S)-$BASHPID
R="$HERE/runs/$ID"
mkdir -m 700 "$R"
mkdir "$R/sources" "$R/drafts" "$R/signoffs"
for source in "${SOURCES[@]}"; do cp "$HERE/$source" "$R/sources/"; done
printf '%s\n' "${AGENTS[@]}" > "$R/agents"
printf '0\n' > "$R/latest"
printf '# Project document review\n' > "$R/board.md"
printf 'Review workspace: %s\n' "$R"

cat > "$R/bb" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
D=$(dirname "$0")
B="$D/board.md"
me=${1:?agent name required}
cmd=${2:?command required}
shift 2
grep -Fxq -- "$me" "$D/agents" || { echo "Unknown agent: $me" >&2; exit 1; }

# Read stdin before locking so a slow editor cannot block other reviewers.
case $cmd in
  publish) text=$(cat) ;;
  finding|question) text=${*:?message required} ;;
  objection|signoff) revision=${1:?draft number required}; shift; text=${*:?review note required} ;;
esac

exec 9>>"$D/.lock"
flock 9
latest=$(cat "$D/latest")
log() {
  printf '\n### %s %s [%s]\n%s\n' "$(date +%H:%M)" "$me" "$1" "$2" >> "$B"
}

case $cmd in
  finding|question)
    log "$cmd" "$text" ;;
  read)
    size=$(stat -c %s "$B")
    off=0
    if [ "${1:-}" != --all ] && [ -f "$D/.cursor-$me" ]; then
      off=$(cat "$D/.cursor-$me")
    fi
    if [ "$size" -gt "$off" ]; then tail -c "+$((off + 1))" "$B"; fi
    printf '%s\n' "$size" > "$D/.cursor-$me" ;;
  status)
    if [ "$latest" = 0 ]; then
      echo "No draft has been published. Use base 0 for the first draft."
    else
      printf 'Current draft %s: %s/drafts/%s.md\n' "$latest" "$D" "$latest"
      while IFS= read -r agent; do
        approval=$(cat "$D/signoffs/$agent" 2>/dev/null || true)
        if [ "$approval" = "$latest" ]; then printf 'Approved by %s\n' "$agent"; fi
      done < "$D/agents"
    fi ;;
  publish)
    base=${1:?base draft number required}
    if [ "$base" != "$latest" ]; then
      echo "Draft $latest is current. Review it and incorporate applicable edits before publishing again." >&2
      exit 1
    fi
    if ! grep -Fxq '## Open questions' <<< "$text"; then
      echo "Include a section headed '## Open questions' in the full document." >&2
      exit 1
    fi
    if [ "$base" != 0 ] && cmp -s "$D/drafts/$base.md" <(printf '%s\n' "$text"); then
      echo "Draft $base is unchanged. Review it for sign-off instead." >&2
      exit 1
    fi
    next=$((latest + 1))
    printf '%s\n' "$text" > "$D/drafts/$next.md"
    printf '%s\n' "$next" > "$D/.latest-next"
    mv -T -- "$D/.latest-next" "$D/latest"
    log draft "Published draft $next (based on $base): $D/drafts/$next.md. All peers must review this revision."
    printf 'Published draft %s: %s/drafts/%s.md\n' "$next" "$D" "$next" ;;
  objection|signoff)
    if [ "$revision" != "$latest" ] || [ "$latest" = 0 ]; then
      echo "Draft $revision is not current. Run status and review the current draft." >&2
      exit 1
    fi
    if [ "$cmd" = signoff ]; then
      if [ "$(cat "$D/signoffs/$me" 2>/dev/null || true)" = "$latest" ]; then
        echo "You already approved draft $latest."
        exit 0
      fi
      printf '%s\n' "$latest" > "$D/signoffs/$me"
    else
      rm -f "$D/signoffs/$me"
    fi
    log "$cmd" "Draft $revision — $text" ;;
  *) echo "Use finding, question, read, status, publish, objection, or signoff." >&2; exit 2 ;;
esac
EOF
chmod +x "$R/bb"

prompt() {
  local bb
  printf -v bb '%q %q' "$R/bb" "$1"
  cat <<EOF
You are "$1", one of ${#AGENTS[@]} peer editors (${AGENTS[*]}). Your assignment is to agree on one clean Markdown project brief for the proposed Swarm Harness. Read BOTH source notes in full before drafting or approving:
  $R/sources/init_description.md
  $R/sources/notes_on_implementation.md
Use these notes as the source for the brief. If useful, inspect $HERE/swarm-debate.sh to verify current prototype behavior. Write scratch work only inside $R, in your own files (for example $R/work-$1.md). Submit drafts through bb, which saves each version for review. The supervisor publishes the agreed document. Leave source notes, published drafts, and other agents' scratch files untouched. This is an editorial assignment. Keep project design choices open where the notes leave them open.

Write one standalone document for the project owner and a future contributor:
- Explain the context, aim, intended users and scope. Preserve the CLI-first and later web direction, cross-platform and free-to-use intent, and the research objective.
- Consolidate what the notes establish about agents, individual and swarm harnesses, the five swarm dimensions, the proposed planes, the adaptive outer loop, independent evaluation, and where control can reside. Preserve the difference between topology, interaction, decision, evaluation, and control. Keep the concrete examples that clarify the design.
- Describe the current prototype only where the local evidence supports it. Present the terminal substrate, control API and UI, shared primitives, instrumentation, run history, replay and learning across runs as proposals or requirements where appropriate. Preserve the aim of learning which sequences of swarm behavior and which model/harness pairings work for which tasks.
- Consolidate overlapping material, resolve wording and terminology, and distinguish explicit goals, observed prototype behavior, proposals, and unresolved choices. Treat example products, framework preferences, protocol options, and phase plans from the notes as illustrative or provisional. Preserve meaningful contradictions as questions (for example, where hc ends and the swarm runtime begins).
- Include a section headed exactly "## Open questions". Write specific, deduplicated questions that can guide decisions or research. Group the questions by topic or dependency, flag which ones affect the first version, and include what needs to be established or decided where that adds clarity. Keep consequential uncertainty visible rather than filling gaps with assumptions.
- Link to the two original source notes by their repository-relative filenames. Keep the prose direct. An open question may remain in an approved document when it is accurately stated.

How to collaborate:
  $bb read --all                       # Review the full blackboard, including objections
  $bb read                             # Read new posts
  $bb status                           # Current draft number, path and approvals
  $bb finding "source-backed editorial finding"
  $bb question "specific unresolved project question"
  $bb publish BASE < YOUR_DRAFT_FILE   # Publish a full Markdown revision; BASE is 0 for the first draft
  $bb objection N "material issue and suggested edit"
  $bb signoff N "what you checked"

Start now: read both notes, identify gaps and duplication, then check status. If no draft exists, contribute findings or publish a complete first draft. If another peer publishes first, review their draft and incorporate useful changes there. For each new draft, read the whole draft and check it against both notes and material feedback on the blackboard. Post specific objections or publish a complete revision based on the current draft. Integrate parallel feedback and make revisions for material issues. Sign off explicitly on the current version, including any you wrote, only when it is accurate, clear, complete enough to stand alone, and captures the open questions. Revisions require fresh approval from every peer.

Every CLOCK message is a new review turn. Read the blackboard and check the current status before proceeding. After posting feedback or signing off, finish your turn and keep the interactive session open for the next CLOCK. The run completes when all four peers approve the same current revision.
EOF
}

# agy (Antigravity) asks "trust this folder?" for new dirs (exact match only): pre-trust $HERE if needed
AGY_SET=~/.gemini/antigravity-cli/settings.json
AGY_ADDED_TRUST=0
agy_trust() { [ -f "$AGY_SET" ] || return 0; local t; t=$(mktemp)
  jq --arg d "$HERE" "$1" "$AGY_SET" > "$t" && mv "$t" "$AGY_SET"; }
if [ -f "$AGY_SET" ] && ! jq -e --arg d "$HERE" '(.trustedWorkspaces // []) | index($d) != null' "$AGY_SET" >/dev/null 2>&1; then
  agy_trust '.trustedWorkspaces = ((.trustedWorkspaces // []) + [$d] | unique)'
  AGY_ADDED_TRUST=1
fi

started=()
cleanup() {
  local a
  for a in "${started[@]}"; do hc kill "$a-$ID" >/dev/null 2>&1 || true; done
  if [ "$AGY_ADDED_TRUST" = 1 ]; then agy_trust '.trustedWorkspaces -= [$d]'; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for a in "${AGENTS[@]}"; do
  case $a in
    ada) cmd=(claude --model "${CLAUDE_MODEL:-claude-opus-5-5}" --effort "${CLAUDE_EFFORT:-max}" --dangerously-skip-permissions) ;;
    bo) cmd=(codex --model "${CODEX_MODEL:-gpt-6.2-sol}" -c "model_reasoning_effort=${CODEX_EFFORT:-xhigh}" --dangerously-bypass-approvals-and-sandbox) ;;
    di) cmd=(agy --model "${AGY_MODEL:-gemini-4-neon-high}" --dangerously-skip-permissions --prompt-interactive) ;;
    ev) cmd=(opencode --mini --model "${OPENCODE_MODEL:-openrouter/~deepseek/deepseek-flash-latest}" --auto --prompt) ;;
  esac
  hc run --bg --no-parent --name "$a-$ID" --cwd "$HERE" -- "${cmd[@]}" "$(prompt "$a")" >/dev/null
  started+=("$a")
  echo "started $a  (watch: hc attach $a-$ID)"
done
say_all() {
  local a
  for a in "${live[@]}"; do
    case ${terminal_state[$a]} in working|blocked:*) continue ;; esac
    if ! hc send "$a-$ID" "$1" >/dev/null; then
      echo "Could not deliver CLOCK message to $a-$ID" >&2
    fi
  done
}

live=()
declare -A terminal_state=()
check_agents() {
  local a status
  live=()
  for a in "${AGENTS[@]}"; do
    status=$(hc get "$a-$ID" --json 2>/dev/null | jq -r '
      if .state != "live" then "exited"
      elif .status.state == "blocked" then "blocked: \(.status.msg // "prompt requires attention")"
      elif .status.state == "working" then "working"
      else "live" end') || status="status unavailable"
    case $status in
      live|working|blocked:*) live+=("$a") ;;
    esac
    case $status in
      live|working) ;;
      *)
        if [ "$status" != "${terminal_state[$a]:-}" ]; then
          echo "$a-$ID $status (inspect: hc attach $a-$ID for live terminals, hc read $a-$ID for history)" >&2
        fi ;;
    esac
    terminal_state[$a]=$status
  done
}

# Check approvals and publish under the same lock used by bb for updates.
publish_if_approved() (
  exec 9>>"$R/.lock"
  flock 9
  local a current approval temporary
  current=$(cat "$R/latest")
  [ "$current" != 0 ] || return 1
  for a in "${AGENTS[@]}"; do
    approval=$(cat "$R/signoffs/$a" 2>/dev/null) || return 1
    [ "$approval" = "$current" ] || return 1
  done

  temporary=$(mktemp "$HERE/.swarm-harness-project.XXXXXX") || return 2
  trap 'rm -f -- "$temporary"' EXIT
  if ! cp -- "$R/drafts/$current.md" "$temporary" || ! ln -T -- "$temporary" "$OUTPUT"; then
    return 2
  fi
  printf 'All %s peers approved draft %s. Saved %s\n' "${#AGENTS[@]}" "$current" "$OUTPUT"
)

last=$(date +%s)
notified=0
while :; do
  if publish_if_approved; then
    break
  elif [ "$?" = 2 ]; then
    echo "Could not publish the approved draft. Review files are in $R." >&2
    exit 1
  fi

  check_agents
  current=$(cat "$R/latest")
  for a in "${AGENTS[@]}"; do
    if [ "${terminal_state[$a]}" = exited ]; then
      approval=$(cat "$R/signoffs/$a" 2>/dev/null || true)
      if [ "$approval" != "$current" ]; then
        echo "$a exited before approving the current draft. Review files are in $R." >&2
        exit 1
      fi
    fi
  done

  now=$(date +%s)
  if [ "$current" != "$notified" ] || [ $((now - last)) -ge $((NUDGE_MIN * 60)) ]; then
    notified=$current
    last=$now
    say_all "CLOCK: Continue the project document review. Read the blackboard and check bb status. If no draft exists, prepare the first draft. Otherwise review the current draft against both notes, address material feedback, and approve the current revision when ready."
  fi
  sleep "$POLL_SEC"
done
