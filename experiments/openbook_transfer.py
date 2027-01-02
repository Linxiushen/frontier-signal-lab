"""Score the frozen ARC selection policies on OpenBookQA once."""

import argparse
from datetime import datetime, timezone
import importlib.metadata
import os
from pathlib import Path
import sys
import time
import unicodedata
from urllib.request import urlopen

from arc_prompt_budget import PROTOCOL as ARC_PROTOCOL, digest, order, preflight, read, require, write

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "research/protocols/openbook-transfer-v1.json"
ARC_RECEIPT = ROOT / "results/arc-prompt-budget-v1/receipt.json"


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def select_previous_questions(arc, files):
    import pyarrow.parquet as parquet

    questions = set()
    for split, file in zip(("validation", "test"), files, strict=True):
        require(digest(file) == arc["dataset_files"][split]["sha256"], "ARC asset mismatch")
        table = parquet.read_table(file, columns=["question"])
        require(table.num_rows == arc["dataset_files"][split]["rows"], "ARC row count mismatch")
        count = len(arc["seeds"]) * arc["rows_per_seed"][split]
        indices = order(split, range(table.num_rows))[:count]
        questions.update(normalized(text) for text in table.take(indices)["question"].to_pylist())
    require(len(questions) == 144, "unexpected prior panel")
    return questions


def load_test(protocol, raw, seen):
    import pyarrow.parquet as parquet

    asset = raw / "test.parquet"
    with urlopen(protocol["test_url"], timeout=30) as response:
        data = response.read(protocol["test_bytes"] + 1)
    require(len(data) == protocol["test_bytes"], "unexpected OpenBookQA asset size")
    with asset.open("xb") as stream:
        stream.write(data)
    require(digest(asset) == protocol["test_sha256"], "OpenBookQA asset digest differs")
    table = parquet.read_table(asset)
    require(table.num_rows == protocol["expected_rows"], "OpenBookQA row count differs")
    keep, excluded = [], []
    for ix, doc in enumerate(table.to_pylist()):
        question = normalized(doc["question_stem"])
        require(bool(question), "empty OpenBookQA question")
        if question in seen:
            excluded.append(ix)
            continue
        seen.add(question)
        keep.append((ix, doc))
    require(len(keep) >= protocol["min_eligible_rows"], "undersized eligible panel")
    write(raw / "documents.json", {"included_indices": [i for i, _ in keep], "excluded_indices": excluded})
    return keep


def score_block(model, rows, block, candidate, arc):
    from datasets import Dataset, DatasetDict
    from lm_eval import evaluator
    from lm_eval.api.task import ConfigurableTask

    name = f"openbook_{block}_{candidate}"
    started = time.perf_counter()

    class OpenBookPanel(ConfigurableTask):
        def download(self, dataset_kwargs=None, **kwargs):
            self.dataset = DatasetDict(test=Dataset.from_list([doc for _, doc in rows]))

    task = OpenBookPanel(config={
        "task": name, "dataset_path": "allenai/openbookqa", "dataset_name": "main",
        "output_type": "multiple_choice", "test_split": "test", "num_fewshot": 0,
        "doc_to_text": arc["templates"][candidate].replace("{{question}}", "{{question_stem}}"),
        "doc_to_choice": "{{choices.text}}", "doc_to_target": "{{choices.label.index(answerKey)}}",
        "metric_list": [{"metric": key, "aggregation": "mean", "higher_is_better": True}
                        for key in ("acc", "acc_norm")],
    })
    task.set_fewshot_seed(block)
    lengths = []
    for _, doc in rows:
        context = task.doc_to_text(doc)
        choices = task.doc_to_choice(doc)
        require(len(choices) == 4 and all(choices), "expected four nonempty choices")
        pair_lengths = [len(model.tok_encode(context + " " + choice)) for choice in choices]
        require(max(pair_lengths) <= 1024, "pair would be truncated")
        lengths.append(pair_lengths)
    result = evaluator.evaluate(model, {"tasks": {name: task}}, bootstrap_iters=0, log_samples=True)
    samples = []
    for (index, doc), item, tokens in zip(rows, result["samples"][name], lengths, strict=True):
        context, choices = task.doc_to_text(doc), doc["choices"]["text"]
        require(item["doc"]["id"] == doc["id"], "native sample identity changed")
        require([list(pair) for pair in item["arguments"]] == [[context, " " + c] for c in choices],
                "unexpected likelihood request")
        samples.append(dict(index=index, id=doc["id"], question=doc["question_stem"], choices=choices,
                            context=context, gold=doc["choices"]["label"].index(doc["answerKey"]),
                            lls=[float(r[0]) for r in item["filtered_resps"]], token_lengths=tokens,
                            acc=float(item["acc"]), acc_norm=float(item["acc_norm"])))
    scores = result["results"][name]
    return dict(seed=block, split="openbook", candidate=candidate, samples=samples,
                options=sum(len(s["lls"]) for s in samples), elapsed_s=time.perf_counter() - started,
                accuracy=scores["acc_norm,none"], accuracy_raw=scores["acc,none"])


