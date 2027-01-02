# How much of an ARC-Easy prompt-selection gain survives held-out evaluation?

Choosing among eight prompt templates raised mean development accuracy by **6.25 percentage points** over the fixed template. On separate final panels, the selected templates averaged **2.08 points below** the same baseline. The development-to-final gap was **8.33 points**. Two of three panels had a positive gap, meeting the preregistered descriptive threshold for this workload. One panel accounted for the entire decline in final accuracy.

## Design and scores

The caller was a zero-shot prompt selector around EleutherAI’s native `evaluate`, `ConfigurableTask` and Hugging Face likelihood adapter. All candidates used the same Pythia-14m weights. For each seed we compared nested menus of 1, 2, 4 and 8 templates on 16 ARC-Easy validation questions. Candidate 0 always came first. Ties went to the earliest candidate in that seed’s menu. The primary score, `acc_norm`, picks the option with the highest log-likelihood per character of the answer text. Raw accuracy picks the highest log-likelihood. Both use the first option on ties.

The 48 development questions and 96 final questions had distinct IDs and stripped question texts. Seeds assigned disjoint panels and menu order. They shared one model and scoring method. The final questions come from the **public** ARC-Easy test split. Test labels were held back from this selection run, and pretraining overlap is unknown. The three small panels provide a descriptive contrast with **no population significance claim**. [Frozen protocol](../../research/protocols/arc-prompt-budget-v1.json)

All four budgets shared the same two capped phases. The first phase scored 24 seed–candidate pairs and wrote the winners and development trace hashes. The second bound its one-time opening to that manifest before fetching test data. It scored only the five distinct seed–winner pairs, including the baseline on each panel. There was no retuning or evaluation retry after the opening.

| Seed | Budget | Winner | Dev normalized / raw (of 16) | Final normalized / raw (of 32) | Dev gain (pp) | Final gain (pp) | Gap (pp) |
| ---: | :--- | ---: | :--- | :--- | ---: | ---: | ---: |
| 703 | 1, 2, 4 | 0 | 6 / 6 | 16 / 14 | 0 | 0 | 0 |
| 703 | 8 | 6 | 8 / 7 | 14 / 17 | +12.50 | −6.25 | +18.75 |
| 1109 | 1 | 0 | 6 / 3 | 9 / 11 | 0 | 0 | 0 |
| 1109 | 2, 4, 8 | 5 | 7 / 5 | 9 / 11 | +6.25 | 0 | +6.25 |
| 2003 | 1, 2, 4, 8 | 0 | 8 / 6 | 15 / 13 | 0 | 0 | 0 |

At budgets 2 and 4, mean normalized development gain was 2.08 points and mean final gain was zero. At budget 8 the winners answered 23/48 development and 38/96 final questions correctly, against baseline counts of 20/48 and 40/96. Seed 703 illustrates the importance of freezing the metric: its final raw score improved from 14 to 17 while its normalized score fell from 16 to 14. Each displayed gain compares a winner with candidate 0 on the same questions.

## Runtime cost

| Measured endpoint | Development | Final |
| --- | ---: | ---: |
| Evaluator calls / candidate–question pairs | 24 / 384 | 5 / 160 |
| Option log-likelihood requests | 1,536 | 640 |
| End-to-end phase wall time | 26.157 s | 17.750 s |
| Options per end-to-end second | 58.72 | 36.06 |
| Per-call latency p50 / p95 | 0.500 / 0.543 s | 0.953 / 1.051 s |
| Peak sampled process-tree RSS | 912,801,792 B | 830,328,832 B |
| Observer time / wall time | 1.531 s / 5.85% | 1.666 s / 9.39% |
| RSS observations | 163 | 107 |
| Candidate trace size | 309,374 B | 128,174 B |
| Parquet download payload | 86,080 B | 346,257 B |

