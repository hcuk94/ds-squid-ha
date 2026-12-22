#!/usr/bin/env python3
"""Reconcile immutable Squid policy generations behind HAProxy."""
import csv
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

PROJECT = os.getenv("COMPOSE_PROJECT_NAME", "squid-ha")
POLICY_FILE = Path("/etc/squid/policy/allowed.squid")
STATE_DIR = Path("/var/lib/squid-ha")
STATE_FILE = STATE_DIR / "state.json"
AGGRESSIVE_FILE = STATE_DIR / "aggressive-rollout"
MAX_CONTAINERS = 10
POLL_INTERVAL = int(os.getenv("ALLOWLIST_MONITOR_INTERVAL_SECONDS", "5"))
SQUID_IMAGE = os.getenv("SQUID_IMAGE", "squid-ha-squid:local")
SLOT_NAMES = [f"squid{i}" for i in range(1, MAX_CONTAINERS + 1)]
BACKEND = "squid_pool"
SOCKET = "/tmp/haproxy-admin.sock"
HEALTH_COMMAND = (
    "curl --silent --show-error --max-time 2 --output /dev/null "
    "--write-out '%{http_code}' --proxy http://127.0.0.1:3128 "
    "http://127.0.0.1/ | grep -Eq '^[1-5][0-9]{2}$'"
)
PROBE_URL = os.getenv("SQUID_HEALTH_PROBE_URL", "").strip()
PROBE_HASH = hashlib.sha256(PROBE_URL.encode()).hexdigest() if PROBE_URL else ""
PROBE_HASH_LABEL = "ds-squid-ha.health-probe-hash"
MANAGED_LABEL = "ds-squid-ha.managed"
GENERATION_LABEL = "ds-squid-ha.generation"
POLICY_HASH_LABEL = "ds-squid-ha.policy-hash"
DNS_SERVERS_LABEL = "ds-squid-ha.dns-servers"


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%S%z"), message, flush=True)


