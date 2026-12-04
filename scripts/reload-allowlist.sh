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

Allow-list changes are applied automatically by allowlist-monitor.
--aggressive requests a fresh Squid generation and terminates every older
generation after the new pair is healthy and serving traffic.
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

if [[ "$aggressive" == true ]]; then
  docker compose exec -T allowlist-monitor sh -c \
    'touch /var/lib/squid-ha/aggressive-rollout'
  echo "Aggressive rollout requested; old sessions will be terminated after cutover."
else
  echo "Allow-list changes are applied automatically by allowlist-monitor."
fi
