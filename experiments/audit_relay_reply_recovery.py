"""Independently check the frozen Relay reply-persistence study. Reads raw files only."""
import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3


TARGET = {
    "request_id": "f80562ff491d4b92b39aa4ef805fb543",
    "prompt": "target reply persistence",
    "model": "deepseek",
    "revision": 0,
    "context": "prompt",
}
MESSAGES = [{"role": "user", "content": TARGET["prompt"]}]
INTERRUPTED = "服务上次关闭前未确认回复。你的问题已保存，重试可能产生额外费用。"


def require(value, reason):
    if not value:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sqlite_view(path):
    require(path.is_file(), f"Missing database {path}")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", str(path))
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), str(path))
        sessions = [r[0] for r in db.execute("SELECT id FROM sessions ORDER BY id")]
        turns = [dict(r) for r in db.execute("SELECT * FROM turns ORDER BY id")]
    return sessions, turns


def process_order(trace):
    procs = trace["processes"]
    require([p["epoch"] for p in procs] == [1, 2, 3], "process epochs")
    require(len({p["pid"] for p in procs}) == 3, "distinct Relay PIDs")
    for i, p in enumerate(procs):
        require(p["start_ns"] <= p["ready_ns"] < p["kill_ns"] <= p["exit_ns"], "process timestamps")
        require(p["pid"] > 0 and isinstance(p["exit_code"], int), "missing child exit status")
        require(p["forced_kill"] is (i < 2), "forced restart classification")
        require(bool(p.get("cleanup")) is (i == 2), "cleanup classification")
        if i < 2:
            require(p["exit_code"] != 0 and p["exit_ns"] <= procs[i + 1]["start_ns"],
                    "unverified kill before replacement process")
    for call in trace["api"]:
        p = procs[call["epoch"] - 1]
        require(call["pid"] == p["pid"] and p["start_ns"] <= call["start_ns"]
                <= call["end_ns"] <= p["exit_ns"], "HTTP exchange outside owning PID")
    return procs


def target_api(trace):
    sid, tid = trace["target"]["session_id"], trace["target"]["turn_id"]
    path = f"/api/sessions/{sid}/turns"
    sends, retries = [], []
    for event in trace["api"]:
        if event["method"] != "POST":
            continue
        body = json.loads(event["request_raw"])
        result = json.loads(event["response_raw"])
        if event["path"] == path:
            require(body == TARGET and result == {"id": tid} and event["status"] == 202,
                    "original send or replay changed")
            sends.append(event)
        elif event["path"] == f"{path}/{tid}/retry":
            require(event["status"] != 202 or result == {"id": tid}, "retry replaced target ID")
            retries.append((event, body))
        else:
            require(event["path"] in ("/api/sessions", f"/api/sessions/{trace['demo_session']}/turns"),
                    "unexpected mutation outside the two sessions")
    require([(e["epoch"], e["label"]) for e in sends] == [(1, "target"), (2, "replay"), (3, "replay")],
            "expected one original admission and two replays")
    require(len({e["request_raw"] for e in sends}) == 1, "replay body bytes changed")
    return sends, retries


def peer_receipts(trace, procs, sends, retries, blocked):
    peer = trace["provider"]
    require(len(peer) == (3 if blocked else 1), "unexpected number of provider deliveries")
    baseline = peer[0]["request_raw"]
    native_body = {"model": "deepseek-v4-flash", "messages": MESSAGES,
                   "stream": False, "thinking": {"type": "disabled"}}
    require(json.loads(baseline) == native_body, "unexpected provider request")
    confirmations = {}
    require(len(retries) == (6 if blocked else 4), "retry control count")
    for epoch in (2, 3):
        prev = epoch - 1 if blocked else 1
        current = [(e, b) for e, b in retries if e["epoch"] == epoch]
        expected = [(409, {"attempt": prev-1, "confirm_retry": True}), (409, {"attempt": prev})]
        if blocked:
            expected.append((202, {"attempt": prev, "confirm_retry": True}))
        require([(e["status"], b) for e, b in current] == expected, "retry request and refusal sequence")
        preceding = sends[epoch-1]
        for event, _ in current:
            require(preceding["end_ns"] <= event["start_ns"], "replay and retry order")
            preceding = event
        if blocked:
            confirmations[epoch] = current[-1][0]
    for i, row in enumerate(peer, 1):
        proc = procs[i - 1]
        require(row["ordinal"] == i and row["path"] == "/chat/completions" and row["request_raw"] == baseline and
                row["request_sha256"] == digest(baseline.encode()), "provider body or order")
        require(row["write"] == "returned" and proc["ready_ns"] <= row["received_ns"]
                <= row["sent_ns"] < proc["exit_ns"], "provider did not complete in owning epoch")
        require(row["received_ns"] >= (sends[0] if i == 1 else confirmations[i])["start_ns"],
                "provider call preceded explicit dispatch")
        choice = json.loads(row["response_raw"])["choices"][0]
        require(choice["message"]["content"] == f"receipt-{i}" and choice["finish_reason"] == "stop",
                "invalid or incomplete numbered reply")
    return digest(baseline.encode())