def worker(model_directory, arc_files, raw):
    protocol, arc = read(PROTOCOL), read(ARC_PROTOCOL)
    require(digest(ARC_PROTOCOL) == protocol["arc_protocol_sha256"], "prior protocol changed")
    require(digest(ARC_RECEIPT) == protocol["arc_receipt_sha256"], "prior receipt changed")
    policy = protocol["policy"]
    winners = [read(ARC_RECEIPT)["selection"]["winners"][str(seed)][str(policy["prior_budget"])]
               for seed in policy["arc_seeds"]]
    require(winners == policy["winners"], "policy differs from frozen selection")
    preflight(arc, model_directory, raw, "openbook")
    seen = select_previous_questions(arc, arc_files)
    import torch
    from lm_eval.models.huggingface import HFLM
    limits = protocol["resources"]
    torch.set_num_threads(limits["torch_threads"])
    torch.set_num_interop_threads(limits["interop_threads"])
    model = HFLM(pretrained=str(model_directory.resolve()), backend="causal", device="cpu",
                 dtype=limits["dtype"], batch_size=limits["batch_size"], max_length=limits["max_length"],
                 trust_remote_code=False)
    write(raw / "environment.json", dict(python=sys.version, device=str(model.device),
          versions={n: importlib.metadata.version(n) for n in
                    ("lm_eval", "transformers", "torch", "datasets", "accelerate", "numpy", "pyarrow")}))
    write(raw / "terminal-open.json", dict(protocol_sha256=digest(PROTOCOL), runner_sha256=digest(Path(__file__)),
          arc_receipt_sha256=digest(ARC_RECEIPT), test_sha256=protocol["test_sha256"],
          winners=winners, at_utc=datetime.now(timezone.utc).isoformat()))
    rows = load_test(protocol, raw, seen)
    candidates = sorted(set([policy["baseline"], *winners]))
    require(len(rows) * len(candidates) * 4 <= limits["max_scored_options_total"], "option budget exceeded")
    width = protocol["block_size"]
    for block, start in enumerate(range(0, len(rows), width)):
        rotation = block % len(candidates)
        for candidate in candidates[rotation:] + candidates[:rotation]:
            result = score_block(model, rows[start:start + width], block, candidate, arc)
            write(raw / f"openbook-{block}-{candidate}.json", result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("validation", type=Path, help="Prior pinned ARC-Easy validation parquet")
    parser.add_argument("test", type=Path, help="Prior pinned ARC-Easy test parquet")
    parser.add_argument("output", type=Path)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--bootstrap", type=Path, help="Optional local interpreter path setup")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.model, [args.validation, args.test], args.output)
        return
    from run_arc_prompt_budget import phase
    raw = args.output.resolve()
    raw.mkdir(parents=True, exist_ok=False)
    command = [str(args.python.resolve()), "-B"]
    if args.bootstrap:
        command += [str(args.bootstrap.resolve())]
    command += [str(Path(__file__).resolve()), str(args.model.resolve()), str(args.validation.resolve()),
                str(args.test.resolve()), str(raw), "--worker"]
    env = {**os.environ, "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
           "TOKENIZERS_PARALLELISM": "false", "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONIOENCODING": "utf-8",
           "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2"}
    phase(command, "openbook", raw, read(PROTOCOL)["resources"], env)
    write(raw / "manifest.json", {"files": {p.name: digest(p) for p in sorted(raw.iterdir()) if p.is_file()}})


if __name__ == "__main__":
    main()
