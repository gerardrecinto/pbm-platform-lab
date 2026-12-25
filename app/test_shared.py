"""Replicas sharing state, the Redis client, and the HEC sender. A tiny in-process Redis stands in
for the real one; the cluster run (scripts/mesh-demo.sh) uses the real thing."""
import io
import json
import socketserver
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adjudicator as a
from hec import HecSink
from store import RedisStore, StoreError


class FakeRedis(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128  # like the real one, it takes a burst of connections

    def __init__(self):
        self.data, self.mu = {}, threading.Lock()
        super().__init__(("127.0.0.1", 0), FakeRedisHandler)


class FakeRedisHandler(socketserver.StreamRequestHandler):
    def handle(self):
        while True:
            line = self.rfile.readline()
            if not line:
                return
            n = int(line[1:-2])
            args = []
            for _ in range(n):
                size = int(self.rfile.readline()[1:-2])
                args.append(self.rfile.read(size + 2)[:-2])
            self.wfile.write(self.run(args))

    def run(self, args):
        d, mu = self.server.data, self.server.mu
        cmd = args[0].upper()
        with mu:
            if cmd == b"GET":
                v = d.get(args[1])
                return b"$-1\r\n" if v is None else b"$%d\r\n%s\r\n" % (len(v), v)
            if cmd == b"SET":
                if b"NX" in [x.upper() for x in args[3:]] and args[1] in d:
                    return b"$-1\r\n"
                d[args[1]] = args[2]
                return b"+OK\r\n"
            if cmd == b"DEL":
                return b":%d\r\n" % (1 if d.pop(args[1], None) is not None else 0)
        return b"-ERR unknown command\r\n"


def claim(cid, **kw):
    base = {"claim_id": cid, "member_id": "M1001", "ndc": "00000000101", "quantity": 30, "days_supply": 30, "date_of_service": 100}
    base.update(kw)
    return base


def replica(addr):
    return a.Adjudicator(a.load("members.json"), a.load("formulary.json"), [tuple(x) for x in a.load("prior_auths.json")], RedisStore(addr))


class SharedState(unittest.TestCase):
    def setUp(self):
        self.srv = FakeRedis()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addr = "127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_refill_seen_by_the_other_replica(self):
        r1, r2 = replica(self.addr), replica(self.addr)
        self.assertEqual(r1.adjudicate(claim("a1"))["status"], "paid")
        again = r2.adjudicate(claim("a2", date_of_service=105))
        self.assertEqual(again["reject_code"], "79", "a second replica must see the first fill")

    def test_same_claim_id_answered_once_across_replicas(self):
        r1, r2 = replica(self.addr), replica(self.addr)
        first = r1.adjudicate(claim("dup"))
        self.assertEqual(r2.adjudicate(claim("dup")), first)
        with self.assertRaises(a.ClaimIdReused):
            r2.adjudicate(claim("dup", member_id="M1003"))

    def test_one_claim_id_sent_twice_at_once_for_two_members_is_paid_once(self):
        reps, out = [replica(self.addr), replica(self.addr)], []

        def go(i):
            try:
                out.append(reps[i % 2].adjudicate(claim("race", member_id=("M1001", "M1002")[i % 2]))["status"])
            except a.ClaimIdReused:
                out.append("reused")

        ts = [threading.Thread(target=go, args=(i,)) for i in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual((out.count("paid"), out.count("reused")), (10, 10), out)

    def test_an_answer_saved_by_the_release_before_is_still_returned(self):
        r = replica(self.addr)
        old = {"claim_id": "old", "status": "paid", "tier": 1, "copay": 5.0}
        r.store.set_answer("old", old)
        self.assertEqual(r.adjudicate(claim("old")), old)

    def test_only_one_of_many_concurrent_claims_is_paid(self):
        reps = [replica(self.addr), replica(self.addr)]
        out = []

        def go(i):
            out.append(reps[i % 2].adjudicate(claim(f"c{i}"))["status"])

        ts = [threading.Thread(target=go, args=(i,)) for i in range(30)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(out.count("paid"), 1, out)

    def test_memory_replicas_do_not_share(self):
        m1, m2 = a.Adjudicator(a.load("members.json"), a.load("formulary.json")), a.Adjudicator(a.load("members.json"), a.load("formulary.json"))
        m1.adjudicate(claim("m1"))
        self.assertEqual(m2.adjudicate(claim("m2", date_of_service=105))["status"], "paid")

    def test_redis_down_means_no_answer_not_a_guess(self):
        self.tearDown()
        adj = replica(self.addr)
        with self.assertRaises(StoreError):
            adj.adjudicate(claim("x"))


def serve(adj, **kw):
    srv = a.Server(("127.0.0.1", 0), a.make_handler(adj, a.Metrics(), "json", out=io.StringIO(), **kw))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def post(url, body, headers=None):
    req = urllib.request.Request(url + "/claim", data=json.dumps(body).encode(), headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


class Http(unittest.TestCase):
    def test_store_failure_is_503(self):
        srv, url = serve(replica("127.0.0.1:1"))
        self.addCleanup(srv.shutdown)
        code, body = post(url, claim("z"))
        self.assertEqual(code, 503)
        self.assertIn("refill history unavailable", body["error"])

    def test_claims_with_no_answer_are_counted(self):
        def errors(url):
            with urllib.request.urlopen(url + "/metrics") as r:
                return [l for l in r.read().decode().splitlines() if l.startswith("claim_errors_total{")]

        srv, url = serve(replica("127.0.0.1:1"))
        self.addCleanup(srv.shutdown)
        self.assertEqual(errors(url), ['claim_errors_total{reason="store"} 0', 'claim_errors_total{reason="injected"} 0'])
        post(url, claim("z1"))
        post(url, claim("z2"))
        self.assertEqual(errors(url)[0], 'claim_errors_total{reason="store"} 2')
        srv2, url2 = serve(a.Adjudicator(a.load("members.json"), a.load("formulary.json")), fault_pct=100)
        self.addCleanup(srv2.shutdown)
        post(url2, claim("z3"))
        self.assertEqual(errors(url2), ['claim_errors_total{reason="store"} 0', 'claim_errors_total{reason="injected"} 1'])

    def test_caller_identity_comes_from_the_mesh_header(self):
        h = {"X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/claims/sa/adjudicator;Hash=ab;Subject="";URI=spiffe://cluster.local/ns/claims/sa/loadgen'}
        self.assertEqual(a.caller_identity(h), "spiffe://cluster.local/ns/claims/sa/loadgen")
        self.assertEqual(a.caller_identity({}), "")

    def test_fault_injection_returns_500_only_when_asked(self):
        adj = a.Adjudicator(a.load("members.json"), a.load("formulary.json"))
        srv, url = serve(adj, fault_pct=100)
        self.addCleanup(srv.shutdown)
        self.assertEqual(post(url, claim("f1"))[0], 500)
        srv2, url2 = serve(adj)
        self.addCleanup(srv2.shutdown)
        self.assertEqual(post(url2, claim("f2"))[0], 200)


class FakeHec(ThreadingHTTPServer):
    def __init__(self, fail_first=0):
        self.bodies, self.auth, self.fail = [], [], fail_first

        class H(BaseHTTPRequestHandler):
            def log_message(s, *x):
                pass

            def do_POST(s):
                n = int(s.headers["Content-Length"])
                body = s.rfile.read(n)
                if self.fail > 0:
                    self.fail -= 1
                    s.send_response(503)
                    s.send_header("Content-Length", "0")
                    s.end_headers()
                    return
                self.bodies.append(body)
                self.auth.append(s.headers.get("Authorization"))
                s.send_response(200)
                s.send_header("Content-Length", "0")
                s.end_headers()

        super().__init__(("127.0.0.1", 0), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Hec(unittest.TestCase):
    def test_events_arrive_as_hec_envelopes_with_the_token(self):
        srv = FakeHec()
        self.addCleanup(srv.shutdown)
        sink = HecSink("http://127.0.0.1:%d" % srv.server_address[1], "tok", flush_s=0.05)
        for i in range(3):
            sink.emit({"event": "claim", "claim_id": f"h{i}"})
        sink.close()
        self.assertEqual(sink.sent, 3)
        self.assertEqual(srv.auth[0], "Splunk tok")
        text = b"".join(srv.bodies).decode()
        self.assertEqual(text.count('"sourcetype": "_json"'), 3)
        self.assertIn('"claim_id": "h2"', text)

    def test_a_failing_endpoint_is_retried(self):
        srv = FakeHec(fail_first=2)
        self.addCleanup(srv.shutdown)
        sink = HecSink("http://127.0.0.1:%d" % srv.server_address[1], "t", flush_s=0.05)
        sink.emit({"event": "claim"})
        sink.close()
        self.assertEqual((sink.sent, sink.failed), (1, 0))

    def test_a_dead_endpoint_never_blocks_the_caller_and_overflow_is_counted(self):
        sink = HecSink("http://127.0.0.1:1", "t", max_queue=5, flush_s=5, retries=1)
        for i in range(50):
            sink.emit({"i": i})
        self.assertGreater(sink.dropped, 0)
        sink._stop.set()


if __name__ == "__main__":
    unittest.main()
