#!/usr/bin/env python3
"""Give a blocked resolver a new VPN exit while the other one keeps serving.

Run on the Docker host from cron every 10 minutes. It never touches ytmusic or its tunnel.
Touch ~/.rotate_resolvers.off to disable. --dry-run reports and restarts nothing.
"""
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

GATEWAY = os.environ.get("WEB_GATEWAY", "172.18.0.1")
SLOTS = {"a": 4418, "b": 4419}
# Ordinary songs: a heavily played video can be served from an exit that refuses the rest.
# Two, so one removed video is not read as a block.
PROBES = ("RV2-eMpxfAs", "Z7crg7Ut6-Y")
ROUNDS = 3              # exits to try per run
BACKOFF = 3600          # after every round failed, leave that slot alone this long

HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, ".rotate_resolvers.json")
LOCK = os.path.join(HOME, ".rotate_resolvers.lock")
OFF = os.path.join(HOME, ".rotate_resolvers.off")


def say(message):
    print(datetime.now(timezone.utc).strftime("%F %T"), message, flush=True)


def docker(*args):
    return subprocess.run(("docker",) + args, capture_output=True, text=True, timeout=180)


def probe(slot):
    """True if the slot can deliver audio. Resolving alone does not reveal a 403."""
    for video in PROBES:
        try:
            with urllib.request.urlopen(f"http://{GATEWAY}:{SLOTS[slot]}/audio/{video}", timeout=30) as r:
                r.read()
            return True
        except (OSError, ValueError):
            pass
    return False


def exit_ip(slot):
    return docker("exec", f"gluetun-{slot}", "wget", "-qO-", "-T", "10",
                  "https://api.ipify.org").stdout.strip()


def restart(slot):
    docker("restart", f"gluetun-{slot}")
    for _ in range(30):
        if docker("inspect", "-f", "{{.State.Health.Status}}", f"gluetun-{slot}").stdout.strip() == "healthy":
            break
        time.sleep(2)
    docker("restart", f"bgutil-{slot}", f"ytresolver-{slot}")  # they lost the namespace
    time.sleep(20)


def rotate(slot):
    others = [exit_ip(other) for other in SLOTS if other != slot]
    for n in range(1, ROUNDS + 1):
        restart(slot)
        ip, ok = exit_ip(slot), probe(slot)
        shared = bool(ip) and ip in others  # same exit as the other slot gives no cover
        say(f"{slot} round {n}: exit {ip or 'unknown'} "
            f"{'same as the other slot' if shared else 'works' if ok else 'blocked'}")
        if ok and not shared:
            return True
    return False


def load():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main(dry=False):
    if os.path.exists(OFF):
        return
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return  # the previous run is still rotating
    until = load()
    for slot in SLOTS:  # one at a time, so the other keeps serving
        if time.time() < until.get(slot, 0) or probe(slot):
            continue
        if dry:
            say(f"{slot} is blocked (dry run)")
            continue
        if not rotate(slot):
            say(f"{slot}: {ROUNDS} exits failed, retrying in {BACKOFF // 60} min")
            until[slot] = time.time() + BACKOFF
            with open(STATE, "w") as f:
                json.dump(until, f)


if __name__ == "__main__":
    main("--dry-run" in sys.argv)
