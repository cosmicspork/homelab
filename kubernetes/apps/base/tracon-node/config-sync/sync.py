"""Keeps the node's live node.toml matching the one in git.

Runs beside the node, so it reaches the operator API on loopback, which the
node treats as the operator at the node: no passkey is asked for. What is
merged to main is therefore what may change the node.

  sync.py serve         run a pass every INTERVAL seconds and serve metrics
  sync.py once          one pass
  sync.py check FILE..  parse the files and check they can be managed

Git wins on every key it sets. A key only the live file has is left alone. A
key dropped from git is removed only if an earlier pass applied it from git.
Each pass is its own process, so a changed script or mode needs no restart.
"""

import hashlib
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request

API = os.environ.get("API", "http://127.0.0.1:7420")
DESIRED = os.environ.get("DESIRED", "/desired/node.toml")
PRIVATE = os.environ.get("PRIVATE", "/private/private.toml")
MODE = os.environ.get("MODE_FILE", "/app/mode")
STATE = os.environ.get("STATE_FILE", "/sync-state/state.json")
PORT = int(os.environ.get("METRICS_PORT", "9464"))
INTERVAL = int(os.environ.get("INTERVAL", "60"))

# What the API shows for a secret, or for a key the node does not read.
REDACTED = "[redacted]"
# What names an entry of an array of tables, first match wins.
IDENTITY = ("name", "id", "path")


class Failed(Exception):
    """A pass that could not be made. The message is safe to log."""


# --- paths: tuples of table keys (str) and array indexes (int)


def spell(path):
    out = ""
    for seg in path:
        if isinstance(seg, int):
            out += f"[{seg}]"
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]+", seg):
            seg = '"' + seg.replace("\\", "\\\\").replace('"', '\\"') + '"'
        out += f".{seg}" if out else seg
    return out


def is_tables(value):
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def by_identity(entries, path):
    """{identity: index} of an array of tables."""
    out = {}
    for i, entry in enumerate(entries):
        ident = next((entry[k] for k in IDENTITY if k in entry), None)
        if ident is None:
            raise Failed(f"{spell(path)}[{i}] has no name, id or path to match it by")
        if ident in out:
            raise Failed(f"{spell(path)} has two entries named {ident}")
        out[ident] = i
    return out


def same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


# --- desired state


def merge(public, private, path=()):
    out = dict(public)
    for key, value in private.items():
        at = path + (key,)
        if key not in out:
            out[key] = value
        elif isinstance(out[key], dict) and isinstance(value, dict):
            out[key] = merge(out[key], value, at)
        else:
            raise Failed(f"{spell(at)} is set in both the ConfigMap and the Secret")
    return out


def load(path):
    try:
        with open(path, "rb") as f:
            table = tomllib.load(f)
        json.dumps(table)
    except OSError as e:
        raise Failed(f"cannot read {path}: {e.strerror}")
    except tomllib.TOMLDecodeError:
        # The decoder's message can quote the file.
        raise Failed(f"{path} is not valid TOML")
    except TypeError:
        raise Failed(f"{path} holds a date or time, which the config API cannot take")
    if not table:
        raise Failed(f"{path} is empty")
    return table


def check_tables(value, path=()):
    """Every array of tables can be matched entry by entry."""
    if isinstance(value, dict):
        for key, below in value.items():
            check_tables(below, path + (key,))
    elif is_tables(value):
        by_identity(value, path)
        for i, entry in enumerate(value):
            check_tables(entry, path + (i,))


# --- the difference, as the config API's operations


def plan(desired, live, previous):
    """The operations that make `live` hold `desired`. `previous` is what was
    last applied from git: the only keys that may be removed."""
    writes, removals = [], []
    _table(desired, live, previous, (), writes, removals)
    # Writes come first and use the indexes as read; an insert appends, so it
    # shifts nothing. Then the deepest removal, and the last entry, first.
    removals.sort(key=lambda p: (-len(p), -p[-1] if isinstance(p[-1], int) else 0))
    return writes + [{"op": "remove", "key": spell(p)} for p in removals]


def _table(desired, live, previous, path, writes, removals):
    for key, want in desired.items():
        at = path + (key,)
        have = live.get(key)
        was = previous.get(key)
        if isinstance(want, dict) and isinstance(have, dict):
            _table(want, have, was if isinstance(was, dict) else {}, at, writes, removals)
        elif is_tables(want) and (not have or is_tables(have)):
            _entries(want, have or [], was if is_tables(was) else [], at, writes, removals)
        elif have == REDACTED:
            raise Failed(
                f"{spell(at)} is hidden by the node: it is a secret, or a key this release does not read"
            )
        elif key not in live or not same(want, have):
            writes.append({"op": "set", "key": spell(at), "value": want})
    for key, was in previous.items():
        if key not in desired and key in live:
            gone, paths = _owned(was, live[key], path + (key,))
            removals.extend([path + (key,)] if gone else paths)


def _entries(desired, live, previous, path, writes, removals):
    want, have, was = (by_identity(e, path) for e in (desired, live, previous))
    for ident, i in want.items():
        if ident in have:
            before = previous[was[ident]] if ident in was else {}
            _table(desired[i], live[have[ident]], before, path + (have[ident],), writes, removals)
        else:
            writes.append({"op": "insert", "array": spell(path), "entry": desired[i]})
    removals.extend(path + (have[x],) for x in was if x in have and x not in want)


