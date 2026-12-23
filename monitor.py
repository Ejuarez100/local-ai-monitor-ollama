#!/usr/bin/env python3
"""Monitor de Ollama para Windows. Panel local y opción de lectura en una red privada.
Python 3.10+, requests y psutil. Ejecutar con python monitor.py
Basado en Local AI Monitor V1.2. Solo persiste métricas, sin texto de inferencia.
"""

import argparse
import csv
import datetime
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import psutil
import requests

VERSION = "2.2.0"
ROOT = Path(__file__).resolve().parent
PAGE = (ROOT / "dashboard.html").read_text(encoding="utf-8")
LOG = ROOT / "datos_monitor" / "solicitudes.csv"
UP = "http://127.0.0.1:11434"
LOCK = threading.RLock()
SAMPLES = deque(maxlen=180)
HISTORY = deque(maxlen=100)
ACTIVE = {}
STATE = {
    "online": False,
    "models": [],
    "gpu": [],
    "cpu": 0,
    "ram": {},
    "disk": {},
    "energy": 0.0,
    "active_energy": 0.0,
}
COUNTS = {"requests": 0, "tokens": 0, "errors": 0, "decode_tokens": 0, "decode_seconds": 0.0}
FIELDS = [
    "time",
    "source",
    "decode_s",
    "model",
    "endpoint",
    "status",
    "tokens",
    "prompt_tokens",
    "decode_tps",
    "prefill_tps",
    "elapsed_s",
    "ttft_s",
    "load_s",
    "api_tps",
]


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def num(v):
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def rate(n, ns):
    return (
        round(n * 1e9 / ns, 2)
        if isinstance(n, (int, float)) and isinstance(ns, (int, float)) and ns > 0
        else None
    )