def command(args, *, input_text=None, check=True, timeout=30):
    result = subprocess.run(
        args, input=input_text, text=True, capture_output=True, timeout=timeout
    )
    if check and result.returncode:
        raise RuntimeError(
            f"{' '.join(args)} failed ({result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result


def docker(*args, input_text=None, check=True, timeout=30):
    return command(["docker", *args], input_text=input_text, check=check, timeout=timeout)


def load_state():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        state = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("active_group", "")
    state.setdefault("active_hash", "")
    state.setdefault("pending_group", "")
    state.setdefault("pending_hash", "")
    state.setdefault("slots", {})
    state.setdefault("addresses", {})
    state.setdefault("haproxy_id", "")
    state.setdefault("haproxy_uptime", -1)
    return state


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n")
    os.replace(tmp, STATE_FILE)


def policy_hash():
    digest = hashlib.sha256()
    with POLICY_FILE.open("rb") as policy:
        for block in iter(lambda: policy.read(131072), b""):
            digest.update(block)
    return digest.hexdigest()


def compose_container_ids():
    result = docker(
        "ps", "-aq",
        "--filter", f"label=com.docker.compose.project={PROJECT}",
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def inspect_container(container_id):
    result = docker("inspect", container_id, check=False)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)[0]
    except (ValueError, IndexError):
        return None


def service_name(meta):
    return meta.get("Config", {}).get("Labels", {}).get(
        "com.docker.compose.service", ""
    )


def policy_hash_for(meta):
    labels = meta.get("Config", {}).get("Labels", {}) or {}
    labeled_hash = labels.get(POLICY_HASH_LABEL, "")
    if labeled_hash:
        return labeled_hash
    if not meta.get("State", {}).get("Running"):
        return ""
    result = docker(
        "exec", meta["Id"], "cat", "/run/squid/loaded-allowlist.sha256",
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def is_squid(meta):
    labels = meta.get("Config", {}).get("Labels", {}) or {}
    return (
        labels.get(MANAGED_LABEL) == "true"
        or service_name(meta) in {"squid-a", "squid-b"}
    )


def group_for(meta, loaded_hash):
    labels = meta.get("Config", {}).get("Labels", {}) or {}
    generation = labels.get(GENERATION_LABEL)
    if generation:
        return generation
    return f"legacy-{loaded_hash or 'unknown'}"


def containers():
    found = []
    for container_id in compose_container_ids():
        meta = inspect_container(container_id)
        if meta is not None and is_squid(meta):
            meta["_policy_hash"] = policy_hash_for(meta)
            labels = meta.get("Config", {}).get("Labels", {}) or {}
            meta["_dns_servers"] = labels.get(DNS_SERVERS_LABEL, "")
            meta["_probe_hash"] = labels.get(PROBE_HASH_LABEL, "")
            meta["_group"] = group_for(meta, meta["_policy_hash"])
            found.append(meta)
    return found


def container_health(meta):
    state = meta.get("State", {})
    if not state.get("Running"):
        return False
    health = state.get("Health", {}).get("Status")
    return health in (None, "healthy")


def validate_probe_url(url):
    if not url:
        return
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if (parsed.scheme not in ("http", "https") or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment):
        raise RuntimeError("SQUID_HEALTH_PROBE_URL must be an HTTP(S) URL without credentials or fragments")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        if re.fullmatch(r"[0-9.]+", hostname):
            raise RuntimeError("SQUID_HEALTH_PROBE_URL must use a DNS hostname")
    else:
        raise RuntimeError("SQUID_HEALTH_PROBE_URL must use a DNS hostname")


def candidate_probe_passed(meta):
    """Verify actual proxy forwarding, including name resolution, before admission."""
    if not PROBE_URL:
        return True
    try:
        result = docker(
            "exec", meta["Id"], "curl", "--disable", "--silent", "--show-error",
            "--max-time", "5", "--output", "/dev/null", "--write-out", "%{http_code}",
            "--proxy", "http://127.0.0.1:3128", "--noproxy", "",
            "--header", "Cache-Control: no-cache", "--url", PROBE_URL,
            check=False, timeout=8,
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and bool(re.fullmatch(r"2[0-9]{2}", result.stdout.strip()))


def latest_created(metas):
    return sorted(metas, key=lambda item: item.get("Created", ""))


def group_members(metas, group, loaded_hash=None):
    members = [item for item in metas if item["_group"] == group]
    if loaded_hash is not None:
        members = [item for item in members if item["_policy_hash"] == loaded_hash]
    return latest_created(members)


def active_pair(metas, state):
    members = [
        item for item in metas
        if item["_group"] == state["active_group"]
        and item["_policy_hash"] == state["active_hash"]
        and container_health(item)
    ]
    return latest_created(members)[-2:]


def discover_active_group(metas, desired_hash, desired_dns_servers, state):
    existing = state["active_group"]
    if existing and any(
        item["_group"] == existing and item["_policy_hash"] == state["active_hash"]
        for item in metas
    ):
        return

    groups = {}
    for item in metas:
        if not container_health(item) or not item["_policy_hash"]:
            continue
        key = (item["_group"], item["_policy_hash"], item["_dns_servers"])
        groups.setdefault(key, []).append(item)

    choices = []
    for (group, loaded_hash, dns_servers), members in groups.items():
        if PROBE_URL:
            # Recovery/adoption must not bypass the candidate admission gate.
            members = latest_created(members)[-2:]
            if len(members) < 2 or not all(candidate_probe_passed(item) for item in members):
                continue
        newest = max(item.get("Created", "") for item in members)
        choices.append((group, loaded_hash, dns_servers, len(members), newest))

    if not choices:
        state["active_group"] = ""
        state["active_hash"] = ""
        save_state(state)
        return

    current = [
        entry for entry in choices
        if entry[1] == desired_hash and entry[2] == desired_dns_servers and entry[3] >= 2
    ]
    pool = current or choices
    group, loaded_hash, dns_servers, _, _ = max(
        pool, key=lambda entry: (entry[3], entry[4])
    )
    state["active_group"] = group
    state["active_hash"] = loaded_hash
    save_state(state)
    log(f"Adopting existing generation {group} with policy {loaded_hash[:12]}")


def haproxy_id():
    for container_id in compose_container_ids():
        meta = inspect_container(container_id)
        if meta and service_name(meta) == "haproxy" and meta["State"]["Running"]:
            return container_id
    raise RuntimeError("Running HAProxy container not found")


def haproxy_cli(haproxy_container, text):
    result = docker(
        "exec", "-i", haproxy_container, "socat", "-",
        f"UNIX-CONNECT:{SOCKET}",
        input_text=text.rstrip("\n") + "\n",
        check=False,
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError(
            f"HAProxy runtime command failed: {result.stderr.strip()}"
        )
    return result.stdout


def server_command(haproxy_container, slot, args):
    return haproxy_cli(
        haproxy_container, f"{args} {BACKEND}/{slot}"
    )


def require_runtime_success(response):
    value = response.strip()
    if not value or value.lower() in {"done", "nothing changed"}:
        return
    if re.fullmatch(
        r"IP changed from '.+' to '.+' by 'stats socket command'",
        value,
    ):
        return
    raise RuntimeError(f"HAProxy rejected runtime command: {value}")


def set_server_state(haproxy_container, slot, state):
    response = haproxy_cli(
        haproxy_container,
        f"set server {BACKEND}/{slot} state {state}",
    )
    require_runtime_success(response)


def set_server_address(haproxy_container, slot, address):
    response = haproxy_cli(
        haproxy_container,
        f"set server {BACKEND}/{slot} addr {address} port 3128",
    )
    require_runtime_success(response)


def server_stats(haproxy_container):
    output = haproxy_cli(haproxy_container, "show stat")
    header_line = next(
        (line for line in output.splitlines() if line.startswith("# pxname,")),
        None,
    )
    if not header_line:
        raise RuntimeError("HAProxy show stat did not contain its CSV header")
    headers = next(csv.reader([header_line[2:]]))
    rows = {}
    for line in output.splitlines():
        if not line or line.startswith("#"):
            continue
        values = next(csv.reader([line]))
        row = dict(zip(headers, values))
        if row.get("pxname") == BACKEND:
            rows[row.get("svname", "")] = row
    return rows


def server_check_passed(row):
    # Candidate servers are deliberately administratively drained, so HAProxy's
    # overall status is DRAIN even when their TCP health check has passed.
    return bool(row) and row.get("check_status", "").upper() == "L4OK"


def active_sessions(stats, slot):
    row = stats.get(slot)
    if not row:
        raise RuntimeError(f"No HAProxy stats row for {BACKEND}/{slot}")
    try:
        return int(row["scur"])
    except (KeyError, ValueError):
        raise RuntimeError(f"Invalid HAProxy connection count for {slot}: {row}")


def haproxy_uptime(haproxy_container):
    output = haproxy_cli(haproxy_container, "show info")
    for line in output.splitlines():
        if line.startswith("Uptime_sec:"):
            return int(line.split(":", 1)[1].strip())
    raise RuntimeError("HAProxy show info did not return Uptime_sec")


def monitor_id():
    hostname = Path("/etc/hostname").read_text().strip()
    meta = inspect_container(hostname)
    if meta and service_name(meta) == "allowlist-monitor":
        return meta["Id"]
    for container_id in compose_container_ids():
        candidate = inspect_container(container_id)
        if candidate and service_name(candidate) == "allowlist-monitor":
            return container_id
    raise RuntimeError("Could not identify allowlist-monitor container")


def runtime_sources():
    monitor = inspect_container(monitor_id())
    haproxy = inspect_container(haproxy_id())
    if not monitor or not haproxy:
        raise RuntimeError("Could not inspect monitor or HAProxy container")
    monitor_networks = monitor.get("NetworkSettings", {}).get("Networks", {})
    haproxy_networks = haproxy.get("NetworkSettings", {}).get("Networks", {})
    shared = [name for name in monitor_networks if name in haproxy_networks]
    if len(shared) != 1:
        raise RuntimeError(f"Expected one shared proxy network, found {shared}")
    network = shared[0]

    policy_source = ""
    for mount in monitor.get("Mounts", []):
        if mount.get("Destination") == "/etc/squid/policy":
            policy_source = mount.get("Source", "")
            break
    if not policy_source:
        raise RuntimeError("Cannot find host source for the policy bind mount")
    return network, policy_source


def container_ip(meta, network):
    return (
        meta.get("NetworkSettings", {})
        .get("Networks", {})
        .get(network, {})
        .get("IPAddress", "")
    )


def free_slot(state):
    used = set(state["slots"].values())
    return next((slot for slot in SLOT_NAMES if slot not in used), "")


def register_container(meta, network, state, haproxy_container, default_state="drain"):
    container_id = meta["Id"]
    ip = container_ip(meta, network)
    if not ip:
        return ""
    slot = state["slots"].get(container_id)
    if not slot:
        slot = free_slot(state)
        if not slot:
            raise RuntimeError("No free HAProxy server-template slot")
        state["slots"][container_id] = slot
    if state["addresses"].get(container_id) != ip:
        set_server_address(haproxy_container, slot, ip)
        state["addresses"][container_id] = ip
    set_server_state(haproxy_container, slot, default_state)
    save_state(state)
    return slot


def release_slot(container_id, state, haproxy_container):
    slot = state["slots"].pop(container_id, "")
    state["addresses"].pop(container_id, None)
    if slot:
        try:
            set_server_state(haproxy_container, slot, "maint")
            set_server_address(haproxy_container, slot, "127.0.0.1")
        except Exception as error:
            log(f"Could not reset HAProxy slot {slot}: {error}")
    save_state(state)


def healthcheck_runtime(haproxy_container, state, metas):
    rows = server_stats(haproxy_container)
    active = set(item["Id"] for item in active_pair(metas, state))
    for meta in metas:
        if not meta.get("State", {}).get("Running"):
            continue
        slot = state["slots"].get(meta["Id"])
        if not slot:
            continue
        desired_state = "ready" if meta["Id"] in active else "drain"
        row = rows.get(slot)
        if row is None:
            continue
        # Only reapply state if needed; leave HAProxy's health checks to detect failures.
        status = row.get("status", "")
        if desired_state == "ready" and status.upper().startswith("MAINT"):
            set_server_state(haproxy_container, slot, "ready")
        elif desired_state == "drain" and status.upper().startswith("MAINT"):
            set_server_state(haproxy_container, slot, "drain")


def self_mounts():
    network, policy_source = runtime_sources()
    return network, policy_source


def start_squid(network, policy_source, generation, digest):
    suffix = secrets.token_hex(3)
    name = f"squid-{digest[:10]}-{int(time.time())}-{suffix}"
    args = [
        "run", "-d", "--name", name, "--restart=no", "--stop-timeout", "45",
        "--network", network,
        "--label", f"com.docker.compose.project={PROJECT}",
        "--label", "com.docker.compose.service=squid-generation",
        "--label", f"{MANAGED_LABEL}=true",
        "--label", f"{GENERATION_LABEL}={generation}",
        "--label", f"{POLICY_HASH_LABEL}={digest}",
        "--label", f"{PROBE_HASH_LABEL}={PROBE_HASH}",
        "--label", f"{DNS_SERVERS_LABEL}={','.join(os.getenv('SQUID_DNS_SERVERS', '').split())}",
        "--mount", f"type=bind,source={policy_source},target=/etc/squid/policy,readonly",
        "--health-cmd", HEALTH_COMMAND,
        "--health-interval", "2s",
        "--health-timeout", "2s",
        "--health-retries", "2",
        "--health-start-period", "10s",
        "-e", f"SQUID_HOSTNAME={os.environ['SQUID_HOSTNAME']}",
        "-e", f"ALLOWED_PORTS={os.environ['ALLOWED_PORTS']}",
        "-e", f"SSL_PORTS={os.environ['SSL_PORTS']}",
    ]
    dns_servers = os.getenv("SQUID_DNS_SERVERS", "").split()
    for dns_server in dns_servers:
        args.extend(["--dns", dns_server])
    args.append(SQUID_IMAGE)

    result = docker(*args, timeout=60)
    container_id = result.stdout.strip()
    if not container_id:
        raise RuntimeError("docker run returned no Squid container ID")
    log(f"Started candidate Squid {name} for policy {digest[:12]}")
    return container_id


def remove_container(meta, state, haproxy_container, reason, stats=None):
    container_id = meta["Id"]
    slot = state["slots"].get(container_id, "")
    sessions = 0
    if slot and stats:
        try:
            sessions = active_sessions(stats, slot)
        except Exception:
            pass
    short_id = container_id[:12]
    log(
        f"Removing Squid {short_id} (generation {meta['_group']}, "
        f"{sessions} active session(s)): {reason}"
    )
    if slot:
        try:
            set_server_state(haproxy_container, slot, "maint")
        except Exception:
            pass
    result = docker("rm", "-f", container_id, check=False)
    if result.returncode:
        raise RuntimeError(
            f"Could not remove Squid {short_id}: {result.stderr.strip()}"
        )
    release_slot(container_id, state, haproxy_container)


def protected_ids(metas, state, pending_group=""):
    protected = {item["Id"] for item in active_pair(metas, state)}
    if pending_group:
        candidates = [
            item for item in metas
            if item["_group"] == pending_group and container_health(item)
        ]
        protected.update(item["Id"] for item in latest_created(candidates)[-2:])
    return protected


def make_capacity(metas, needed, state, pending_group, haproxy_container, stats):
    protected = protected_ids(metas, state, pending_group)
    while len(metas) + needed > MAX_CONTAINERS:
        evictable = [item for item in metas if item["Id"] not in protected]
        if not evictable:
            raise RuntimeError(
                "Container limit reached but no non-active Squid can be evicted"
            )
        victim = min(evictable, key=lambda item: item.get("Created", ""))
        remove_container(
            victim, state, haproxy_container,
            f"making room under the {MAX_CONTAINERS}-container limit",
            stats,
        )
        metas = [item for item in metas if item["Id"] != victim["Id"]]
    return metas


def wait_until_healthy(generation, digest, dns_servers, state, network, policy_source,
                       haproxy_container):
    next_log = 0
    while True:
        if policy_hash() != digest:
            log("Allow-list changed while candidate generation was starting")
            return None

        metas = containers()
        candidates = [
            item for item in metas
            if item["_group"] == generation
            and item["_policy_hash"] == digest
            and item["_dns_servers"] == dns_servers
            and item.get("_probe_hash", "") == PROBE_HASH
            and container_health(item)
        ]
        candidates = latest_created(candidates)[-2:]
        stats = server_stats(haproxy_container)
        healthy = []
        for meta in candidates:
            slot = register_container(
                meta, network, state, haproxy_container, default_state="drain"
            )
            if (slot and server_check_passed(stats.get(slot, {}))
                    and candidate_probe_passed(meta)):
                healthy.append(meta)

        if len(healthy) >= 2:
            return latest_created(healthy)[-2:]

        # Replace stopped or unhealthy candidate containers; they have never
        # received production traffic because this generation is still drained.
        group_containers = [item for item in metas if item["_group"] == generation]
        for meta in group_containers:
            if meta["Id"] not in {item["Id"] for item in healthy}:
                if not meta.get("State", {}).get("Running") or (
                    meta.get("State", {}).get("Health", {}).get("Status") == "unhealthy"
                ):
                    remove_container(
                        meta, state, haproxy_container,
                        "candidate did not become healthy",
                        stats,
                    )
                    metas = [item for item in metas if item["Id"] != meta["Id"]]

        group_containers = [item for item in metas if item["_group"] == generation]
        while len(group_containers) < 2:
            stats = server_stats(haproxy_container)
            metas = make_capacity(
                metas, 1, state, generation, haproxy_container, stats
            )
            new_id = start_squid(network, policy_source, generation, digest)
            new_meta = inspect_container(new_id)
            if new_meta:
                new_meta["_policy_hash"] = policy_hash_for(new_meta)
                new_meta["_group"] = group_for(new_meta, new_meta["_policy_hash"])
                metas.append(new_meta)
                register_container(
                    new_meta, network, state, haproxy_container,
                    default_state="drain",
                )
            group_containers = [item for item in metas if item["_group"] == generation]

        if time.monotonic() >= next_log:
            log(
                f"Waiting for candidate generation {generation} to become healthy "
                f"({len(healthy)}/2 ready; "
                f"end-to-end probe {'enabled' if PROBE_URL else 'disabled'})"
            )
            next_log = time.monotonic() + 30
        time.sleep(POLL_INTERVAL)


def choose_candidate_group(metas, digest, dns_servers, state, aggressive):
    pending_matches = any(
        item["_group"] == state["pending_group"]
        and item["_policy_hash"] == digest
        and item["_dns_servers"] == dns_servers
        and item.get("_probe_hash", "") == PROBE_HASH
        for item in metas
    )
    if (
        not aggressive
        and state["pending_hash"] == digest
        and state["pending_group"]
        and pending_matches
    ):
        return state["pending_group"]

    if not aggressive:
        groups = {}
        for item in metas:
            if (
                item["_policy_hash"] != digest
                or item["_dns_servers"] != dns_servers
                or item.get("_probe_hash", "") != PROBE_HASH
                or not container_health(item)
            ):
                continue
            if item["_group"] == state["active_group"]:
                continue
            groups.setdefault(item["_group"], []).append(item)
        complete = [
            (group, members) for group, members in groups.items()
            if len(members) >= 2
        ]
        if complete:
            group, _ = max(
                complete,
                key=lambda pair: max(item.get("Created", "") for item in pair[1]),
            )
            return group

    return f"{digest[:12]}-{int(time.time())}-{secrets.token_hex(3)}"


def cutover(candidate_group, digest, targets, metas, state, haproxy_container):
    target_ids = {item["Id"] for item in targets}
    old_pair = active_pair(metas, state)

    # Drain the old policy first so no new request can use it after the switch.
    # There can be a brief no-server interval while the new servers are enabled.
    for meta in old_pair:
        if meta["Id"] in target_ids:
            continue
        slot = state["slots"].get(meta["Id"])
        if slot:
            set_server_state(haproxy_container, slot, "drain")

    for meta in targets:
        slot = state["slots"].get(meta["Id"])
        if not slot:
            raise RuntimeError(f"No HAProxy slot assigned to candidate {meta['Id']}")
        set_server_state(haproxy_container, slot, "ready")

    state["active_group"] = candidate_group
    state["active_hash"] = digest
    state["pending_group"] = ""
    state["pending_hash"] = ""
    save_state(state)
    log(
        f"Traffic now uses generation {candidate_group} "
        f"with policy {digest[:12]}"
    )


def cleanup_retired(metas, state, haproxy_container, stats, desired_hash):
    active_ids = {item["Id"] for item in active_pair(metas, state)}
    pending_ids = {
        item["Id"] for item in metas
        if state["pending_group"]
        and item["_group"] == state["pending_group"]
    }
    for meta in metas:
        if meta["Id"] in active_ids or meta["Id"] in pending_ids:
            continue
        slot = state["slots"].get(meta["Id"])
        if slot:
            set_server_state(haproxy_container, slot, "drain")
            count = active_sessions(stats, slot)
        else:
            count = 0
        if count == 0:
            remove_container(
                meta, state, haproxy_container,
                "retired generation has no remaining connections",
                stats,
            )


def aggressive_requested():
    return AGGRESSIVE_FILE.exists()


def clear_aggressive_request():
    try:
        AGGRESSIVE_FILE.unlink()
    except FileNotFoundError:
        pass


def prune_slots(metas, state, haproxy_container):
    existing_ids = {item["Id"] for item in metas}
    for container_id in list(state["slots"]):
        if container_id not in existing_ids:
            release_slot(container_id, state, haproxy_container)


def rehydrate(haproxy_container, state, metas, network):
    # Reapply addresses and service states after monitor or HAProxy restarts.
    prune_slots(metas, state, haproxy_container)
    rows = server_stats(haproxy_container)
    active_ids = {item["Id"] for item in active_pair(metas, state)}
    for meta in metas:
        if not meta.get("State", {}).get("Running"):
            continue
        slot = state["slots"].get(meta["Id"])
        address = container_ip(meta, network)
        if not slot:
            slot = free_slot(state)
            if not slot:
                raise RuntimeError("No HAProxy server slots available")
            state["slots"][meta["Id"]] = slot
        if not address:
            continue
        if state["addresses"].get(meta["Id"]) != address:
            set_server_address(haproxy_container, slot, address)
            state["addresses"][meta["Id"]] = address
        state_name = "ready" if meta["Id"] in active_ids else "drain"
        row = rows.get(slot, {})
        status = row.get("status", "").upper()
        if status.startswith("MAINT") or (
            state_name == "ready" and status.startswith("DRAIN")
        ):
            set_server_state(haproxy_container, slot, state_name)
    save_state(state)


def build_squid_image():
    context = Path("/opt/squid-build-context")
    if not (context / "Dockerfile").is_file():
        raise RuntimeError(f"Squid image build context is missing: {context}")
    log(f"Building Squid image {SQUID_IMAGE} from {context}")
    docker("build", "--tag", SQUID_IMAGE, str(context), timeout=600)


def main():
    validate_probe_url(PROBE_URL)
    if POLL_INTERVAL < 1:
        raise RuntimeError("ALLOWLIST_MONITOR_INTERVAL_SECONDS must be positive")
    for name in ("SQUID_HOSTNAME", "ALLOWED_PORTS", "SSL_PORTS"):
        if not os.getenv(name):
            raise RuntimeError(f"{name} must be set in the Compose environment")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    network, policy_source = self_mounts()
    last_haproxy_id = ""
    last_haproxy_uptime = -1

    log(
        f"Monitoring {POLICY_FILE} every {POLL_INTERVAL}s; "
        f"maximum {MAX_CONTAINERS} Squid containers"
    )
    image_ready = False

    while True:
        try:
            if not image_ready:
                build_squid_image()
                image_ready = True
                log(f"Squid image {SQUID_IMAGE} is ready")
            haproxy_container = haproxy_id()
            uptime = haproxy_uptime(haproxy_container)
            metas = containers()
            prune_slots(metas, state, haproxy_container)
            digest = policy_hash()
            dns_servers = ",".join(os.getenv("SQUID_DNS_SERVERS", "").split())
            discover_active_group(metas, digest, dns_servers, state)

            if haproxy_container != last_haproxy_id or uptime < last_haproxy_uptime:
                rehydrate(haproxy_container, state, metas, network)
                last_haproxy_id = haproxy_container
                last_haproxy_uptime = uptime

            # Pick a known active pair before enforcing the hard cap.
            stats = server_stats(haproxy_container)
            active_ids = {item["Id"] for item in active_pair(metas, state)}
            extras = [item for item in metas if item["Id"] not in active_ids]
            if len(metas) > MAX_CONTAINERS:
                make_capacity(
                    metas, 0, state, state["pending_group"],
                    haproxy_container, stats,
                )
                metas = containers()

            active = active_pair(metas, state)
            active_ready = len(active) >= 2 and all(
                stats.get(state["slots"].get(item["Id"], ""), {})
                .get("status", "").upper().startswith("UP")
                for item in active
            )
            needs_rollout = (
                state["active_hash"] != digest
                or len(active) < 2
                or any(item["_dns_servers"] != dns_servers for item in active)
                or any(item.get("_probe_hash", "") != PROBE_HASH for item in active)
                or aggressive_requested()
            )
            if (
                state["active_hash"] == digest
                and len(active) >= 2
                and not active_ready
            ):
                log("Active Squid containers are healthy; waiting for HAProxy checks")

            if needs_rollout:
                aggressive = aggressive_requested()
                group = choose_candidate_group(metas, digest, dns_servers, state, aggressive)
                if state["pending_group"] != group or state["pending_hash"] != digest:
                    state["pending_group"] = group
                    state["pending_hash"] = digest
                    save_state(state)
                log(
                    f"Preparing Squid generation {group} for policy {digest[:12]}"
                    + (" (aggressive request)" if aggressive else "")
                )
                targets = wait_until_healthy(
                    group, digest, dns_servers, state, network, policy_source, haproxy_container
                )
                if targets is None:
                    state["pending_group"] = ""
                    state["pending_hash"] = ""
                    save_state(state)
                    continue

                # A candidate image can load a newer file if it changed while
                # containers were starting. Never cut over to a stale snapshot.
                if policy_hash() != digest:
                    log("Policy changed before cutover; leaving candidate drained")
                    state["pending_group"] = ""
                    state["pending_hash"] = ""
                    save_state(state)
                    continue

                metas = containers()
                stats = server_stats(haproxy_container)
                targets = [
                    item for item in metas
                    if item["_group"] == group
                    and item["_policy_hash"] == digest
                    and item["_dns_servers"] == dns_servers
                    and item.get("_probe_hash", "") == PROBE_HASH
                    and container_health(item)
                    and server_check_passed(
                        stats.get(state["slots"].get(item["Id"], ""), {})
                    )
                    and candidate_probe_passed(item)
                ]
                targets = latest_created(targets)[-2:]
                if len(targets) < 2:
                    log("Candidate pair changed before cutover; retrying")
                    continue

                if policy_hash() != digest:
                    log("Policy changed during final probe; leaving candidate drained")
                    continue

                old_group = state["active_group"]
                cutover(
                    group, digest, targets, metas, state, haproxy_container
                )
                if aggressive:
                    stats = server_stats(haproxy_container)
                    metas = containers()
                    for meta in metas:
                        if meta["Id"] not in {item["Id"] for item in targets}:
                            remove_container(
                                meta, state, haproxy_container,
                                "aggressive rollout requested",
                                stats,
                            )
                    clear_aggressive_request()
                    log(f"Removed prior generations after aggressive cutover from {old_group}")

            metas = containers()
            stats = server_stats(haproxy_container)
            cleanup_retired(
                metas, state, haproxy_container, stats, policy_hash()
            )
            save_state(state)
            last_haproxy_id = haproxy_container
            last_haproxy_uptime = uptime
        except Exception as error:
            log(f"Reconciliation error: {error}; retrying")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log(f"Fatal startup error: {error}")
        sys.exit(1)
