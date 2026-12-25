"""Synthetic pharmacy claim adjudicator. Fake members, fake drugs, no real data.

POST /claim   adjudicate one claim, answers paid or rejected with an NCPDP style reject code
GET  /healthz liveness

Set API_TOKEN to require "Authorization: Bearer <token>" on POST /claim.
GET  /metrics Prometheus text format

Environment: REDIS_ADDR=host:port shares refill history between replicas. HEC_URL and HEC_TOKEN
send each claim log to a Splunk HEC endpoint. RELEASE labels logs and /healthz. FAULT_PCT makes
that percent of claims answer 500, so a canary can be shown failing. DRAIN_SECONDS keeps answering
that long after SIGTERM, while the Service stops sending new claims here.
"""
import errno
import hashlib
import hmac
import json
import os
import random
import re
import signal
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hec import HecSink
from store import MemoryStore, RedisStore, StoreError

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


class ClaimIdReused(Exception):
    pass


def fingerprint(c):
    """The same for two sends of one claim, different when any field that decides it changed."""
    numbers = [float(c.get(k) or 0) for k in ("quantity", "days_supply", "date_of_service")]
    return hashlib.sha256(json.dumps([c.get("member_id"), c.get("ndc"), *numbers]).encode()).hexdigest()


class Adjudicator:
    def __init__(self, members, formulary, prior_auths=None, store=None):
        self.members = members
        self.formulary = formulary
        self.prior_auths = set(prior_auths or [])
        self.store = store or MemoryStore()

    def adjudicate(self, claim):
        cid = claim.get("claim_id") or str(uuid.uuid4())
        print_of_claim = fingerprint(claim)
        # One decision at a time per claim id, and per member and drug, across every replica when the
        # store is shared. Always in this order, so two claims cannot wait on each other.
        with self.store.lock(f"id:{cid}"), self.store.lock(f"{claim.get('member_id')}:{claim.get('ndc')}"):
            seen = self.store.get_answer(cid)
            if seen is not None:
                # An answer saved by an older release has no fingerprint. It is returned as before.
                if seen.pop("claim_sha256", print_of_claim) != print_of_claim:
                    raise ClaimIdReused(f"claim_id {cid} was already used for a different claim")
                return seen
            result = self._decide(cid, claim)
            self.store.set_answer(cid, dict(result, claim_sha256=print_of_claim))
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
        last = self.store.get_fill(f"{key[0]}:{key[1]}")
        if last is not None and c.get("date_of_service", 0) < last["date"] + int(last["days"] * 0.75):
            return self._reject(cid, "79")
        self.store.set_fill(f"{key[0]}:{key[1]}", {"date": c.get("date_of_service", 0), "days": days})
        return {"claim_id": cid, "status": "paid", "tier": drug["tier"], "copay": COPAY[drug["tier"]]}

    @staticmethod
    def _reject(cid, code):
        return {"claim_id": cid, "status": "rejected", "reject_code": code, "reject_message": REJECTS[code]}


class Metrics:
    BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5)

    def __init__(self, hec=None):
        self.hec = hec
        self.lock = threading.Lock()
        self.counts = {}
        # Claims that got a 5xx instead of an answer. Always shown, so an alert has a zero to rise from.
        self.errors = {"store": 0, "injected": 0}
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

    def failed(self, reason):
        with self.lock:
            self.errors[reason] += 1

    def render(self):
        out = ["# TYPE claims_total counter"]
        with self.lock:
            for (status, code), n in sorted(self.counts.items()):
                out.append(f'claims_total{{status="{status}",reject_code="{code}"}} {n}')
            out.append("# TYPE claim_errors_total counter")
            for reason, n in self.errors.items():
                out.append(f'claim_errors_total{{reason="{reason}"}} {n}')
            out.append("# TYPE claim_duration_seconds histogram")
            for i, b in enumerate(self.BUCKETS):
                out.append(f'claim_duration_seconds_bucket{{le="{b}"}} {self.hist[i]}')
            out.append(f'claim_duration_seconds_bucket{{le="+Inf"}} {self.hist[-1]}')
            out.append(f"claim_duration_seconds_sum {self.sum:.6f}")
            out.append(f"claim_duration_seconds_count {self.hist[-1]}")
        if self.hec:
            out.append("# TYPE hec_events_total counter")
            out.append(f'hec_events_total{{result="sent"}} {self.hec.sent}')
            out.append(f'hec_events_total{{result="failed"}} {self.hec.failed}')
            out.append(f'hec_events_total{{result="dropped"}} {self.hec.dropped}')
        return "\n".join(out) + "\n"


def log_line(fmt, event, **fields):
    """One JSON line per event. With LOG_FORMAT=hec the line is a Splunk HTTP Event Collector envelope."""
    body = {"event": event, **fields}
    if fmt == "hec":
        body = {"time": round(time.time(), 3), "sourcetype": "_json", "source": "adjudicator", "event": body}
    return json.dumps(body, sort_keys=True)


SPIFFE = re.compile(r"URI=(spiffe://[^;,\s]+)")


def caller_identity(headers):
    """Who the mesh says is calling. Envoy puts the verified client certificate identity in
    X-Forwarded-Client-Cert after the mTLS handshake. Outside a mesh the header is absent."""
    m = SPIFFE.search(headers.get("X-Forwarded-Client-Cert", ""))
    return m.group(1) if m else ""


