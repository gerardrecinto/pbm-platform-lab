"""Send log events to a Splunk HTTP Event Collector endpoint without ever blocking a claim.

Events go into a bounded queue. One thread batches them and posts to /services/collector/event.
If the endpoint is slow or down the queue fills and new events are dropped and counted, because a
claim must not wait on logging.
"""
import json
import queue
import threading
import time
import urllib.error
import urllib.request


class HecSink:
    def __init__(self, url, token, source="adjudicator", max_queue=10000, batch=50, flush_s=1.0, retries=3, timeout=3.0):
        self.url = url.rstrip("/") + "/services/collector/event"
        self.token, self.source = token, source
        self.q = queue.Queue(max_queue)
        self.batch, self.flush_s, self.retries, self.timeout = batch, flush_s, retries, timeout
        self.sent = self.failed = self.dropped = 0
        self._stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def emit(self, event):
        env = {"time": round(time.time(), 3), "sourcetype": "_json", "source": self.source, "event": event}
        try:
            self.q.put_nowait(env)
        except queue.Full:
            self.dropped += 1

    def _run(self):
        while not self._stop.is_set() or not self.q.empty():
            items = []
            try:
                items.append(self.q.get(timeout=self.flush_s))
            except queue.Empty:
                continue
            while len(items) < self.batch:
                try:
                    items.append(self.q.get_nowait())
                except queue.Empty:
                    break
            self._post(items)

    def _post(self, items):
        body = "".join(json.dumps(i, sort_keys=True) for i in items).encode()
        req = urllib.request.Request(self.url, data=body, method="POST", headers={"Authorization": "Splunk " + self.token})
        for attempt in range(self.retries):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    if r.status == 200:
                        self.sent += len(items)
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.2 * (attempt + 1))
        self.failed += len(items)

    def close(self):
        self._stop.set()
        self.t.join(timeout=5)
