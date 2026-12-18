#!/usr/bin/env python3
"""Local servers dashboard: switch Ollama and vLLM servers and their models on and off.

Standard library only. Listens on 127.0.0.1 and accepts requests from this machine only.
Run:  python3 server.py   (or double-click start.command)
"""
import atexit
import collections
import json
import os
import pwd
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOGS = ROOT / "logs"
CFG = json.loads((ROOT / "config.json").read_text())
PORT = int(os.environ.get("DASHBOARD_PORT") or CFG.get("dashboard_port", 8088))
OL = CFG["ollama"]
VL = CFG["vllm"]
OL_URL = f"http://{OL['host']}:{OL['port']}"

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_lock = threading.Lock()
pending = {}   # key -> True (turning on) / False (turning off)
errors = {}    # key -> last error message
cancelled = set()  # keys switched off while they were still starting
SEEN = ROOT / "seen-models.json"   # model list from the last time Ollama was running
try:
    _seen = json.loads(SEEN.read_text())
except Exception:
    _seen = {}
mem_by_pid = {}  # pid -> bytes (memory footprint from top)
cpu_by_pid = {}  # pid -> percent of one core (from top)
SAMPLE_SECS = 2
HISTORY = collections.deque(maxlen=90)   # one sample every SAMPLE_SECS: three minutes
NCPU = os.cpu_count() or 1


# ---------- helpers ----------