def gpu_read():
    binary = shutil.which("nvidia-smi")
    if os.name == "nt":
        standard = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
        if standard.is_file():
            binary = str(standard)
    if not binary or Path(binary).resolve().parent == Path.cwd().resolve():
        raise FileNotFoundError("No se encontró nvidia-smi")
    p = subprocess.run(
        [
            binary,
            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if p.returncode:
        raise RuntimeError(p.stderr.strip())
    out = []
    for row in csv.reader(p.stdout.splitlines()):
        if len(row) == 8:
            i, name, *values = [x.strip() for x in row]
            out.append(
                dict(
                    index=i,
                    name=name,
                    **dict(
                        zip(["util", "used", "total", "temp", "power", "limit"], map(num, values))
                    ),
                )
            )
    return out


def sampler(stop):
    psutil.cpu_percent(None)
    prev = time.monotonic()
    oldpower = None
    oldactive = False
    tick = 0
    while not stop.is_set():
        start = time.monotonic()
        err = None
        try:
            gpu = gpu_read()
        except Exception as e:
            gpu = []
            err = str(e)
        m = psutil.virtual_memory()
        cpu = psutil.cpu_percent(None)
        disk = psutil.disk_usage(str(ROOT))
        online = None
        models = []
        if tick % 3 == 0:
            try:
                with http_local(
                    "GET", UP + "/api/ps", timeout=(1.3, 2), allow_redirects=False
                ) as r:
                    r.raise_for_status()
                    payload = r.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
                        raise ValueError("Respuesta de Ollama no válida")
                    models = [model for model in payload["models"] if isinstance(model, dict)]
                    online = True
            except (requests.RequestException, ValueError):
                online = False
        powers = [g["power"] for g in gpu if g["power"] is not None]
        power = sum(powers) if powers else None
        with LOCK:
            active = bool(ACTIVE or RUNNING)
            delta = start - prev
            if power is not None and oldpower is not None and 0 < delta < 15:
                energy = (power + oldpower) / 2 * delta / 3600000
                STATE["energy"] += energy
                if active and oldactive:
                    STATE["active_energy"] += energy
            STATE.update(
                gpu=gpu,
                gpu_error=err,
                cpu=cpu,
                ram={"used": m.total - m.available, "total": m.total, "percent": m.percent},
                disk={"free": disk.free, "total": disk.total},
                sample_time=now(),
            )
            if online is not None:
                STATE.update(online=online, models=models)
            g = gpu[0] if gpu else {}
            SAMPLES.append(
                dict(
                    time=now(),
                    gpu=g.get("util"),
                    vram=(
                        100 * g["used"] / g["total"]
                        if g.get("used") is not None and g.get("total")
                        else None
                    ),
                    ram=m.percent,
                    cpu=cpu,
                    power=power,
                    temp=g.get("temp"),
                )
            )
        prev = start
        oldpower = power
        oldactive = active
        tick += 1
        stop.wait(max(0.1, 1.5 - (time.monotonic() - start)))


def begin(model, path):
    i = uuid.uuid4().hex
    with LOCK:
        ACTIVE[i] = {
            "model": model,
            "endpoint": path,
            "start": time.monotonic(),
            "chunks": 0,
            "first": None,
            "recent": deque(maxlen=10000),
        }

    return i


def observe(i, obj):
    if not isinstance(obj, dict):
        return
    msg = obj.get("message") or {}
    visible = bool(
        obj.get("response")
        or obj.get("thinking")
        or msg.get("content")
        or msg.get("thinking")
        or msg.get("tool_calls")
    )
    for c in obj.get("choices") or []:
        d = c.get("delta") or c.get("message") or {}
        visible = visible or bool(
            d.get("content") or d.get("reasoning_content") or d.get("tool_calls") or c.get("text")
        )
    if visible:
        with LOCK:
            a = ACTIVE.get(i)
            if a:
                t = time.monotonic()
                if a["first"] is None:
                    a["first"] = t
                a["chunks"] += 1
                a["recent"].append(t)




# La sesión empieza cuando se abre el monitor. El historial del servidor se muestra por separado.
def default_log():
    if os.name == "nt":
        return (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            / "Ollama"
            / "server.log"
        )
    return Path.home() / ".ollama" / "logs" / "server.log"


SERVER_LOG = default_log()
RUNNING = {}
OLD = deque(maxlen=100)
PENDING = deque()
SEEN_PROXY = deque()
STATE.update(log_ready=False, log_notice="", version=VERSION, source_mode="Ollama + proxy")
CLOCK = time.monotonic


@contextmanager
def http_local(method, url, **kwargs):
    with requests.Session() as session:
        session.trust_env = False
        with session.request(method, url, **kwargs) as response:
            yield response


def clean_name(name):
    if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:-]{0,148}", name):
        return name.removeprefix("registry.ollama.ai/").removeprefix("library/")
    return "Ollama local"


def positive(value):
    return value if type(value) is int and value >= 0 else None


def row(model, path, source, status, stats, elapsed, first=None, stamp=None):
    usage = stats.get("usage") if isinstance(stats.get("usage"), dict) else {}
    tokens = positive(stats.get("eval_count", usage.get("completion_tokens")))
    prompt = positive(stats.get("prompt_eval_count", usage.get("prompt_tokens")))
    ns = positive(stats.get("eval_duration"))
    load = positive(stats.get("load_duration"))
    return dict(
        time=stamp or now(),
        model=clean_name(model),
        source=source,
        endpoint=path,
        status=status,
        tokens=tokens,
        prompt_tokens=prompt,
        decode_s=ns / 1e9 if ns else None,
        decode_tps=rate(tokens, ns) if tokens else None,
        prefill_tps=rate(prompt, positive(stats.get("prompt_eval_duration"))) if prompt else None,
        elapsed_s=round(elapsed, 3) if elapsed else None,
        ttft_s=first,
        load_s=round(load / 1e9, 3) if load else None,
        api_tps=round(tokens / elapsed, 2) if elapsed and tokens is not None else None,
    )


def record(r):
    HISTORY.append(r)
    COUNTS["requests"] += 1
    COUNTS["tokens"] += r["tokens"] or 0
    COUNTS["errors"] += int(r["status"] != "OK")
    if r["decode_tps"] and r["status"] == "OK":
        COUNTS["decode_tokens"] += r["tokens"]
        COUNTS["decode_seconds"] += r["decode_s"]
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        header = not LOG.exists() or LOG.stat().st_size == 0
        with LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if header:
                w.writeheader()
            w.writerow(r)
        STATE.pop("log_error", None)
    except OSError as exc:
        STATE["log_error"] = str(exc)


def matches(proxy, engine):
    if proxy["endpoint"] != engine["endpoint"]:
        return False
    if proxy["model"] != engine["model"] and "Ollama local" not in (
        proxy["model"],
        engine["model"],
    ):
        if proxy["model"].removesuffix(":latest") != engine["model"].removesuffix(":latest"):
            return False
    if proxy["tokens"] is not None and engine["tokens"] != proxy["tokens"]:
        return False
    if proxy["decode_s"] and engine["decode_s"]:
        return abs(proxy["decode_s"] - engine["decode_s"]) < 0.001
    if proxy["elapsed_s"] and engine["elapsed_s"]:
        return abs(proxy["elapsed_s"] - engine["elapsed_s"]) < max(0.5, engine["elapsed_s"] * 0.03)
    return False


def merge(proxy, engine):
    for k in ("tokens", "prompt_tokens", "decode_s", "decode_tps", "prefill_tps", "api_tps"):
        if proxy[k] is None:
            proxy[k] = engine[k]
    record(proxy)


def expire(t):
    while SEEN_PROXY and t - SEEN_PROXY[0][0] > 6:
        _, r = SEEN_PROXY.popleft()
        if r["decode_s"] is None:
            record(r)
    for pending in list(PENDING):
        started, r = pending
        # Al servir el último fragmento, el motor puede escribir el registro antes
        # de que cierre la respuesta HTTP. Esperar si el proxy sigue ocupado.
        in_flight = any(a["endpoint"] == r["endpoint"] for a in ACTIVE.values())
        if t - started > (6 if in_flight else 1):
            PENDING.remove(pending)
            record(r)
    for key in list(RUNNING):
        if t - RUNNING[key]["updated"] > 900:
            RUNNING.pop(key)


def dispatch(r, direct=False):
    with LOCK:
        t = CLOCK()
        expire(t)
        if direct:
            for pair in SEEN_PROXY:
                previous, pr = pair
                if matches(pr, r):
                    SEEN_PROXY.remove(pair)
                    if pr["decode_s"] is None:
                        merge(pr, r)
                    return
            PENDING.append((t, r))
        else:
            for pair in PENDING:
                if matches(r, pair[1]):
                    PENDING.remove(pair)
                    merge(r, pair[1])
                    return
            if not STATE["log_ready"] or r["status"] != "OK":
                record(r)
            else:
                if r["decode_s"]:
                    record(r)
                SEEN_PROXY.append((t, r))


def finish(i, result, stats):
    with LOCK:
        info = ACTIVE.pop(i, None)
        if info is None:
            return
        latency = max(0.001, CLOCK() - info["start"])
        first = (
            round(info["first"] - info["start"], 3)
            if info["first"] and stats.get("_stream")
            else None
        )
        if stats.get("eval_count") == 0 and result == "OK":
            return
        dispatch(row(info["model"], info["endpoint"], "Proxy", result, stats, latency, first))


# Solo se interpretan el nombre del modelo, tiempos, conteos y rutas de inferencia conocidas.
MODEL = re.compile(
    r"\bmodel=(?:registry\.ollama\.ai/)?((?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_.-]+:[a-zA-Z0-9_.-]+)\s"
)
SLOT = re.compile(r"^slot\s+[\w()]+:\s*id\s+(\d+)\s*\|\s*task\s+(\d+)\s*\|\s*(.*)")
EVAL = re.compile(r"^(prompt )?eval time\s*=\s*([\d.]+) ms\s*/\s*(\d+) tokens?")
LIVE = re.compile(r"^n_gen\s*=\s*(\d+),\s*tg\s*=\s*([\d.]+) t/s(?:,\s*tg_3s\s*=\s*([\d.]+) t/s)?")
GIN = re.compile(
    r'^\[GIN\]\s+(\d{4}/\d\d/\d\d) - (\d\d:\d\d:\d\d)\s*\|\s*(\d+)\s*\|\s*(\S+)\s*\|[^|]+\|\s*POST\s+"(/(?:api/(?:chat|generate)|v1/(?:chat/completions|completions|responses)))(?:\?|")'
)
UNIT = {
    "h": 3600,
    "m": 60,
    "s": 1,
    "ms": 0.001,
    "µs": 0.000001,
    "μs": 0.000001,
    "us": 0.000001,
    "ns": 1e-9,
}


def elapsed_s(s):
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|µs|μs|us|ns|h|m|s)", s)
    if not parts or "".join("".join(x) for x in parts) != s:
        return None
    return sum(float(x) * UNIT[u] for x, u in parts)


