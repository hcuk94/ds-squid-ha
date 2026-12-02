#!/usr/bin/env bash
set -euo pipefail

# Run after updating policy/allowed.squid. Both Squid containers share the
# bind-mounted file. Recreate them one at a time so one remains available.
for service in squid-a squid-b; do
  echo "Recreating ${service} to load the updated allow-list"
  docker compose up -d --no-deps --force-recreate "$service"

  healthy=false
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
    exit 1
  fi
done

echo "Both Squid replicas have loaded the shared allow-list."
