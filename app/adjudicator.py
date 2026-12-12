"""Synthetic pharmacy claim adjudicator. Fake members, fake drugs, no real data.

POST /claim   adjudicate one claim, answers paid or rejected with an NCPDP style reject code
GET  /healthz liveness

Set API_TOKEN to require "Authorization: Bearer <token>" on POST /claim.
GET  /metrics Prometheus text format
"""
import hmac
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

# A small subset of NCPDP reject codes.
REJECTS = {
    "65": "Patient Is Not Covered",
    "70": "Product/Service Not Covered",
    "75": "Prior Authorization Required",
    "76": "Plan Limitations Exceeded",
    "79": "Refill Too Soon",
}
COPAY = {1: 5.00, 2: 20.00, 3: 45.00, 4: 90.00}


def load(name):
    with open(os.path.join(HERE, "data", name)) as f:
        return json.load(f)


class Adjudicator:
    def __init__(self, members, formulary, prior_auths=None):
        self.members = members
        self.formulary = formulary
        self.prior_auths = set(prior_auths or [])
        self.last_fill = {}
        self.seen = {}
        self.lock = threading.Lock()

    def adjudicate(self, claim):
        cid = claim.get("claim_id") or str(uuid.uuid4())
        with self.lock:
            if cid in self.seen:
                return self.seen[cid]
            result = self._decide(cid, claim)
            self.seen[cid] = result
            return result

    def _decide(self, cid, c):
        member = self.members.get(c.get("member_id"))
        drug = self.formulary.get(c.get("ndc"))
        if member is None or not member.get("active"):
            return self._reject(cid, "65")
        if drug is None or drug["tier"] == 0:
            return self._reject(cid, "70")
        if drug.get("pa_required") and (c["member_id"], c["ndc"]) not in self.prior_auths:
            return self._reject(cid, "75")
        qty, days = c.get("quantity", 0), c.get("days_supply", 0)
        if qty <= 0 or days <= 0 or qty > drug["max_qty_per_fill"]:
            return self._reject(cid, "76")
        key = (c["member_id"], c["ndc"])
        last = self.last_fill.get(key)
        if last is not None and c.get("date_of_service", 0) < last["date"] + int(last["days"] * 0.75):
            return self._reject(cid, "79")
        self.last_fill[key] = {"date": c.get("date_of_service", 0), "days": days}
        return {"claim_id": cid, "status": "paid", "tier": drug["tier"], "copay": COPAY[drug["tier"]]}

    @staticmethod
    def _reject(cid, code):
        return {"claim_id": cid, "status": "rejected", "reject_code": code, "reject_message": REJECTS[code]}


class Metrics:
    BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5)

    def __init__(self):
        self.lock = threading.Lock()
        self.counts = {}
        self.hist = [0] * (len(self.BUCKETS) + 1)
        self.sum = 0.0

    def observe(self, result, seconds):
        label = (result["status"], result.get("reject_code", ""))
        with self.lock:
            self.counts[label] = self.counts.get(label, 0) + 1
            self.sum += seconds
            for i, b in enumerate(self.BUCKETS):
                if seconds <= b:
                    self.hist[i] += 1
            self.hist[-1] += 1

    def render(self):
        out = ["# TYPE claims_total counter"]
        with self.lock:
            for (status, code), n in sorted(self.counts.items()):
                out.append(f'claims_total{{status="{status}",reject_code="{code}"}} {n}')
            out.append("# TYPE claim_duration_seconds histogram")
            for i, b in enumerate(self.BUCKETS):
                out.append(f'claim_duration_seconds_bucket{{le="{b}"}} {self.hist[i]}')
            out.append(f'claim_duration_seconds_bucket{{le="+Inf"}} {self.hist[-1]}')
            out.append(f"claim_duration_seconds_sum {self.sum:.6f}")
            out.append(f"claim_duration_seconds_count {self.hist[-1]}")
        return "\n".join(out) + "\n"


def log_line(fmt, event, **fields):
    """One JSON line per event. With LOG_FORMAT=hec the line is a Splunk HTTP Event Collector envelope."""
    body = {"event": event, **fields}
    if fmt == "hec":
        body = {"time": round(time.time(), 3), "sourcetype": "_json", "source": "adjudicator", "event": body}
    return json.dumps(body, sort_keys=True)


def make_handler(adj, metrics, log_fmt, out=sys.stdout, token=""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, payload, ctype="application/json"):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                return self._send(200, {"ok": True})
            if self.path == "/metrics":
                return self._send(200, metrics.render().encode(), "text/plain; version=0.0.4")
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/claim":
                return self._send(404, {"error": "not found"})
            if token and not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                return self._send(401, {"error": "missing or wrong bearer token"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                claim = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(claim, dict):
                    raise ValueError("body must be an object")
            except (ValueError, json.JSONDecodeError) as exc:
                return self._send(400, {"error": f"bad request: {exc}"})
            t0 = time.perf_counter()
            result = adj.adjudicate(claim)
            metrics.observe(result, time.perf_counter() - t0)
            # The log carries the outcome and a hashed-free claim id only. No member id, no drug.
            print(log_line(log_fmt, "claim", claim_id=result["claim_id"], status=result["status"],
                           reject_code=result.get("reject_code", "")), file=out, flush=True)
            self._send(200, result)

    return Handler


def main():
    adj = Adjudicator(load("members.json"), load("formulary.json"), [tuple(x) for x in load("prior_auths.json")])
    port = int(os.environ.get("PORT", "8080"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(adj, Metrics(), os.environ.get("LOG_FORMAT", "json"), token=os.environ.get("API_TOKEN", "")))
    srv.serve_forever()


if __name__ == "__main__":
    main()
