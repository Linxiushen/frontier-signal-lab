"""Run the preregistered H4 study against a pinned, unmodified DeepInfer PR checkout.

Usage: python experiments/deepinfer_judge_revision_resume.py DEEPINFER NEW_OUTPUT
Dependencies: requests==2.34.2 and psutil==7.2.2.
"""
import argparse
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from threading import Event, Thread
import time

import psutil
import requests


PROTOCOL = Path(__file__).resolve().parents[1] / "research/protocols/deepinfer-judge-revision-resume-v1.json"


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf8")


def jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")


def query_count(path):
    if not path.is_file():
        return 0
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        return db.execute("SELECT count(*) FROM replies").fetchone()[0]


class LocalJudge(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        tick = time.perf_counter()
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(raw)
        arm = self.server.arm
        phase = self.server.phase
        phase["arrivals"] += 1
        task = re.search(r"fixture (q[0-7])\b", payload["messages"][0]["content"]).group(1)
        held = phase["arrivals"] == phase["hold"]
        event = dict(arm=arm["name"], phase=phase["number"], task=task, model=payload["model"],
                     revision=phase["revision"], payload=payload, base_url=self.server.endpoint,
                     held=held, wire_request_bytes=len(raw), wire_response_bytes=0)
        arm["events"].append(event)
        if len(arm["events"]) > 16:
            self.send_error(429)
            return
        if held:
            phase["waiting"].set()
            phase["release"].wait(32)
        else:
            content = "correct" if phase["revision"] == "A" else "wrong"
            reply = json.dumps({"model": "judge-" + phase["revision"], "choices": [
                {"message": {"content": content}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            event["wire_response_bytes"] = len(reply)
        event["service_ms"] = (time.perf_counter() - tick) * 1000
        if held:
            phase["closed"].set()


def run_phase(repo, folder, server, phase_no, revision, model, hold, total_deadline):
    phase = dict(number=phase_no, revision=revision, hold=hold, arrivals=0,
                 waiting=Event(), release=Event(), closed=Event())
    server.phase = phase
    checkpoint = folder / "judge.sqlite3"
    initial_rows = query_count(checkpoint)
    env = {**os.environ, "EVAL_JUDGE_BASE_URL": server.endpoint, "EVAL_JUDGE_API_KEY": "local-only",
           "EVAL_JUDGE_MODEL": model, "EVAL_JUDGE_ATTEMPTS": "1", "EVAL_JUDGE_TIMEOUT": "35",
           "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "DEEPINFER_REPO": str(repo)}
    command = [sys.executable, str(repo/"eval/score.py"), "--out-dir", str(folder),
               "--judge", "llm", "--judge-concurrency", "1", "--resume-judge"]
    started = time.perf_counter()
    peak = samples = observer_s = 0
    barrier_rows = None
    with (folder/f"phase-{phase_no}.log").open("wb") as log:
        proc = subprocess.Popen(command, cwd=repo, env=env, stdout=log, stderr=subprocess.STDOUT)
        child, controller = psutil.Process(proc.pid), psutil.Process()
        try:
            while proc.poll() is None:
                sample_started = time.perf_counter()
                if sample_started - started > 30 or sample_started > total_deadline:
                    raise TimeoutError(f"{folder.name} phase {phase_no} exceeded its deadline")
                try:
                    peak = max(peak, child.memory_info().rss + controller.memory_info().rss)
                    samples += 1
                except psutil.NoSuchProcess:
                    pass
                if peak > 512 * 1024**2:
                    raise MemoryError("sampled memory cap exceeded")
                if phase["waiting"].is_set():
                    count = query_count(checkpoint)
                    if count == initial_rows + hold - 1:
                        barrier_rows = count
                        proc.kill()
                        observer_s += time.perf_counter() - sample_started
                        break
                observer_s += time.perf_counter() - sample_started
                time.sleep(0.01)
            code = proc.wait(timeout=3)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            phase["release"].set()
            if phase["waiting"].is_set() and not phase["closed"].wait(3):
                raise RuntimeError("fixture barrier did not close")
    wall = time.perf_counter() - started
    if wall > 30 or time.perf_counter() > total_deadline or len(server.arm["events"]) > 16:
        raise RuntimeError("phase duration or HTTP budget exceeded")
    if (hold and (barrier_rows is None or code == 0)) or (not hold and code != 0):
        raise RuntimeError(f"unexpected exit {code} in {folder}/phase-{phase_no}.log")
    with closing(sqlite3.connect(checkpoint.as_uri()+"?mode=ro",uri=True)) as source:
        with closing(sqlite3.connect(folder/f"phase-{phase_no}.sqlite3")) as copy:
            source.backup(copy)
    metrics = dict(pid=proc.pid, returncode=code, phase=phase_no, revision=revision, model=model,
                   barrier_db_rows=barrier_rows, db_rows=query_count(checkpoint),
                   wall_s=wall, sampled_rss_peak_bytes=peak, rss_samples=samples,
                   polling_and_rss_s=observer_s)
    save(folder/f"phase-{phase_no}.json",metrics)


def create_inputs(folder):
    folder.mkdir()
    ids = [f"q{i}" for i in range(8)]
    jsonl(folder/"tasks.jsonl", [{"task_id":i,"question":f"fixture {i}: what is 1+0?","answer":"1"} for i in ids])
    jsonl(folder/"raw_rank000.jsonl", [{"task_id":i,"sample_idx":0,"finish_reason":"stop",
                                       "raw_text":r"\boxed{1}"} for i in ids])
    save(folder/"meta.json", {"bench":"aime","n_sample":1,"data_file":str(folder/"tasks.jsonl")})


def main(repo, out):
    protocol = json.loads(PROTOCOL.read_text(encoding="utf8"))
    head = subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True).strip()
    if head != protocol["input"]["commit"] or subprocess.check_output(["git","status","--porcelain"],cwd=repo):
        raise ValueError("expected a clean checkout at the preregistered commit")
    if (requests.__version__, psutil.__version__) != ("2.34.2", "7.2.2"):
        raise ValueError("unexpected HTTP client or resource observer version")
    out.mkdir(exist_ok=False)
    shutil.copyfile(PROTOCOL,out/"protocol.json")
    save(out/"environment.json",dict(python=sys.version,platform=platform.platform(),deepinfer=head,
                                     requests=requests.__version__,psutil=psutil.__version__,
                                     upstream_pr=protocol["input"]["proposed_change"]))
    start = time.perf_counter()
    observed = []
    with ThreadingHTTPServer(("127.0.0.1",0),LocalJudge) as server:
        server.endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        try:
            for arm in protocol["workload"]["order"]:
                folder = out/arm
                create_inputs(folder)
                events = []
                server.arm = dict(name=arm,events=events)
                phases = [("B",0)] if arm=="reference" else [("A",4),("B",3),("B",0)]
                tick = time.perf_counter()
                try:
                    for index, (revision,hold) in enumerate(phases,1):
                        name = "judge-alias" if arm=="alias" else "judge-"+revision
                        run_phase(repo,folder,server,index,revision,name,hold,start+180)
                finally:
                    observed.extend(events)
                    save(folder/"arm-wall.json",{"wall_s":time.perf_counter()-tick,"includes_sqlite_snapshots":True})
                    jsonl(out/"http.jsonl",observed)
        finally:
            server.shutdown()
            worker.join()
    manifest = {p.relative_to(out).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(out.rglob("*")) if p.is_file()}
    save(out/"sha256.json",manifest)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deepinfer",type=Path)
    parser.add_argument("new_output",type=Path)
    args=parser.parse_args()
    main(args.deepinfer.resolve(),args.new_output.resolve())