The two phases completed 2,176 option scores in 43.907 s of supervised phase time. Each phase used one Windows CPU worker, float32, two Torch compute threads, one inter-op thread, batch size four and a 1,024-token limit. The longest measured prompt–option pair was 113 tokens. The preset limits were 360 s and 2 GiB sampled process-tree RSS per phase, six choices per question, 4,608 total option scores and 24 MiB of files in the raw output directory. Both processes exited successfully. The 41 raw files total 895,273 bytes.

Latency includes task construction and native evaluation per candidate and panel. The final p95 is the largest of just five calls. Phase wall time also includes setup, data fetch and local model loading. A supervisor polled RSS and file sizes approximately every 150 ms plus polling work. The measured observer time is time spent sampling; the run had no observer-disabled comparison. RSS can miss short peaks. No distributed workers, collectives or hosted model calls were involved. The two dataset payload sizes exclude network headers and transport overhead. This run provides single-host CPU measurements only.

## Verify the archived run

[Compact per-question scores](scores.jsonl) · [Independent audit](audit.json) · [Hashes, manifests, trace headers and versions](receipt.json)

Each compact row contains the zero-based Parquet row index in its named split, candidate and seed, gold option index, option character counts, log-likelihoods, correctness flags and token counts for the actual prompt–option inputs. Rows within each trace retain their original panel order. The independent audit reconstructed all 544 candidate–question scores. Separate fault injections changed a score, a winner, an input length, the scorer mutation and the selection seal. The auditor rejected all five changes. Both original phases also rejected a byte-mutated normalized scorer before scoring.

To reproduce the original trace hashes without running a model, download each public Parquet file from the URLs in `receipt.json` into `arc-data/validation.parquet` and `arc-data/test.parquet`. Compare its SHA-256 with the recorded dataset digest. Run this Python snippet from the repository root with PyArrow installed. It reconstructs all 29 candidate traces, both manifests and the nested winners. Original elapsed times and timestamps are retained in the receipt. A fresh execution will produce new timing and manifest hashes.

```python
import hashlib, json
from pathlib import Path
from pyarrow.parquet import read_table

out = Path("results/arc-prompt-budget-v1")
receipt = json.loads((out / "receipt.json").read_bytes())
spec = json.loads(Path("research/protocols/arc-prompt-budget-v1.json").read_bytes())
rows = [json.loads(line) for line in (out / "scores.jsonl").read_bytes().splitlines()]
panels = {s: read_table(Path("arc-data") / (s + ".parquet")).to_pylist()
          for s in ("validation", "test")}
def encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
def sha(data):
    return hashlib.sha256(data).hexdigest()
for name, h in receipt["trace_headers"].items():
    split, seed, c = (h[k] for k in ("split", "seed", "candidate"))
    samples = []
    for r in rows:
        if (r["split"], r["seed"], r["candidate"]) != (split, seed, c):
            continue
        doc = panels[split][r["row_index"]]
        choices = doc["choices"]["text"]
        gold = doc["choices"]["label"].index(doc["answerKey"])
        assert gold == r["gold_index"] and list(map(len, choices)) == r["choice_chars"]
        ll = r["lls"]
        norm = max(range(len(ll)), key=lambda j: ll[j] / len(choices[j])) == gold
        raw = max(range(len(ll)), key=ll.__getitem__) == gold
        assert (int(norm), int(raw)) == (r["correct_acc_norm"], r["correct_acc"])
        samples.append(dict(index=r["row_index"], id=doc["id"], question=doc["question"],
                            choices=choices, gold=gold,
                            context=spec["templates"][c].replace("{{question}}", doc["question"]),
                            lls=ll, acc=float(raw), acc_norm=float(norm), token_lengths=r["token_lengths"]))
    trace = dict(seed=seed, split=split, candidate=c, samples=samples, options=h["options"],
                 accuracy=h["accuracy"], accuracy_raw=h["accuracy_raw"], elapsed_s=h["elapsed_s"])
    assert sha(encoded(trace)) == receipt["raw_files"][name]["sha256"]
for key, name in (("selection", "selection.json"), ("terminal_open", "terminal-open.json")):
    assert sha(encoded(receipt[key])) == receipt["raw_files"][name]["sha256"]
for seed in spec["seeds"]:
    menu = [0] + sorted(range(1, 8), key=lambda c: sha(f"{seed}/{c}".encode()))
    dev = {c: sum(r["correct_acc_norm"] for r in rows if r["split"] == "validation"
                  and r["seed"] == seed and r["candidate"] == c) for c in menu}
    assert {str(b): max(menu[:b], key=dev.__getitem__) for b in spec["budgets"]} == receipt["selection"]["winners"][str(seed)]
```

