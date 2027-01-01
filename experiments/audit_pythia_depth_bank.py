"""Audit Pythia depth-mixer receipts without importing model or training code."""
import argparse
import hashlib
import json
import math
import random
from pathlib import Path


PROTOCOL = Path(__file__).resolve().parents[1] / "research/protocols/pythia-depth-bank-v1.json"
YEARS = list(range(2001, 2026, 4))
RSS_CAP = 9 * 1024**3 // 4


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def number(value, name, minimum=0):
    check(type(value) in (float, int) and math.isfinite(value) and value >= minimum, name)
    return value


def integer(value, name, minimum=1):
    check(type(value) is int and value >= minimum, name)
    return value


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def external_job(job, timeout, folder, prefix=""):
    pid = integer(job["actual_pid"], "invalid worker PID")
    check(0 < number(job["wall_s"], "job wall") <= timeout, "job timeout")
    check(integer(job["tree_peak_rss"], "tree RSS") <= RSS_CAP, "worker tree exceeded RSS cap")
    check(int((folder / (prefix + "pid.txt")).read_text()) == pid, "worker PID marker")
    samples = read(folder / (prefix + "rss.json"))
    check(len(samples) == job["samples"] > 0, "parent RSS sample count")
    check(any(str(pid) in s["rss"] for s in samples), "actual interpreter absent from RSS samples")
    peak = max(sum(number(v, "PID RSS") for v in s["rss"].values()) for s in samples)
    check(peak == job["tree_peak_rss"], "sampled tree peak reconstruction")
    number(job["parent_observer_s"], "parent observer time")


def audit_train(raw, case, schedule, seal, manifest):
    seed, budget, mode = case.split("-")
    seed = int(seed)
    data = read(raw / case / "train.json")
    job = read(raw / case / "job.json")
    external_job(job, 180, raw / case)
    check((data["case"], data["mode"], data["seed"]) == (case, mode, seed), f"{case} identity")
    check(data["pid"] == job["actual_pid"], f"{case} training PID")
    checksum = manifest[f"{case}/ckpt.pt"]
    check(checksum == job["checkpoint_sha256"] == seal["checkpoints"][case], f"{case} checkpoint")
    check((raw / case / "ckpt.pt").stat().st_size > 0, f"{case} empty checkpoint")
    hash_s = number(job["checkpoint_hash_s"], "checkpoint hash time")
    backend = data["memory_backend"]
    check(backend == "Windows GetProcessMemoryInfo", f"{case} memory backend")
    peak = integer(data["peak_bytes"], "native peak working set")
    check(peak <= RSS_CAP, f"{case} native memory cap")
    check((data["threads"], data["interop_threads"], data["transformers_version"]) ==
          (2, 1, "4.57.3"), f"{case} worker configuration")
    loop = number(data["loop_s"], "loop time")
    check(0 < loop <= job["wall_s"], f"{case} loop timing")
    nblocks = integer(data["train_blocks"], "train block count")
    generator = random.Random(seed)
    steps = data["steps"]
    check(isinstance(steps, list) and steps, f"{case} empty steps")
    stage_keys = ("step_s", "forward_s", "backward_s", "optimizer_s", "mixer_s", "data_s",
                  "zero_grad_s", "observer_s")
    previous = 0.0
    for index, row in enumerate(steps):
        check(row["index"] == index, f"{case} step sequence")
        ids = [generator.randrange(nblocks) for _ in range(schedule["batch"])]
        check(row["block_ids"] == ids, f"{case} step {index} training block selection")
        number(row["loss"], f"{case} step {index} loss")
        for key in stage_keys:
            number(row[key], f"{case} step {index} {key}")
        stamp = number(row["elapsed_s"], f"{case} step elapsed")
        check(previous < stamp <= loop + 1e-6, f"{case} elapsed order")
        previous = stamp
    if budget == "token":
        check(len(steps) == schedule["token_steps"], f"{case} token budget")
    else:
        lower, upper = schedule["time_loop_range_seconds"]
        check(lower <= loop <= upper, f"{case} time budget")
        crossing = schedule["time_loop_seconds"]
        check(steps[-1]["elapsed_s"] >= crossing and
              (len(steps) == 1 or steps[-2]["elapsed_s"] < crossing),
              f"{case} not stopped at first complete step across the budget")
    gate = number(data["gate_max_abs"], f"{case} gate") if mode != "dense" else data["gate_max_abs"]
    query = number(data["query_max_abs"], f"{case} query") if mode != "dense" else data["query_max_abs"]
    if mode != "dense":
        check(gate > 0 and query > 0, f"{case} missing learned adapter updates")
    later = [row["step_s"] for row in steps[1:]]
    targets = len(steps) * schedule["targets_per_step"]
    return {
        "checkpoint_sha256": checksum, "pid": job["actual_pid"], "train_blocks": nblocks,
        "steps": len(steps), "targets": targets, "first_loss": steps[0]["loss"],
        "last_training_loss": steps[-1]["loss"], "gate_max_abs": gate, "query_max_abs": query,
        "native_peak_bytes": peak, "memory_backend": backend, "sampled_tree_peak_bytes": job["tree_peak_rss"],
        "loop_s": loop, "job_wall_s": job["wall_s"], "checkpoint_hash_s": hash_s,
        "finished_ns": integer(job["finished_ns"], "worker completion time"),
        "checkpoint_save_s": number(data["checkpoint_save_s"], "save time"),
        "load_and_setup_s": number(data["load_and_setup_s"], "load and setup time"),
        "parent_observer_s": job["parent_observer_s"], "rss_samples": job["samples"],
        "model_parameters": integer(data["model_parameters"], "model parameter count"),
        "mixer_parameters": integer(data["mixer_parameters"], "mixer parameter count", 0),
        "targets_per_loop_s": targets / loop, "targets_per_job_s": targets / job["wall_s"],
        "cold_first_step_s": steps[0]["step_s"],
        "later_p50_step_s": percentile(later, .5) if later else None,
        "later_p95_step_s": percentile(later, .95) if later else None,
        "stage_seconds_summed": {key: math.fsum(row[key] for row in steps) for key in stage_keys},
    }