class Reader:
    def __init__(self, path):
        self.path = Path(path)
        self.initial = True
        self.reset()

    def reset(self):
        self.file_id = None
        self.pos = 0
        self.tail = b""
        self.model = "Ollama local"
        self.slots = {}
        self.completed = deque(maxlen=32)
        self.generation = 0

    def parse(self, line, old=False):
        t = CLOCK()
        if "template selection" in line:
            m = MODEL.search(line)
            self.model = clean_name(m[1]) if m else "Ollama local"
            return
        if "loading model via llama-server" in line:
            self.model = "Ollama local"
            self.generation += 1
            return
        if line.startswith("[GIN]"):
            m = GIN.match(line)
            if not m:
                return
            while self.completed and t - self.completed[0][0] > 10:
                self.completed.popleft()
            if not self.completed:
                return
            _, name, info = self.completed.popleft()
            stamp = m[1].replace("/", "-") + "T" + m[2]
            status = "OK" if m[3].startswith("2") else "HTTP " + m[3]
            r = row(name, m[5], "Ollama", status, info, elapsed_s(m[4]), stamp=stamp)
            if old:
                r["source"] = "Anterior"
                OLD.append(r)
            else:
                dispatch(r, True)
            return
        m = SLOT.match(line)
        if not m:
            return
        slot = (self.generation, m[1], m[2])
        text = m[3]
        if text.startswith("new prompt"):
            for stale in [x for x in self.slots if x[:2] == slot[:2] and x != slot]:
                self.slots.pop(stale, None)
                RUNNING.pop(stale, None)
            self.slots[slot] = (self.model, {})
            if not old:
                RUNNING[slot] = dict(start=t, updated=t, model=self.model, tokens=0, tps=None)
        elif text.startswith("stop processing"):
            RUNNING.pop(slot, None)
            self.slots.pop(slot, None)
        elif text.startswith("n_gen"):
            g = LIVE.match(text)
            if not old and g:
                a = RUNNING.setdefault(slot, dict(start=t, model=self.model))
                a.update(tokens=int(g[1]), tps=float(g[3] or g[2]), updated=t)
        else:
            e = EVAL.match(text)
            if not e:
                return
            name, stats = self.slots.setdefault(slot, (self.model, {}))
            prefix = "prompt_" if e[1] else ""
            stats[prefix + "eval_duration"] = int(Decimal(e[2]) * 1000000)
            stats[prefix + "eval_count"] = int(e[3])
            if not prefix:
                if stats["eval_count"] > 0:
                    self.completed.append((t, name, stats))
                RUNNING.pop(slot, None)
                self.slots.pop(slot, None)

    def update(self):
        try:
            with self.path.open("rb") as f:
                st = os.fstat(f.fileno())
                ident = (st.st_dev, st.st_ino)
                if self.file_id != ident or st.st_size < self.pos:
                    self.reset()
                    self.file_id = ident
                    with LOCK:
                        RUNNING.clear()
                    self.pos = max(0, st.st_size - 2 * 1024 * 1024)
                    if self.pos:
                        f.seek(self.pos)
                        f.readline()
                        self.pos = f.tell()
                f.seek(self.pos)
                buf = f.read(2 * 1024 * 1024)
                self.pos = f.tell()
            lines = (self.tail + buf).split(b"\n")
            self.tail = lines.pop()[:4096]
            with LOCK:
                STATE.update(log_ready=True, log_notice="")
                for b in lines:
                    if b.startswith((b"slot", b"[GIN]", b"time=")):
                        try:
                            self.parse(b[:2048].decode("utf-8", "replace"), self.initial)
                        except (ArithmeticError, ValueError, OverflowError):
                            continue
                self.initial = False
        except OSError:
            with LOCK:
                self.initial = False
                STATE.update(
                    log_ready=False,
                    log_notice="Esperando server.log de Ollama. El proxy sigue disponible.",
                )
        with LOCK:
            expire(CLOCK())


