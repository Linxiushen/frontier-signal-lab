"""Check the commit-cut workload directly from read-only SQLite and captured HTTP."""
import argparse
from contextlib import closing
import hashlib
import json
import math
import sqlite3
from pathlib import Path


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", str(path))
        return [dict(row) for row in db.execute("SELECT * FROM turns ORDER BY id")]


def audit_arm(root):
    t = read(root / "trace.json")
    m = read(root / "metrics.json")
    api = t["api"]
    jobs = t["provider"]
    preserved = root.name == "commit-first"
    require(m["completed"] and not t["provider_errors"], root.name)
    def item(label, epoch):
        entries = [r for r in api if r["label"] == label and r["epoch"] == epoch]
        require(len(entries) == 1, (label, epoch))
        return entries[0]

    def response(r):
        return json.loads(r["response_raw"])

    processes = t["processes"]
    require(len(processes) == len({p["pid"] for p in processes}) == 3, "distinct native workers")
    for i in (0, 1):
        p = processes[i]
        require(p["forced_kill"] and p["exit_code"] != 0 and p["exit_ns"] < processes[i + 1]["ready_ns"],
                "forced exit and reopen order")
    for r in api:
        require(r["pid"] == processes[r["epoch"]-1]["pid"], "HTTP client epoch")
    require(len(jobs) == (1 if preserved else 2), "provider calls")
    cut = t["lock_boundary"]
    require(jobs[0]["received_ns"] <= cut["acquired_ns"] < cut["adapter_return_ns"] and
            jobs[0]["write"] == "returned", "adapter and writer barrier")
    require(item("during-lock", 1)["start_ns"] >= cut["adapter_return_ns"] + 6_000_000_000,
            "writer hold after native adapter return")
    if preserved:
        require(cut["released_ns"] < processes[0]["kill_ns"], "writer release before kill")
    else:
        require(processes[0]["exit_ns"] < cut["released_ns"], "kill before writer release")
    markers = []
    for i in range(1, 4):
        lines = (root / f"stdout-{i}.log").read_bytes().splitlines()
        markers.append([json.loads(s.removeprefix(b"ADAPTER_RETURN ")) for s in lines
                        if s.startswith(b"ADAPTER_RETURN ")])
    require(markers[0] == [[cut["adapter_return_ns"], 1, "receipt-1"]] and not markers[1],
            "first response identity and keyless epoch")
    require([r[1:] for r in markers[2]] == ([] if preserved else [[2, "receipt-2"]]),
            "terminal adapter-return markers")
    confirmed = item("confirmed-send", 1)
    denied = item("history-consent-omitted", 1)
    require(denied["status"] == 409 and response(denied).get("confirm_history_required") is True and
            confirmed["start_ns"] > denied["end_ns"] and jobs[0]["received_ns"] > confirmed["start_ns"],
            "history permission boundary")
    request = json.loads(confirmed["request_raw"])
    require(request["confirm_history"] is True and request["context"] == "recent", "approved context")
    ident = response(confirmed)["id"]
    saved = {}
    for label, expected_state, attempt, receipt in (
        ("after-first-exit", "done" if preserved else "pending", 1, "receipt-1" if preserved else None),
        ("before-second-exit", "done" if preserved else "failed", 1, "receipt-1" if preserved else None),
        ("final", "done", 1 if preserved else 2, "receipt-1" if preserved else "receipt-2"),
    ):
        db = rows(root / (label + ".sqlite"))
        require(len(db) == (2 if label == "after-first-exit" else 3), "unexpected number of persisted turns")
        seed, target = db[:2]
        require(seed["model"] == "demo" and seed["state"] == "done" and seed["id"] == request["revision"]
                and seed["session_id"] == target["session_id"], "seed or target identity")
        require(target["request_id"] == request["request_id"] and target["prompt"] == request["prompt"] and
                (target["id"], target["state"], target["attempt"], target["reply"]) ==
                (ident, expected_state, attempt, receipt), f"durable state {label}")
        conversation = [{"role": "user", "content": seed["prompt"]},
                        {"role": "assistant", "content": seed["reply"]},
                        {"role": "user", "content": target["prompt"]}]
        require(json.loads(target["context"]) == ([] if expected_state=="done" else conversation),
                "retry context or cleanup")
        if len(db) == 3:
            side = db[-1]
            require(side["session_id"] != target["session_id"] and side["model"] == "demo"
                    and side["state"]=="done" and side["prompt"]=="demo-2", "independent session")
        saved[label] = dict(state=target["state"], attempt=attempt, reply=receipt)
    for epoch in (2, 3):
        replay = item("same-id-replay", epoch)
        require(replay["status"] == 202 and response(replay)["id"] == ident and
                json.loads(replay["request_raw"]) == request, "idempotent replay")
    require(item("keyless-confirmed-retry", 2)["status"] == (409 if preserved else 400) and
            item("stale-retry", 3)["status"] == item("unconfirmed-retry", 3)["status"] == 409,
            "retry gates")
    if not preserved:
        retry = item("confirmed-retry", 3)
        require(retry["status"]==202 and response(retry)["id"] == ident and
                jobs[1]["received_ns"] >= retry["start_ns"] and
                json.loads(retry["request_raw"]) == {"attempt": 1, "confirm_retry": True},
                "second dispatch requires explicit retry")
    require(len({j["request_raw"] for j in jobs}) == 1 and
            all(json.loads(j["request_raw"])["messages"]==conversation for j in jobs),
            "approved conversation changed on dispatch")
    independent = response(item("final-independent", 3))
    require(len(independent["turns"]) == 1 and independent["id"] == side["session_id"],
            "wrong independent conversation returned")
    independent_turn = independent["turns"][0]
    require(independent_turn["reply"] == side["reply"] and independent_turn["id"] == side["id"]
            and independent_turn["prompt"] == side["prompt"] and "0 轮历史" in side["reply"],
            "unexpected history in independent demo")
    require(all(json.loads(j["response_raw"])["choices"][0]["message"]["content"] == f"receipt-{i}"
                for i,j in enumerate(jobs,1)), "fixture response")
    for ep, label, state in ((1, "during-lock", "pending"), (2, "reopened-without-key",
                "done" if preserved else "failed"), (3, "reopened-with-key","done" if preserved else "failed")):
        turn = response(item(label, ep))["turns"][-1]
        require(turn["id"] == ident and turn["state"] == state and turn["attempt"] == 1, (label,state))
    done = [r for r in api if r["label"] in ("visible-before-exit","final-target")
            and response(r)["turns"][-1]["state"] == "done"]
    require(done and response(done[-1])["turns"][-1]["reply"] == saved["final"]["reply"], "final HTTP result")
    durations = sorted((r["end_ns"]-r["start_ns"])/1e6 for r in api)
    peak = max(s[1]+(s[3] or 0) for s in t["rss"])
    require({p["pid"] for p in processes} <= {s[2] for s in t["rss"] if s[3] is not None}, "missing worker RSS")
    require(len(api)<=160 and peak==m["sample_max_combined_rss_bytes"] <=536870912 and m["wall_s"]<=120,
            "resource budget")
    traffic = dict(relay_received=sum(len(r["request_raw"].encode()) for r in api),
                   relay_sent=sum(len(r["response_raw"].encode()) for r in api),
                   provider_received=sum(len(j["request_raw"].encode()) for j in jobs),
                   provider_sent=sum(len(j["response_raw"].encode()) for j in jobs))
    require(traffic == m["http_body_bytes"], "HTTP byte totals")
    return dict(snapshots=saved, provider_calls=len(jobs), provider_request_sha256=jobs[0]["request_sha256"],
                first_reply_survived=saved["final"]["reply"]=="receipt-1", denied_automatic_dispatches=0,
                wall_s=m["wall_s"], final_turns_per_s=1/m["wall_s"], http_operations=len(api),
                e2e_first_visible_s=(done[0]["end_ns"]-confirmed["start_ns"])/1e9,
                e2e_final_confirmed_s=(done[-1]["end_ns"]-confirmed["start_ns"])/1e9,
                http_p50_ms=durations[math.ceil(.5*len(durations))-1],
                http_p95_ms=durations[math.ceil(.95*len(durations))-1],
                rss_samples=len(t["rss"]), peak_rss_bytes=peak, body_bytes=traffic,
                sampler_cpu_ms=m["sampler_cpu_ms"], backup_wall_ms=m["backup_wall_ms"],
                trace_write_ms=m["trace_write_ms"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    root = parser.parse_args().output
    manifest = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*") if p.is_file() and p != root / "manifest.json"}
    require(manifest == read(root / "manifest.json"), "raw file hashes")
    result = {arm:audit_arm(root / arm) for arm in ("commit-first","exit-first")}
    require(len({r["provider_request_sha256"] for r in result.values()}) == 1, "mismatched workloads")
    print(json.dumps({"verified_files":len(manifest), "arms":result}, indent=2))


if __name__ == "__main__":
    main()
