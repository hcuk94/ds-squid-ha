#!/usr/bin/env bash
set -euo pipefail

readonly PROJECT_NAME=squid-ha
readonly ALLOWLIST_FILE=/etc/squid/policy/allowed.squid
readonly LOADED_HASH_FILE=/run/squid/loaded-allowlist.sha256
readonly HAPROXY_SOCKET=/tmp/haproxy-admin.sock
readonly SERVICES=(squid-a squid-b)
readonly POLL_INTERVAL=\${ALLOWLIST_MONITOR_INTERVAL_SECONDS:-5}
DRAINED_SERVICE=""

if [[ ! "\${POLL_INTERVAL}" =~ ^[1-9][0-9]*$ ]]; then
  echo "ALLOWLIST_MONITOR_INTERVAL_SECONDS must be a positive integer." >&2
  exit 2
fi

current_hash() {
  sha256sum "\${ALLOWLIST_FILE}" | awk '{print $1}'
}

container_id() {
  local service=$1
  docker ps -aq \
    --filter "label=com.docker.compose.project=\${PROJECT_NAME}" \
    --filter "label=com.docker.compose.service=\${service}" | head -n 1
}

is_running() {
  local id=$1
  [[ "$(docker inspect -f '{{.State.Running}}' "\${id}" 2>/dev/null || true)" == true ]]
}

health_status() {
  local id=$1
  docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "\${id}" 2>/dev/null || true
}

loaded_hash() {
  local service=$1
  local id
  id="$(container_id "\${service}")"
  [[ -n "\${id}" ]] || return 0
  docker exec "\${id}" cat "\${LOADED_HASH_FILE}" 2>/dev/null | tr -d '[:space:]' || true
}

haproxy_cli() {
  local command=$1
  local id
  id="$(container_id haproxy)"
  [[ -n "\${id}" ]] || return 1
  printf '%s\n' "\${command}" | docker exec -i "\${id}" socat - "UNIX-CONNECT:\${HAPROXY_SOCKET}"
}

active_sessions() {
  local service=$1
  local stats count
  stats="$(haproxy_cli "show stat")" || return 1
  if ! count="$(printf '%s\n' "\${stats}" | awk -F, -v server="\${service}" '
    /^# pxname,/ {
      for (i = 1; i <= NF; i++) {
        gsub(/^# /, "", $i)
        gsub(/\r/, "", $i)
        if ($i == "scur") scur_col = i
      }
      next
    }
    $1 == "squid_pool" && $2 == server {
      if (scur_col < 1) exit 2
      gsub(/\r/, "", $scur_col)
      if ($scur_col !~ /^[0-9]+$/) exit 2
      print $scur_col
      found = 1
    }
    END {
      if (!found) exit 1
    }
  ')"; then
    return 1
  fi
  [[ "\${count}" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "\${count}"
}

set_backend_state() {
  local service=$1
  local state=$2
  local response
  response="$(haproxy_cli "set server squid_pool/\${service} state \${state}")" || return 1
  if [[ "\${response}" != done ]]; then
    echo "HAProxy rejected state \${state} for \${service}: \${response}" >&2
    return 1
  fi
}

restore_drained_backend() {
  if [[ -n "\${DRAINED_SERVICE}" ]]; then
    echo "Restoring \${DRAINED_SERVICE} to HAProxy load balancing"
    set_backend_state "\${DRAINED_SERVICE}" ready || true
    DRAINED_SERVICE=""
  fi
}
trap restore_drained_backend EXIT
trap 'exit 0' INT TERM

wait_for_healthy() {
  local service=$1
  local id status next_log=$((SECONDS + 30))
  while true; do
    id="$(container_id "\${service}")"
    if [[ -n "\${id}" ]]; then
      status="$(health_status "\${id}")"
      if [[ "\${status}" == healthy ]]; then
        return 0
      fi
    else
      status=missing
    fi
    if (( SECONDS >= next_log )); then
      echo "Waiting for \${service} health (status: \${status})"
      next_log=$((SECONDS + 30))
    fi
    sleep "\${POLL_INTERVAL}"
  done
}

reconcile_service() {
  local service=$1
  local desired loaded id count next_log

  desired="$(current_hash)"
  loaded="$(loaded_hash "\${service}")"
  if [[ "\${desired}" == "\${loaded}" ]]; then
    return 0
  fi

  echo "Allow-list change detected for \${service}; draining new connections"
  set_backend_state "\${service}" drain
  DRAINED_SERVICE="\${service}"
  next_log=$((SECONDS + 30))

  while true; do
    desired="$(current_hash)"
    loaded="$(loaded_hash "\${service}")"
    if [[ -n "\${loaded}" && "\${desired}" == "\${loaded}" ]]; then
      echo "Policy is current on \${service}; no restart needed"
      set_backend_state "\${service}" ready
      DRAINED_SERVICE=""
      return 0
    fi

    count="$(active_sessions "\${service}")"
    if [[ "\${count}" == 0 ]]; then
      break
    fi
    if (( SECONDS >= next_log )); then
      echo "Waiting for \${count} existing connection(s) on \${service} to close"
      next_log=$((SECONDS + 30))
    fi
    sleep "\${POLL_INTERVAL}"
  done

  while true; do
    id="$(container_id "\${service}")"
    if [[ -z "\${id}" ]]; then
      echo "\${service} container is missing; waiting for Compose to create it"
      sleep "\${POLL_INTERVAL}"
      continue
    fi
    if ! docker restart "\${id}" >/dev/null; then
      echo "Could not restart \${service}; will retry" >&2
      sleep "\${POLL_INTERVAL}"
      continue
    fi

    wait_for_healthy "\${service}"
    desired="$(current_hash)"
    loaded="$(loaded_hash "\${service}")"
    if [[ "\${desired}" == "\${loaded}" ]]; then
      break
    fi
    echo "Allow-list changed during \${service} restart; applying the latest version"
  done

  set_backend_state "\${service}" ready
  DRAINED_SERVICE=""
  echo "\${service} is healthy and has loaded the current allow-list"
}

echo "Monitoring \${ALLOWLIST_FILE} every \${POLL_INTERVAL}s"

while true; do
  desired="$(current_hash)"
  selected=""
  selected_count=0
  runtime_ready=true

  for service in "\${SERVICES[@]}"; do
    id="$(container_id "\${service}")"
    [[ -n "\${id}" ]] || continue
    is_running "\${id}" || continue

    loaded="$(loaded_hash "\${service}")"
    [[ "\${desired}" != "\${loaded}" ]] || continue

    if ! count="$(active_sessions "\${service}")"; then
      runtime_ready=false
      break
    fi
    if [[ -z "\${selected}" ]] || (( count < selected_count )); then
      selected="\${service}"
      selected_count="\${count}"
    fi
  done

  if [[ "\${runtime_ready}" != true ]]; then
    echo "HAProxy runtime socket is unavailable; retrying"
    sleep "\${POLL_INTERVAL}"
    continue
  fi

  if [[ -n "\${selected}" ]]; then
    reconcile_service "\${selected}"
  else
    sleep "\${POLL_INTERVAL}"
  fi
done