def http(url, data=None, timeout=1.0):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with _opener.open(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else {}


def http_error_text(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            return json.loads(e.read()).get("error", str(e))
        except Exception:
            return str(e)
    return str(e)


def ps_rows():
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,rss=,command="],
                         capture_output=True, text=True).stdout
    rows = []
    for line in out.splitlines():
        p = line.split(None, 3)
        if len(p) == 4:
            rows.append((int(p[0]), int(p[1]), int(p[2]) * 1024, p[3]))
    return rows


def tree(rows, pid):
    """pid and all its descendants."""
    pids, grew = {pid}, True
    while grew:
        grew = False
        for p, pp, _, _ in rows:
            if pp in pids and p not in pids:
                pids.add(p)
                grew = True
    return pids


def mem_of(rows, pids):
    rss = {p: r for p, _, r, _ in rows}
    return sum(mem_by_pid.get(p, rss.get(p, 0)) for p in pids)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_pids(pids, term_wait=10):
    for sig, wait in ((signal.SIGTERM, term_wait), (signal.SIGKILL, 3)):
        left = [p for p in pids if alive(p)]
        if not left:
            return True
        for p in left:
            try:
                os.kill(p, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.time() + wait
        while time.time() < end and any(alive(p) for p in left):
            time.sleep(0.2)
    return not any(alive(p) for p in pids)


def log_tail(path, start=0):
    """The reason for a failure: the root error written to the log since `start`."""
    try:
        with open(path, "rb") as f:
            f.seek(start)
            lines = [l.strip() for l in f.read().decode(errors="replace").splitlines() if l.strip()]
    except OSError:
        return ""
    for l in lines:  # the first real error is the root cause; later ones only repeat it
        m = re.search(r"\b(\w+(?:Error|Exception)): (.+)", l)
        if m and "Traceback" not in l and "ulimit" not in l:
            return (m.group(1) + ": " + m.group(2))[:420]
    return " | ".join(lines[-2:])[-300:]


_UNIT = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def stream(cmd, on_line):
    """Runs a command that never ends and hands over its lines; starts it again if it stops."""
    while True:
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, text=True)
            atexit.register(proc.terminate)
            state = {}
            for line in proc.stdout:
                on_line(line, state)
        except Exception:
            pass
        finally:
            if proc:
                _quiet(proc.terminate)
                atexit.unregister(proc.terminate)
        time.sleep(3)


def top_line(line, st):
    """Per-process memory footprint (includes compressed memory, unlike RSS) and CPU, from `top`."""
    global mem_by_pid, cpu_by_pid
    if line.startswith("Processes:"):   # a new sample starts: the one before is complete
        if st.get("mem"):
            st["n"] = st.get("n", 0) + 1
            mem_by_pid = st["mem"]
            if st["n"] > 1:   # the first sample has no CPU figures yet
                cpu_by_pid = st["cpu"]
        st["mem"], st["cpu"] = {}, {}
        return
    m = re.match(r"^\s*(\d+)\s+([\d.]+)\s+(\d+(?:\.\d+)?)([BKMGT])", line)
    if m and "mem" in st:
        pid, mem = int(m.group(1)), int(float(m.group(3)) * _UNIT[m.group(4)])
        st["mem"][pid] = mem_by_pid[pid] = mem
        st["cpu"][pid] = float(m.group(2))
        if st.get("n", 0) >= 1:
            cpu_by_pid[pid] = st["cpu"][pid]


def iostat_line(line, st):
    """One line of `iostat` every SAMPLE_SECS: system CPU, and the clock for the graphs."""
    m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+[\d.]+\s+[\d.]+\s+[\d.]+\s*$", line)
    if not m:
        return
    st["n"] = st.get("n", 0) + 1
    if st["n"] > 1:   # the first line is the average since the Mac started
        st["prev"] = record(100 - int(m.group(3)), st.get("prev"))


def sampler():
    threading.Thread(target=stream, daemon=True, args=(
        ["top", "-l", "0", "-s", "3", "-stats", "pid,cpu,mem"], top_line)).start()
    stream(["iostat", "-n", "0", "-w", str(SAMPLE_SECS)], iostat_line)


def run_text(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""


def counters():
    """Bytes since boot: network in, network out, disk read, disk written."""
    rx = tx = 0
    for line in run_text(["netstat", "-ibn"]).splitlines():
        p = line.split()
        if len(p) >= 10 and p[0].startswith("en") and p[2].startswith("<Link#"):
            try:
                rx += int(p[-5])
                tx += int(p[-2])
            except ValueError:
                pass
    io = run_text(["ioreg", "-r", "-w", "0", "-c", "IOBlockStorageDriver"])
    rd = sum(int(x) for x in re.findall(r'"Bytes \(Read\)"=(\d+)', io))
    wr = sum(int(x) for x in re.findall(r'"Bytes \(Write\)"=(\d+)', io))
    return rx, tx, rd, wr


def swap_usage():
    m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", run_text(["sysctl", "vm.swapusage"]))
    return {"total": int(float(m.group(1)) * 1048576), "used": int(float(m.group(2)) * 1048576)} if m \
        else {"total": 0, "used": 0}


def gpu_usage():
    found = re.findall(r'"Device Utilization %"=(\d+)',
                       run_text(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]))
    return max(int(x) for x in found) if found else None


def record(cpu, prev):
    """Adds one point to the graphs. `prev` is (time, counters) from the point before."""
    now, cnt = time.time(), counters()
    mem, swap = system_memory(), swap_usage()
    rates = [0, 0, 0, 0]
    if prev and now > prev[0]:
        rates = [max(0, round((a - b) / (now - prev[0]))) for a, b in zip(cnt, prev[1])]
    HISTORY.append({
        "t": round(now, 1), "cpu": round(cpu or 0, 1), "gpu": gpu_usage(),
        "mem": round(100 * mem["used"] / mem["total"], 1) if mem["total"] else 0,
        "mem_used": mem["used"], "mem_total": mem["total"],
        "swap": round(100 * swap["used"] / swap["total"], 1) if swap["total"] else 0,
        "swap_used": swap["used"], "swap_total": swap["total"],
        "rx": rates[0], "tx": rates[1], "rd": rates[2], "wr": rates[3],
    })
    return now, cnt


# ---------- processes ----------

def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def processes():
    """Every process: name, the app it belongs to, owner, CPU and memory."""
    paths = {}
    for line in run_text(["ps", "-axo", "pid=,uid=,comm="]).splitlines():
        p = line.split(None, 2)
        if len(p) == 3:
            paths[int(p[0])] = (int(p[1]), p[2])
    me, own, procs = os.getuid(), os.getpid(), []
    for pid, _, rss, cmd in ps_rows():
        if pid not in paths:
            continue
        uid, path = paths[pid]
        name = path.rsplit("/", 1)[-1] or path
        app = re.search(r"/([^/]+)\.app/", path)
        procs.append({
            "pid": pid, "name": name, "app": app.group(1) if app else name,
            "user": user_name(uid), "mine": uid == me, "self": pid == own,
            "cpu": cpu_by_pid.get(pid, 0), "mem": mem_by_pid.get(pid, rss), "cmd": cmd[:160],
        })
    return procs


def system():
    return {"cores": NCPU, "interval": SAMPLE_SECS, "history": list(HISTORY), "processes": processes()}


def end_processes(pids, name, by_app):
    """Ends processes (asks first, then forces). `name` must still match, so a reused PID is never hit."""
    table = {p["pid"]: p for p in processes()}
    targets = []
    for pid in pids:
        p = table.get(pid)
        if not p or p["app" if by_app else "name"] != name:
            continue   # already gone
        if p["self"]:
            if len(pids) == 1:
                raise ValueError('This is the dashboard itself. Use "Close the dashboard".')
            continue
        if pid <= 1 or not p["mine"]:
            raise ValueError(f"{name} belongs to {p['user']}, so the dashboard cannot end it.")
        targets.append(pid)
    if targets and not stop_pids(targets, 3):
        raise RuntimeError(name + " is still running.")
    return len(targets)


def system_memory():
    total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout or 0)
    out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    page = int((re.search(r"page size of (\d+)", out) or [0, 4096])[1])
    def pages(label):
        m = re.search(label + r":\s+(\d+)", out)
        return int(m.group(1)) if m else 0
    used = (pages("Pages active") + pages("Pages wired down") + pages("Pages occupied by compressor")) * page
    return {"total": total, "used": min(used, total)}


