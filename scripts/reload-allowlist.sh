#!/usr/bin/env bash
set -euo pipefail

# Run after updating the host-local policy/allowed.squid. The two Squid containers share the
# file; reconfigure them one at a time so the other remains available.
for service in squid-a squid-b; do
  echo "Reconfiguring ${service}"
  docker compose exec -T "$service" squid -k reconfigure
  healthy=false
  for _ in $(seq 1 30); do
    id="$(docker compose ps -q "$service")"
    status="$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || true)"
    if [[ "$status" == healthy ]]; then
      healthy=true
      break
    fi
    sleep 2
  done
  if [[ "$healthy" != true ]]; then
    echo "${service} did not become healthy after reconfigure; stopping rollout" >&2
    exit 1
  fi
done

echo "Both Squid replicas reloaded the shared allow-list."
