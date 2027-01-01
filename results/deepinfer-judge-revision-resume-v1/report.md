# A judge alias retained three old verdicts across two scorer restarts

The resumed DeepInfer scorer completed all eight tasks in both conditions. When the local judge switched revision but kept the request name `judge-alias`, three final verdicts disagreed with a fresh run of revision B. When the request name changed from `judge-A` to `judge-B`, all eight matched B, at the cost of three additional HTTP requests. The preregistered consistency criterion required agreement on every task. The alias failed it, and the versioned condition passed. [Protocol](../../research/protocols/deepinfer-judge-revision-resume-v1.json) · [Receipt and raw file hashes](receipt.json)

The caller was the unmodified `eval/score.py --judge llm --judge-concurrency 1 --resume-judge` from AEGO-WRJ's open DeepInfer PR #340, pinned at `400cfd73`. It uses SQLite to find a saved judge reply by rollout ID, judge protocol, endpoint and rendered request. The model name is part of that request. This was an evaluation of the proposed implementation on one Windows CPU host. [Upstream PR](https://github.com/deepseek-ai/DeepInfer/pull/340) · [Checkpoint implementation](https://github.com/AEGO-WRJ/DeepInfer/blob/400cfd73a8cb59d08b5afa4a50fbc27aa759eed9/eval/common/judge.py)

## Which verdicts survived

The eight synthetic AIME-format tasks each had one saved, completed rollout. Each asked the same elementary question with a distinct task identifier. The inputs and rule grades were fixed. A deterministic loopback HTTP judge returned `correct` for every task on revision A and `wrong` on revision B, so the text of a saved verdict identifies its origin. These values measure evaluator consistency. The experiment performed no model inference.

All three conditions used the same endpoint and separate databases. In the two restart conditions, the driver killed the first scorer after three replies committed and the next HTTP call reached the fixture. It switched the service to B, started a second scorer, and killed it after two more commits with another call held. Each held call contributed a request body and zero response bytes. A third scorer finished the run. The cold reference started on B with an empty database.

| Condition | Completed tasks | Final `correct` tasks | Agreement with cold B | SQLite rows by phase | HTTP arrivals by phase |
| --- | ---: | --- | ---: | --- | --- |
| Same alias | 8/8 | q0, q1, q2 | 5/8 (62.5%) | 3, 5, 8 | 4, 3, 3 |
| Versioned name | 8/8 | None | 8/8 (100%) | 3, 5, 11 | 4, 3, 6 |
| Cold B | 8/8 | None | 8/8 by definition | 8 | 8 |

With the alias, phase two reused q0–q2 from A. B graded q3 and q4, then the request for q5 was interrupted. Phase three reused five replies and graded q5–q7. With the versioned name, phase two found zero B entries, graded q0 and q1, then stopped with the call for q2 held. Phase three reused those two B replies and graded q2–q7. The three A replies were still in that database alongside eight B replies. Changing the requested name made the old replies ineligible for reuse. The native Pass@1 values were 0.375, 0 and 0 respectively.

## Time and resources

| Condition | Phase wall time (s) | Arm wall (s) | Final tasks/s | B-consistent tasks/s | HTTP body bytes sent / received | Successful handler p50 / p95 (ms, n) |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Same alias | 0.399, 0.430, 0.428 | 1.314 | 6.09 | 3.80 | 29,400 / 750 | 0.130 / 0.226 (8) |
| Versioned name | 0.420, 0.392, 0.480 | 1.340 | 5.97 | 5.97 | 38,168 / 1,029 | 0.143 / 0.164 (11) |
| Cold B | 0.497 | 0.516 | 15.49 | 15.49 | 23,488 / 744 | 0.127 / 0.140 (8) |

The three arm timers summed to 3.170 seconds. Each includes launching and waiting for the native scorer processes and backing up SQLite between phases. The throughput numerators count each final task once. Handler latency covers reading the request body through writing the response on loopback. Its p95 uses the nearest rank, which equals the maximum for these small samples. Per-task end-to-end timestamps were not captured. There was one ordered run per condition, so these rates describe the observed workload without establishing a comparative speedup.

The largest sampled combined RSS of controller and scorer was 67.46 MiB over 108 samples with the alias, 67.59 MiB over 114 with versioned names, and 68.16 MiB over 45 for cold B. The controller hosted the HTTP service. Timed polling work totaled 94.86, 55.06 and 2.63 ms respectively. It includes RSS reads and, where applicable, checking the SQLite barrier and requesting the kill. Sleep, snapshot copies and trace serialization are outside this counter. Polling slept 10 ms between observations, so a short memory peak could fall between samples.

## Verification and reproduction

The independent auditor used each received payload, base URL and task identity to reconstruct the exact checkpoint key. It checked the full key, reply text and finish reason in seven stopped database backups and three final databases. It verified that each blocked request was absent at its kill barrier and that a later process obtained a reply for that task. It also reconciled the per-task verdicts, the native summaries and the cold B result. All 45 files in the raw manifest matched their hashes. The receipt includes the manifest's own hash, per-phase measurements and per-task request keys. The raw run is held locally. A new run will have different PIDs, port, timing and corresponding key and file hashes. [Independent auditor](../../experiments/audit_deepinfer_judge_revision_resume.py) · [Receipt](receipt.json)

From the research checkout, use a clean upstream checkout and a fresh output directory. The recorded environment used Python 3.12.16, requests 2.34.2 and psutil 7.2.2. The driver binds a local port and stops its own child scorer processes. The frozen limits were 16 HTTP arrivals per arm, 30 seconds per process, 180 seconds for the trial, one judge worker and a 512 MiB sampled controller-plus-scorer RSS ceiling. [Frozen protocol and code](https://github.com/Linxiushen/frontier-signal-lab/commit/afdc84ca334b068b1e34d8adc4178a3b9af8ca87)

```sh
git clone https://github.com/deepseek-ai/DeepInfer.git deepinfer-input
git -C deepinfer-input fetch origin refs/pull/340/head
git -C deepinfer-input checkout --detach 400cfd73a8cb59d08b5afa4a50fbc27aa759eed9
python -m pip install requests==2.34.2 psutil==7.2.2
python experiments/deepinfer_judge_revision_resume.py deepinfer-input local-results
python -S experiments/audit_deepinfer_judge_revision_resume.py local-results
```

This H4 result establishes a specific failure mode for a reusable evaluator name on the pinned scorer. Real-provider model aliases, judge accuracy, training rewards and production workloads remain unmeasured.
