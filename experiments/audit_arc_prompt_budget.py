"""Independently verify the frozen ARC-Easy prompt-budget experiment receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from fractions import Fraction
from pathlib import Path


SPLITS = ("validation", "test")
FROZEN_PROTOCOL = "694f8f445694fa2d03d3fd79ed4d2e285f2a72c04b4c69e8851bb47fc93dbdf2"


class AuditError(ValueError):
    """A receipt disagrees with the protocol or the underlying observations."""


def require(condition: bool, detail: str) -> None:
    if not condition:
        raise AuditError(detail)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def choice_scores(choices: list[str], scores: list[float], gold: int) -> tuple[int, int]:
    """Match the task's first-maximum tie rule and character-length normalization."""
    require(len(scores) == len(choices) > 1, "choice count differs from likelihood count")
    require(all(isinstance(s, str) and s for s in choices), "choice is empty or not a string")
    require(type(gold) is int and 0 <= gold < len(choices), "invalid gold index")
    require(all(type(s) in (int, float) and math.isfinite(s) for s in scores), "invalid likelihood")
    require(all(s <= 0 for s in scores), "positive log-likelihood")
    indices = range(len(choices))
    raw = max(indices, key=scores.__getitem__)
    normalized = max(indices, key=lambda i: scores[i] / len(choices[i]))
    return int(raw == gold), int(normalized == gold)


def hash_order(prefix: str | int, values) -> list[int]:
    def key(value: int) -> bytes:
        return hashlib.sha256(f"{prefix}/{value}".encode("utf-8")).digest()

    return sorted(values, key=key)


def load_panels(raw: Path, protocol: dict) -> dict:
    from pyarrow import parquet

    seen_ids: set[str] = set()
    seen_questions: set[str] = set()
    panels = {}
    for split in SPLITS:
        path = raw / f"{split}.parquet"
        expected = protocol["dataset_files"][split]
        require(digest(path) == expected["sha256"], f"{split} Parquet digest mismatch")
        table = parquet.read_table(path, columns=["id", "question", "choices", "answerKey"])
        require(table.num_rows == expected["rows"], f"{split} dataset size mismatch")
        indices = hash_order(split, range(table.num_rows))
        count = protocol["rows_per_seed"][split]
        for i, seed in enumerate(protocol["seeds"]):
            selected = indices[count * i : count * (i + 1)]
            docs = table.take(selected).to_pylist()
            for doc in docs:
                doc_id, question = doc["id"], doc["question"].strip()
                require(doc_id and doc_id not in seen_ids, "repeated document ID in selected panels")
                require(question and question not in seen_questions, "repeated question in selected panels")
                seen_ids.add(doc_id)
                seen_questions.add(question)
            panels[split, seed] = list(zip(selected, docs, strict=True))
    return panels


def check_record(raw, split, seed, candidate, panel, protocol, tokenizer):
    path = raw / f"{split}-{seed}-{candidate}.json"
    record = read_json(path)
    require((record["split"], record["seed"], record["candidate"]) == (split, seed, candidate), f"{path.name}: identity")
    require(len(record["samples"]) == len(panel), f"{path.name}: sample count")
    total_raw = total_norm = options = 0
    for sample, (idx, doc) in zip(record["samples"], panel, strict=True):
        tag = f"{path.name} / row {idx}"
        choices = doc["choices"]["text"]
        labels = doc["choices"]["label"]
        answer = doc["answerKey"]
        require(len(labels) == len(choices) and labels.count(answer) == 1, tag + ": ambiguous target")
        gold = labels.index(answer)
        require((idx, doc["id"], doc["question"]) == (sample["index"], sample["id"], sample["question"]), tag + ": wrong document or order")
        require(sample["choices"] == choices and type(sample["gold"]) is int and sample["gold"] == gold, tag + ": choices or target changed")
        require(len(choices) <= protocol["resources"]["max_options_per_doc"], tag + ": too many options")
        context = protocol["templates"][candidate].replace("{{question}}", doc["question"])
        require(sample["context"] == context, tag + ": prompt context mismatch")
        evidence = sample["token_lengths"]
        require(len(evidence) == len(choices) and all(type(n) is int and 0 < n <= protocol["resources"]["max_length"] for n in evidence),
                tag + ": missing option lengths or length bound exceeded")
        pair_lengths = [len(tokenizer.encode(context + " " + c, add_special_tokens=False).ids) for c in choices]
        require(evidence == pair_lengths, tag + ": token lengths differ from independent encoding")
        raw_correct, norm_correct = choice_scores(choices, sample["lls"], gold)
        require((sample["acc"], sample["acc_norm"]) == (raw_correct, norm_correct), tag + ": wrong per-example score")
        total_raw += raw_correct
        total_norm += norm_correct
        options += len(choices)
    n = len(panel)
    require((record["accuracy_raw"], record["accuracy"]) == (total_raw / n, total_norm / n), f"{path.name}: aggregate differs")
    require(record["options"] == options, f"{path.name}: option count differs")
    require(math.isfinite(record["elapsed_s"]) and record["elapsed_s"] > 0, f"{path.name}: invalid elapsed time")
    return {"n": n, "correct": total_norm, "correct_raw": total_raw, "options": options, "sha256": digest(path),
            "elapsed_s": record["elapsed_s"], "bytes": path.stat().st_size}


