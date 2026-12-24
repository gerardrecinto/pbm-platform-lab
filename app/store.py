"""Where refill history and answered claim ids live.

MemoryStore is one process. RedisStore is shared, so any replica sees every fill and every
claim id that any other replica has already answered. It speaks the Redis protocol directly
over a socket so the app stays standard library only.
"""
import contextlib
import json
import socket
import threading
import time
import uuid


class StoreError(Exception):
    pass


class MemoryStore:
    def __init__(self):
        self._lock = threading.RLock()  # a decision holds two locks, and here both are this one
        self.fills = {}
        self.answers = {}

    @contextlib.contextmanager
    def lock(self, key):
        with self._lock:
            yield

    def get_fill(self, key):
        return self.fills.get(key)

    def set_fill(self, key, fill):
        self.fills[key] = fill

    def get_answer(self, cid):
        answer = self.answers.get(cid)
        return dict(answer) if answer else None

    def set_answer(self, cid, result):
        self.answers[cid] = result


class RedisStore:
    """Two replicas deciding refills for the same member and drug must not interleave, so every
    decision takes a short lock in Redis (SET NX PX). If Redis is unreachable the claim is not
    decided at all: paying without history would let a refill-too-soon claim through."""

    def __init__(self, addr, timeout=2.0, lock_ms=5000, wait_s=3.0):
        host, _, port = addr.partition(":")
        self.host, self.port = host, int(port or 6379)
        self.timeout, self.lock_ms, self.wait_s = timeout, lock_ms, wait_s
        self.local = threading.local()

    # -- protocol --
    def _conn(self):
        c = getattr(self.local, "c", None)
        if c is None:
            try:
                s = socket.create_connection((self.host, self.port), timeout=self.timeout)
            except OSError as exc:
                raise StoreError(f"cannot reach redis at {self.host}:{self.port}: {exc}") from exc
            c = self.local.c = (s, s.makefile("rb"))
        return c

    def _drop(self):
        c = getattr(self.local, "c", None)
        self.local.c = None
        if c:
            with contextlib.suppress(OSError):
                c[0].close()

    def _cmd(self, *args):
        for attempt in (0, 1):  # one retry on a stale pooled connection
            sock, rd = self._conn()
            try:
                out = b"*%d\r\n" % len(args)
                for a in args:
                    b = a if isinstance(a, bytes) else str(a).encode()
                    out += b"$%d\r\n%s\r\n" % (len(b), b)
                sock.sendall(out)
                return self._read(rd)
            except (OSError, ConnectionError) as exc:
                self._drop()
                if attempt:
                    raise StoreError(f"redis connection failed: {exc}") from exc

    def _read(self, rd):
        line = rd.readline()
        if not line:
            raise ConnectionError("closed")
        kind, rest = line[:1], line[1:-2]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise StoreError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = rd.read(n + 2)[:-2]
            return data
        raise StoreError(f"unexpected reply {line!r}")

    # -- store api --
    @contextlib.contextmanager
    def lock(self, key):
        name, token = f"lock:{key}", uuid.uuid4().hex
        deadline = time.monotonic() + self.wait_s
        while self._cmd("SET", name, token, "NX", "PX", self.lock_ms) is None:
            if time.monotonic() > deadline:
                raise StoreError(f"timed out waiting for the lock on {key}")
            time.sleep(0.005)
        try:
            yield
        finally:
            with contextlib.suppress(StoreError):
                if (self._cmd("GET", name) or b"").decode() == token:
                    self._cmd("DEL", name)

    def get_fill(self, key):
        v = self._cmd("GET", f"fill:{key}")
        return json.loads(v) if v else None

    def set_fill(self, key, fill):
        self._cmd("SET", f"fill:{key}", json.dumps(fill))

    def get_answer(self, cid):
        v = self._cmd("GET", f"claim:{cid}")
        return json.loads(v) if v else None

    def set_answer(self, cid, result):
        self._cmd("SET", f"claim:{cid}", json.dumps(result), "EX", 86400)
