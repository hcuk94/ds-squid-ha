FROM docker:cli
RUN apk add --no-cache bash
COPY allowlist-monitor.sh /usr/local/bin/allowlist-monitor
RUN chmod 0755 /usr/local/bin/allowlist-monitor
ENTRYPOINT ["/usr/local/bin/allowlist-monitor"]
