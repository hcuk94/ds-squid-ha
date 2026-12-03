FROM haproxy:3.2-alpine
USER root
RUN apk add --no-cache gettext socat
COPY haproxy.cfg.template /usr/local/etc/haproxy/haproxy.cfg.template
COPY entrypoint.sh /usr/local/bin/haproxy-entrypoint
RUN chmod 0755 /usr/local/bin/haproxy-entrypoint
USER haproxy
ENTRYPOINT ["/usr/local/bin/haproxy-entrypoint"]