def native_errors(folder, trace, procs, blocked):
    locks = trace["locks"]
    require([lock["epoch"] for lock in locks] == ([1, 2] if blocked else [1]), "writer schedule")
    for epoch, proc in enumerate(procs, 1):
        log = (folder / f"stderr-{epoch}.log").read_text(encoding="utf-8", errors="replace")
        errors = log.count("sqlite3.OperationalError: database is locked")
        held = blocked and epoch <= 2
        require(errors == int(held), f"epoch {epoch} native SQLite errors: {errors}")
        require(log.count("Traceback (most recent call last):") == int(held), "unexpected traceback")
        if epoch > len(locks):
            continue
        lock = locks[epoch - 1]
        job = trace["provider"][epoch - 1]
        require(lock["attempt"] == epoch and job["received_ns"] <= lock["acquired_ns"]
                <= lock["released_ns"] <= proc["exit_ns"], "writer interval outside request")
        if held:
            require("in run_turn" in log and "BEGIN IMMEDIATE" in log and "in transaction" in log,
                    "SQLite exception not traced to native run_turn transaction")
            require(lock["acquired_ns"] <= job["sent_ns"] < lock["traceback_ns"]
                    <= lock["released_ns"], "reply, worker failure and writer release order")
            require(lock["traceback_ns"] - job["sent_ns"] <= 10_000_000_000,
                    "write-error barrier exceeded 10s")
            settled = [e for e in trace["api"] if e["label"] == "settled-target" and e["epoch"] == epoch]
            require(len(settled) == 1 and settled[0]["start_ns"] >= lock["released_ns"] + 1_000_000_000,
                    "missing one-second settle after writer release")
        else:
            require(lock["released_ns"] <= job["sent_ns"], "control writer held through reply")


def databases(folder, trace, blocked):
    tid = trace["target"]["turn_id"]
    sid = trace["target"]["session_id"]
    demo_sid = trace["demo_session"]
    context = json.dumps(MESSAGES, ensure_ascii=False)
    require(sid != demo_sid, "shared demo and target session")
    created = {json.loads(e["response_raw"])["id"] for e in trace["api"]
               if e["method"] == "POST" and e["path"] == "/api/sessions" and e["status"] == 201}
    require(created == {sid, demo_sid}, "session IDs differ from HTTP receipts")
    backups = [
        ("pre-kill-1.sqlite", 1, "pending"),
        ("post-reopen-2.sqlite", 1, "failed"),
        ("pre-kill-2.sqlite", 2, "pending"),
        ("post-reopen-3.sqlite", 2, "failed"),
        ("final.sqlite", 3, "done"),
        ("relay.sqlite", 3, "done"),
    ]
    previous_demos = {}
    rows = []
    observations = {r["backup"]: r for r in trace["observations"]}
    require(len(observations) == len(trace["observations"]) == 5, "backup observations")
    require(set(observations) == {r[0] for r in backups[:-1]}, "backup names")
    for filename, demo_count, blocked_state in backups:
        sessions, turns = sqlite_view(folder / filename)
        require(set(sessions) == {sid, demo_sid} and len(turns) == demo_count + 1,
                f"{filename}: unexpected sessions or turns")
        targets = [t for t in turns if t["session_id"] == sid]
        require(len(targets) == 1, f"{filename}: target cardinality")
        t = targets[0]
        state = blocked_state if blocked else "done"
        attempt = demo_count if blocked else 1
        require((t["id"], t["request_id"], t["prompt"], t["model"], t["context_mode"], t["simulate"]) ==
                (tid, TARGET["request_id"], TARGET["prompt"], "deepseek", "prompt", 0),
                f"{filename}: durable identity")
        require((t["state"], t["attempt"], t["reply"], t["error"]) ==
                (state, attempt, f"receipt-{attempt}" if state == "done" else None,
                 INTERRUPTED if state == "failed" else None), f"{filename}: durable outcome")
        require(t["context"] == ("[]" if state == "done" else context), f"{filename}: saved context")
        if filename in observations:
            obs = observations[filename]
            events = [e for e in trace["api"] if e["label"] == obs["label"]]
            require(len(events) == 1, f"{filename}: checkpoint HTTP count")
            event = events[0]
            require(event["method"] == "GET" and event["path"] == "/api/sessions/" + sid and event["status"] == 200,
                    f"{filename}: checkpoint HTTP intent")
            require(event["epoch"] == obs["epoch"] and event["end_ns"] <= obs["observed_ns"]
                    <= trace["processes"][obs["epoch"]-1]["kill_ns"], f"{filename}: checkpoint timing")
            session = json.loads(event["response_raw"])
            require(session["id"] == sid and session["revision"] == tid and len(session["turns"]) == 1,
                    f"{filename}: checkpoint HTTP session")
            expect = {k: t[k] for k in ("id", "model", "prompt", "state", "attempt", "reply", "error")}
            require(session["turns"][0] == obs["target"] == expect, f"{filename}: HTTP, observation and SQLite")
            completed = sum(p["sent_ns"] < event["start_ns"] for p in trace["provider"])
            require(completed == obs["provider_count"] == (demo_count if blocked else 1),
                    f"{filename}: provider count at checkpoint")
        demos = {t["prompt"]: t for t in turns if t["session_id"] == demo_sid}
        require(set(demos) == {f"demo-{i}" for i in range(1, demo_count + 1)}, f"{filename}: demo count")
        for prompt, demo in demos.items():
            calls = [e for e in trace["api"] if e["label"] == "demo-send"
                     and json.loads(e["request_raw"])["prompt"] == prompt]
            require(len(calls) == 1 and calls[0]["epoch"] == int(prompt.split("-")[1])
                    and calls[0]["path"] == "/api/sessions/" + demo_sid + "/turns" and calls[0]["status"] == 202,
                    f"{filename}: demo admission")
            require(json.loads(calls[0]["response_raw"]) == {"id": demo["id"]}
                    and json.loads(calls[0]["request_raw"])["request_id"] == demo["request_id"],
                    f"{filename}: demo HTTP identity")
            require(demo["model"] == "demo" and demo["attempt"] == 1 and demo["state"] == "done"
                    and demo["error"] is None and demo["reply"] and prompt in demo["reply"],
                    f"{filename}: demo outcome")
            require(previous_demos.get(prompt, demo) == demo, f"{filename}: demo changed after restart")
        previous_demos = demos
        rows.append([filename, state, attempt, t["reply"]])
    return rows