# ---------- Ollama ----------

def ollama_up():
    try:
        http(OL_URL + "/api/version", timeout=0.6)
        return True
    except Exception:
        return False


def ollama_pids(rows):
    pids = set()
    for p, _, _, cmd in rows:
        if "Ollama.app/Contents/MacOS/Ollama" in cmd or re.search(r"(^|/)ollama (serve|runner)\b", cmd):
            pids.add(p)
    return pids


def ollama_disk_models():
    base = Path(os.environ.get("OLLAMA_MODELS", Path.home() / ".ollama" / "models")) / "manifests"
    found = {}
    if not base.is_dir():
        return found
    for f in base.rglob("*"):
        if not f.is_file() or f.name.startswith("."):
            continue
        parts = f.relative_to(base).parts
        if len(parts) < 4:
            continue
        host, ns, name, tag = parts[0], "/".join(parts[1:-2]), parts[-2], parts[-1]
        if host == "registry.ollama.ai":
            full = name if ns == "library" else f"{ns}/{name}"
        else:
            full = f"{host}/{ns}/{name}"
        try:
            man = json.loads(f.read_text())
            size = sum(l.get("size", 0) for l in man.get("layers", []))
        except Exception:
            size = 0
        found[f"{full}:{tag}"] = size
    return found


def ollama_status(rows):
    up = ollama_up()
    models, loaded = {}, {}
    if up:
        try:
            for m in http(OL_URL + "/api/tags", timeout=2).get("models", []):
                models[m["name"]] = m.get("size", 0)
            if models and models != _seen.get("ollama"):
                _seen["ollama"] = dict(models)
                SEEN.write_text(json.dumps(_seen, indent=1))
            for m in http(OL_URL + "/api/ps", timeout=2).get("models", []):
                loaded[m["name"]] = m.get("size", 0)
        except Exception:
            pass
    if not models:
        models = dict(ollama_disk_models(), **_seen.get("ollama", {}))
    pids = ollama_pids(rows)
    return {
        "installed": Path(OL["bin"]).exists(),
        "running": up,
        "addr": f"{OL['host']}:{OL['port']}",
        "mem": mem_of(rows, pids) if pids else 0,
        "pending": pending.get("ollama-server"),
        "error": errors.get("ollama-server"),
        "models": [{
            "id": n, "size": s, "on": n in loaded, "mem": loaded.get(n, 0),
            "pending": pending.get("ollama-model:" + n),
            "error": errors.get("ollama-model:" + n),
        } for n, s in sorted(models.items())],
    }


