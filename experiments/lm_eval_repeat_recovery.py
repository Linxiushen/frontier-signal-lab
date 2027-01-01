"""Run a single two-arm native lm-eval recovery trial against a loopback fixture."""

import argparse
import collections
import datetime
import hashlib
import http.server
import importlib.metadata
import json
import math
import os
from pathlib import Path
import pickle
import platform
import random
import sqlite3
import subprocess
import sys
import threading
import time
import traceback


BASE = "65a25f43a712bceced763bcb2a1e31e16936253f"
TASK = "repeat_recovery"
PROMPTS = ("Repeat fixture alpha", "Repeat fixture bravo")
SEED = 1234
ARM_SECONDS = 160
BARRIER_SECONDS = 45
RSS_LIMIT = 1_342_177_280
ARRIVAL_LIMIT = 14
SAMPLE_PERIOD_S = 0.05


def utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def save(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")
    temp.replace(path)


def kwargs_for(arm):
    kwargs = {"temperature": 0.7, "until": ["\n"], "max_gen_toks": 1}
    if arm == "explicit":
        kwargs["do_sample"] = True
    return kwargs


def dataset():
    from datasets import Dataset, DatasetDict

    return DatasetDict({"test": Dataset.from_dict({"prompt": list(PROMPTS), "label": ["Y", "Y"]})})


def score(doc, results):
    return {"acc": int(results[0] == doc["label"])}


def task_for(arm):
    from lm_eval.api.task import ConfigurableTask

    task = ConfigurableTask(config={
        "task": TASK, "custom_dataset": dataset, "test_split": "test",
        "doc_to_text": "prompt", "doc_to_target": "label",
        "output_type": "generate_until", "num_fewshot": 0,
        "repeats": 3, "generation_kwargs": kwargs_for(arm),
        "filter_list": [{"name": "majority", "filter": [
            {"function": "majority_vote"}, {"function": "take_first"}
        ]}],
        "process_results": score,
        "metric_list": [{"metric": "acc", "aggregation": "mean", "higher_is_better": True}],
    })
    task.set_fewshot_seed(SEED)
    return task


def native_worker(checkout, folder, arm, port):
    save(folder / "worker-start.json", {"pid": os.getpid(), "utc": utc()})
    sys.path.insert(0, str(checkout))
    import numpy
    import lm_eval.evaluator as evaluator
    from lm_eval.api.model import CachingLM
    from lm_eval.models.openai_completions import LocalCompletionsAPI

    if not Path(evaluator.__file__).resolve().is_relative_to(checkout):
        raise RuntimeError("Evaluator imported from a different checkout")
    dependencies = ("lm_eval", "datasets", "numpy", "pyarrow", "requests", "aiohttp",
                    "tenacity", "sqlitedict", "psutil", "typing_extensions")
    save(folder / "environment.json", {
        "python": sys.version, "sqlite": sqlite3.sqlite_version,
        "evaluator": Path(evaluator.__file__).resolve().relative_to(checkout).as_posix(),
        "versions": {name: importlib.metadata.version(name) for name in dependencies},
    })
    random.seed(SEED)
    numpy.random.seed(SEED)
    task = task_for(arm)
    lm = LocalCompletionsAPI(model="fixture", base_url=f"http://127.0.0.1:{port}/v1/completions",
                             tokenizer_backend=None, tokenized_requests=False, batch_size=1,
                             num_concurrent=1, seed=SEED, max_retries=1, timeout=60)
    cached = CachingLM(lm, str(folder.parent / "cache.sqlite"))
    try:
        native = evaluator.evaluate(cached, {"tasks": {TASK: task}}, log_samples=True,
                                    bootstrap_iters=0, cache_requests=False)
        save(folder / "native.json", {"results": native["results"], "samples": native["samples"]})
    finally:
        cached.dbdict.close()


def sqlite_snapshot(db_path, backup=None):
    with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2) as db:
        if backup is not None:
            with sqlite3.connect(backup) as dst:
                db.backup(dst)
        rows = db.execute('SELECT key, value FROM unnamed ORDER BY key').fetchall()
    # Match the two permitted surrogate responses without unpickling database content.
    known = {pickle.dumps(value, protocol=protocol): value for value in ("N", "Y")
             for protocol in range(pickle.HIGHEST_PROTOCOL + 1)}
    return [{"key": key, "value": known.get(blob), "value_hex": blob.hex()} for key, blob in rows]