def check_arm(folder, blocked):
    trace = read(folder / "trace.json")
    metrics = read(folder / "metrics.json")
    require(trace["target"]["body"] == TARGET and trace["arm"] == folder.name, "recorded target/arm")
    require(metrics["completed"] is True and not trace["provider_errors"], "incomplete arm")
    procs = process_order(trace)
    sends, retries = target_api(trace)
    wire_hash = peer_receipts(trace, procs, sends, retries, blocked)
    native_errors(folder, trace, procs, blocked)
    checkpoints = databases(folder, trace, blocked)
    rss = trace["rss"]
    sampled_max = max(driver + (worker or 0) for ns, driver, pid, worker in rss)
    require(sampled_max == metrics["sample_max_combined_rss_bytes"] and sampled_max <= 512 * 2**20,
            "sampled combined memory limit")
    require({p["pid"] for p in procs} <= {pid for ns, driver, pid, worker in rss if worker},
            "missing per-process RSS sample")
    wall = metrics["wall_s"]
    require(0 < wall <= 120 and procs[-1]["exit_ns"] - procs[0]["start_ns"] <= wall * 1e9,
            "120s arm wall bound")
    require(math.isclose(metrics["useful_target_turns_per_s"], 1 / wall), "useful throughput")
    lengths = {}
    for name, values, key in (
        ("relay_received", trace["api"], "request_raw"), ("relay_sent", trace["api"], "response_raw"),
        ("provider_received", trace["provider"], "request_raw"), ("provider_sent", trace["provider"], "response_raw")
    ):
        lengths[name] = sum(len(row[key].encode()) for row in values)
    require(lengths == metrics["http_body_bytes"], "HTTP entity byte totals")
    latency = sorted((e["end_ns"] - e["start_ns"]) / 1e6 for e in trace["api"])
    n = len(latency)
    pcts = {"n": n, "p50_ms": latency[math.ceil(n * .5)-1], "p95_ms": latency[math.ceil(n * .95)-1],
            "max_ms": latency[-1]}
    require(pcts == metrics["api_latency"], "HTTP latency samples")
    first_admission = sends[0]["start_ns"]
    durable_read = next(e["end_ns"] for e in trace["api"] if e["method"] == "GET" and
                        e["path"] == "/api/sessions/" + trace["target"]["session_id"] and
                        any(t["id"] == trace["target"]["turn_id"] and t["state"] == "done"
                            for t in json.loads(e["response_raw"])["turns"]))
    return {"sqlite": checkpoints, "provider_replies": len(trace["provider"]),
            "durable_target_replies": 1, "native_lock_errors": 2 if blocked else 0,
            "provider_request_sha256": wire_hash, "target_request_sha256": digest(sends[0]["request_raw"].encode()),
            "pids": [p["pid"] for p in procs], "wall_s": wall, "sample_max_combined_rss_bytes": sampled_max,
            "http_body_bytes": lengths, "api_latency": pcts,
            "initial_send_to_first_http_observation_of_durable_reply_s": (durable_read-first_admission)/1e9,
            "input_sha256": {p.name: digest(p.read_bytes()) for p in sorted(folder.iterdir())
                             if p.is_file() and p.suffix in {".sqlite", ".log", ".json"}}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    require(read(args.directory / "environment.json")["relay"] == "338b4f230733278460781b2b05c9b0b368d75ca5",
            "unexpected Relay revision")
    result = {arm: check_arm(args.directory / arm, arm == "blocked") for arm in ("control", "blocked")}
    for key in ("target_request_sha256", "provider_request_sha256"):
        require(result["control"][key] == result["blocked"][key], "unmatched arms: " + key)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
