"""Measure Relay's process-local admission bound against a separately owned model service.

Requires psutil 7.2.2 and a clean Relay Harness checkout at RELAY_HEAD. The two
positional arguments are the checkout and a new output directory.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
from threading import Condition, Event, Thread
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5

import psutil

RELAY_HEAD = "ac5c033449280e6976d40653f3e75d384030882a"
MODELS = ("deepseek", "kimi", "minimax")
CHILD = """
from dataclasses import replace
import os,sys
sys.path.insert(0, sys.argv.pop(1))
import providers,relay
endpoint = sys.argv.pop(1)
for key in ('deepseek', 'kimi', 'minimax'):
    spec = providers.MODELS[key]
    providers.MODELS[key] = replace(spec, endpoint=endpoint)
    os.environ[spec.key_env] = 'loopback-fixture'
relay.main()
"""


def wait_for(predicate):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if result := predicate():
            return result
        time.sleep(0.015)
    raise TimeoutError("no progress within ten seconds")


def quantiles(values):
    ordered = sorted(values)
    def percentile(p):
        return ordered[math.ceil(len(ordered) * p) - 1]
    return {"n": len(values), "p50_ms": percentile(0.5), "p95_ms": percentile(0.95), "max_ms": ordered[-1]}


class Fixture:
    def __init__(self):
        self.release = Event()
        self.lock = Condition()
        self.jobs = []
        self.active = self.peak = 0

    def handler(self):
        fixture = self

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                data = json.loads(raw)
                prompt = data["messages"][-1]["content"]
                job = {"prompt": prompt, "body": data, "request_bytes": len(raw), "enter_ns": time.perf_counter_ns()}
                with fixture.lock:
                    fixture.jobs.append(job)
                    fixture.active += 1
                    fixture.peak = max(fixture.active, fixture.peak)
                try:
                    if prompt.startswith("held-") and not fixture.release.wait(30):
                        raise TimeoutError("model barrier timeout")
                    reply = json.dumps({"choices": [{"message": {"content": prompt + " reply"}, "finish_reason": "stop"}]}).encode()
                    job.update(finished_ns=time.perf_counter_ns(), response_bytes_attempted=len(reply))
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)
                    job["write"] = "returned"
                except OSError as exc:
                    job["write"] = type(exc).__name__
                finally:
                    with fixture.lock:
                        fixture.active -= 1

        return Model


class MemorySampler:
    def __init__(self):
        self.relay_pid = None
        self.stop = Event()
        self.rows = []
        self.cpu_ns = 0

    def run(self):
        start = time.thread_time_ns()
        driver = psutil.Process()
        while not self.stop.is_set():
            pid = self.relay_pid
            try:
                rss = psutil.Process(pid).memory_info().rss if pid else None
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                rss = None
            self.rows.append((time.perf_counter_ns(), driver.memory_info().rss, pid, rss))
            self.stop.wait(0.02)
        self.cpu_ns = time.thread_time_ns() - start


@dataclass
class Client:
    base: str
    events: list
    pid: int

    def request(self, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        start = time.perf_counter_ns()
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            result = json.loads(raw)
            self.events.append(dict(path=path, method=req.get_method(), payload=payload, result=result,
                status=response.status, pid=self.pid, start_ns=start, end_ns=time.perf_counter_ns(),
                request_bytes=len(data or b""), response_bytes=len(raw)))
            return response.status, result

    def session(self):
        code, session = self.request("/api/sessions", {})
        assert code == 201
        return "/api/sessions/" + session["id"]


@contextmanager
def relay_process(repo, work, endpoint, events, sampler, *, child=CHILD):
    args = [sys.executable, "-B", "-u", "-c", child, str(repo), endpoint, "--db", str(work/"relay.sqlite"), "--port", "0"]
    with (work/"server.log").open("ab") as log:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, text=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        sampler.relay_pid = proc.pid
        try:
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(proc.stdout.readline)
                try:
                    line = future.result(timeout=8).strip()
                except TimeoutError:
                    proc.kill()
                    raise
            assert line.startswith("Relay: http://127.0.0.1:"), line
            yield Client(line.removeprefix("Relay: ").rstrip("/"), events, proc.pid)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()
            sampler.relay_pid = None


def make_body(arm, prompt, model, revision=0):
    return dict(request_id=uuid5(NAMESPACE_URL, arm + "/" + prompt).hex,
                prompt=prompt, model=model, revision=revision)


def run_arm(arm, repo, out):
    work = out/arm
    work.mkdir()
    fixture, sampler = Fixture(), MemorySampler()
    provider = ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler())
    service = Thread(target=provider.serve_forever)
    observer = Thread(target=sampler.run)
    api, waves, accepted, checkpoints = [], [], [], []
    outcome = {}
    start = time.perf_counter_ns()
    service.start()
    observer.start()
    runtime = None
    try:
        for wave in range(3):
            if runtime is None or arm == "two_restarts":
                if runtime:
                    runtime.__exit__(None, None, None)
                runtime = relay_process(repo, work, f"http://127.0.0.1:{provider.server_port}/chat/completions", api, sampler)
                client = runtime.__enter__()
                for prior in accepted:
                    previously = client.request(prior["session"])[1]["turns"][0]
                    assert previously["state"] == ("stopped" if prior["index"] == 0 else "failed")
                assert len(fixture.jobs) == len(accepted)
            codes = []
            for index in range(4):
                session = client.session()
                body = make_body(arm, f"held-{wave}-{index}", MODELS[(wave * 4 + index) % 3])
                code, detail = client.request(session + "/turns", body)
                codes.append(code)
                if code == 202:
                    record = dict(wave=wave, index=index, session=session, body=body, turn=detail["id"],
                                  admitted_ns=api[-1]["start_ns"])
                    accepted.append(record)
                    wait_for(lambda: any(j["prompt"] == body["prompt"] for j in fixture.jobs))
                else:
                    assert code == 503 and not client.request(session)[1]["turns"]
            current = [r for r in accepted if r["wave"] == wave]
            if current:
                r = current[0]
                assert client.request(f"{r['session']}/turns/{r['turn']}/stop", {"attempt": 1})[0] == 200
            probe = client.session()
            assert client.request(probe+"/turns", make_body(arm, f"probe-{wave}", "kimi"))[0] == 503
            assert not client.request(probe)[1]["turns"]
            waves.append(dict(wave=wave, pid=client.pid, codes=codes, downstream_active=fixture.active))

        fixture.release.set()
        wait_for(lambda: fixture.active == 0)
        for r in accepted:
            def settled():
                turn = client.request(r["session"])[1]["turns"][0]
                return turn if turn["state"] != "pending" else None
            turn = wait_for(settled)
            expected = "stopped" if r["index"] == 0 else ("failed" if arm == "two_restarts" and r["wave"] < 2 else "done")
            assert turn["state"] == expected and turn["attempt"] == 1
            assert turn["reply"] == (r["body"]["prompt"] + " reply" if expected == "done" else None)
            checkpoints.append(dict(turn=r["turn"], state=expected, observed_ns=api[-1]["end_ns"]))
        prior = accepted[0]
        assert client.request(prior["session"]+"/turns", prior["body"]) == (202, {"id":prior["turn"]})
        session = client.session()
        code, seed = client.request(session+"/turns", make_body(arm, "control", "deepseek"))
        assert code == 202
        wait_for(lambda: client.request(session)[1]["turns"][-1]["state"] == "done")
        cont = make_body(arm, "continue", "kimi", seed["id"])
        code, confirm = client.request(session+"/turns", cont)
        assert code == 409 and confirm.get("confirm_history_required") and confirm["count"] == 1
        assert client.request(session+"/turns", {**cont, "confirm_history":True})[0] == 202
        wait_for(lambda: client.request(session)[1]["turns"][-1]["state"] == "done")
        assert fixture.jobs[-1]["body"]["messages"] == [{"role":"user","content":"control"},
            {"role":"assistant","content":"control reply"},{"role":"user","content":"continue"}]
        assert Counter(j["prompt"] for j in fixture.jobs) == Counter([r["body"]["prompt"] for r in accepted] + ["control","continue"])
        assert all("finished_ns" in j for j in fixture.jobs)
        end = time.perf_counter_ns()
        states = Counter(r["state"] for r in checkpoints)
        assert [w["codes"] for w in waves] == [[202]*4] + [[202 if arm == "two_restarts" else 503]*4]*2
        assert len(set(w["pid"] for w in waves)) == (3 if arm == "two_restarts" else 1)
        outcome = dict(controls_passed=True, bound_passed=fixture.peak <= 4, peak_outstanding=fixture.peak, admitted=len(accepted),
            wave_candidates=12, wave_terminal=dict(states), provider_completions=len(fixture.jobs), completed_followup_controls=2,
            wall_s=(end-start)/1e9, useful_wave_turns_per_s=states["done"]*1e9/(end-start),
            api_latency=quantiles([(e["end_ns"]-e["start_ns"])/1e6 for e in api]),
            observed_terminal_latency=quantiles([(c["observed_ns"]-r["admitted_ns"])/1e6 for c,r in zip(checkpoints,accepted,strict=True)]),
            http_body_bytes={"relay_received":sum(e["request_bytes"] for e in api),"relay_sent":sum(e["response_bytes"] for e in api),
                             "provider_received":sum(j["request_bytes"] for j in fixture.jobs),
                             "provider_attempted_response":sum(j["response_bytes_attempted"] for j in fixture.jobs)})
    finally:
        fixture.release.set()
        if runtime:
            runtime.__exit__(None,None,None)
        sampler.stop.set()
        observer.join()
        provider.shutdown()
        service.join()
        provider.server_close()
        trace = dict(arm=arm, api=api, waves=waves, accepted=accepted, checkpoints=checkpoints, jobs=fixture.jobs, rss_samples=sampler.rows)
        before = time.perf_counter_ns()
        raw = json.dumps(trace,ensure_ascii=False,indent=2).encode()
        (work/"trace.json").write_bytes(raw)
        outcome.update(trace_serialization_and_write_ms=(time.perf_counter_ns()-before)/1e6, trace_bytes=len(raw),
                       trace_sha256=hashlib.sha256(raw).hexdigest(), sampled_relay_max_rss_bytes=max((r[3] or 0 for r in sampler.rows),default=0),
                       sampled_driver_provider_max_rss_bytes=max((r[1] for r in sampler.rows),default=0),
                       sampler_cpu_ms=sampler.cpu_ns/1e6, samples=len(sampler.rows))
        (work/"metrics.json").write_text(json.dumps(outcome,indent=2),encoding="utf-8")
    return outcome


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout",type=Path)
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    repo=args.checkout.resolve()
    assert subprocess.check_output(["git","rev-parse","HEAD"],cwd=repo,text=True).strip() == RELAY_HEAD
    assert not subprocess.check_output(["git","status","--porcelain"],cwd=repo)
    args.output.mkdir()
    system=dict(relay=RELAY_HEAD,python=sys.version,platform=platform.platform(),psutil=psutil.__version__)
    (args.output/"environment.json").write_text(json.dumps(system,indent=2),encoding="utf-8")
    for arm in ("no_restart","two_restarts"):
        print(arm,json.dumps(run_arm(arm,repo,args.output)),flush=True)


if __name__ == "__main__":
    main()