def ollama_start():
    if ollama_up():
        return
    LOGS.mkdir(exist_ok=True)
    log = open(LOGS / "ollama.log", "ab")
    proc = subprocess.Popen([OL["bin"], "serve"], stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    end = time.time() + 20
    while time.time() < end:
        if ollama_up():
            return
        if proc.poll() is not None:
            break
        time.sleep(0.3)
    raise RuntimeError("Ollama did not start. " + log_tail(LOGS / "ollama.log"))


def ollama_stop():
    rows = ps_rows()
    pids = ollama_pids(rows)
    # the menu bar app restarts "ollama serve", so it has to go first
    app = [p for p, _, _, c in rows if "Ollama.app/Contents/MacOS/Ollama" in c]
    stop_pids(app, 5)
    if not stop_pids(pids, 8):
        raise RuntimeError("Ollama is still running.")


def ollama_model(name, on):
    if on:
        ollama_start()
        req = {"model": name, "keep_alive": OL.get("keep_alive", -1)}
        try:
            http(OL_URL + "/api/generate", req, timeout=900)
        except urllib.error.HTTPError as e:
            msg = http_error_text(e)
            if "generate" not in msg and "embed" not in msg:
                raise RuntimeError(msg)
            try:  # embedding models are loaded through the embed endpoint
                http(OL_URL + "/api/embed", dict(req, input="hi"), timeout=900)
            except Exception as e2:
                raise RuntimeError(http_error_text(e2))
    else:
        if not ollama_up():
            return
        r = subprocess.run([OL["bin"], "stop", name], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[-300:])


# ---------- vLLM ----------

def hf_models():
    hub = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
    found = {}
    for d in hub.glob("models--*") if hub.is_dir() else []:
        parts = d.name.split("--")
        if len(parts) < 3 or parts[1] not in VL.get("discover_orgs", []):
            continue
        skip = VL.get("discover_exclude")
        if skip and re.search(skip, d.name, re.I):
            continue
        best = 0
        for snap in (d / "snapshots").glob("*"):
            if not (snap / "config.json").exists():
                continue
            size = 0
            for f in snap.glob("*.safetensors"):
                try:
                    size += f.stat().st_size
                except OSError:
                    pass
            best = max(best, size)
        if best > 1_000_000_000:  # complete language-model weights only
            found[parts[1] + "/" + "--".join(parts[2:])] = best
    return found


def vllm_catalog():
    """model id -> {name, port, args, size}; config entries first, then models found on disk."""
    disk = hf_models()
    cat = {}
    for e in VL.get("models", []):
        cat[e["model"]] = {"name": e.get("name") or e["model"].split("/")[-1].lower(),
                           "port": e.get("port"), "args": list(e.get("args", [])),
                           "size": disk.get(e["model"], 0)}
    for mid, size in sorted(disk.items()):
        cat.setdefault(mid, {"name": mid.split("/")[-1].lower(), "port": None, "args": [], "size": size})
    return cat


def vllm_running(rows):
    """model id -> {pid, port, name}"""
    run = {}
    for pid, _, _, cmd in rows:
        if "vllm serve " not in cmd:
            continue
        try:
            tok = shlex.split(cmd)
        except ValueError:
            tok = cmd.split()
        idx = next((i for i, t in enumerate(tok[:-1])
                    if t == "serve" and i > 0 and tok[i - 1].endswith("vllm")), None)
        if idx is None:
            continue
        def opt(flag, default=None):
            return tok[tok.index(flag) + 1] if flag in tok and tok.index(flag) + 1 < len(tok) else default
        model = tok[idx + 1]
        run[model] = {"pid": pid, "port": int(opt("--port", 8000)),
                      "name": opt("--served-model-name", model)}
    return run


def vllm_ready(port):
    try:
        http(f"http://{VL['host']}:{port}/v1/models", timeout=0.6)
        return True
    except Exception:
        return False


def vllm_status(rows):
    cat, run = vllm_catalog(), vllm_running(rows)
    for mid, r in run.items():
        cat.setdefault(mid, {"name": r["name"], "port": r["port"], "args": [], "size": 0})
    models = []
    for mid, c in cat.items():
        r = run.get(mid)
        models.append({
            "id": mid, "name": r["name"] if r else c["name"], "size": c["size"],
            "on": bool(r), "ready": bool(r) and vllm_ready(r["port"]),
            "port": r["port"] if r else c["port"],
            "mem": mem_of(rows, tree(rows, r["pid"])) if r else 0,
            "pending": pending.get("vllm-model:" + mid),
            "error": errors.get("vllm-model:" + mid),
        })
    return {
        "installed": Path(VL["bin"]).exists(),
        "running": bool(run),
        "addr": VL["host"],
        "mem": sum(m["mem"] for m in models),
        "pending": pending.get("vllm-server"),
        "error": errors.get("vllm-server"),
        "default": VL.get("default"),
        "models": models,
    }


def port_busy(port):
    return subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                          capture_output=True, text=True).stdout.strip() != ""


def vllm_model(mid, on):
    rows = ps_rows()
    run = vllm_running(rows)
    if not on:
        if mid in run and not stop_pids(sorted(tree(rows, run[mid]["pid"])), 12):
            raise RuntimeError("The vLLM process is still running.")
        return
    if mid in run:
        return
    c = vllm_catalog()[mid]
    taken = {r["port"] for r in run.values()}
    port = c["port"] or int(VL.get("base_port", 8000))
    while port in taken or port_busy(port):
        port += 1
    LOGS.mkdir(exist_ok=True)
    log_path = LOGS / ("vllm-" + re.sub(r"[^A-Za-z0-9._-]", "_", c["name"]) + ".log")
    log = open(log_path, "ab")
    log_start = log.tell()
    cmd = [VL["bin"], "serve", mid, "--served-model-name", c["name"],
           "--host", VL["host"], "--port", str(port)] + c["args"]
    proc = subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    end = time.time() + 900
    while time.time() < end:
        if proc.poll() is not None:
            raise RuntimeError("vLLM could not start. " + log_tail(log_path, log_start))
        if vllm_ready(port):
            return
        time.sleep(1)
    raise RuntimeError("vLLM did not become ready in 15 minutes. See " + str(log_path))


