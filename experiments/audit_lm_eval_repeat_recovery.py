"""Audit the repeat-recovery workload using only the saved native output and logs."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
import pickle
import sqlite3
import statistics
from pathlib import Path


PROMPTS = {"Repeat fixture alpha", "Repeat fixture bravo"}
TASK = "repeat_recovery"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def saved_responses(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], str(path))
        records = db.execute('SELECT key, value FROM "unnamed"').fetchall()
    # SqliteDict uses pickle. Compare the two precomputed allowed literals
    # without executing any serialized object in the evidence being audited.
    allowed = {
        pickle.dumps(value, protocol=protocol): value
        for value in ("N", "Y")
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1)
    }
    return {key: allowed[bytes(value)] for key, value in records}


def audit_native(path, arm):
    data = read(path)
    samples = data["samples"][TASK]
    require(len(samples) == 2, f"expected two samples in {path}")
    decisions = {}
    for sample in samples:
        (arguments,) = sample["arguments"]
        prompt, kwargs = arguments
        require(prompt in PROMPTS and prompt not in decisions, f"unexpected prompt {prompt}")
        require(kwargs["temperature"] == 0.7 and kwargs["max_gen_toks"] == 1, str(kwargs))
        require(kwargs["until"] == ["\n"] or kwargs["until"] == "\n", str(kwargs))
        if arm == "implicit":
            require("do_sample" not in kwargs, f"unexpected sample flag: {arm}")
        else:
            require(kwargs.get("do_sample") is True, f"unexpected sample flag: {arm}")
        (votes,) = sample["resps"]
        require(len(votes) == 3 and set(votes) <= {"Y", "N"}, f"invalid votes: {votes}")
        majority = Counter(votes).most_common(1)[0][0]
        require(sample["filter"] == "majority" and sample["filtered_resps"] == [majority],
                f"native majority disagrees on {prompt}")
        require(sample["target"] == "Y", f"unexpected target on {prompt}")
        require(sample["acc"] == int(majority == "Y"), f"native item score mismatch on {prompt}")
        key = hashlib.sha256(json.dumps(["generate_until", *arguments]).encode()).hexdigest()
        decisions[prompt] = dict(votes=votes, majority=majority, cache_key=key)
    score = sum(row["majority"] == "Y" for row in decisions.values()) / len(decisions)
    require(score == data["results"][TASK]["acc,majority"], f"native aggregate disagrees in {path}")
    return decisions, score


def audit_wire(path):
    arrivals = {}
    replies = {}
    aborted = set()
    delays = []
    sizes = Counter()
    payloads = {}
    by_prompt = defaultdict(list)
    for line in path.read_bytes().splitlines():
        event = json.loads(line)
        request_id = event["request_id"]
        if "raw" in event:
            require(json.loads(event["raw"]) == event["body"], f"wire body mismatch in {path}")
            sizes[event["event"]] += len(event["raw"].encode())
        if event["event"] == "arrival":
            require(request_id not in arrivals, f"duplicate arrival in {path}")
            body = event["body"]
            prompt = body["prompt"]
            if isinstance(prompt, list) and len(prompt) == 1:
                prompt = prompt[0]
            require(prompt in PROMPTS, f"unexpected prompt {prompt}")
            require(body["model"] == "fixture" and body["temperature"] == 0.7
                    and body["max_tokens"] == 1 and body["seed"] == 1234
                    and "\n" in body["stop"], f"wrong provider inputs: {body}")
            require(payloads.setdefault(prompt, body) == body, f"wire inputs changed for {prompt}")
            arrivals[request_id] = prompt
        elif event["event"] == "response":
            require(request_id in arrivals and request_id not in replies, f"orphan response in {path}")
            prompt = arrivals[request_id]
            answer = event["body"]["choices"][0]["text"]
            require(answer == ("Y" if by_prompt[prompt] else "N"), f"fixture sequence error: {prompt}")
            by_prompt[prompt].append(answer)
            replies[request_id] = answer
            delays.append(event["latency_ms"])
        elif event["event"] == "aborted":
            require(request_id in arrivals and request_id not in aborted, f"unexpected abort in {path}")
            aborted.add(request_id)
        else:
            raise ValueError(f"unexpected wire event in {path}: {event['event']}")
    require(set(arrivals) - set(replies) == aborted, f"unaccounted provider arrivals in {path}")
    return arrivals, replies, by_prompt, payloads, delays, sizes


def audit(root):
    expected = {}
    for line in (root / "SHA256SUMS").read_text().splitlines():
        digest, path = line.split("  ", 1)
        require(path not in expected, f"duplicate manifest entry: {path}")
        expected[path] = digest
    actual = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in root.rglob("*") if p.is_file() and p != root / "SHA256SUMS"}
    require(actual == expected, "raw artifact hash or inventory mismatch")
    run = read(root / "run.json")
    require(run["base"] == "65a25f43a712bceced763bcb2a1e31e16936253f" and
            run["status"] == "completed", "missing completed pinned workload")
    output = {}
    shared_payloads = {}
    for arm in ("implicit", "explicit"):
        arm_dir = root / arm
        phases = []
        pids = set()
        latencies = []
        observed_prompts = set()
        for number in (1, 2, 3):
            phase_dir = arm_dir / f"phase-{number}"
            info = read(phase_dir / "phase.json")
            arrivals, replies, new_votes, payloads, delays, sizes = audit_wire(phase_dir / "wire.jsonl")
            latencies.extend(delays)
            observed_prompts.update(payloads)
            for prompt, body in payloads.items():
                require(shared_payloads.setdefault(prompt, body) == body, f"wire payload mismatch: {prompt}")
            cache = saved_responses(phase_dir / "cache.sqlite")
            require(info["arrivals"] == len(arrivals) and info["completions"] == len(replies),
                    f"native vs wire counts disagree in {phase_dir}")
            require(info["pid"] not in pids, f"worker PID reused within {arm}")
            pids.add(info["pid"])
            rss_samples = [sum(json.loads(line)["rss"].values())
                           for line in (phase_dir / "rss.jsonl").read_bytes().splitlines()]
            require(max(rss_samples) == info["rss_peak_bytes"] <= 1_342_177_280,
                    f"RSS sample mismatch or cap exceeded in {phase_dir}")
            require(sizes["arrival"] == info["request_body_bytes"]
                    and sizes["response"] == info["response_body_bytes"], f"body byte count in {phase_dir}")
            row = dict(arrivals=len(arrivals), completions=len(replies), pid=info["pid"],
                       cache=cache, elapsed_s=info["elapsed_s"], rss_peak_bytes=info["rss_peak_bytes"],
                       observer_s=info["rss_and_sqlite_observation_s"],
                       request_bytes=sizes["arrival"], response_bytes=sizes["response"])
            if number == 1:
                require(len(arrivals) == 2 and len(replies) == 1 and list(cache.values()) == ["N"],
                        f"barrier did not commit one reply and withhold another in {arm}")
                require(not (phase_dir / "native.json").exists(), f"interrupted worker completed in {arm}")
                first_prompt = arrivals[next(iter(replies))]
                require(info["barrier"]["elapsed_s"] <= 45 and info["killed_utc"]
                        and info["exit_code"] != 0, f"invalid worker termination in {arm}")
            else:
                require(len(arrivals) == len(replies), f"unfinished request in {phase_dir}")
                decisions, score = audit_native(phase_dir / "native.json", arm)
                require(info["accuracy"] == score and info["exit_code"] == 0, f"invalid worker result in {arm}")
                require(set(cache) == {d["cache_key"] for d in decisions.values()},
                        f"durable keys disagree with native arguments in {phase_dir}")
                require(phases[0]["cache"] == {decisions[first_prompt]["cache_key"]: "N"},
                        f"durable barrier key disagrees with first completed request in {arm}")
                independently_served = 0
                for prompt, decision in decisions.items():
                    key = decision["cache_key"]
                    if new_votes[prompt]:
                        require(new_votes[prompt] == decision["votes"], f"served votes disagree: {prompt}")
                        require(cache[key] == new_votes[prompt][-1], f"last write mismatch: {prompt}")
                        independently_served += 1
                    else:
                        previous = phases[-1]["cache"][key]
                        require(decision["votes"] == [previous] * 3 and cache[key] == previous,
                                f"replayed votes disagree with durable value: {prompt}")
                row.update(decisions=decisions, accuracy=score, fully_served_items=independently_served)
            phases.append(row)
        elapsed = run["arms"][arm]["elapsed_s"]
        require(observed_prompts == PROMPTS and elapsed <= 160 and sum(p["arrivals"] for p in phases) <= 14,
                f"incomplete observation or budget exceeded in {arm}")
        output[arm] = {"phases": phases, "arm_elapsed_s": elapsed, "scored_items_per_s": 4 / elapsed,
                       "handler_p50_ms": statistics.median(latencies),
                       "handler_p95_ms": sorted(latencies)[math.ceil(.95 * len(latencies)) - 1],
                       "passes_repeat_consistency": all(
            phase["fully_served_items"] == 2 and phase["accuracy"] == 1 for phase in phases[1:])}
    require(set(shared_payloads) == PROMPTS, "missing provider inputs")
    return {"arms": output, "verified_raw_files": len(actual), "shared_provider_payloads": shared_payloads}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.output), indent=2))
