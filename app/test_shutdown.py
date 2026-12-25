"""Bursts and shutdown, against the real process: Kubernetes stops a pod with SIGTERM on every rollout."""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import adjudicator as a

HERE = os.path.dirname(os.path.abspath(__file__))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def body(cid):
    return json.dumps({"claim_id": cid, "member_id": "M1001", "ndc": "00000000101", "quantity": 30, "days_supply": 30, "date_of_service": 100}).encode()


class Collector(HTTPServer):
    def __init__(self):
        self.ids = []
        super().__init__(("127.0.0.1", 0), CollectorHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class CollectorHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        text, at = self.rfile.read(int(self.headers["Content-Length"])).decode(), 0
        while at < len(text):
            event, at = json.JSONDecoder().raw_decode(text, at)
            self.server.ids.append(event["event"]["claim_id"])
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Burst(unittest.TestCase):
    def test_fifty_callers_can_connect_before_any_is_served(self):
        srv = a.Server(("127.0.0.1", 0), a.make_handler(None, a.Metrics(), "json"))
        waiting = []
        try:
            for _ in range(50):
                waiting.append(socket.create_connection(srv.server_address, timeout=1))
        finally:
            for s in waiting:
                s.close()
            srv.server_close()


class Shutdown(unittest.TestCase):
    def start(self, **env):
        self.port, self.collector = free_port(), Collector()
        self.app = subprocess.Popen([sys.executable, os.path.join(HERE, "adjudicator.py")], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    env=dict(os.environ, PORT=str(self.port), HEC_URL="http://127.0.0.1:%d" % self.collector.server_address[1], **env))
        self.addCleanup(self.app.stderr.close)
        self.addCleanup(self.app.wait)
        self.addCleanup(self.app.kill)
        self.addCleanup(self.collector.server_close)
        self.addCleanup(self.collector.shutdown)
        for _ in range(100):
            try:
                return self.get("/healthz")
            except OSError:
                time.sleep(0.05)
        self.fail("the app did not start")

    def get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=3).read()

    def pay(self, cid):
        return json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/claim", data=body(cid), timeout=3))

    def test_every_answered_claim_is_logged_and_the_exit_is_clean(self):
        self.start()
        sent = [f"s{i}" for i in range(120)]
        for cid in sent:
            self.pay(cid)
        self.app.send_signal(signal.SIGTERM)
        self.assertEqual(self.app.wait(10), 0, "SIGTERM must end the process itself, as PID 1 it is ignored otherwise")
        self.assertEqual(sorted(self.collector.ids), sorted(sent))

    def test_a_claim_already_arriving_is_answered(self):
        self.start()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            data = body("slow")
            s.sendall(b"POST /claim HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(data) + data[:10])
            time.sleep(0.2)
            self.app.send_signal(signal.SIGTERM)
            time.sleep(0.8)
            s.sendall(data[10:])
            answer = b"".join(iter(lambda: s.recv(4096), b""))
        self.assertIn(b'"status": "paid"', answer)
        self.assertEqual(self.app.wait(10), 0)
        self.assertEqual(self.collector.ids, ["slow"])

    def test_new_claims_are_still_answered_while_the_load_balancer_catches_up(self):
        self.start(DRAIN_SECONDS="1.5")
        self.app.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        self.assertEqual(self.pay("late")["status"], "paid")
        self.assertEqual(self.app.wait(10), 0)
        self.assertEqual(self.collector.ids, ["late"])


if __name__ == "__main__":
    unittest.main()
