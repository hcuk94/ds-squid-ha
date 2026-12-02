#!/bin/sh
set -eu
: "${ALLOWED_CLIENT_NETWORKS:?Set ALLOWED_CLIENT_NETWORKS in .env}"
envsubst '${ALLOWED_CLIENT_NETWORKS}' \
  < /usr/local/etc/haproxy/haproxy.cfg.template \
  > /usr/local/etc/haproxy/haproxy.cfg
exec haproxy -W -db -f /usr/local/etc/haproxy/haproxy.cfg
