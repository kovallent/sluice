#!/usr/bin/env bash
# The scripted terminal session that scripts/record-demo.sh records.
# Every command shown is typed out and then really run; nothing is faked.
set -u
cd "$1"
export STOPLOG_POLICY=policies.yaml STOPLOG_AGENT_ID=claude-code STOPLOG_SESSION_ID=demo
# jq colours: keys muted, numbers in the accent, everything else plain.
export JQ_COLORS="0;90:0;39:0;39:0;36:0;39:0;39:0;39:0;37"
ACC=$'\e[36m' DIM=$'\e[90m' R=$'\e[0m'
SPEED="${DEMO_TYPING_DELAY:-0.035}"

run() {
  printf '%s$%s ' "$ACC" "$R"
  local s="$1" i
  for ((i = 0; i < ${#s}; i++)); do printf '%s' "${s:i:1}"; sleep "$SPEED"; done
  sleep 0.5
  printf '\n'
  eval "$s"
  sleep "${2:-2.5}"
}

say() { printf '%s# %s%s\n' "$DIM" "$1" "$R"; sleep 1.4; }

clear
say "Stoplog sits between an AI agent and your warehouse. One policy file:"
run "cat policies.yaml" 3
printf '\n'
say "Agents call it over MCP (stoplog serve). stoplog run takes the same path."
printf '\n'
say "1. A normal question: parsed, priced, allowed"
run "stoplog run \"SELECT status, count(*) FROM orders GROUP BY 1 LIMIT 10\" | jq -c '.status, .estimate.usd, .rows'" 3
printf '\n'
say "2. SELECT * would expose a blocked column"
run "stoplog run \"SELECT * FROM customers\" | jq '.status, .reasons[].message'" 3
printf '\n'
say "3. Filtered, but the estimate is over the \$10 cap (cost simulated on DuckDB)"
run "stoplog run \"SELECT * FROM events WHERE event_date >= DATE '2026-06-01'\" | jq '.status, .reasons[].message'" 3
printf '\n'
say "Each decision was written to the audit log before anything ran:"
run "jq -c '{event, decision, agent_id, rule: .reasons[0].rule, usd: .estimate.usd}' stoplog-audit.jsonl" 5
