import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import requests
import monitor as m

# Líneas sintéticas del formato de Ollama y del motor llama.cpp.
TEMPLATE = 'time=0 msg="template selection" model=registry.ollama.ai/library/demo:1b selected=renderer_parser\n'
NEW = "slot   operator(): id  1 | task 0 | new prompt, n_ctx_slot = 32768, n_keep = 4, task.n_tokens = 132\n"
MID = "slot print_timing: id  1 | task 0 | n_gen =    222, tg =  73.03 t/s, tg_3s =  73.36 t/s\n"
FINAL = (
    "slot print_timing: id  1 | task 0 | prompt eval time =     411.11 ms /   132 tokens (    3.11 ms per token,   321.08 tokens per second)\n"
    "slot print_timing: id  1 | task 0 |        eval time =    6385.39 ms /   515 tokens (   12.42 ms per token,    80.50 tokens per second)\n"
    '[GIN] 2025/01/01 - 12:00:00 | 200 |    6.91s |       127.0.0.1 | POST     "/api/chat"\n'
)
RAW = TEMPLATE + NEW + MID + FINAL
STATS = dict(
    eval_count=515, eval_duration=6385390300, prompt_eval_count=132, prompt_eval_duration=411110000
)


class Metrics(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, m, "UP", m.UP)
        self.addCleanup(setattr, m, "LOG", m.LOG)
        for x in [m.OLD, m.ACTIVE, m.HISTORY, m.PENDING, m.SEEN_PROXY, m.RUNNING]:
            x.clear()
        for k in m.COUNTS:
            m.COUNTS[k] = 0
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.log = Path(self.dir.name) / "server.log"
        m.LOG = Path(self.dir.name) / "export.csv"
        self.log.write_bytes(b"")
        self.reader = m.Reader(self.log)
        self.reader.update()

    def push(self, msg):
        with self.log.open("ab") as f:
            f.write(msg.encode())
        self.reader.update()

    def finish(self, stats=None):
        i = m.begin("demo:1b", "/api/chat")
        m.ACTIVE[i]["start"] -= 6.91
        m.finish(i, "OK", stats or STATS)

    def check(self, n=1):
        m.expire(m.CLOCK() + 10)
        self.assertEqual(m.COUNTS["requests"], n)
        self.assertEqual(m.COUNTS["tokens"], n * 515)
        self.assertEqual(m.snapshot()["last_valid"]["decode_tps"], 80.65)
        self.assertEqual(len(m.LOG.read_text().splitlines()), n + 1)

    def test_both_orders(self):
        self.finish()
        self.push(RAW)
        self.push(RAW)
        self.finish()
        self.check(2)

    def test_live_and_partial(self):
        self.push(TEMPLATE + NEW + MID)
        self.assertEqual(m.snapshot()["active"][0]["tps"], 73.36)
        self.push(FINAL[:-7])
        self.assertEqual(m.COUNTS["requests"], 0)
        self.push(FINAL[-7:])
        self.check()
        self.assertFalse(m.snapshot()["active"])

    def test_duplicate_direct_allowed(self):
        self.push(RAW + RAW)
        self.check(2)

    def test_slow_client(self):
        i = m.begin("demo:1b", "/api/chat")
        self.push(RAW)
        m.expire(m.CLOCK() + 2)
        self.assertEqual(m.COUNTS["requests"], 0)
        m.finish(i, "OK", STATS)
        self.check()

    def test_reuse_slot(self):
        self.push(TEMPLATE + NEW + MID + NEW.replace("task 0", "task 7"))
        self.assertEqual(len(m.snapshot()["active"]), 1)
        self.push(FINAL.replace("task 0", "task 7"))
        self.check()
        self.assertFalse(m.snapshot()["active"])

    def test_previous(self):
        self.log.write_bytes(RAW.encode())
        r = m.Reader(self.log)
        r.update()
        r.update()
        self.assertEqual(m.COUNTS["requests"], 0)
        self.assertEqual(m.snapshot()["last_valid"]["source"], "Anterior")
        self.assertFalse(m.LOG.exists())

    def test_parallel(self):
        self.push(
            TEMPLATE
            + NEW
            + NEW.replace("1 | task 0", "0 | task 44")
            + MID
            + MID.replace("1 | task 0", "0 | task 44")
        )
        self.assertEqual(len(m.snapshot()["active"]), 2)
        self.push(FINAL.replace("1 | task 0", "0 | task 44") + FINAL)
        self.check(2)

    def test_openai_no_usage(self):
        self.push(RAW.replace("/api/chat", "/v1/chat/completions"))
        i = m.begin("demo:1b", "/v1/chat/completions")
        m.ACTIVE[i]["start"] -= 6.93
        m.finish(i, "OK", {})
        self.check()

    def test_private(self):
        self.push("prompt=NO_GUARDAR\n" + RAW)
        self.check()
        self.assertNotIn("NO_GUARDAR", json.dumps(m.snapshot()) + m.LOG.read_text())

    def test_rotate(self):
        self.push(RAW)
        self.log.rename(self.log.with_suffix(".old"))
        self.push(RAW)
        self.check(2)

    def test_no_log(self):
        self.log.unlink()
        self.reader.update()
        self.assertFalse(m.STATE["log_ready"])
        self.finish()
        self.check()

    def test_duration(self):
        self.assertEqual(m.elapsed_s("3m30s"), 210)
        self.assertAlmostEqual(m.elapsed_s("1.5ms"), 0.0015)

    def test_unload(self):
        self.finish({"eval_count": 0})
        m.expire(m.CLOCK() + 10)
        self.assertEqual(m.COUNTS["requests"], 0)

    @patch.object(
        m,
        "gpu_read",
        return_value=[{"name": "Demo GPU", "power": 10, "util": 20, "used": 128, "total": 512}],
    )
    def test_api_dashboard(self, _gpu):
        class Mock(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"models":[{"name":"demo:1b"}]}')

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                streaming = data["stream"]
                self.send_response(200)
                self.send_header(
                    "Content-Type", "application/x-ndjson" if streaming else "application/json"
                )
                self.end_headers()
                if streaming:
                    self.wfile.write(b'{"message":{"content":"NO_GUARDAR"}}\n')
                self.wfile.write(json.dumps(dict(**STATS, done=True)).encode() + b"\n")

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        m.UP = "http://127.0.0.1:" + str(upstream.server_port)
        srv = m.LocalServer(("127.0.0.1", 0), m.Handler)
        base = "http://127.0.0.1:" + str(srv.server_port)
        for server in [upstream, srv]:
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        st = threading.Event()
        sampler = threading.Thread(target=m.sampler, args=(st,), daemon=True)
        sampler.start()
        self.addCleanup(sampler.join, 3)
        self.addCleanup(st.set)
        c = requests.Session()
        c.trust_env = False
        for x in ("/monitor", "/monitor/", "/", "/api/ps", "/monitor/api/status"):
            self.assertEqual(c.get(base + x, timeout=4).status_code, 200)
        self.assertEqual(c.post(base + "/api/delete", timeout=3).status_code, 404)
        self.assertEqual(
            c.post(
                base + "/api/chat", headers={"Origin": "https://example.invalid"}, timeout=3
            ).status_code,
            403,
        )
        for stream in [True, False]:
            a = c.post(
                base + "/api/chat",
                json=dict(model="demo:1b", messages=[], stream=stream),
                timeout=5,
            )
            self.assertEqual(a.status_code, 200)
            self.assertIn("eval_count", a.text)
            self.push(RAW)
        time.sleep(0.7)
        self.check(2)
        d = c.get(base + "/monitor/api/status", timeout=5).json()
        self.assertTrue(d["online"])
        self.assertTrue(d["gpu"])
        self.assertTrue(d["samples"])
        self.assertNotIn("NO_GUARDAR", c.get(base + "/monitor/export.csv", timeout=5).text)