def audit_endpoint(entry, expected_hash):
    check(entry["checkpoint_sha256"] == expected_hash, "evaluated checkpoint mismatch")
    docs = entry["documents"]
    check([row["year"] for row in docs] == YEARS, "held-out years or order")
    counts, sums = [], []
    for doc in docs:
        count = integer(doc["targets"], "held-out targets")
        check(count % 64 == 0 and count <= 8 * 64, "held-out block size or budget")
        counts.append(count)
        sums.append(number(doc["nll_sum"], "per-document summed NLL"))
    total = sum(counts)
    nll = math.fsum(sums) / total
    check(total == entry["targets"] and math.isclose(nll, number(entry["nll"], "endpoint NLL"),
          rel_tol=1e-12, abs_tol=1e-12), "reported endpoint NLL or target count")
    return counts, nll


def audit(raw):
    spec = read(PROTOCOL)
    schedule = spec["schedule"]
    order = schedule["order"]
    plan = read(raw / "plan.json")
    check(plan["protocol_sha256"] == digest(PROTOCOL), "protocol digest")
    seal = read(raw / "training-seal.json")
    final = read(raw / "final.json")
    final_job = read(raw / "final-job.json")
    check(plan["order"] == order and len(order) == len(set(order)) == 12, "run order or cases")
    check(set(seal["checkpoints"]) == set(order), "sealed cases")
    check(integer(seal["created_ns"], "training seal time") <
          integer(final["holdout_open_ns"], "holdout open time"), "holdout opened before seal")
    for name in ("weights", "config", "tokenizer", "corpus"):
        expected = spec["source"]["sha256"] if name == "corpus" else spec["model"][name + "_sha256"]
        check(plan["asset_sha256"][name] == expected, f"{name} asset digest")
    manifest = read(raw / "manifest.json")
    actual_files = {p.relative_to(raw).as_posix(): digest(p) for p in raw.rglob("*")
                    if p.is_file() and p != raw / "manifest.json"}
    check(actual_files == manifest, "raw file manifest differs")
    cases = {case: audit_train(raw, case, schedule, seal, manifest) for case in order}
    completion = [v["finished_ns"] for v in cases.values()]
    check(all(a < b for a, b in zip(completion, completion[1:])) and completion[-1] <= seal["created_ns"],
          "worker completion or seal order")
    train_docs, train_blocks = read(raw / "train-documents.json"), read(raw / "train.json")
    train_years = [d["year"] for d in train_docs]
    check(train_years and sorted(train_years) == train_years and max(train_years) <= 1997, "training years")
    check(sum(integer(d["blocks"], "per-document train blocks", 0) for d in train_docs) ==
          len(train_blocks) and all(len(b) == 65 for b in train_blocks), "prepared block record")
    check(all(v["train_blocks"] == len(train_blocks) for v in cases.values()), "worker training block count")
    check(len({v["train_blocks"] for v in cases.values()}) == 1, "unmatched training dataset")
    check(len({v["memory_backend"] for v in cases.values()}) == 1, "unmatched memory endpoints")
    check(set(final["endpoints"]) == {"initial", *order}, "final endpoint coverage")
    initial_counts, initial_nll = audit_endpoint(final["endpoints"]["initial"], spec["model"]["weights_sha256"])
    for case, data in cases.items():
        counts, nll = audit_endpoint(final["endpoints"][case], data["checkpoint_sha256"])
        check(counts == initial_counts, f"{case} unmatched held-out tokens")
        data["final_nll"] = nll
    comparisons = []
    for seed in schedule["seeds"]:
        seed_losses = [v["first_loss"] for k, v in cases.items() if k.startswith(f"{seed}-")]
        check(max(seed_losses) - min(seed_losses) <= 1e-6, f"{seed} initial forward mismatch")
        for budget in ("token", "time"):
            dense, full, bank = (cases[f"{seed}-{budget}-{m}"] for m in ("dense", "full", "last2"))
            check(dense["mixer_parameters"] == 0 and full["mixer_parameters"] ==
                  bank["mixer_parameters"] > 0 and full["model_parameters"] == bank["model_parameters"] ==
                  dense["model_parameters"] + bank["mixer_parameters"], "parameter matching")
            quality = {"below_initial": bank["final_nll"] < initial_nll,
                       "no_worse_than_dense": bank["final_nll"] <= dense["final_nll"],
                       "no_worse_than_full": bank["final_nll"] <= full["final_nll"]}
            if budget == "token":
                cost = {"lower_native_peak_than_full": bank["native_peak_bytes"] < full["native_peak_bytes"],
                        "lower_job_wall_than_full": bank["job_wall_s"] < full["job_wall_s"]}
            else:
                cost = {"at_least_full_targets": bank["targets"] >= full["targets"]}
            comparisons.append({"seed": seed, "budget": budget, "quality": quality, "cost": cost,
                                "quality_pass": all(quality.values()), "cost_pass": all(cost.values()),
                                "last2_minus_full_nll": bank["final_nll"] - full["final_nll"],
                                "last2_minus_dense_nll": bank["final_nll"] - dense["final_nll"],
                                "last2_minus_full_peak_bytes": bank["native_peak_bytes"] - full["native_peak_bytes"],
                                "last2_minus_full_wall_s": bank["job_wall_s"] - full["job_wall_s"],
                                "last2_minus_full_targets": bank["targets"] - full["targets"]})
    prep_job = read(raw / "prepare-job.json")
    external_job(prep_job, 180, raw, "prepare-")
    external_job(final_job, 360, raw, "final-")
    check(final["pid"] == final_job["actual_pid"] and final["sha256_corpus"] == spec["source"]["sha256"],
          "final interpreter or corpus mismatch")
    suite_s = number(final_job["suite_elapsed_s"], "suite wall")
    check(0 < suite_s <= 1800, "suite time budget")
    return {"protocol": spec["id"], "verified_raw_files": len(manifest), "initial_nll": initial_nll,
            "heldout_targets_per_year": dict(zip(YEARS, initial_counts)), "cases": cases,
            "comparisons": comparisons, "joint_pass": all(p["quality_pass"] and p["cost_pass"] for p in comparisons),
            "prepared_wall_s": number(plan["prepared_wall_s"], "data preparation time"),
            "final_job_wall_s": final_job["wall_s"], "final_tree_peak_bytes": final_job["tree_peak_rss"],
            "prepare_observer_s": prep_job["parent_observer_s"], "final_observer_s": final_job["parent_observer_s"],
            "suite_elapsed_s": suite_s}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw", type=Path, help="directory containing plan, case files, final evaluation and manifest")
    print(json.dumps(audit(parser.parse_args().raw), indent=2, allow_nan=False))
