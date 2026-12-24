import io
import json
import os
import socket
import subprocess
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import adjudicator as a


def new():
    return a.Adjudicator(a.load("members.json"), a.load("formulary.json"), [tuple(x) for x in a.load("prior_auths.json")])


def claim(**kw):
    base = {"member_id": "M1001", "ndc": "00000000101", "quantity": 30, "days_supply": 30, "date_of_service": 100}
    base.update(kw)
    return base


class Rules(unittest.TestCase):
    def test_paid_with_tier_copay(self):
        r = new().adjudicate(claim())
        self.assertEqual((r["status"], r["tier"], r["copay"]), ("paid", 1, 5.0))

    def test_inactive_member_65(self):
        self.assertEqual(new().adjudicate(claim(member_id="M1003"))["reject_code"], "65")

    def test_unknown_member_65(self):
        self.assertEqual(new().adjudicate(claim(member_id="nope"))["reject_code"], "65")

    def test_excluded_and_unknown_drug_70(self):
        self.assertEqual(new().adjudicate(claim(ndc="00000000505"))["reject_code"], "70")
        self.assertEqual(new().adjudicate(claim(ndc="99999999999"))["reject_code"], "70")

    def test_prior_auth_75_then_paid_when_on_file(self):
        self.assertEqual(new().adjudicate(claim(ndc="00000000404", quantity=4))["reject_code"], "75")
        self.assertEqual(new().adjudicate(claim(member_id="M1002", ndc="00000000404", quantity=4))["status"], "paid")

    def test_quantity_limit_76(self):
        self.assertEqual(new().adjudicate(claim(ndc="00000000202", quantity=31))["reject_code"], "76")
        self.assertEqual(new().adjudicate(claim(quantity=0))["reject_code"], "76")

    def test_refill_too_soon_79_then_ok_after_75_percent(self):
        adj = new()
        self.assertEqual(adj.adjudicate(claim(claim_id="a", date_of_service=100))["status"], "paid")
        self.assertEqual(adj.adjudicate(claim(claim_id="b", date_of_service=110))["reject_code"], "79")
        self.assertEqual(adj.adjudicate(claim(claim_id="c", date_of_service=123))["status"], "paid")

    def test_same_claim_id_returns_same_answer_and_does_not_refill(self):
        adj = new()
        first = adj.adjudicate(claim(claim_id="x"))
        self.assertEqual(first, {"claim_id": "x", "status": "paid", "tier": 1, "copay": 5.0})
        for _ in range(3):
            self.assertEqual(adj.adjudicate(claim(claim_id="x")), first)
        self.assertEqual(adj.adjudicate(claim(claim_id="x", quantity=30.0)), first)

    def test_a_claim_id_cannot_carry_its_answer_to_another_claim(self):
        adj = new()
        self.assertEqual(adj.adjudicate(claim(claim_id="x"))["status"], "paid")
        for other in ({"member_id": "M1003"}, {"ndc": "00000000505"}, {"quantity": 90000}, {"days_supply": 1},
                      {"date_of_service": 101}):
            with self.subTest(other), self.assertRaises(a.ClaimIdReused):
                adj.adjudicate(claim(claim_id="x", **other))

    def test_concurrent_claims_pay_a_refill_once(self):
        adj, out = new(), []
        def go(i):
            out.append(adj.adjudicate(claim(claim_id=f"c{i}", date_of_service=100))["status"])
        ts = [threading.Thread(target=go, args=(i,)) for i in range(20)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(out.count("paid"), 1)


class Http(unittest.TestCase):
    def setUp(self):
        self.log = io.StringIO()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), a.make_handler(new(), a.Metrics(), "hec", self.log))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()

    def post(self, body):
        req = urllib.request.Request(self.base + "/claim", data=body, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_claim_metrics_and_hec_log_without_member_or_drug(self):
        self.assertEqual(self.post(json.dumps(claim()).encode())[1]["status"], "paid")
        self.assertEqual(self.post(json.dumps(claim(member_id="M1003")).encode())[1]["reject_code"], "65")
        text = urllib.request.urlopen(self.base + "/metrics").read().decode()
        self.assertIn('claims_total{status="paid",reject_code=""} 1', text)
        self.assertIn('claims_total{status="rejected",reject_code="65"} 1', text)
        lines = [json.loads(l) for l in self.log.getvalue().splitlines()]
        self.assertEqual(lines[0]["sourcetype"], "_json")
        self.assertEqual(lines[0]["event"]["event"], "claim")
        raw = self.log.getvalue()
        self.assertNotIn("M1001", raw)
        self.assertNotIn("00000000101", raw)

    def test_missing_or_mistyped_fields_are_400_and_named(self):
        for field, value in [("member_id", None), ("member_id", ["x"]), ("ndc", ""), ("quantity", "30"),
                             ("quantity", True), ("days_supply", None), ("date_of_service", "today"),
                             ("claim_id", ["x"])]:
            body = claim(**{field: value})
            if value is None:
                del body[field]
            status, answer = self.post(json.dumps(body).encode())
            self.assertEqual(status, 400, (field, value, answer))
            self.assertIn(field, answer["error"])

    def test_numbers_that_are_not_finite_cannot_skip_the_refill_rule(self):
        self.assertEqual(self.post(json.dumps(claim(date_of_service=100)).encode())[1]["status"], "paid")
        for field in ("quantity", "days_supply", "date_of_service"):
            for value in (float("nan"), float("inf"), float("-inf"), 10**400):
                status, answer = self.post(json.dumps(claim(**{field: value})).encode())
                self.assertEqual(status, 400, (field, value, answer))
                self.assertIn(field, answer["error"])

    def test_a_reused_claim_id_is_409_and_says_so(self):
        self.assertEqual(self.post(json.dumps(claim(claim_id="r1")).encode())[0], 200)
        code, body = self.post(json.dumps(claim(claim_id="r1", member_id="M1003")).encode())
        self.assertEqual((code, body), (409, {"error": "claim_id r1 was already used for a different claim"}))

    def raw(self, length, body=b""):
        with socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=5) as s:
            s.sendall(b"POST /claim HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % length + body)
            return int(s.makefile("rb").readline().split()[1])

    def test_sizes_that_cannot_be_a_claim_get_an_answer(self):
        self.assertEqual(self.raw(-1), 400)
        self.assertEqual(self.raw(5_000_000_000), 413)
        self.assertEqual(self.post(b"[" * 60_000)[0], 400)
        for _ in range(5):
            self.assertEqual(self.post(b"[" * 900_000)[0], 413)
        self.assertEqual(self.post(json.dumps(claim()).encode())[0], 200)

    def test_bad_body_is_400_and_unknown_path_404(self):
        self.assertEqual(self.post(b"not json")[0], 400)
        self.assertEqual(self.post(b"[1]")[0], 400)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.base + "/nope")
        self.assertEqual(e.exception.code, 404)


class Token(unittest.TestCase):
    def test_claim_needs_the_bearer_token_when_one_is_set(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), a.make_handler(new(), a.Metrics(), "json", io.StringIO(), token="s3cret"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}/claim"
        body = json.dumps(claim()).encode()
        def call(auth):
            req = urllib.request.Request(url, data=body, method="POST", headers={"Authorization": auth} if auth else {})
            # "caf\u00e9" is a wrong token, not a reason to drop the connection.
            try:
                return urllib.request.urlopen(req).status
            except urllib.error.HTTPError as e:
                return e.code
        try:
            self.assertEqual([call(""), call("Bearer nope"), call("Bearer caf\u00e9"), call("Bearer s3cret")], [401, 401, 401, 200])
        finally:
            srv.shutdown()


class Startup(unittest.TestCase):
    def test_busy_port_says_how_to_pick_another(self):
        with socket.socket() as taken:
            taken.bind(("0.0.0.0", 0))
            taken.listen()
            port = str(taken.getsockname()[1])
            server = os.path.join(a.HERE, "adjudicator.py")
            r = subprocess.run([sys.executable, server], env={**os.environ, "PORT": port},
                               capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"Port {port} is already in use", r.stderr)
        self.assertIn("PORT=", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
