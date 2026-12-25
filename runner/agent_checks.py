"""
How often the agent ran the full Gate 2 checks in a build stage: the "build attempts to green".

The Gate 2 sandbox counts (check_server.py, GET /checks/<caller>), never the agent. Only the agent's calls carry a caller
(CHECK_CALLER, the stage's request_id), so the runner's own check at the end is not in the count. The runner reads the count every
few seconds while the agent works and keeps it in the job file, so it outlives an interruption of the stage.
"""
import json
import threading
import urllib.parse
import urllib.request

CALLER = "CHECK_CALLER"          # the environment variable check.py passes on to the sandbox
EVERY = 3                        # seconds; the sandbox counts a check when it starts, and one takes longer than this


class Watch:
    """with Watch(job, url, keep): the agent works. Afterwards job["agent_checks"] is the number for the whole stage so far, or None
    when it is not known. keep(job, agent_checks=…, agent_checks_seen=…) saves it."""

    def __init__(self, job, url, keep):
        self.job, self.url, self.keep, self.done = job, url, keep, threading.Event()
        self.caller = job["request"]["request_id"]

    def read(self):
        """Asks the sandbox. A sandbox that started again counts from zero, so what each one said is added up."""
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))        # an internal address: no proxy
            with opener.open(f"{self.url.rstrip('/')}/checks/{urllib.parse.quote(self.caller, safe='')}", timeout=5) as r:
                answer = json.loads(r.read())
            started, full = str(answer["started"]), int(answer["full"])
        except Exception:                                    # never a reason to stop a build
            return False
        seen = self.job.get("agent_checks_seen") or {}
        seen = {**seen, started: max(full, seen.get(started, 0))}
        total = sum(seen.values())
        if (total, seen) != (self.job.get("agent_checks"), self.job.get("agent_checks_seen")):
            self.keep(self.job, agent_checks=total, agent_checks_seen=seen)
        return True

    def watch(self):
        while not self.done.wait(EVERY):
            self.read()

    def __enter__(self):
        if not self.read():
            self.keep(self.job, agent_checks=None)
        self.thread = threading.Thread(target=self.watch, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join(10)
        if not self.read() and not self.read():
            self.keep(self.job, agent_checks=None)           # what was counted last may be too low
