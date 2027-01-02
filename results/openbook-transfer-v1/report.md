# Transferring a closed ARC prompt policy to OpenBookQA

**Formal outcome: unverified.** All 30 model-evaluation calls wrote their score records. The supervisor then lost the child process while enumerating its children on Windows and exited before writing the job receipt and sealed manifest. The preregistered transfer decision is unavailable. The original run and its missing receipts were preserved. [Strict audit](audit.json) · [Preregistration](../../research/protocols/openbook-transfer-v1.json)

## Question and workload

Can a developer reuse a prompt selected on ARC-Easy on another multiple-choice benchmark? We froze the previous eight-template search's winners (6, 5 and 0), their equal weights and fixed baseline 0 before opening the public OpenBookQA test file. We specified a transfer criterion of +3.125 percentage points, half the earlier ARC development gain of 3/48. No new prompt selection took place. All candidates saw the same questions in the same order, in blocks of 50 with rotated candidate order. [Previous study](../arc-prompt-budget-v1/report.md) · [Frozen runner](https://github.com/Linxiushen/frontier-signal-lab/commit/944a14401fb813ea6a4f1383b4603dba497fec4f)

## Descriptive results from surviving records

Of the 500 source questions, 2 repeated an earlier normalized OpenBookQA question and 0 matched the selected ARC panel. The independent records-only audit verified the ordered source rows, native prompt and answer identities, tokenizer lengths and 5,976 likelihoods across 498 retained questions and three prompts. Each item uses the option with the greatest loglikelihood per answer character. The secondary score uses raw loglikelihood. [Score audit](scores-audit.json) · [Compact trace](scores.jsonl)

| Template | Correct after length normalization | Newly correct vs 0 | Newly wrong vs 0 | Raw correct |
| --- | ---: | ---: | ---: | ---: |
| 0 | 132/498 | 0 | 0 | 63/498 |
| 5 | 152/498 | 36 | 16 | 72/498 |
| 6 | 128/498 | 17 | 21 | 68/498 |

The fixed baseline scored 26.51% and the equal-weight policy scored 27.58%. The descriptive difference was +1.07 percentage points. Template 5 uses the abbreviated Q/A format, while template 6 ends the prompt with “Correct response”. There are 498 distinct questions. Averaging three answers to each one does not triple the number of independent questions. The outcome describes this public test panel and this small model. Pretraining overlap is unknown.

## Execution and missing measurements

Pythia-14M ran in FP32 with one CPU worker, two intra-op threads, one inter-op thread and batch size four. The six harness sources and six model assets matched the prior protocol. The OpenBookQA worker used Transformers 5.20.1 and PyTorch 2.14.1+cpu. The ARC worker used 4.57.3 and 2.9.1+cpu. All within-OpenBookQA comparisons share the same runtime. Changes between the two studies cannot be attributed solely to changing tasks.

The 29 warm evaluator calls had p50 0.993 s and p95 1.193 s (nearest rank). The per-call traces occupied 959,046 bytes. The worker was single-process for model inference and used zero inter-worker communication. End-to-end successful job time, useful job throughput, peak RSS, observer cost and the worker's recorded exit status are unavailable. The supervisor exit code was 1. Its traceback ended in `psutil.NoSuchProcess` at `tree.children(recursive=True)`. The records-only audit hashed surviving files **after** the failure; those digests identify the reviewed artifacts and do not certify completion-time integrity. The SHA-256 of the compact published trace is `d9ea9c7d951c8081e751d9eedeb87b8733302631b5d6cb9df91a2590e232d053`.

## Supervisor regression and reproduction

A regression forced an exit between a live process poll and tree enumeration for exit codes 0 and 7. Both cases failed on the frozen supervisor. The correction uses the operating-system child status when traversal loses the root process; errors while the worker is still running continue to propagate. The regression and two native short-lived child processes passed after the change. These checks used no model or benchmark data. [Supervisor](../../experiments/run_arc_prompt_budget.py) · [Regression](../../tests/test_prompt_worker_exit.py)

To reproduce the design, prepare the pinned Pythia assets, ARC-Easy validation and test Parquet files and exact six harness source files following the previous study's environment notes, with the package versions in the records-only audit. The runner creates a fresh output directory and opens the pinned OpenBookQA file only after writing its opening record. For previously saved output, the strict audit checks both scores and completion evidence. The optional records-only mode evaluates only the saved scores. [Prior environment and source hashes](../arc-prompt-budget-v1/report.md) · [OpenBookQA data revision](https://huggingface.co/datasets/allenai/openbookqa/tree/388097ea7776314e93a529163e0fea805b8a6454/main)

```sh
python experiments/openbook_transfer.py MODEL_DIR ARC_VALIDATION.parquet ARC_TEST.parquet new-openbook-raw
python experiments/audit_openbook_transfer.py new-openbook-raw MODEL_DIR ARC_VALIDATION.parquet ARC_TEST.parquet new-audit.json
python experiments/audit_openbook_transfer.py --scores-only new-openbook-raw MODEL_DIR ARC_VALIDATION.parquet ARC_TEST.parquet scores-only.json
```

The historical run uses the frozen supervisor. The branch containing this report also includes the exit-race correction for future jobs. Reproducing that timing race in a full model run is nondeterministic.
