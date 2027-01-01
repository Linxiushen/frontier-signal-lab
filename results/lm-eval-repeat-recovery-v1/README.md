# Restarting a three-vote evaluation with a partially populated response cache

One durable response supplied three votes after a worker restart. EleutherAI's native LM Evaluation Harness gave one of two synthetic items the wrong majority on both resumed evaluations when the generation configuration omitted `do_sample`. With `do_sample=True`, all three votes for each item reached the HTTP responder on both resumed evaluations. The responder received identical JSON for a given prompt across configurations. [Preregistered criteria](../../research/protocols/lm-eval-repeat-recovery-v1.json) · [Numerical receipt and raw file hashes](receipt.json)

## What reached the scorer

Each item had target `Y`. The serial loopback responder returned `N`, `Y`, then `Y` for each prompt, resetting its counters at each phase. A new worker and evaluator started at each phase. Each arm kept one SQLite database across its three phases.

In phase 1, the first response for `Repeat fixture alpha` was `N`. An independent SQLite reader confirmed the committed key and value while the second HTTP request was still pending. The controller killed the worker and the responder dropped that connection. The barrier took 2.418 s for the implicit arm and 2.563 s for the explicit arm. Neither interrupted worker produced a score.

| Configuration | Phase | HTTP arrivals / replies | Alpha votes → majority | Bravo votes → majority | Native accuracy | Vote slots served from cache |
| --- | ---: | ---: | --- | --- | ---: | ---: |
| Omit `do_sample` | 1 | 2 / 1 | Interrupted | — | — | — |
| Omit `do_sample` | 2 | 3 / 3 | NNN → N | NYY → Y | 1/2 | 3/6 |
| Omit `do_sample` | 3 | 0 / 0 | NNN → N | YYY → Y | 1/2 | 6/6 |
| `do_sample=True` | 1 | 2 / 1 | Interrupted | — | — | — |
| `do_sample=True` | 2 | 6 / 6 | NYY → Y | NYY → Y | 2/2 | 0/6 |
| `do_sample=True` | 3 | 6 / 6 | NYY → Y | NYY → Y | 2/2 | 0/6 |

The implicit arm failed the preregistered requirement for three independently served votes per scored item on both restarts. Its native cache key includes the prompt and generation arguments. All three repeats for a given item share that key. On the first restart, the three alpha lookups returned the committed `N`. The fresh bravo requests returned `N,Y,Y` and left `Y` at their shared key. The second restart consequently produced three bravo votes of `Y`, with no HTTP requests.

The explicit arm passed the requirement. The native cache wrapper bypassed reads on requests with `do_sample=True`, even though successful responses were still written. The local completions adapter removed that flag before sending the request. Both arms used model identifier `fixture`, temperature 0.7, seed 1234, a one-token limit and a newline stop sequence. [Cache implementation at the tested commit](https://github.com/EleutherAI/lm-evaluation-harness/blob/65a25f43a712bceced763bcb2a1e31e16936253f/lm_eval/api/model.py) · [Local completions adapter](https://github.com/EleutherAI/lm-evaluation-harness/blob/65a25f43a712bceced763bcb2a1e31e16936253f/lm_eval/models/openai_completions.py)

## Cost of this run

| Measured quantity | Omit `do_sample` | `do_sample=True` |
| --- | ---: | ---: |
| Wall time for phases 1 / 2 / 3 (s) | 2.473 / 3.063 / 2.855 | 2.647 / 2.737 / 3.349 |
| Total wall time including interruption and restarts (s) | 8.431 | 8.745 |
| Scored item evaluations per second | 0.474 | 0.457 |
| Scored item evaluations with three fresh replies per second | 0.119 | 0.457 |
| Completed HTTP handler times, median / p95 (ms) | 0.301 / 0.337 | 0.211 / 0.335 |
| HTTP request / response body bytes | 605 / 160 | 1,694 / 520 |
| Sampled peak controller and worker-tree RSS (MiB) | 186.3 | 187.5 |
| Timed RSS sampling and SQLite observation (s) | 1.200 | 1.344 |

Both throughput measures use the entire arm wall time. Each arm scored four item evaluations. One implicit and four explicit item evaluations received all three fresh responses. Handler times cover the four implicit and thirteen explicit successful replies, measured from handler entry through the response flush. The p95 is the nearest rank. Byte counts cover JSON bodies, including the two held requests across the trial. Each SQLite phase snapshot occupied 12,288 bytes. Timed observation covers sampling and database inspection or backup. The counterfactual runtime with instrumentation disabled was unmeasured.

This was one fixed-order execution on a single Windows CPU host, with implicit first. The evaluator, cache, filters, scoring and process restarts were native. The provider supplied deterministic sentinel labels over loopback. The measurements establish the cache and scoring behavior for this fixture. Model accuracy, hosted latency and distributed execution remain unmeasured.

## Reproduce

Use Python 3.12 in an isolated environment. From the research repository containing the frozen driver, prepare the clean upstream checkout and install the pinned caller and its API dependencies. The receipt lists the dependency versions observed during execution.

```sh
git clone https://github.com/EleutherAI/lm-evaluation-harness.git ../lm-eval-repeat-input
git -C ../lm-eval-repeat-input checkout --detach 65a25f43a712bceced763bcb2a1e31e16936253f
python -m pip install "lm_eval[api] @ git+https://github.com/EleutherAI/lm-evaluation-harness.git@65a25f43a712bceced763bcb2a1e31e16936253f" psutil
python experiments/lm_eval_repeat_recovery.py ../lm-eval-repeat-input reports/runs/repeat-recovery-replication
python experiments/audit_lm_eval_repeat_recovery.py reports/runs/repeat-recovery-replication
```

Use a new output directory for an independent replication. A reader who already has the original raw directory can run just the auditor against it. The published receipt records the SHA-256 digest of each of the 49 original raw files, including the SQLite snapshots, native sample outputs, HTTP traces and RSS observations. Independent replications produce their own timestamps, process IDs, timing data and hashes. [Preregistration commit](https://github.com/Linxiushen/frontier-signal-lab/commit/710250de3fea22efd63487336f9d2cedd12d0e35) · [Frozen driver and independent auditor](https://github.com/Linxiushen/frontier-signal-lab/commit/3959831f0c3847553f45a862315c1050d4e934e1)