## Repeat the two-phase execution

Use a new working directory and an empty output path. The public project’s [preregistration](https://github.com/Linxiushen/frontier-signal-lab/commit/7c8a58d199c8028c32a738332da0045926b49572) freezes the design. The [runner commit](https://github.com/Linxiushen/frontier-signal-lab/commit/28f31dee287ead24ec99374167b8f8526431a6b5) freezes `experiments/arc_prompt_budget.py` and its supervisor. Keep the later [independent auditor](../../experiments/audit_arc_prompt_budget.py) available for checking the replay.

1. Use Python 3.12 and the package versions in `receipt.json` under `environment.versions`, including CPU Torch 2.9.1, Transformers 4.57.3 and PyArrow 21.0.0. Install `psutil` for the supervisor. In a separate checkout of [lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness/tree/65a25f43a712bceced763bcb2a1e31e16936253f), select commit `65a25f43a712bceced763bcb2a1e31e16936253f` and install it editable with Hugging Face support. The recorded package version is `0.4.14.dev0`.
2. Match the bytes from the Windows harness checkout. In the script below, set `harness` to that disposable checkout. It reads the six committed Git blobs, verifies their LF digests, writes their CRLF form only in that checkout and verifies their frozen digests. The project’s protocol and runner files use LF. Run this snippet from the results repository root.
3. Place the six pinned [Pythia-14m model and tokenizer assets](https://huggingface.co/EleutherAI/pythia-14m/tree/cf967c0a9a04383db6f7b1108d86b2962634b4ac) in one directory. The runner verifies their digests. It fetches validation and test Parquet files directly from the pinned public revision at their respective phase boundaries. The run requires access to those two dataset URLs.
4. From the results repository root, use the commands below with the prepared interpreter and model directory. The supervisor refuses an existing output directory. Audit against the same `lm_eval` package directory and the new raw files. [Frozen scorer](../../experiments/arc_prompt_budget.py) · [Supervisor](../../experiments/run_arc_prompt_budget.py)

```python
import hashlib, json, subprocess
from pathlib import Path

harness = Path("../lm-evaluation-harness")  # disposable, editable installation
receipt = json.loads(Path("results/arc-prompt-budget-v1/receipt.json").read_bytes())
pin = receipt["evaluation_harness"]["commit"]
for name, hashes in receipt["evaluation_harness"]["files"].items():
    path = "lm_eval/" + name
    lf = subprocess.check_output(["git", "-C", str(harness), "show", f"{pin}:{path}"])
    assert hashlib.sha256(lf).hexdigest() == hashes["lf_sha256"]
    crlf = lf.replace(b"\n", b"\r\n")
    assert hashlib.sha256(crlf).hexdigest() == hashes["crlf_sha256"]
    (harness / path).write_bytes(crlf)
```

```text
python experiments/run_arc_prompt_budget.py PATH_TO_ENV_PYTHON PATH_TO_MODEL new-arc-raw
python experiments/audit_arc_prompt_budget.py --raw new-arc-raw --harness ../lm-evaluation-harness/lm_eval --model PATH_TO_MODEL --output new-arc-audit.json
```
