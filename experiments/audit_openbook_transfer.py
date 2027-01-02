"""Audit the frozen OpenBookQA transfer study without running a language model."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import unicodedata
from collections import Counter
from datetime import datetime
from fractions import Fraction
from pathlib import Path

from audit_arc_prompt_budget import (
    FROZEN_PROTOCOL as ARC_PROTOCOL_HASH,
    AuditError,
    check_record,
    choice_scores,
    digest,
    hash_order,
    read_json,
    require,
)


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "research/protocols/openbook-transfer-v1.json"
PROTOCOL_HASH = "3844b76644f9745642460e368328d25220f07ca34b330d4501966356cbb1ceec"
RUNNER_HASH = "5c3b89b04e5ca37d2460860da1c7d90876b7d668321d534ac97d4abe4700d6b0"
ARC_PROTOCOL = ROOT / "research/protocols/arc-prompt-budget-v1.json"
ARC_RECEIPT = ROOT / "results/arc-prompt-budget-v1/receipt.json"
ARC_RECEIPT_HASH = "b99ae94f3c08a5a3b0c8c1ec9de4b4f0e61f0502cc53f53bec29f0e93336d22d"
CANDIDATES = (0, 5, 6)


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def prior_questions(validation: Path, test: Path, arc_spec: dict) -> set[str]:
    from pyarrow import parquet

    seen = set()
    for split, path in (("validation", validation), ("test", test)):
        expected = arc_spec["dataset_files"][split]
        require(digest(path) == expected["sha256"], f"ARC {split} digest mismatch")
        table = parquet.read_table(path, columns=["question"])
        require(table.num_rows == expected["rows"], f"ARC {split} count mismatch")
        order = hash_order(split, range(table.num_rows))
        width = arc_spec["rows_per_seed"][split]
        indices = order[:width * len(arc_spec["seeds"])]
        for row in table.take(indices).to_pylist():
            text = normalized(row["question"])
            require(text and text not in seen, "empty or duplicate selected ARC question")
            seen.add(text)
    require(len(seen) == 144, "expected 144 prior ARC questions")
    return seen


def openbook_panel(path: Path, previous: set[str]):
    from pyarrow import parquet

    table = parquet.read_table(path, columns=["id", "question_stem", "choices", "answerKey"])
    require(table.num_rows == 500, "OpenBookQA source count mismatch")
    selected = []
    seen = set()
    removed_prior, removed_repeat = [], []
    for index, source in enumerate(table.to_pylist()):
        question = source.pop("question_stem")
        text = normalized(question)
        require(text, f"empty question at OpenBookQA row {index}")
        if text in previous:
            removed_prior.append(index)
        elif text in seen:
            removed_repeat.append(index)
        else:
            selected.append((index, {**source, "question": question}))
        seen.add(text)
    require(len(selected) >= 450, "too few eligible OpenBookQA rows")
    require(len({doc["id"] for _, doc in selected}) == len(selected), "duplicate retained ID")
    return selected, removed_prior, removed_repeat


def count_pairs(reference, candidate):
    pairs = Counter(zip(reference, candidate, strict=True))
    return {
        "both_correct": pairs[1, 1],
        "both_wrong": pairs[0, 0],
        "improved": pairs[0, 1],
        "lost": pairs[1, 0],
    }


def summarize(outcomes, winners, column):
    ref = [row[column] for row in outcomes[0]]
    n = len(ref)
    totals = {}
    for candidate, observations in outcomes.items():
        values = [row[column] for row in observations]
        pairs = count_pairs(ref, values)
        correct = sum(values)
        require(correct - sum(ref) == pairs["improved"] - pairs["lost"], "paired count mismatch")
        totals[str(candidate)] = {"correct": correct, "n": n, **pairs}
    weighted = Fraction(sum(totals[str(w)]["correct"] for w in winners), len(winners) * n)
    baseline = Fraction(sum(ref), n)
    gain = weighted - baseline
    return {
        "by_candidate": totals,
        "policy_accuracy_exact": str(weighted), "policy_accuracy": float(weighted),
        "baseline_accuracy_exact": str(baseline), "baseline_accuracy": float(baseline),
        "gain_exact": str(gain), "gain": float(gain),
    }, gain


def check_manifest(raw: Path) -> dict:
    manifest = read_json(raw / "manifest.json")["files"]
    files = {f.name: f for f in raw.iterdir() if f.name != "manifest.json"}
    require(set(manifest) == set(files), "raw manifest does not match file inventory")
    for name, path in files.items():
        require(path.is_file() and digest(path) == manifest[name], f"raw digest mismatch: {name}")
    return manifest


def check_code(raw, arc_spec):
    module = importlib.util.find_spec("lm_eval")
    require(module is not None and module.origin, "installed harness could not be located")
    package = Path(module.origin).parent
    for name, expected in arc_spec["harness_sha256"].items():
        require(digest(package / name) == expected, "harness file mismatch: " + name)
    task = (package / "api/task.py").read_bytes()
    altered = task.replace(b"pred_norm = np.argmax(", b"pred_norm = np.argmin(", 1)
    guard = read_json(raw / "openbook-guard.json")
    require(altered != task and guard["rejected"] is True, "scorer guard failed")
    require(guard["mutant_sha256"] == hashlib.sha256(altered).hexdigest()
            and guard["message"] == "evaluator bytes changed: api/task.py"
            and guard["mutation"] == "argmax to argmin", "scorer guard differs from the frozen mutation")


def check_worker(raw, spec, calls):
    limits = spec["resources"]
    job = read_json(raw / "openbook-job.json")
    require(job["split"] == "openbook" and job["exit_code"] == 0 and job["stopped_for"] is None,
            "scoring worker did not complete normally")
    elapsed = job["elapsed_s"]
    require(0 < elapsed <= limits["max_wall_seconds_per_phase"], "wall-time cap exceeded")
    require(0 < job["peak_tree_rss_bytes"] <= limits["sampled_process_tree_rss_cap_bytes"],
            "sampled RSS outside cap")
    require(type(job["samples"]) is int and job["samples"] > 0 and 0 <= job["observer_s"] <= elapsed,
            "invalid observer samples or time")
    payload = sum(f.stat().st_size for f in raw.iterdir()
                  if f.name not in ("openbook-job.json", "manifest.json"))
    require(job["artifacts_bytes"] == payload and 0 < payload <= limits["max_artifact_bytes"],
            "scoring artifact byte count or cap mismatch")
    require(sum(f.stat().st_size for f in raw.iterdir()) <= limits["max_artifact_bytes"],
            "final raw artifact cap exceeded")
    env = read_json(raw / "environment.json")
    require(env["device"] == "cpu", "unexpected scoring device")
    latencies = [c["elapsed_s"] for c in calls.values()]
    require(sum(latencies) <= elapsed, "serial evaluator call time exceeds total worker time")
    warm = sorted(latencies[1:])
    options = sum(c["options"] for c in calls.values())
    return {
        **job, "device": env["device"], "python": env["python"], "versions": env["versions"], "option_requests": options,
        "options_per_job_second": options / elapsed,
        "warm_call_count": len(warm),
        "warm_call_p50_s": warm[math.ceil(.5 * len(warm)) - 1],
        "warm_call_p95_s": warm[math.ceil(.95 * len(warm)) - 1],
        "warm_call_definition": "All native calls after the first call (block 0, candidate 0); nearest-rank percentiles.",
        "observer_wall_fraction": job["observer_s"] / elapsed,
        "trace_bytes": sum(c["bytes"] for c in calls.values()),
    }


def audit(raw, model, validation, test, *, scores_only=False):
    from tokenizers import Tokenizer

    require(digest(PROTOCOL) == PROTOCOL_HASH, "transfer preregistration mismatch")
    spec = read_json(PROTOCOL)
    require(spec["arc_protocol_sha256"] == digest(ARC_PROTOCOL) == ARC_PROTOCOL_HASH
            and spec["arc_receipt_sha256"] == digest(ARC_RECEIPT) == ARC_RECEIPT_HASH, "ARC freeze mismatch")
    arc_spec, arc_receipt = read_json(ARC_PROTOCOL), read_json(ARC_RECEIPT)
    policy = spec["policy"]
    winners = [arc_receipt["selection"]["winners"][str(s)][str(policy["prior_budget"])] for s in policy["arc_seeds"]]
    require(winners == policy["winners"] == [6, 5, 0] and policy["weights"] == [1, 1, 1]
            and policy["baseline"] == 0, "prior policy or weights do not agree")
    missing = [name for name in ("openbook-job.json", "manifest.json") if not (raw / name).is_file()]
    if missing and not scores_only:
        return {
            "status": "unverified", "decision": None, "missing_receipts": missing,
            "reason": "Protocol requires clean worker exit, measured resource bounds and a sealed raw manifest.",
        }
    if not scores_only:
        hashes = check_manifest(raw)
    check_code(raw, arc_spec)
    marker = read_json(raw / "terminal-open.json")
    require(marker["protocol_sha256"] == PROTOCOL_HASH and marker["arc_receipt_sha256"] == ARC_RECEIPT_HASH
            and marker["winners"] == winners and marker["test_sha256"] == spec["test_sha256"],
            "terminal marker differs from the freeze")
    require(datetime.fromisoformat(marker["at_utc"].replace("Z", "+00:00")).utcoffset() is not None,
            "terminal opening has no UTC offset")
    runner = ROOT / "experiments/openbook_transfer.py"
    require(digest(runner) == marker["runner_sha256"] == RUNNER_HASH,
            "scoring runner differs from the freeze or opening marker")
    for name, expected in arc_spec["model_files"].items():
        require(digest(model / name) == expected, "model or tokenizer differs: " + name)
    cfg = read_json(model / "tokenizer_config.json")
    require(cfg["add_bos_token"] is False and cfg["add_eos_token"] is False, "special-token policy mismatch")
    tokenizer = Tokenizer.from_file(str(model / "tokenizer.json"))
    source = raw / "test.parquet"
    require(digest(source) == spec["test_sha256"] and source.stat().st_size == spec["test_bytes"],
            "OpenBookQA asset mismatch")
    previous = prior_questions(validation, test, arc_spec)
    eligible, prior, repeats = openbook_panel(source, previous)
    indices = [i for i, _ in eligible]
    documents = read_json(raw / "documents.json")
    require(indices == documents["included_indices"] and sorted(prior + repeats) == documents["excluded_indices"],
            "source-selected identifiers or order differ from worker")
    require(all(len(doc["choices"]["text"]) == 4 for _, doc in eligible), "expected exactly four options")
    size = spec["block_size"]
    outcomes = {candidate: [] for candidate in CANDIDATES}
    calls = {}
    for block, start in enumerate(range(0, len(eligible), size)):
        panel = eligible[start:start + size]
        shift = block % len(CANDIDATES)
        for candidate in CANDIDATES[shift:] + CANDIDATES[:shift]:
            name = f"openbook-{block}-{candidate}.json"
            calls[name] = check_record(raw, "openbook", block, candidate, panel, arc_spec, tokenizer)
            for sample in read_json(raw / name)["samples"]:
                outcomes[candidate].append(choice_scores(sample["choices"], sample["lls"], sample["gold"]))
    require(set(raw.glob("openbook-[0-9]*.json")) == {raw / n for n in calls}, "missing or additional score calls")
    n = len(eligible)
    options = sum(c["options"] for c in calls.values())
    require(options == n * 4 * len(CANDIDATES) <= spec["resources"]["max_scored_options_total"],
            "option budget or observed count mismatch")
    raw_summary, _ = summarize(outcomes, winners, 0)
    norm_summary, gain = summarize(outcomes, winners, 1)
    threshold = Fraction(1, 32)
    traces = {
        "protocol_sha256": PROTOCOL_HASH, "runner_sha256": marker["runner_sha256"],
        "prior_arc_questions": len(previous), "source_rows": n + len(prior) + len(repeats),
        "excluded_prior_indices": prior, "excluded_repeated_indices": repeats, "eligible": n,
        "winners": winners, "baseline": policy["baseline"], "weights": ["1/3"] * len(winners),
        "primary_acc_norm": norm_summary, "secondary_acc": raw_summary, "criterion": str(threshold),
        "score_calls": len(calls), "sample_scores_recomputed": n * len(CANDIDATES),
        "options_recomputed": options, "calls": calls,
    }
    if scores_only:
        return {
            "status": "scores_only", "decision": None, "missing_receipts": missing,
            "scope": "Existing trace alignment and descriptive results; worker and resource acceptance not evaluated.",
            "observed_file_hashes_at_audit": {path.name: digest(path) for path in sorted(raw.iterdir()) if path.is_file()},
            "reported_environment": read_json(raw / "environment.json"), **traces,
        }
    job = check_worker(raw, spec, calls)
    decision = "transfer criterion met" if gain >= threshold else (
        "partial transfer below criterion" if gain > 0 else "no positive transfer"
    )
    return {
        "status": "verified", "decision": decision, "raw_manifest_sha256": digest(raw / "manifest.json"),
        "raw_files": hashes, "job": job, **traces,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scores-only", action="store_true",
                        help="Check score traces for descriptive diagnostics; omit resource certification and any decision.")
    for name in ("raw_directory", "model_directory", "prior_arc_validation_parquet",
                 "prior_arc_test_parquet", "output_json"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    output = args.output_json
    require(not output.resolve().is_relative_to(args.raw_directory.resolve()), "audit output belongs outside raw receipts")
    try:
        result = audit(args.raw_directory, args.model_directory, args.prior_arc_validation_parquet,
                       args.prior_arc_test_parquet, scores_only=args.scores_only)
    except (AuditError, KeyError, TypeError, ValueError, OSError, ImportError) as exc:
        result = {"status": "unverified", "error_type": type(exc).__name__, "error": str(exc)}
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(result["status"], output)
    return 0 if result["status"] in ("verified", "scores_only") else 1


if __name__ == "__main__":
    raise SystemExit(main())