def accuracy(record: dict) -> Fraction:
    return Fraction(record["correct"], record["n"])


def check_guard(raw: Path, harness: Path, spec: dict) -> dict:
    for name, expected in spec["harness_sha256"].items():
        require(digest(harness / name) == expected, "local harness differs from protocol: " + name)
    source = (harness / "api/task.py").read_bytes()
    altered = source.replace(b"pred_norm = np.argmax(", b"pred_norm = np.argmin(", 1)
    require(altered != source, "specified mutation did not change the scorer")
    mutant_hash = hashlib.sha256(altered).hexdigest()
    evidence = {}
    for split in SPLITS:
        path = raw / f"{split}-guard.json"
        guard = read_json(path)
        require(guard["rejected"] is True and guard["mutant_sha256"] == mutant_hash
                and guard["mutation"] == "argmax to argmin" and guard["message"] == "evaluator bytes changed: api/task.py",
                f"{split}: scorer mutation evidence mismatch")
        evidence[split] = digest(path)
    return {"sha256": mutant_hash, "receipts": evidence}


def check_job(raw: Path, split: str, records: dict, resources: dict) -> dict:
    path = raw / f"{split}-job.json"
    job = read_json(path)
    require(job["split"] == split and job["exit_code"] == 0 and job["stopped_for"] is None,
            f"{split}: scoring job did not finish cleanly")
    seconds = job["elapsed_s"]
    rss = job["peak_tree_rss_bytes"]
    require(0 < seconds <= resources["max_wall_seconds_per_phase"], f"{split}: wall budget exceeded")
    require(0 < rss <= resources["sampled_process_tree_rss_cap_bytes"], f"{split}: sampled RSS exceeds cap")
    require(0 < job["artifacts_bytes"] <= resources["max_artifact_bytes"], f"{split}: artifact cap exceeded")
    require(0 <= job["observer_s"] <= seconds and job["samples"] > 0, f"{split}: invalid observer receipt")
    env = read_json(raw / f"{split}-env.json")
    require(env["device"] == "cpu", f"{split}: reported device differs from protocol")
    latency = sorted(r["elapsed_s"] for r in records.values())
    def nearest_rank(q):
        return latency[math.ceil(q * len(latency)) - 1]
    options = sum(r["options"] for r in records.values())
    return {**job, "receipt_sha256": digest(path), "device": env["device"], "versions": env["versions"],
            "evaluator_calls": len(latency), "option_requests": options, "options_per_job_second": options / seconds,
            "call_latency_nearest_rank_p50_s": nearest_rank(.50), "call_latency_nearest_rank_p95_s": nearest_rank(.95),
            "observer_time_fraction": job["observer_s"] / seconds, "evaluation_trace_bytes": sum(r["bytes"] for r in records.values())}


