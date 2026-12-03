#!/usr/bin/env bash
set -euo pipefail

aggressive=false
while (($#)); do
  case "$1" in
    --aggressive|-a)
      aggressive=true
      ;;
    --help|-h)
      cat <<'USAGE'
Usage: ./scripts/reload-allowlist.sh [--aggressive]

Default mode drains existing connections from each Squid replica before
recreating it. This can wait indefinitely for long-lived sessions to close.
--aggressive recreates each replica immediately, as the previous script did.
USAGE
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Use --help for usage." >&2
      exit 2
      ;;
  esac
  shift
done

services=(squid-a squid-b)
admin_socket=/tmp/haproxy-admin.sock
drained_service=""

haproxy_cli() {
  docker compose exec -T haproxy socat - "UNIX-CONNECT:${admin_socket}"
}

active_sessions() {
  local service=$1
  local count

  if ! count="$(printf 'show stat\n' | haproxy_cli | awk -F, -v server="$service" '
    /^# pxname,/ {
      for (i = 1; i <= NF; i++) {
        gsub(/^# /, "", $i)
        gsub(/\r/, "", $i)
        if ($i == "scur") scur_col = i
      }
      next
    }
    $1 == "squid_pool" && $2 == server {
      gsub(/\r/, "", $scur_col)
      if (scur_col == 0 || $scur_col !~ /^[0-9]+$/) exit 2
      print $scur_col
      found = 1
    }
    END {
      if (!found) exit 1
    }
  ')"; then
    echo "Could not read active connection count for ${service} from HAProxy." >&2
    return 1
  fi

  if [[ ! "$count" =~ ^[0-9]+$ ]]; then
    echo "HAProxy returned an invalid connection count for ${service}: ${count}" >&2
    return 1
  fi
  printf '%s\n' "$count"
}

set_backend_state() {
  local service=$1
  local state=$2
  local response

  if ! response="$(printf 'set server squid_pool/%s state %s\n' "$service" "$state" | haproxy_cli)"; then
    echo "Could not set HAProxy state for ${service} to ${state}." >&2
    return 1
  fi
  if [[ -n "$response" && "$response" != "done" ]]; then
    echo "HAProxy did not accept state ${state} for ${service}: ${response}" >&2
    return 1
  fi
}

restore_drained_backend() {
  if [[ -n "$drained_service" ]]; then
    echo "Restoring ${drained_service} to HAProxy load balancing"
    set_backend_state "$drained_service" ready || true
    drained_service=""
  fi
}
trap restore_drained_backend EXIT

wait_for_healthy() {
  local service=$1
  local healthy=false
  local id status

  for _ in $(seq 1 45); do
    id="$(docker compose ps -q "$service")"
    status="$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || true)"
    if [[ "$status" == healthy ]]; then
      healthy=true
      break
    fi
    sleep 2
  done

  if [[ "$healthy" != true ]]; then
    echo "${service} did not become healthy after recreation; stopping rollout" >&2
    return 1
  fi
}

recreate_service() {
  local service=$1
  echo "Recreating ${service} to load the updated allow-list"
  docker compose up -d --no-deps --force-recreate "$service"
  wait_for_healthy "$service"
  echo "${service} is healthy"
}

if [[ "$aggressive" == true ]]; then
  echo "Aggressive mode: existing sessions on a recreated Squid may be interrupted."
  for service in "${services[@]}"; do
    recreate_service "$service"
  done
  echo "Both Squid replicas have loaded the shared allow-list."
  exit 0
fi

# Fail before changing backend state if the HAProxy runtime socket is unavailable.
active_sessions squid-a >/dev/null
active_sessions squid-b >/dev/null

sessions_a="$(active_sessions squid-a)"
sessions_b="$(active_sessions squid-b)"
echo "Active connections: squid-a=${sessions_a}, squid-b=${sessions_b}"

# Start with a replica that is already idle, if one exists. This performs the
# first restart immediately while the other replica continues to take traffic.
if [[ "$sessions_a" == 0 ]]; then
  first=squid-a
  second=squid-b
elif [[ "$sessions_b" == 0 ]]; then
  first=squid-b
  second=squid-a
else
  first=squid-a
  second=squid-b
fi

for service in "$first" "$second"; do
  echo "Draining ${service}; existing connections will stay open"
  set_backend_state "$service" drain
  drained_service="$service"

  while true; do
    sessions="$(active_sessions "$service")"
    if [[ "$sessions" == 0 ]]; then
      break
    fi
    echo "Waiting for ${sessions} connection(s) on ${service} to close"
    sleep 5
  done

  recreate_service "$service"
  set_backend_state "$service" ready
  drained_service=""
done

echo "Both Squid replicas have loaded the shared allow-list."