class Fixture(http.server.HTTPServer):
    """Serial peer for one phase. Only the controller can release the held request."""

    def __init__(self, folder, phase, remaining):
        super().__init__(("127.0.0.1", 0), Reply)
        self.phase = phase
        self.remaining = remaining
        self.log = (folder / "wire.jsonl").open("x", encoding="utf-8")
        self.arrivals = 0
        self.first_prompt = None
        self.per_prompt = collections.Counter()
        self.latencies_ms = []
        self.error = None
        self.held = threading.Event()
        self.release = threading.Event()
        self.request_bytes = self.response_bytes = 0

    def event(self, event, request_id, **data):
        row = {"event": event, "request_id": request_id, "utc": utc(),
               "monotonic_ns": time.perf_counter_ns(), **data}
        self.log.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.log.flush()


class Reply(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        peer = self.server
        start = time.perf_counter()
        peer.arrivals += 1
        index = peer.arrivals
        try:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            peer.request_bytes += len(raw)
            peer.event("arrival", index, body=body, raw=raw.decode(), path=self.path)
            if index > peer.remaining or self.path != "/v1/completions":
                raise ValueError("Provider request cap or unexpected endpoint")
            prompt = body["prompt"]
            if prompt not in PROMPTS:
                raise ValueError(f"Unexpected prompt {prompt!r}")
            if index == 1:
                peer.first_prompt = prompt
            peer.per_prompt[prompt] += 1
            if peer.phase == 1 and index == 2:
                peer.held.set()
                peer.release.wait()
                peer.event("aborted", index)
                self.close_connection = True
                return
            value = ("N", "Y", "Y")[peer.per_prompt[prompt] - 1]
            answer = {"choices": [{"index": 0, "text": value}]}
            payload = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            latency = 1000 * (time.perf_counter() - start)
            peer.latencies_ms.append(latency)
            peer.response_bytes += len(payload)
            peer.event("response", index, body=answer, raw=payload.decode(), latency_ms=latency)
        except Exception as exc:
            peer.error = repr(exc)
            peer.event("error", index, detail=peer.error)
            self.close_connection = True


def worker_env():
    env = os.environ.copy()
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(key, None)
        env.pop(key.lower(), None)
    env.update({"NO_PROXY": "*", "no_proxy": "*", "HF_HUB_OFFLINE": "1",
                "HF_DATASETS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                "PYTHONHASHSEED": str(SEED), "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"})
    return env


def kill_worker(proc):
    import psutil

    try:
        root = psutil.Process(proc.pid)
        children = root.children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    # A Windows venv launcher can be a different process from the evaluator.
    for child in reversed(children):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    proc.kill()
    proc.wait(timeout=5)
    _, alive = psutil.wait_procs(children, timeout=3)
    if alive:
        raise RuntimeError("Worker process tree did not exit")


def phase_run(checkout, python, folder, arm, phase, arm_deadline, remaining):
    import psutil

    folder.mkdir()
    db_path = folder.parent / "cache.sqlite"
    peer = Fixture(folder, phase, remaining)
    thread = threading.Thread(target=peer.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    controller = psutil.Process()
    started = time.perf_counter()
    report = {"phase": phase, "started_utc": utc(), "accuracy": None, "barrier": None,
              "rss_peak_bytes": 0, "rss_samples": 0, "killed_utc": None}
    proc = None
    observation_s = 0.0
    try:
        with (folder / "worker.log").open("xb") as log, (folder / "rss.jsonl").open("x") as rss_log:
            command = [str(python), "-B", str(Path(__file__).resolve()), "--worker",
                       str(checkout), str(folder), arm, str(peer.server_port)]
            proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=worker_env())
            report["launcher_pid"] = proc.pid
            while True:
                now = time.perf_counter()
                observed = {}
                for process in [controller, *controller.children(recursive=True)]:
                    try:
                        observed[process.pid] = process.memory_info().rss
                    except psutil.NoSuchProcess:
                        continue
                rss = sum(observed.values())
                rss_log.write(json.dumps({"elapsed_s": now - started, "rss": observed}) + "\n")
                report["rss_samples"] += 1
                report["rss_peak_bytes"] = max(report["rss_peak_bytes"], rss)
                observation_s += time.perf_counter() - now
                if rss > RSS_LIMIT or now > arm_deadline:
                    raise RuntimeError("Resource cap reached")
                if peer.error:
                    raise RuntimeError(peer.error)
                if phase == 1 and now - started > BARRIER_SECONDS:
                    raise TimeoutError("No committed partial-cache barrier before deadline")
                if proc.poll() is not None:
                    if phase == 1 or proc.returncode:
                        raise RuntimeError(f"Unexpected worker exit {proc.returncode}")
                    break
                if phase == 1 and peer.held.is_set():
                    observation_start = time.perf_counter()
                    try:
                        rows = sqlite_snapshot(db_path)
                    except sqlite3.OperationalError as exc:
                        if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                            raise
                        rows = []
                    observation_s += time.perf_counter() - observation_start
                    key = hashlib.sha256(json.dumps(["generate_until", peer.first_prompt,
                                                    kwargs_for(arm)]).encode()).hexdigest()
                    if (len(rows) == 1 and rows[0]["key"] == key and rows[0]["value"] == "N"
                            and time.perf_counter() - started <= BARRIER_SECONDS):
                        report["barrier"] = {"utc": utc(), "elapsed_s": time.perf_counter() - started,
                                             "first_prompt": peer.first_prompt, "cache_rows": rows}
                        kill_worker(proc)
                        report["killed_utc"] = utc()
                        break
                time.sleep(SAMPLE_PERIOD_S)
        if phase != 1:
            native = json.loads((folder / "native.json").read_text(encoding="utf-8"))
            report["accuracy"] = native["results"][TASK]["acc,majority"]
        report["status"] = "completed"
    except Exception:
        report["status"] = "incomplete"
        report["error"] = traceback.format_exc()
        raise
    finally:
        if proc is not None and proc.poll() is None:
            kill_worker(proc)
        peer.release.set()
        peer.shutdown()
        thread.join()
        peer.server_close()
        peer.log.close()
        start_path = folder / "worker-start.json"
        report["pid"] = json.loads(start_path.read_text())["pid"] if start_path.exists() else None
        report["exit_code"] = proc.returncode if proc else None
        report["arrivals"] = peer.arrivals
        report["completions"] = len(peer.latencies_ms)
        report["request_body_bytes"] = peer.request_bytes
        report["response_body_bytes"] = peer.response_bytes
        if db_path.is_file():
            observation_start = time.perf_counter()
            try:
                report["cache_rows"] = sqlite_snapshot(db_path, folder / "cache.sqlite")
            except sqlite3.Error as exc:
                report["cache_backup_error"] = str(exc)
            observation_s += time.perf_counter() - observation_start
        elapsed = time.perf_counter() - started
        report.update(elapsed_s=elapsed, rss_and_sqlite_observation_s=observation_s,
                      finished_utc=utc(),
                      provider_completions_per_s=len(peer.latencies_ms) / elapsed,
                      scored_docs_per_s=2 / elapsed if report.get("accuracy") is not None else 0,
                      provider_handler_p95_ms=(sorted(peer.latencies_ms)[
                          math.ceil(.95 * len(peer.latencies_ms)) - 1] if peer.latencies_ms else None))
        save(folder / "phase.json", report)
    if "cache_rows" not in report:
        raise RuntimeError("Required SQLite snapshot unavailable")
    return report


def git(checkout, *args):
    return subprocess.check_output(["git", "-C", str(checkout), *args], encoding="utf-8").strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_checkout", type=Path)
    parser.add_argument("new_output", type=Path)
    parser.add_argument("--worker-python", type=Path, default=Path(sys.executable))
    args = parser.parse_args()
    root = args.input_checkout.resolve()
    if git(root, "rev-parse", "HEAD") != BASE or git(root, "status", "--porcelain"):
        parser.error("Expected a clean checkout of the pinned native base")
    output = args.new_output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    state = {"base": BASE, "controller_pid": os.getpid(), "controller_python": sys.version,
             "platform": platform.platform(), "worker_python": str(args.worker_python.resolve()),
             "seed": SEED, "prompts": PROMPTS, "started_utc": utc(), "arms": {}}
    try:
        for arm in ("implicit", "explicit"):
            start = time.perf_counter()
            arm_dir = output / arm
            arm_dir.mkdir()
            arm_state = {"generation_kwargs": kwargs_for(arm), "phases": []}
            state["arms"][arm] = arm_state
            remaining = ARRIVAL_LIMIT
            for phase in (1, 2, 3):
                phase_state = phase_run(root, args.worker_python, arm_dir / f"phase-{phase}",
                                        arm, phase, start + ARM_SECONDS, remaining)
                arm_state["phases"].append(phase_state)
                remaining -= phase_state["arrivals"]
            arm_state["elapsed_s"] = time.perf_counter() - start
            if arm_state["elapsed_s"] > ARM_SECONDS:
                raise RuntimeError("Arm wall time exceeded")
        state["status"] = "completed"
    except Exception:
        state.update(status="incomplete", error=traceback.format_exc())
        raise
    finally:
        state["finished_utc"] = utc()
        state["driver_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        save(output / "run.json", state)
        with (output / "SHA256SUMS").open("x", encoding="utf-8") as manifest:
            for path in sorted(output.rglob("*")):
                if path.is_file() and path.name != "SHA256SUMS":
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    manifest.write(f"{digest}  {path.relative_to(output).as_posix()}\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        native_worker(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], int(sys.argv[5]))
    else:
        main()