MAX_NUMBER = 10**12
MAX_BODY = 64 * 1024  # a claim is a few hundred bytes


def claim_problem(claim):
    """What is wrong with the shape of a claim, or "" when it can be decided. A claim that
    cannot be read is the sender's error, not a coverage answer."""
    for name in ("member_id", "ndc"):
        if not isinstance(claim.get(name), str) or not claim[name]:
            return f"{name} is required and must be a non-empty string"
    for name in ("quantity", "days_supply", "date_of_service"):
        value = claim.get(name, 0 if name == "date_of_service" else None)
        # NaN compares false with everything, so it would slip past every limit. The bound
        # also shuts out infinity and integers too large to do date arithmetic on.
        if type(value) not in (int, float) or not -MAX_NUMBER <= value <= MAX_NUMBER:
            return f"{name} must be a number"
    if not isinstance(claim.get("claim_id", ""), str):
        return "claim_id must be a string"
    return ""


def make_handler(adj, metrics, log_fmt, out=sys.stdout, token="", hec=None, release="", fault_pct=0.0):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds without a byte before a slow or silent sender is dropped

        def log_message(self, *a):
            pass

        def _send(self, code, payload, ctype="application/json"):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _refuse(self, code, message):
            """Answer without using the body. Closing while it is still arriving resets the
            connection and the sender never sees the answer, so take in a bounded part of it."""
            self._send(code, {"error": message})
            stop = time.monotonic() + 2
            left = 1024 * 1024
            try:
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.settimeout(1)
                while left > 0 and time.monotonic() < stop:
                    part = self.rfile.read1(65536)
                    if not part:
                        break
                    left -= len(part)
            except OSError:
                pass

        def do_GET(self):
            if self.path == "/healthz":
                return self._send(200, {"ok": True, "release": release})
            if self.path == "/metrics":
                return self._send(200, metrics.render().encode(), "text/plain; version=0.0.4")
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/claim":
                return self._refuse(404, "not found")
            # Compared as bytes: compare_digest refuses text that is not ASCII. Headers arrive as latin-1.
            sent = self.headers.get("Authorization", "").encode("latin-1", "replace")
            if token and not hmac.compare_digest(sent, b"Bearer " + token.encode()):
                return self._refuse(401, "missing or wrong bearer token")
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n < 0:
                    raise ValueError("Content-Length cannot be negative")
                if n > MAX_BODY:
                    return self._refuse(413, f"a claim can be at most {MAX_BODY} bytes")
                claim = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(claim, dict):
                    raise ValueError("body must be an object")
                if claim_problem(claim):
                    raise ValueError(claim_problem(claim))
            except RecursionError:
                return self._send(400, {"error": "bad request: nested too deep"})
            except ValueError as exc:
                return self._send(400, {"error": f"bad request: {exc}"})
            if fault_pct and random.random() * 100 < fault_pct:
                metrics.failed("injected")
                return self._send(500, {"error": "injected fault for the canary demo"})
            t0 = time.perf_counter()
            try:
                result = adj.adjudicate(claim)
            except ClaimIdReused as exc:
                return self._send(409, {"error": str(exc)})
            except StoreError as exc:
                metrics.failed("store")
                # Without shared history a refill check is a guess, so do not answer.
                return self._send(503, {"error": f"refill history unavailable: {exc}"})
            metrics.observe(result, time.perf_counter() - t0)
            # The log carries the outcome, the release and the verified caller. No member id, no drug.
            fields = dict(claim_id=result["claim_id"], status=result["status"], reject_code=result.get("reject_code", ""),
                          release=release, caller=caller_identity(self.headers))
            print(log_line(log_fmt, "claim", **fields), file=out, flush=True)
            if hec:
                hec.emit({"event": "claim", **fields})
            self._send(200, result)

    return Handler


class Server(ThreadingHTTPServer):
    request_queue_size = 128  # Python's default of 5 resets callers when claims arrive in a burst
    daemon_threads = False    # so server_close waits for the claims being answered


def stop_on_sigterm(srv, drain):
    """As PID 1 in a container the process ignores SIGTERM unless it asks for it, so every rollout
    would wait out the grace period and then lose the log events still in the queue."""
    def stop():
        time.sleep(drain)
        srv.shutdown()

    # shutdown() waits for serve_forever, which runs in the thread the signal interrupts.
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=stop, daemon=True).start())


def main():
    env = os.environ
    store = RedisStore(env["REDIS_ADDR"]) if env.get("REDIS_ADDR") else MemoryStore()
    adj = Adjudicator(load("members.json"), load("formulary.json"), [tuple(x) for x in load("prior_auths.json")], store)
    hec = HecSink(env["HEC_URL"], env.get("HEC_TOKEN", "")) if env.get("HEC_URL") else None
    port = int(env.get("PORT", "8080"))
    handler = make_handler(adj, Metrics(hec), env.get("LOG_FORMAT", "json"), token=env.get("API_TOKEN", ""), hec=hec,
                           release=env.get("RELEASE", ""), fault_pct=float(env.get("FAULT_PCT", "0")))
    try:
        srv = Server(("0.0.0.0", port), handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"Port {port} is already in use. Pick another one, for example: "
                 f"PORT={port + 1} python3 app/adjudicator.py (then use that port in the curl command).")
    stop_on_sigterm(srv, float(env.get("DRAIN_SECONDS", "0")))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if hec:
            hec.close()


if __name__ == "__main__":
    main()