class Configuration(unittest.TestCase):
    def test_default_is_private(self):
        options = m.arguments([])
        self.assertIsNone(options.lan)
        self.assertEqual(options.port, 8502)
        self.assertEqual(options.upstream, "http://127.0.0.1:11434")

    def test_no_wildcard_or_public_interface(self):
        for host in ("0.0.0.0", "127.0.0.1", "::1", "203.0.113.4", "example.com"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                m.local_network(host)

    def test_explicit_interface(self):
        from types import SimpleNamespace

        iface = SimpleNamespace(
            address="10.12.0.5", netmask="255.255.255.0", family=m.socket.AF_INET
        )
        with patch.object(m.psutil, "net_if_addrs", return_value={"Demo": [iface]}):
            self.assertEqual(str(m.local_network("10.12.0.5")), "10.12.0.0/24")
            with self.assertRaises(ValueError):
                m.local_network("10.12.0.6")

    def test_bad_parameters(self):
        from contextlib import redirect_stderr
        from io import StringIO

        for args in (
            ["--port", "0"],
            ["--port", "11434"],
            ["--upstream", "http://example.com:11434"],
            ["--upstream", "http://127.0.0.1:80000"],
            ["--csv", "server.log"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit),
            ):
                m.arguments(args)

    def test_read_only_dashboard(self):
        import ipaddress

        panel = m.LocalServer(("127.0.0.1", 0), m.PanelHandler)
        panel.subnet = ipaddress.ip_network("127.0.0.0/8")
        self.addCleanup(panel.server_close)
        threading.Thread(target=panel.serve_forever, daemon=True).start()
        self.addCleanup(panel.shutdown)
        url = "http://127.0.0.1:" + str(panel.server_port)
        with requests.Session() as client:
            client.trust_env = False
            self.assertEqual(client.get(url + "/monitor", timeout=3).status_code, 200)
            status = client.get(url + "/monitor/api/status", timeout=3).json()
            self.assertEqual(status["panel"], "lan")
            self.assertNotIn("upstream", status)
            self.assertEqual(client.post(url + "/api/chat", timeout=3).status_code, 405)
            self.assertEqual(client.get(url + "/api/ps", timeout=3).status_code, 404)
            self.assertEqual(
                client.get(
                    url + "/monitor", headers={"Host": "example.invalid"}, timeout=3
                ).status_code,
                403,
            )

    def test_cpu_only(self):
        with (
            patch.object(m, "gpu_read", side_effect=FileNotFoundError()),
            patch.object(m, "http_local", side_effect=requests.ConnectionError()),
        ):
            st = threading.Event()
            with patch.object(st, "wait", side_effect=lambda timeout: st.set()):
                m.sampler(st)
            state = m.snapshot()
            self.assertFalse(state["gpu"])
            self.assertGreater(state["ram"]["total"], 0)
            self.assertFalse(state["online"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