def watch(reader, stop):
    while not stop.wait(0.25):
        try:
            reader.update()
        except Exception as e:
            with LOCK:
                STATE.update(
                    log_ready=False,
                    log_notice="No se pudo interpretar el registro (" + type(e).__name__ + ").",
                )
            stop.wait(1)


def snapshot():
    with LOCK:
        t = CLOCK()
        expire(t)
        active = []
        for a in ACTIVE.values():
            recent = a["recent"]
            while recent and recent[0] < t - 5:
                recent.popleft()
            first = a["first"]
            per = round(len(recent) / min(5, t - first), 1) if first and t - first >= 0.25 else None
            active.append(
                dict(
                    model=a["model"],
                    endpoint=a["endpoint"],
                    elapsed=round(t - a["start"], 1),
                    chunks=a["chunks"],
                    chunk_rate=per,
                    source="Proxy",
                    tps=None,
                )
            )
        linked = set()
        for a in RUNNING.values():
            live = a.get("tps") if t - a["updated"] < 7 else None
            target = next(
                (
                    i
                    for i, x in enumerate(active)
                    if i not in linked
                    and (x["model"] == a["model"] or a["model"] == "Ollama local")
                ),
                None,
            )
            if target is not None:
                linked.add(target)
                active[target].update(tps=live, tokens=a["tokens"])
            else:
                active.append(
                    dict(
                        model=a["model"],
                        endpoint="Ollama",
                        elapsed=round(t - a["start"], 1),
                        chunks=None,
                        chunk_rate=None,
                        source="Ollama",
                        tokens=a["tokens"],
                        tps=live,
                    )
                )
                linked.add(len(active) - 1)
        hist = (list(reversed(HISTORY)) + list(reversed(OLD)))[:100]
        last = next((r for r in hist if r["status"] == "OK" and r["decode_tps"] is not None), None)
        return dict(
            **STATE,
            active=active,
            counts=dict(COUNTS),
            samples=list(SAMPLES),
            history=hist,
            last_valid=last,
            upstream=UP,
            session_mean=(
                round(COUNTS["decode_tokens"] / COUNTS["decode_seconds"], 2)
                if COUNTS["decode_seconds"]
                else None
            ),
        )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def parse_request(self):
        if not super().parse_request():
            return False
        self.close_connection = True
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if (
            len(self.headers.get_all("Host", [])) != 1
            or self.headers.get("Host", "").lower() not in allowed
            or self.headers.get("Sec-Fetch-Site") == "cross-site"
            and self.command != "GET"
        ):
            self.send_error(403)
            return False
        return True

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, *args):
        pass

    def send_bytes(self, body, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_bytes(
            json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", code
        )

    def do_HEAD(self):
        path = urlsplit(self.path).path
        if path != "/":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            with http_local("HEAD", UP + "/", timeout=5, allow_redirects=False) as r:
                code = r.status_code
        except requests.RequestException:
            code = 502
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/", "/monitor", "/monitor/"):
            return self.send_bytes(PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/monitor/api/status":
            return self.send_json(snapshot())
        if path == "/monitor/export.csv":
            try:
                with LOCK:
                    data = LOG.read_bytes() if LOG.exists() else (",".join(FIELDS) + "\n").encode()
            except OSError:
                return self.send_json({"error": "CSV no disponible"}, 503)
            return self.send_bytes(
                data,
                "text/csv; charset=utf-8",
                extra={"Content-Disposition": 'attachment; filename="ollama_requests.csv"'},
            )
        self.proxy()

    def do_POST(self):
        self.proxy()

    def proxy(self):
        path = urlsplit(self.path).path
        allowed = {
            "/api/tags",
            "/api/ps",
            "/api/version",
            "/api/status",
            "/api/show",
            "/api/chat",
            "/api/generate",
            "/api/embed",
            "/api/embeddings",
            "/v1/models",
            "/v1/chat/completions",
            "/v1/completions",
            "/v1/embeddings",
        }
        if path not in allowed:
            return self.send_json({"error": "Endpoint not enabled in local inference proxy"}, 404)
        if (
            self.command == "POST"
            and self.headers.get("Origin")
            and self.headers["Origin"] != "http://" + self.headers.get("Host", "")
        ):
            return self.send_json({"error": "Cross-origin browser POST not allowed"}, 403)
        if len(self.headers.get_all("Content-Length", [])) > 1:
            return self.send_json({"error": "Invalid length"}, 400)
        if self.headers.get("Transfer-Encoding"):
            return self.send_json({"error": "Chunked request bodies not supported"}, 411)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.send_json({"error": "Invalid length"}, 400)
        if length < 0 or length > 64 * 1024 * 1024:
            return self.send_json({"error": "Body too large"}, 413)
        raw = self.rfile.read(length) if length else None
        try:
            data = json.loads(raw) if raw else {}
            data = data if isinstance(data, dict) else {}
        except ValueError:
            data = {}
        tracked = self.command == "POST" and path in {
            "/api/chat",
            "/api/generate",
            "/v1/chat/completions",
            "/v1/completions",
        }
        ident = begin(clean_name(data.get("model")), path) if tracked else None
        stats = {}
        result = "ERROR"
        sent = False
        try:
            headers = {"Accept-Encoding": "identity"}
            for key in ("Content-Type", "Authorization"):
                if self.headers.get(key):
                    headers[key] = self.headers[key]
            with http_local(
                self.command,
                UP + path + ("?" + urlsplit(self.path).query if urlsplit(self.path).query else ""),
                data=raw,
                headers=headers,
                stream=True,
                timeout=(5, 900),
                allow_redirects=False,
            ) as r:
                ctype = r.headers.get("Content-Type", "application/json")
                streaming = "ndjson" in ctype or "event-stream" in ctype
                result = "OK" if 200 <= r.status_code < 300 else "HTTP " + str(r.status_code)
                if streaming:
                    self.send_response(r.status_code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    sent = True
                    self.close_connection = True
                    stats["_stream"] = True
                    for line in r.iter_lines(chunk_size=512):
                        if ident and line:
                            payload = line[5:].strip() if line.startswith(b"data:") else line
                            try:
                                obj = json.loads(payload)
                                if isinstance(obj, dict):
                                    observe(ident, obj)
                                    if obj.get("done"):
                                        stats["_done"] = True
                                    for k in (
                                        "eval_count",
                                        "eval_duration",
                                        "prompt_eval_count",
                                        "prompt_eval_duration",
                                        "load_duration",
                                        "usage",
                                    ):
                                        if obj.get(k) is not None:
                                            stats[k] = obj[k]
                                    if obj.get("error"):
                                        result = "ERROR"
                            except ValueError:
                                pass
                        self.wfile.write(line + b"\n")
                        self.wfile.flush()
                    if ident and result == "OK" and "ndjson" in ctype and not stats.get("_done"):
                        result = "INCOMPLETA"
                else:
                    body = r.content
                    if ident:
                        try:
                            obj = r.json()
                            stats = {
                                k: obj[k]
                                for k in (
                                    "eval_count",
                                    "eval_duration",
                                    "prompt_eval_count",
                                    "prompt_eval_duration",
                                    "load_duration",
                                    "usage",
                                    "error",
                                )
                                if isinstance(obj, dict) and k in obj
                            }
                            if stats.get("error"):
                                result = "ERROR"
                        except ValueError:
                            pass
                    sent = True
                    self.send_bytes(body, ctype, r.status_code)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            result = "CANCELLED"
            self.close_connection = True
        except requests.RequestException as e:
            result = "UPSTREAM ERROR"
            self.close_connection = True
            if not sent:
                try:
                    self.send_json({"error": str(e)}, 502)
                except OSError:
                    pass
        finally:
            if ident:
                finish(ident, result, stats)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        print("Se interrumpió una conexión local.", flush=True)


# No hereda la clase del proxy. Solo publica la pantalla y las métricas del monitor.
class PanelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def reply(self, code, body=b"", kind="text/plain; charset=utf-8"):
        self.close_connection = True
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        if kind == "text/csv; charset=utf-8":
            self.send_header("Content-Disposition", 'attachment; filename="ollama_metricas.csv"')
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        dest, port = self.server.server_address[:2]
        peer = self.client_address[0]
        if (
            ipaddress.ip_address(peer) not in self.server.subnet
            or self.headers.get_all("Host") != [f"{dest}:{port}"]
            or self.headers.get("Origin") not in (None, f"http://{dest}:{port}")
        ):
            return self.reply(403)
        path = self.path.split("?", 1)[0]
        if path in ("/", "/monitor", "/monitor/"):
            html = PAGE
            if peer != dest:
                html = re.sub(
                    r'<a href="/monitor/export.csv".*?</a>',
                    '<span class="pill">Solo lectura</span>',
                    html,
                )
            return self.reply(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/monitor/api/status":
            state = snapshot()
            state["panel"] = "lan"
            state["models"] = [
                {
                    key: model.get(key)
                    for key in ("name", "model", "size", "size_vram", "context_length")
                }
                | {
                    "details": {
                        "quantization_level": (model.get("details") or {}).get("quantization_level")
                    }
                }
                for model in state.get("models", [])
                if isinstance(model, dict)
            ]
            if state.get("log_error"):
                state["log_error"] = "CSV no disponible"
            if state.get("gpu_error"):
                state["gpu_error"] = "Sin lectura de GPU"
            state.pop("upstream", None)
            if peer != dest:
                state["history"] = [r for r in state["history"] if r["source"] != "Anterior"]
                if (state.get("last_valid") or {}).get("source") == "Anterior":
                    state["last_valid"] = None
            return self.reply(
                200,
                json.dumps(state, ensure_ascii=False).encode("utf8"),
                "application/json; charset=utf-8",
            )
        if path == "/monitor/export.csv":
            if dest != peer:
                return self.reply(403)
            try:
                with LOCK:
                    data = LOG.read_bytes() if LOG.exists() else (",".join(FIELDS) + "\n").encode()
            except OSError:
                return self.reply(503)
            return self.reply(200, data, "text/csv; charset=utf-8")
        return self.reply(404)

    do_HEAD = do_GET

    def do_POST(self):
        return self.reply(405)

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST


def local_network(address):
    """Selecciona una interfaz real para el panel de solo lectura."""
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError as error:
        raise ValueError("Especifica una dirección IPv4 válida de este equipo.") from error
    private = (ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    block = next((n for n in private if ip in n), None)
    if block is None:
        raise ValueError("Usa una IPv4 privada de la red local.")
    for rows in psutil.net_if_addrs().values():
        for item in rows:
            if item.family == socket.AF_INET and item.address == address and item.netmask:
                subnet = ipaddress.IPv4Network((address, item.netmask), strict=False)
                if subnet.subnet_of(block):
                    return subnet
    raise ValueError("La dirección debe estar asignada a una interfaz local con máscara privada.")


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="Local AI Monitor para Ollama")
    parser.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    parser.add_argument("--port", type=int, default=8502, help="Puerto HTTP del monitor (8502)")
    parser.add_argument(
        "--upstream", default="http://127.0.0.1:11434", help="Servidor local de Ollama"
    )
    parser.add_argument(
        "--server-log", type=Path, default=SERVER_LOG, help="Archivo server.log de Ollama"
    )
    parser.add_argument("--no-browser", action="store_true", help="Iniciar sin abrir el navegador")
    parser.add_argument("--csv", type=Path, default=LOG, help="Destino de las métricas")
    parser.add_argument(
        "--lan",
        metavar="IP",
        help="Habilitar una vista de solo lectura en una IPv4 privada del equipo",
    )
    cfg = parser.parse_args(argv)
    cfg.upstream = cfg.upstream.rstrip("/")
    if not re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}", cfg.upstream) or not 1 <= cfg.port <= 65535:
        parser.error("Se requiere http://127.0.0.1:PUERTO y puertos entre 1 y 65535.")
    port = int(cfg.upstream.rsplit(":", 1)[-1])
    if not 1 <= port <= 65535 or port == cfg.port:
        parser.error("Verifica los puertos. Ollama y el monitor necesitan puertos distintos.")
    if cfg.csv.suffix.lower() != ".csv" or cfg.csv.resolve() == cfg.server_log.resolve():
        parser.error("Usa un archivo .csv independiente para las métricas.")
    try:
        cfg.subnet = local_network(cfg.lan) if cfg.lan else None
    except ValueError as exc:
        parser.error(str(exc))
    return cfg


def open_dashboard(url):
    import webbrowser

    try:
        webbrowser.open(url)
    except (OSError, webbrowser.Error):
        print("Abre en tu navegador", url, flush=True)


def already_running(url, cfg):
    try:
        with http_local("GET", url + "/api/status", timeout=2, allow_redirects=False) as response:
            if response.status_code != 200:
                return False
            doc = response.json()
            return doc.get("version") == VERSION and (
                doc.get("panel") == "lan" if cfg.lan else doc.get("upstream") == cfg.upstream
            )
    except (requests.RequestException, ValueError, AttributeError):
        return False


def main(argv=None):
    global UP, LOG
    cfg = arguments(argv)
    UP = cfg.upstream
    LOG = cfg.csv
    url = f"http://127.0.0.1:{cfg.port}/monitor"
    lan_url = f"http://{cfg.lan}:{cfg.port}/monitor" if cfg.lan else None
    stop = threading.Event()
    lan = None
    loop = None
    jobs = []
    try:
        try:
            loop = LocalServer(("127.0.0.1", cfg.port), Handler)
            if cfg.lan:
                lan = LocalServer((cfg.lan, cfg.port), PanelHandler)
                lan.subnet = cfg.subnet
        except OSError as exc:
            if loop is None and already_running(lan_url or url, cfg):
                print("Monitor en ejecución", lan_url or url)
                if not cfg.no_browser:
                    open_dashboard(lan_url or url)
                return 0
            print(f"No se pudo iniciar el monitor en el puerto {cfg.port}. {exc}")
            print("Cierra la instancia anterior o elige otro puerto con --port.")
            return 1

        reader = Reader(cfg.server_log)
        reader.update()
        jobs = [
            threading.Thread(target=watch, args=(reader, stop), daemon=True),
            threading.Thread(target=sampler, args=(stop,), daemon=True),
        ]
        if lan:
            jobs.append(threading.Thread(target=lan.serve_forever, args=(0.3,), daemon=True))
        for job in jobs:
            job.start()
        print(f"Local AI Monitor {VERSION}   {url}", flush=True)
        print("Ollama  ", UP, flush=True)
        if lan:
            print(f"Vista sin contraseña para {cfg.subnet}   {lan_url}", flush=True)
        print("Deja esta ventana abierta. Ctrl+C detiene solo el monitor.", flush=True)
        if not cfg.no_browser:
            threading.Timer(0.6, open_dashboard, (url,)).start()
        loop.serve_forever(0.35)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if lan:
            if jobs and jobs[-1].is_alive():
                lan.shutdown()
            lan.server_close()
        if loop:
            loop.server_close()
        for job in jobs[:2]:
            if job.is_alive():
                job.join(1)
        with LOCK:
            expire(CLOCK() + 12)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