def _owned(was, live, path):
    """Whether all of `live` came from git, and if not, the parts that did."""
    if isinstance(was, dict) and isinstance(live, dict):
        parts = {k: _owned(was[k], live[k], path + (k,)) for k in live if k in was}
        paths = [p for k, (gone, below) in parts.items() for p in ([path + (k,)] if gone else below)]
        return len(parts) == len(live) and all(gone for gone, _ in parts.values()), paths
    if is_tables(was) and is_tables(live):
        ours, have = by_identity(was, path), by_identity(live, path)
        return set(have) <= set(ours), [path + (i,) for x, i in have.items() if x in ours]
    return True, []


# --- the node


def call(method, body=None):
    request = urllib.request.Request(
        f"{API}/api/config",
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {}
    except (OSError, ValueError) as e:
        raise Failed(f"the node did not answer: {type(e).__name__}")


def strings(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return [value] if isinstance(value, str) and value else []


def read_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Failed(f"{STATE} does not read; what git applied before is unknown")


def write_state(state):
    fd = os.open(STATE + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(STATE + ".new", STATE)


def once():
    """One pass. Returns what the metrics say of it, and prints one line."""
    try:
        with open(MODE) as f:
            mode = f.read().strip()
    except OSError:
        raise Failed("cannot read the mode")
    if mode not in ("log-only", "apply"):
        raise Failed("the mode is neither log-only nor apply")

    private = load(PRIVATE)
    desired = merge(load(DESIRED), private)
    check_tables(desired)
    want = hashlib.sha256(json.dumps(desired, sort_keys=True).encode()).hexdigest()

    status, config = call("GET")
    if status != 200:
        raise Failed(f"reading the live config answered {status}")
    live, now = config["document"], config["hash"]
    restart = len((config.get("pending_restart") or {}).get("keys") or [])
    state = read_state()
    ops = plan(desired, live, state.get("applied") or {})
    keys = ", ".join(op.get("key") or op["array"] + "[+]" for op in ops)
    result = {"differences": len(ops), "restart": restart}

    if mode == "log-only":
        print(f"log-only: {len(ops)} differences{': ' + keys if ops else ''}")
        return result
    if not ops:
        if state.get("want") != want or state.get("held"):
            write_state({**state, "applied": desired, "want": want, "held": None})
        print("in sync")
        return result

    held = state.get("held")
    if held and held["want"] == want and held["live"] == now:
        raise Failed(held["why"])

    def hold(why):
        write_state({**state, "held": {"want": want, "live": now, "why": why}})
        raise Failed(why)

    # The node puts its last good file back when it cannot start on a new
    # one. Applying the same commit again would undo that.
    replaced = state.get("replaced") or []
    if state.get("want") == want and now in replaced:
        hold(f"node.toml went back to an earlier version; not applying this commit again: {keys}")

    status, answer = call("PATCH", {"expected_hash": now, "ops": ops})
    if status == 409:
        raise Failed("node.toml changed while it was being compared; trying again next pass")
    if status != 200:
        error = answer.get("error") or {}
        why = "; ".join(
            [str(error.get("message", ""))]
            + [f"{f.get('field')}: {f.get('message')}" for f in error.get("fields", [])]
        )
        for text in strings(private):
            why = why.replace(text, "[private]")
        why = f"the node refused ({status}) {keys}: {why}"
        if 400 <= status < 500:
            hold(why)
        raise Failed(why)
    write_state({"applied": desired, "want": want, "replaced": [*replaced, now][-20:], "held": None})
    waiting = (answer.get("pending_restart") or {}).get("keys") or []
    print(f"applied: {keys}" + (f" (waiting for a restart: {', '.join(waiting)})" if waiting else ""))
    return {"differences": 0, "restart": len(waiting)}


# --- the loop

METRICS = {
    "ok": "Whether the last pass succeeded.",
    "last_pass_timestamp_seconds": "When the last pass ended.",
    "differences": "Keys that differ from git, as of the last pass that succeeded.",
    "restart": "Live keys that wait for a restart of the node, likewise.",
}


def serve():
    # PID 1 ignores a SIGTERM it has no handler for, which would hold up every
    # restart of the node for the whole grace period.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    values = {"ok": 0, "last_pass_timestamp_seconds": time.time(), "differences": 0, "restart": 0}

    class Metrics(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = "".join(
                f"# HELP tracon_config_sync_{k} {METRICS[k]}\n"
                f"# TYPE tracon_config_sync_{k} gauge\n"
                f"tracon_config_sync_{k} {v}\n"
                for k, v in dict(values).items()
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("", PORT), Metrics)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    said = None
    while True:
        try:
            done = subprocess.run(
                [sys.executable, "-I", os.path.abspath(__file__), "once"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            lines = done.stdout.splitlines()
            ok = done.returncode == 0
            if ok:
                values.update(json.loads(lines.pop()))
            # A traceback can hold a value, so only its last line's type is kept.
            line = " ".join(lines) or "a pass crashed: " + (
                (done.stderr.strip().splitlines() or ["no output"])[-1].split(":")[0]
            )
        except Exception as e:
            ok, line = False, f"a pass could not run: {type(e).__name__}"
        values.update(ok=int(ok), last_pass_timestamp_seconds=time.time())
        if line != said:
            print(line, flush=True)
            said = line
        time.sleep(INTERVAL)


def main(args):
    try:
        if args == ["serve"]:
            serve()
        elif args == ["once"]:
            print(json.dumps(once()))
        elif args[:1] == ["check"] and args[1:]:
            for path in args[1:]:
                check_tables(load(path))
        else:
            sys.exit(__doc__)
    except Failed as e:
        print(f"failed: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