def vllm_server(on):
    if on:
        cat = vllm_catalog()
        mid = VL.get("default") if VL.get("default") in cat else next(iter(cat), None)
        if not mid:
            raise RuntimeError("No vLLM model found. Add one to config.json.")
        run_job("vllm-model:" + mid, True, lambda: vllm_model(mid, True))
    else:
        for mid in list(vllm_running(ps_rows())):
            toggle("vllm-model", mid, False)


# ---------- jobs ----------

def run_job(key, on, fn):
    with _lock:
        if key in pending:
            return False
        pending[key] = on
        errors.pop(key, None)

    def work():
        try:
            fn()
        except Exception as e:  # shown next to the switch
            if key not in cancelled:
                errors[key] = str(e) or e.__class__.__name__
        finally:
            pending.pop(key, None)
            cancelled.discard(key)

    threading.Thread(target=work, daemon=True).start()
    return True


def cancel_start(key, stop):
    """Switched off while still starting: stop it now and drop the start error."""
    cancelled.add(key)
    threading.Thread(target=lambda: _quiet(stop), daemon=True).start()
    return True


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass


def toggle(kind, mid, on):
    if kind == "ollama-server":
        return run_job(kind, on, ollama_start if on else ollama_stop)
    if kind == "ollama-model":
        known = set(ollama_disk_models()) | set(_seen.get("ollama", {}))
        if ollama_up():
            try:
                known |= {m["name"] for m in http(OL_URL + "/api/tags", timeout=2).get("models", [])}
            except Exception:
                pass
        if mid not in known:
            raise ValueError("Unknown Ollama model")
        if not on and pending.get(f"{kind}:{mid}") is True:
            return cancel_start(f"{kind}:{mid}", lambda: ollama_model(mid, False))
        return run_job(f"{kind}:{mid}", on, lambda: ollama_model(mid, on))
    if kind == "vllm-server":
        vllm_server(on)
        return True
    if kind == "vllm-model":
        if mid not in vllm_catalog() and mid not in vllm_running(ps_rows()):
            raise ValueError("Unknown vLLM model")
        if not on and pending.get(f"{kind}:{mid}") is True:
            return cancel_start(f"{kind}:{mid}", lambda: vllm_model(mid, False))
        return run_job(f"{kind}:{mid}", on, lambda: vllm_model(mid, on))
    raise ValueError("Unknown switch")


def status():
    rows = ps_rows()
    return {"memory": system_memory(), "ollama": ollama_status(rows), "vllm": vllm_status(rows)}


# ---------- web ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "LocalServersDashboard"

    def log_message(self, *a):
        pass

    def local_only(self):
        host = self.headers.get("Host", "")
        ok_hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        origin = self.headers.get("Origin")
        return host in ok_hosts and (origin is None or origin in {"http://" + h for h in ok_hosts})

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.local_only():
            return self.send(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html"):
            return self.send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/status":
            return self.send(200, status())
        if self.path == "/api/system":
            return self.send(200, system())
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if not self.local_only() or self.headers.get("X-Dashboard") != "1":
            return self.send(403, {"error": "forbidden"})
        if self.path == "/api/quit":   # closes the dashboard only; servers keep running
            self.send(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path not in ("/api/toggle", "/api/end"):
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
            if self.path == "/api/end":
                pids = [int(x) for x in req.get("pids", [])][:500]
                ended = end_processes(pids, str(req.get("name", "")), bool(req.get("by_app")))
                return self.send(200, {"ok": True, "ended": ended})
            started = toggle(str(req.get("kind")), str(req.get("id", "")), bool(req.get("on")))
            self.send(200, {"ok": True, "started": started})
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except Exception as e:
            self.send(500, {"error": str(e)})


def main():
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"The dashboard is already running: http://127.0.0.1:{PORT}")
        return 0
    threading.Thread(target=sampler, daemon=True).start()
    print(f"Local servers dashboard: http://127.0.0.1:{PORT}   (Ctrl+C to close)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