def audit(raw: Path, protocol_path: Path, runner_path: Path, harness: Path, model: Path):
    from tokenizers import Tokenizer

    require(digest(protocol_path) == FROZEN_PROTOCOL, "protocol differs from preregistration")
    p = read_json(protocol_path)
    selection = read_json(raw / "selection.json")
    terminal = read_json(raw / "terminal-open.json")
    require(selection["protocol_sha256"] == FROZEN_PROTOCOL, "selection protocol mismatch")
    require(selection["runner_sha256"] == digest(runner_path), "runner differs from selection")
    require(terminal["selection_sha256"] == digest(raw / "selection.json"), "terminal manifest does not bind selection")
    require(terminal["test_sha256"] == p["dataset_files"]["test"]["sha256"], "terminal manifest does not bind test dataset")
    require(0 < selection["time_ns"] < terminal["time_ns"], "terminal opened before selection was frozen")
    guards = check_guard(raw, harness, p)
    model_digests = {name: digest(model / name) for name in p["model_files"]}
    require(model_digests == p["model_files"], "model or tokenizer differs from preregistration")
    config = read_json(model / "tokenizer_config.json")
    require(config["add_bos_token"] is False and config["add_eos_token"] is False, "unexpected tokenizer special tokens")
    tokenizer = Tokenizer.from_file(str(model / "tokenizer.json"))
    panels = load_panels(raw, p)
    all_candidates = range(len(p["templates"]))
    validation, final = {}, {}
    hashes, winners = {}, {}
    for seed in p["seeds"]:
        order = [0, *hash_order(seed, list(all_candidates)[1:])]
        for candidate in order:
            result = check_record(raw, "validation", seed, candidate, panels["validation", seed], p, tokenizer)
            validation[seed, candidate] = result
            hashes[f"validation-{seed}-{candidate}.json"] = result["sha256"]
        winners[str(seed)] = {}
        for budget in p["budgets"]:
            winners[str(seed)][str(budget)] = max(order[:budget], key=lambda c: validation[seed, c]["correct"])
    require(hashes == selection["validation_files"] == terminal["validation_files"], "development hashes differ from sealed set")
    require({v.name for v in raw.glob("validation-*-*.json")} == hashes.keys(), "extraneous development evaluation")
    require(winners == selection["winners"], "selection inconsistent with nested budgets / deterministic tie-breaking")
    for seed in p["seeds"]:
        for candidate in sorted(set(winners[str(seed)].values())):
            final[seed, candidate] = check_record(raw, "test", seed, candidate, panels["test", seed], p, tokenizer)
    final_hashes = {f"test-{s}-{c}.json": r["sha256"] for (s, c), r in final.items()}
    require({v.name for v in raw.glob("test-*-*.json")} == final_hashes.keys(), "terminal candidate set differs from distinct frozen winners")
    contrasts = []
    final_budget = p["budgets"][-1]
    gap8, dev8 = [], []
    for seed in p["seeds"]:
        for budget in p["budgets"]:
            c = winners[str(seed)][str(budget)]
            dev, test = validation[seed, c], final[seed, c]
            d_gain = accuracy(dev) - accuracy(validation[seed, 0])
            t_gain = accuracy(test) - accuracy(final[seed, 0])
            gap = d_gain - t_gain
            contrasts.append({"seed": seed, "budget": budget, "candidate": c,
                              "validation": [dev["correct"], dev["correct_raw"], dev["n"]],
                              "test": [test["correct"], test["correct_raw"], test["n"]],
                              "development_gain": float(d_gain), "terminal_gain": float(t_gain), "gap": float(gap)})
            if budget == final_budget:
                gap8.append(gap)
                dev8.append(d_gain)
    count = len(p["seeds"])
    gap, dev_gain = sum(gap8) / count, sum(dev8) / count
    positives = sum(x > 0 for x in gap8)
    supportive = dev_gain > 0 and gap >= Fraction(1, 20) and positives >= 2
    calls = [*validation.values(), *final.values()]
    options = sum(r["options"] for r in calls)
    require(options <= p["resources"]["max_scored_options_total"], "total option budget exceeded")
    jobs = {split: check_job(raw, split, records, p["resources"]) for split, records in zip(SPLITS, (validation, final), strict=True)}
    return {"status": "verified", "protocol_sha256": FROZEN_PROTOCOL, "runner_sha256": digest(runner_path),
            "model_files": model_digests, "scorer_negative_control": guards, "jobs": jobs,
            "selection_sha256": digest(raw / "selection.json"), "terminal_open_sha256": digest(raw / "terminal-open.json"),
            "validation_files": hashes, "terminal_files": final_hashes, "winners": winners, "per_seed_budget": contrasts,
            "score_columns": ["correct_acc_norm", "correct_acc", "panel_size"], "native_calls": len(calls),
            "sample_scores_recomputed": sum(r["n"] for r in calls), "options_recomputed": options,
            "mean_development_gain_at_8": float(dev_gain), "mean_gap_at_8": float(gap),
            "seeds_with_positive_gap": positives, "supportive_on_this_workload": supportive}


def main() -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", required=True, type=Path)
    parser.add_argument("--harness", required=True, type=Path, help="Root of the pinned lm_eval Python package")
    parser.add_argument("--model", required=True, type=Path, help="Pinned model assets to hash and tokenizer to check input lengths")
    parser.add_argument("--protocol", type=Path, default=here.parent / "research/protocols/arc-prompt-budget-v1.json")
    parser.add_argument("--runner", type=Path, default=here / "arc_prompt_budget.py")
    parser.add_argument("--output", type=Path, required=True, help="New audit JSON file, outside the raw receipt directory")
    args = parser.parse_args()
    require(not args.output.resolve().is_relative_to(args.raw.resolve()), "audit output must be outside raw receipts")
    try:
        result = audit(args.raw, args.protocol, args.runner, args.harness, args.model)
    except (AuditError, KeyError, TypeError, ValueError, OSError) as exc:
        result = {"status": "unverified", "failure": str(exc), "error_type": type(exc).__name__}
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(result["status"], args.output)
    return 0 if result["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
