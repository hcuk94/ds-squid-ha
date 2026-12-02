FROM haproxy:3.2-alpine
RUN apk add --no-cache gettext
COPY haproxy.cfg.template /usr/local/etc/haproxy/haproxy.cfg.template
COPY entrypoint.sh /usr/local/bin/haproxy-entrypoint
RUN chmod 0755 /usr/local/bin/haproxy-entrypoint
ENTRYPOINT ["/usr/local/bin/haproxy-entrypoint"]
