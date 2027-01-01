"""Run the two-arm Relay reply recovery protocol against a pinned, clean checkout."""
import argparse
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from uuid import NAMESPACE_URL, uuid5

from relay_restart_admission import MemorySampler, psutil, quantiles

HEAD = "338b4f230733278460781b2b05c9b0b368d75ca5"
TARGET = {"request_id": "f80562ff491d4b92b39aa4ef805fb543", "model": "deepseek",
          "revision": 0, "prompt": "target reply persistence", "context": "prompt"}
BOOT = """
from dataclasses import replace
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import providers, relay
spec = providers.MODELS['deepseek']
providers.MODELS['deepseek'] = replace(spec, endpoint=sys.argv.pop(1))
os.environ[spec.key_env] = 'loopback-fixture'
relay.main()
"""
now = time.perf_counter_ns
MIB = 1024 ** 2


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class Arm:
    max_provider_arrivals = 3

    def worker_bootstrap(self, epoch):
        return BOOT

    def __init__(self, arm, repo, work):
        self.arm, self.repo, self.work = arm, repo, work
        self.db = work / "relay.sqlite"
        self.trace = dict(arm=arm, target={"body": TARGET}, api=[], provider=[], processes=[],
                          locks=[], observations=[], epochs=[], rss=[])
        self.start = now()
        self.sampler = MemorySampler()
        self.sample_index = 0
        self.events = [Event() for _ in range(3)]
        self.arrival_lock = Lock()
        self.errors = []
        self.backup_ns = 0

    def check(self):
        require(now() - self.start < 120 * 10**9, "120-second arm limit")
        rows = self.sampler.rows[self.sample_index:]
        self.sample_index += len(rows)
        require(all(r[1] + (r[3] or 0) <= 512 * MIB for r in rows), "512 MiB sampled RSS limit")
        require(not self.errors, str(self.errors))

    def wait(self, predicate, message, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.check()
            result = predicate()
            if result:
                return result
            time.sleep(0.02)
        raise TimeoutError(message)

    def handler(self):
        owner = self

        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    raw = self.rfile.read(int(self.headers["Content-Length"]))
                    require(self.path == "/chat/completions", "unexpected provider route")
                    with owner.arrival_lock:
                        ordinal = len(owner.trace["provider"]) + 1
                        require(ordinal <= owner.max_provider_arrivals, "provider arrival limit")
                        entry = dict(ordinal=ordinal, path=self.path, received_ns=now(),
                                     request_raw=raw.decode(), request_sha256=hashlib.sha256(raw).hexdigest())
                        owner.trace["provider"].append(entry)
                    require(owner.events[ordinal-1].wait(15), "provider reply gate timed out")
                    reply = {"choices": [{"message": {"content": f"receipt-{ordinal}"}, "finish_reason": "stop"}]}
                    response = json.dumps(reply).encode()
                    entry["response_raw"] = response.decode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response)))
                    self.end_headers()
                    self.wfile.write(response)
                    self.wfile.flush()
                    entry.update(sent_ns=now(), write="returned")
                except Exception as exc:
                    owner.errors.append(repr(exc))

        return Peer

    @contextmanager
    def process(self, epoch, port):
        self.check()
        endpoint = f"http://127.0.0.1:{port}/chat/completions"
        args = [sys.executable, "-I", "-B", "-u", "-c", self.worker_bootstrap(epoch), str(self.repo), endpoint,
                "--db", str(self.db), "--port", "0"]
        log = self.work/f"stderr-{epoch}.log"
        startup = self.work/f"stdout-{epoch}.log"
        env = {k: v for k, v in os.environ.items() if k.lower() not in
               {"http_proxy", "https_proxy", "all_proxy", "deepseek_api_key", "moonshot_api_key", "minimax_api_key"}}
        env["NO_PROXY"] = "*"
        start = now()
        with startup.open("wb") as stdout, log.open("wb") as stderr:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                    env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            row = dict(epoch=epoch, pid=proc.pid, start_ns=start, forced_kill=False, cleanup=False)
            self.trace["processes"].append(row)
            self.epoch, self.pid, self.stderr = epoch, proc.pid, log
            self.sampler.relay_pid = proc.pid
            try:
                def advertised():
                    require(proc.poll() is None, f"Relay exited during startup; inspect {log.name}")
                    return re.search(rb"Relay: http://127\.0\.0\.1:(\d+)/\r?\n", startup.read_bytes())
                match = self.wait(advertised, "Relay did not publish a port")
                self.port = int(match[1])
                row["ready_ns"] = now()
                yield
            finally:
                running = proc.poll() is None
                row.update(kill_ns=now(), forced_kill=running and epoch < 3, cleanup=epoch == 3)
                if running:
                    proc.kill()
                row.update(exit_code=proc.wait(timeout=5), exit_ns=now())
                self.sampler.relay_pid = None

    def api(self, label, path, payload=None, expected=200):
        self.check()
        raw = "" if payload is None else json.dumps(payload)
        method = "GET" if payload is None else "POST"
        row = dict(label=label, epoch=self.epoch, pid=self.pid, method=method, path=path,
                   request_raw=raw, start_ns=now())
        self.trace["api"].append(row)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request(method, path, None if payload is None else raw.encode(),
                           headers={"Content-Type": "application/json"})
            response = client.getresponse()
            body = response.read().decode("utf-8")
            row.update(status=response.status, response_raw=body, end_ns=now())
        require(row["status"] == expected, f"{label} returned {row['status']}: {body}")
        return json.loads(body)

    def next_call(self, ordinal, lock):
        jobs = self.trace["provider"]
        self.wait(lambda: len(jobs) == ordinal, f"provider call {ordinal} did not arrive")
        with closing(sqlite3.connect(self.db, timeout=5)) as writer:
            if lock:
                writer.execute("BEGIN IMMEDIATE")
                row = dict(epoch=self.epoch, attempt=ordinal, acquired_ns=now())
                self.trace["locks"].append(row)
                if self.arm == "control":
                    writer.rollback()
                    row["released_ns"] = now()
            self.events[ordinal-1].set()
            self.wait(lambda: jobs[ordinal-1].get("write"), "peer did not write the reply")
            if lock and self.arm == "blocked":
                def worker_failed():
                    text = self.stderr.read_bytes()
                    return (b"in run_turn" in text and b"in transaction" in text
                            and b"sqlite3.OperationalError: database is locked" in text)
                self.wait(worker_failed, "native terminal SQLite timeout not observed")
                row["traceback_ns"] = now()
                writer.rollback()
                row["released_ns"] = now()

    def checkpoint(self, name, turn_state, attempt):
        result = self.api(name, self.target_path)
        target = result["turns"][0]
        require(len(result["turns"]) == 1 and target["id"] == self.turn_id, "target identity drift")
        path = self.work/(name + ".sqlite")
        start = now()
        with closing(sqlite3.connect(self.db)) as source, closing(sqlite3.connect(path)) as dest:
            source.backup(dest, pages=8, progress=lambda *_: self.check(), sleep=.02)
        self.backup_ns += now() - start
        self.trace["observations"].append(dict(label=name, epoch=self.epoch, backup=path.name,
                                              target=target, provider_count=len(self.trace["provider"]),
                                              observed_ns=now()))
        require((target["state"], target["attempt"]) == (turn_state, attempt), f"{name}: {target}")
        require(target["reply"] == (f"receipt-{attempt}" if turn_state == "done" else None), name)

    def demo(self, epoch):
        previous = self.api("demo-before", self.demo_path)
        prompt = f"demo-{epoch}"
        payload = {"request_id": uuid5(NAMESPACE_URL, prompt).hex, "prompt": prompt, "model": "demo",
                   "context": "prompt", "revision": previous["revision"]}
        result = self.api("demo-send", self.demo_path+"/turns", payload, 202)

        def complete():
            turn = self.api("demo-read", self.demo_path)["turns"][-1]
            return turn["id"] == result["id"] and turn["state"] == "done"
        self.wait(complete, "independent demo did not finish")

    def workload(self, server_port):
        for epoch in (1, 2, 3):
            with self.process(epoch, server_port):
                row = dict(epoch=epoch, began_ns=now())
                self.trace["epochs"].append(row)
                if epoch == 1:
                    target = self.api("create-target", "/api/sessions", {}, 201)["id"]
                    demo = self.api("create-demo", "/api/sessions", {}, 201)["id"]
                    self.target_path, self.demo_path = "/api/sessions/"+target, "/api/sessions/"+demo
                    row["submit_ns"] = now()
                    detail = self.api("target", self.target_path+"/turns", TARGET, 202)
                    self.turn_id = detail["id"]
                    self.trace["target"].update(session_id=target, turn_id=self.turn_id)
                    self.trace["demo_session"] = demo
                else:
                    previous = epoch - 1 if self.arm == "blocked" else 1
                    # Give any automatic recovery dispatch a fixed opportunity to reach the peer.
                    time.sleep(1)
                    self.checkpoint(f"post-reopen-{epoch}", "failed" if self.arm == "blocked" else "done", previous)
                    row["recovery_observed_ns"] = now()
                    row["submit_ns"] = now()
                    replay = self.api("replay", self.target_path+"/turns", TARGET, 202)
                    require(replay["id"] == self.turn_id, "original request allocated another turn")
                    route = f"{self.target_path}/turns/{self.turn_id}/retry"
                    self.api("retry-stale", route, {"attempt": previous-1, "confirm_retry": True}, 409)
                    self.api("retry-unconfirmed", route, {"attempt": previous}, 409)
                    require(len(self.trace["provider"]) == previous, "unexpected replay or recovery dispatch")
                    if self.arm == "blocked":
                        retry = self.api("retry-confirmed", route, {"attempt": previous, "confirm_retry": True}, 202)
                        require(retry["id"] == self.turn_id, "retry changed the target identity")
                if self.arm == "blocked" or epoch == 1:
                    self.next_call(epoch, lock=epoch < 3)
                # Settle before checking if the worker repaired its own terminal write.
                time.sleep(1)
                expected = "pending" if self.arm == "blocked" and epoch < 3 else "done"
                observed = self.api("settled-target", self.target_path)["turns"][0]
                row["settled_ns"] = now()
                require(observed["state"] == expected, f"settled target was {observed}")
                self.demo(epoch)
                name = f"pre-kill-{epoch}" if epoch < 3 else "final"
                self.checkpoint(name, expected, epoch if self.arm == "blocked" else 1)
                row["finished_ns"] = now()
                self.check()
        jobs = self.trace["provider"]
        require(len(jobs) == (3 if self.arm == "blocked" else 1), "unexpected provider count")
        require(len({j["request_sha256"] for j in jobs}) == 1, "provider request changed on retry")
        require(len({r["pid"] for r in self.trace["processes"]}) == 3, "expected three distinct PIDs")
        require(all(r["forced_kill"] and r["exit_code"] != 0 for r in self.trace["processes"][:2]),
                "a planned kill/reopen did not terminate a running process")
        seen_pids = {r[2] for r in self.sampler.rows if r[3] is not None}
        require(all(p["pid"] in seen_pids for p in self.trace["processes"]), "missing a Relay RSS sample")

    def run(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        service = Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        observer = Thread(target=self.sampler.run)
        metrics = {"completed": False}
        service.start()
        observer.start()
        try:
            self.workload(server.server_port)
            self.check()
            metrics["completed"] = True
        except BaseException as exc:
            metrics["error"] = repr(exc)
            raise
        finally:
            for event in self.events:
                event.set()
            self.sampler.stop.set()
            observer.join(timeout=2)
            server.shutdown()
            service.join(timeout=2)
            server.server_close()
            self.trace["rss"] = self.sampler.rows
            self.trace["provider_errors"] = self.errors
            elapsed = (now()-self.start)/1e9
            measured = [r for r in self.trace["api"] if "end_ns" in r]
            jobs = self.trace["provider"]
            durations = [(r["end_ns"]-r["start_ns"])/1e6 for r in measured]
            peak = max((r[1]+(r[3] or 0) for r in self.sampler.rows), default=0)
            metrics.update(wall_s=elapsed, useful_target_turns_per_s=(1/elapsed if metrics["completed"] else None),
                           api_latency=quantiles(durations) if durations else None,
                           api_latency_scope="all completed public HTTP operations, including observation GETs",
                           sample_max_combined_rss_bytes=peak, sampler_cpu_ms=self.sampler.cpu_ns/1e6,
                           backup_wall_ms=self.backup_ns/1e6,
                           http_body_bytes={"relay_received":sum(len(r["request_raw"].encode()) for r in measured),
                                            "relay_sent":sum(len(r["response_raw"].encode()) for r in measured),
                                            "provider_received":sum(len(j["request_raw"].encode()) for j in jobs),
                                            "provider_sent":sum(len(j["response_raw"].encode()) for j in jobs if j.get("write") == "returned")})
            start = now()
            save(self.work/"trace.json", self.trace)
            metrics["trace_write_ms"] = (now()-start)/1e6
            save(self.work/"metrics.json", metrics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    repo = args.checkout.resolve()
    require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == HEAD, "wrong Relay revision")
    require(not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo), "dirty Relay checkout")
    args.output.mkdir()
    save(args.output/"environment.json", dict(relay=HEAD, python=sys.version, platform=platform.platform(),
                                              psutil=psutil.__version__, sqlite=sqlite3.sqlite_version))
    for arm in ("control", "blocked"):
        work = args.output/arm
        work.mkdir()
        Arm(arm, repo, work).run()


if __name__ == "__main__":
    main()
