"""Audit saved DeepInfer judge-restart artifacts without importing or running DeepInfer."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3


TASKS = {f"q{i}" for i in range(8)}
ARMS = ("alias", "versioned", "reference")
EXPECTED_DB = {"alias": [3, 5, 8], "versioned": [3, 5, 11], "reference": [8]}
EXPECTED_CALLS = {"alias": [4, 3, 3], "versioned": [4, 3, 6], "reference": [8]}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def object_without_duplicates(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON keys")
    return obj


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=object_without_duplicates)


def read_rows(path):
    return [
        json.loads(line, object_pairs_hook=object_without_duplicates)
        for line in path.read_bytes().splitlines() if line.strip()
    ]


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def db_rows(path):
    # The scorer must have stopped. Reading via a URI prevents accidental DB creation.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"damaged SQLite file {path}")
        rows = db.execute("SELECT key, text, finish_reason FROM replies").fetchall()
    contents = {key: (text, reason) for key, text, reason in rows}
    require(len(contents) == len(rows), f"duplicate keys in {path}")
    for key, (text, reason) in contents.items():
        require(re.fullmatch("[0-9a-f]{64}", key), f"invalid key in {path}")
        require(text in {"correct", "wrong"} and reason == "stop", f"unusable saved verdict in {path}")
    return contents


def cache_key(event):
    require(event["payload"]["model"] == event["model"], "wire payload and recorded model disagree")
    obj = [["aime", event["task"], 0], "equivalence", event["base_url"].rstrip("/"), event["payload"]]
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def audit_arm(root, arm, events):
    folder = root / arm
    score_path = folder / "scored.jsonl"
    summary_path = folder / "summary.json"
    db_path = folder / "judge.sqlite3"
    scored = read_rows(score_path)
    summary = read_json(summary_path)
    cache = db_rows(db_path)
    files = [score_path, summary_path, db_path]
    require(len(scored) == 8 and {r["task_id"] for r in scored} == TASKS, f"{arm}: invalid scored task inventory")
    final = {}
    for row in scored:
        task = row["task_id"]
        require(row["sample_idx"] == 0 and row.get("finish_reason") == "stop", f"{arm}/{task}: unexpected rollout")
        require(row.get("judge_parsed") is True and not row.get("judge_error"), f"{arm}/{task}: no usable verdict")
        require(row["judge_raw"] in {"correct", "wrong"}, f"{arm}/{task}: unknown verdict text")
        require(row["correct"] is (row["judge_raw"] == "correct"), f"{arm}/{task}: score disagrees with saved verdict")
        final[task] = row["correct"]
    rate = sum(final.values()) / len(final)
    require(summary["bench"] == "aime" and summary["judge"] == "llm", f"{arm}: wrong native scorer")
    require(summary["coverage_complete"] is True and summary["num_rollouts"] == summary["num_tasks"] == 8,
            f"{arm}: incomplete coverage")
    require(summary["Pass@1"] == summary["score"] == rate, f"{arm}: native summary disagrees with rows")
    require(summary["task_accuracy"] == {task: float(score) for task, score in final.items()},
            f"{arm}: native per-task accuracy disagrees with rows")
    phase_ids = sorted({e["phase"] for e in events})
    if arm == "reference":
        require(phase_ids == [1], "cold reference must have a single phase numbered 1")
    else:
        require(phase_ids == [1, 2, 3], f"{arm}: expected three phases")

    pids = []
    row_counts = []
    counts = []
    held_tasks = []
    observed_replies = {}
    verified_keys = {}
    by_revision = {}
    require(len({e["base_url"].rstrip("/") for e in events}) == 1, f"{arm}: judge endpoint changed within the arm")
    for i, phase in enumerate(phase_ids):
        batch = [e for e in events if e["phase"] == phase]
        revision = "A" if arm != "reference" and i == 0 else "B"
        model = "judge-alias" if arm == "alias" else f"judge-{revision}"
        if arm == "reference":
            model = summary["judge_model"]
        counts.append(len(batch))
        held = [e for e in batch if e["held"]]
        stopped = arm != "reference" and i in (0, 1)
        require(len(held) == int(stopped), f"{arm}/{phase}: held request count")
        if held:
            require(batch[-1] is held[0], f"{arm}/{phase}: requests followed the blocked request")
            held_tasks.append(held[0]["task"])
        prior_for_phase = set()
        for e in batch:
            task = e["task"]
            require(task in TASKS and e["revision"] == revision and e["model"] == model, f"{arm}/{phase}: wrong task, revision or model")
            require(task not in prior_for_phase, f"{arm}/{phase}: duplicate task attempt")
            prior_for_phase.add(task)
            require(type(e["held"]) is bool, f"{arm}/{phase}: bad held flag")
            require(type(e["wire_request_bytes"]) is int and e["wire_request_bytes"] > 0, f"{arm}/{phase}: empty request")
            require(type(e["wire_response_bytes"]) is int and e["wire_response_bytes"] >= 0, f"{arm}/{phase}: invalid response length")
            key = cache_key(e)
            if e["held"]:
                require(e["wire_response_bytes"] == 0, f"{arm}/{phase}: held call has response bytes")
                require(key not in verified_keys, f"{arm}/{phase}: a held call was already cached")
                continue
            require(e["wire_response_bytes"] > 0, f"{arm}/{phase}: empty response")
            by_revision.setdefault(revision, []).append(task)
            identity = (task, model)
            require(identity not in observed_replies, f"{arm}/{phase}: duplicate successful call for one task/model")
            observed_replies[identity] = revision
            verified_keys[key] = ("correct" if revision == "A" else "wrong", "stop")
        phase_file = folder / f"phase-{phase}.json"
        phase_db = folder / f"phase-{phase}.sqlite3"
        files.extend((phase_file, phase_db))
        info = read_json(phase_file)
        require(type(info["pid"]) is int and info["pid"] > 0, f"{arm}/{phase}: invalid PID")
        pids.append(info["pid"])
        require(type(info["returncode"]) is int and (info["returncode"] != 0) == stopped, f"{arm}/{phase}: process return code")
        require(type(info["db_rows"]) is int and info["db_rows"] == len(observed_replies),
                f"{arm}/{phase}: database count vs successful task/model identities")
        phase_cache = db_rows(phase_db)
        require(phase_cache == verified_keys, f"{arm}/{phase}: database keys or verdicts differ from captured requests")
        if stopped:
            require(info["barrier_db_rows"] == len(phase_cache), f"{arm}/{phase}: observed barrier count vs stopped SQLite copy")
            require(cache_key(held[0]) not in phase_cache, f"{arm}/{phase}: held request acquired a verdict")
            retried = any(e["task"] == held[0]["task"] and e["phase"] > phase and not e["held"] for e in events)
            require(retried, f"{arm}/{phase}: interrupted task never received a successful later verdict")
        row_counts.append(info["db_rows"])
        if i == len(phase_ids) - 1:
            require(summary["judge_model"] == model, f"{arm}: native summary names a different final model")

    require(len(set(pids)) == len(pids), f"{arm}: scorer process identities are not distinct")
    a = set(by_revision.get("A", []))
    b = set(by_revision.get("B", []))
    require(a | b == TASKS, f"{arm}: tasks missing from both judge revisions")
    for task in TASKS:
        require(final[task] is (task not in b), f"{arm}/{task}: score disagrees with the last observed completed judge call")
    histogram = dict(Counter(text for text, _ in cache.values()))
    expected_text = Counter("correct" if rev == "A" else "wrong" for rev in observed_replies.values())
    require(histogram == dict(expected_text), f"{arm}: SQLite verdict counts disagree with completed wire calls")
    require(verified_keys == cache, f"{arm}: SQLite keys or verdicts disagree with wire payloads")
    require(row_counts[-1] == len(cache), f"{arm}: final SQLite row count")
    verified = {
        "phase_calls": counts, "phase_db_rows": row_counts, "distinct_scorer_pids": pids,
        "held_task_by_kill": held_tasks, "completed_tasks_by_revision": by_revision,
        "positive_tasks": sorted(t for t, correct in final.items() if correct), "pass_at_1": rate,
        "sqlite_verdicts": histogram, "verified_full_sqlite_keys_from_wire": True,
        "wire_request_bytes": sum(e["wire_request_bytes"] for e in events),
        "wire_response_bytes": sum(e["wire_response_bytes"] for e in events),
        "output_sha256": {str(p.relative_to(root)): file_digest(p) for p in files},
    }
    return final, verified


def audit(root):
    http_file = root / "http.jsonl"
    events = read_rows(http_file)
    require({e["arm"] for e in events} == set(ARMS), "unexpected or missing experiment arms")
    requests_by_task = {}
    for event in events:
        task = event["task"]
        body = {k: v for k, v in event["payload"].items() if k != "model"}
        if task in requests_by_task:
            require(requests_by_task[task] == body, f"{task}: non-model payload changed between attempts or arms")
        else:
            requests_by_task[task] = body
    results = {}
    verdicts = {}
    for arm in ARMS:
        verdicts[arm], results[arm] = audit_arm(root, arm, [e for e in events if e["arm"] == arm])
    cold = verdicts["reference"]
    differences = {a: sorted(t for t in TASKS if verdicts[a][t] != cold[t]) for a in ("alias", "versioned")}
    predictions = {
        "reference_has_eight_wrong": not any(cold.values()),
        "alias_three_differ_from_cold": len(differences["alias"]) == 3,
        "versioned_agrees_with_cold": not differences["versioned"],
        "preregistered_db_counts": all(results[a]["phase_db_rows"] == EXPECTED_DB[a] for a in ARMS),
        "preregistered_wire_calls": all(results[a]["phase_calls"] == EXPECTED_CALLS[a] for a in ARMS),
    }
    return {
        "http_sha256": file_digest(http_file), "arms": results, "differences_from_cold_by_task": differences,
        "predictions": predictions, "all_predictions_met": all(predictions.values()),
        "scope": "Pinned scorer with local deterministic judge replies. Each stopped SQLite backup and the final DB were checked by task/model request key against observed HTTP payloads. Byte totals refer to bodies and exclude HTTP headers.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="directory containing the three arms and http.jsonl")
    args = parser.parse_args()
    print(json.dumps(audit(args.root), indent=2, sort_keys=True))
