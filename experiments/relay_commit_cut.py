"""Exercise a durable-write boundary in the native Relay runtime. Loopback only."""
import argparse
from contextlib import closing
import hashlib
import json
import platform
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from relay_reply_recovery import Arm, now, require, save
from relay_restart_admission import psutil


REVISION = "5c3cae5a4e789656203dd7d7412a010a8841388b"
SEED_PROMPT = "remember the amber folder"
TARGET = {"request_id": "34179963866e4666a0654bb88140759b", "model": "deepseek",
          "prompt": "use the folder we discussed", "context": "recent"}
BOOTSTRAP = """
from dataclasses import replace
import json, os, sys, time
sys.path.insert(0, sys.argv.pop(1))
import providers
model = providers.MODELS["deepseek"]
providers.MODELS["deepseek"] = replace(model, endpoint=sys.argv.pop(1))
if KEY_AVAILABLE:
    os.environ[model.key_env] = "loopback-fixture"
elif model.key_env in os.environ:
    raise RuntimeError("Expected a keyless worker")
native_call = providers.call
def observed(model_id, messages, attempt, **options):
    value = native_call(model_id, messages, attempt, **options)
    if model_id == "deepseek":
        print("ADAPTER_RETURN " + json.dumps([time.perf_counter_ns(), attempt, value]), flush=True)
    return value
providers.call = observed
import relay
relay.main()
"""


class CommitCut(Arm):
    max_provider_arrivals = 2

    def worker_bootstrap(self, epoch):
        return f"KEY_AVAILABLE = {epoch != 2!r}\n" + BOOTSTRAP

    def api(self, *args, **kwargs):
        require(len(self.trace["api"]) < 160, "public HTTP exchange limit")
        return super().api(*args, **kwargs)

    def check(self):
        super().check()
        require(len(self.trace["provider"]) <= 2, "provider arrival limit")

    def snapshot(self, name):
        before = now()
        path = self.work / (name + ".sqlite")
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            with closing(sqlite3.connect(path)) as dest:
                db.backup(dest, pages=8, progress=lambda *_: self.check())
        self.backup_ns += now() - before

    def state(self, label):
        return self.api(label, self.target_path)["turns"][-1]

    def until_state(self, label, desired):
        def reached():
            turn = self.state(label)
            return turn if turn["state"] == desired else None
        return self.wait(reached, "state not reached: " + desired)

    def initialize(self):
        self.target_path = "/api/sessions/" + self.api("create-target", "/api/sessions", {}, 201)["id"]
        self.demo_path = "/api/sessions/" + self.api("create-independent", "/api/sessions", {}, 201)["id"]
        seed = {"model": "demo", "prompt": SEED_PROMPT, "context": "prompt", "revision": 0,
                "request_id": "868d194046744e048086d8cb63926ad5"}
        self.api("seed-history", self.target_path + "/turns", seed, 202)
        prior = self.until_state("seed-complete", "done")
        request = {**TARGET, "revision": prior["id"]}
        denial = self.api("history-consent-omitted", self.target_path + "/turns", request, 409)
        require(denial.get("confirm_history_required") is True, "expected history confirmation")
        self.request = {**request, "confirm_history": True}
        turn = self.api("confirmed-send", self.target_path + "/turns", self.request, 202)
        self.turn = turn["id"]
        self.trace["target"] = dict(body=self.request, id=self.turn, session=self.target_path,
                                    independent=self.demo_path, history=prior)
        self.retry = f"{self.target_path}/turns/{self.turn}/retry"

    def replay(self):
        found = self.api("same-id-replay", self.target_path + "/turns", self.request, 202)
        require(found["id"] == self.turn, "replay changed the turn identity")

    def first_epoch(self, port):
        lock = None
        timing = {}
        self.trace["lock_boundary"] = timing
        try:
            with self.process(1, port):
                self.initialize()
                self.wait(lambda: len(self.trace["provider"]) == 1, "provider did not receive target")
                lock = sqlite3.connect(self.db)
                lock.execute("BEGIN IMMEDIATE")
                timing["acquired_ns"] = now()
                self.events[0].set()
                log = self.work / "stdout-1.log"
                def read_return():
                    return next((json.loads(line[15:]) for line in log.read_bytes().splitlines(keepends=True)
                                 if line.endswith(b"\n") and line.startswith(b"ADAPTER_RETURN ")), None)
                marker = self.wait(read_return, "native adapter did not return")
                require(marker[1:] == [1, "receipt-1"], "unexpected native return")
                timing["adapter_return_ns"] = marker[0]
                while now() - marker[0] < 6_000_000_000:
                    self.check()
                    time.sleep(0.05)
                require(self.state("during-lock")["state"] == "pending", "unexpected state under writer lock")
                if self.arm == "commit-first":
                    lock.rollback()
                    timing["released_ns"] = now()
                    self.until_state("visible-before-exit", "done")
        finally:
            if lock is not None:
                if lock.in_transaction:
                    lock.rollback()
                    timing["released_ns"] = now()
                lock.close()
        self.snapshot("after-first-exit")

    def workload(self, server_port):
        self.first_epoch(server_port)
        preserved = self.arm == "commit-first"
        with self.process(2, server_port):
            self.state("reopened-without-key")
            self.replay()
            self.api("keyless-confirmed-retry", self.retry, {"attempt": 1, "confirm_retry": True},
                     409 if preserved else 400)
            self.demo(2)
            self.snapshot("before-second-exit")
        with self.process(3, server_port):
            self.state("reopened-with-key")
            self.replay()
            self.api("stale-retry", self.retry, {"attempt": 0, "confirm_retry": True}, 409)
            self.api("unconfirmed-retry", self.retry, {"attempt": 1}, 409)
            if not preserved:
                self.events[1].set()
                self.api("confirmed-retry", self.retry, {"attempt": 1, "confirm_retry": True}, 202)
            self.until_state("final-target", "done")
            self.api("final-independent", self.demo_path)
            self.snapshot("final")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    root = args.checkout.resolve()
    require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip() == REVISION,
            "Expected the specified Relay revision")
    require(not subprocess.check_output(["git", "status", "--porcelain"], cwd=root), "checkout is dirty")
    args.output.mkdir(parents=True, exist_ok=False)
    save(args.output / "environment.json", dict(relay=REVISION, python=sys.version, platform=platform.platform(),
                                                sqlite=sqlite3.sqlite_version, psutil=psutil.__version__))
    try:
        for arm in ("commit-first", "exit-first"):
            out = args.output / arm
            out.mkdir()
            CommitCut(arm, root, out).run()
    finally:
        paths = sorted(p for p in args.output.rglob("*") if p.is_file())
        manifest = {p.relative_to(args.output).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in paths}
        save(args.output / "manifest.json", manifest)


if __name__ == "__main__":
    main()
