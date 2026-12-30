"""Read archived Relay raw evidence and print an independent audit as JSON."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import sys
from uuid import uuid5, NAMESPACE_URL


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def byte_length(value, ascii=True):
    return len(json.dumps(value, ensure_ascii=ascii).encode())


def percentiles(durations_ns):
    values = sorted(n / 1e6 for n in durations_ns)
    return {"n": len(values), "p50_ms": values[math.ceil(len(values) / 2) - 1],
            "p95_ms": values[math.ceil(len(values) * 0.95) - 1], "max_ms": values[-1]}


def check_arm(folder):
    dbfile = folder / "relay.sqlite"
    with closing(sqlite3.connect(dbfile.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        turns = {r["prompt"]: dict(r) for r in db.execute("select * from turns")}
        assert len(turns) == db.execute("select count(*) from turns").fetchone()[0]
        session_ids = {r[0] for r in db.execute("select id from sessions")}
    trace_path = folder / "trace.json"
    trace = read(trace_path)
    metrics = read(folder / "metrics.json")
    api, jobs, samples = trace["api"], trace["jobs"], trace["rss_samples"]
    by_prompt = defaultdict(list)
    relay_bytes = [0, 0]
    for event in api:
        payload = event["payload"]
        if payload and "prompt" in payload:
            by_prompt[payload["prompt"]].append(event)
        request_size = 0 if payload is None else byte_length(payload)
        response_size = byte_length(event["result"], ascii=False)
        assert (request_size, response_size) == (event["request_bytes"], event["response_bytes"])
        relay_bytes[0] += request_size
        relay_bytes[1] += response_size
    assert session_ids == {e["result"]["id"] for e in api if e["status"] == 201}
    job_prompts = [j["body"]["messages"][-1]["content"] for j in jobs]
    assert Counter(job_prompts) == Counter(turns.keys())
    provider_bytes = [0, 0]
    endpoints = []
    wire_models = {"deepseek": "deepseek-v4-flash", "kimi": "kimi-k3.1-pro", "minimax": "MiniMax-M4"}
    for j, prompt in zip(jobs, job_prompts, strict=True):
        request_size = byte_length(j["body"])
        response_size = byte_length({"choices": [{"message": {"content": prompt + " reply"}, "finish_reason": "stop"}]})
        assert j["prompt"] == prompt and j["body"]["model"] == wire_models[turns[prompt]["model"]]
        assert (request_size, response_size) == (j["request_bytes"], j["response_bytes_attempted"])
        provider_bytes[0] += request_size
        provider_bytes[1] += response_size
        assert j["enter_ns"] < j["finished_ns"]
        endpoints += [(j["enter_ns"], 1), (j["finished_ns"], -1)]
    current = peak = 0
    for _, delta in sorted(endpoints):
        current += delta
        peak = max(peak, current)
    assert current == 0
    measurement_bytes = {"relay_received":relay_bytes[0], "relay_sent":relay_bytes[1],
                         "provider_received":provider_bytes[0], "provider_attempted_response":provider_bytes[1]}
    assert measurement_bytes == metrics["http_body_bytes"]
    admissions, active_at_probe, wave_pids, terminal_timing = [], [], [], []
    held_rows = []
    last_held_finish = max(j["finished_ns"] for j in jobs if j["prompt"].startswith("held-"))
    for wave in range(3):
        responses = [by_prompt[f"held-{wave}-{i}"][0] for i in range(4)]
        statuses = [e["status"] for e in responses]
        expected = [202 if wave == 0 or folder.name == "two_restarts" else 503] * 4
        assert statuses == expected
        admissions.append(statuses.count(202))
        probe = by_prompt[f"probe-{wave}"][0]
        assert probe["status"] == 503 and len({e["pid"] for e in responses + [probe]}) == 1
        wave_pids.append(probe["pid"])
        active_at_probe.append(sum(j["enter_ns"] <= probe["end_ns"] < j["finished_ns"] for j in jobs))
        for event in responses + [probe]:
            prompt = event["payload"]["prompt"]
            sid = event["path"].split("/")[3]
            assert sid in session_ids
            if event["status"] == 503:
                assert all(r["session_id"] != sid for r in turns.values())
                continue
            row = turns[prompt]
            assert row["session_id"] == sid and row["id"] == event["result"]["id"]
            assert row["request_id"] == event["payload"]["request_id"] == uuid5(NAMESPACE_URL, f"{folder.name}/{prompt}").hex
            assert row["attempt"] == 1
            stopped = prompt.endswith("-0")
            expected_state = "stopped" if stopped else ("failed" if folder.name == "two_restarts" and wave < 2 else "done")
            assert row["state"] == expected_state
            assert row["reply"] == (prompt + " reply" if expected_state == "done" else None)
            stops = [e for e in api if e["path"] == event["path"] + f"/{row['id']}/stop"]
            assert [e["status"] for e in stops] == ([200] if stopped else [])
            observations = [e for e in api if e["method"] == "GET" and e["path"] == f"/api/sessions/{sid}"
                            and e["end_ns"] >= last_held_finish and any(t["id"] == row["id"] and t["state"] == row["state"] for t in e["result"]["turns"])]
            terminal_timing.append(observations[0]["end_ns"] - event["start_ns"])
            held_rows.append(row)
    first, replay = by_prompt["held-0-0"]
    assert first["payload"] == replay["payload"] and first["path"] == replay["path"] and first["result"] == replay["result"]
    assert first["status"] == replay["status"] == 202
    denied, confirmed = by_prompt["continue"]
    assert denied["status"] == 409 and denied["result"]["count"] == 1 and denied["result"]["confirm_history_required"] is True
    assert "confirm_history" not in denied["payload"] and confirmed["payload"] == {**denied["payload"], "confirm_history": True}
    assert confirmed["status"] == 202 and denied["end_ns"] < confirmed["start_ns"]
    assert turns["control"]["state"] == turns["continue"]["state"] == "done"
    assert turns["control"]["session_id"] == turns["continue"]["session_id"] == confirmed["path"].split("/")[3]
    assert turns["control"]["id"] == denied["payload"]["revision"]
    followup = next(j for j in jobs if j["prompt"] == "continue")
    assert followup["enter_ns"] >= confirmed["start_ns"]
    assert followup["body"]["messages"] == [{"role":"user","content":"control"},{"role":"assistant","content":"control reply"},{"role":"user","content":"continue"}]
    assert set(wave_pids) == {s[2] for s in samples if s[3]} == {e["pid"] for e in api}
    assert len(set(wave_pids)) == (3 if folder.name == "two_restarts" else 1)
    states = Counter(t["state"] for t in held_rows)
    api_latency = percentiles(e["end_ns"] - e["start_ns"] for e in api)
    terminal_latency = percentiles(terminal_timing)
    assert api_latency == metrics["api_latency"] and terminal_latency == metrics["observed_terminal_latency"]
    assert peak == metrics["peak_outstanding"] and metrics["bound_passed"] == (peak <= 4)
    assert metrics["admitted"] == len(held_rows) and metrics["wave_terminal"] == states
    assert len(jobs) == metrics["provider_completions"] and metrics["wave_candidates"] == 12
    assert digest(trace_path) == metrics["trace_sha256"] and trace_path.stat().st_size == metrics["trace_bytes"]
    assert max(s[1] for s in samples) == metrics["sampled_driver_provider_max_rss_bytes"]
    assert max(s[3] or 0 for s in samples) == metrics["sampled_relay_max_rss_bytes"] and len(samples) == metrics["samples"]
    lower_bound = (api[-1]["end_ns"] - samples[0][0]) / 1e9
    assert lower_bound <= metrics["wall_s"] and math.isclose(states["done"] / metrics["wall_s"], metrics["useful_wave_turns_per_s"])
    return {"input_hashes":{name:digest(folder / name) for name in ["trace.json","relay.sqlite","metrics.json","server.log"]},
            "peak_unfinished_from_fixture_timestamps":peak, "wave_pids":wave_pids,"active_at_probe_response":active_at_probe,
            "wave_admitted_from_four":admissions,"done_fraction_of_admitted":[states["done"],len(held_rows)],"wave_sqlite_terminal":states,
            "useful_completed_wave_turns":states["done"],"arm_wall_s_reported":metrics["wall_s"],
            "wall_s_lower_bound_first_sample_to_last_api_end":lower_bound,"throughput_reusing_reported_denominator":states["done"]/metrics["wall_s"],
            "completed_fixture_jobs":len(jobs),"fixture_response_write_outcomes":Counter(j["write"] for j in jobs),
            "api_latency":api_latency,"terminal_observation_latency":terminal_latency,"json_entity_bytes":measurement_bytes,
            "replay_same_id_and_one_fixture_call":True,"no_row_for_overloads":True,"authorized_followup_only_and_exact_history":True,
            "rss_samples":len(samples),"max_rss_relay":metrics["sampled_relay_max_rss_bytes"],"max_rss_driver_and_fixture":metrics["sampled_driver_provider_max_rss_bytes"]}


if __name__ == "__main__":
    raw = Path(sys.argv[1])
    results = {arm: check_arm(raw / arm) for arm in ("no_restart", "two_restarts")}
    print(json.dumps(results, indent=2))
