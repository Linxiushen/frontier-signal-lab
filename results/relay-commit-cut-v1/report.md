# Which reply survives a Relay restart under SQLite write contention?

On the tested Relay Harness PR #8 revision, the original answer survived two forced restarts when the first worker could commit it before exit. Killing that worker while a second connection held the SQLite writer lock lost the original answer. The same turn ID survived. A later, explicitly confirmed retry submitted the same provider request a second time and saved its new answer. [Pinned Relay source](https://github.com/Linxiushen/relay-harness/blob/5c3cae5a4e789656203dd7d7412a010a8841388b/relay.py)

| Observation for the target turn | Commit before first exit | Exit before releasing writer |
| --- | --- | --- |
| Adapter returned, writer still held for 6 s | Pending | Pending |
| Database after first exit | Done, attempt 1, `receipt-1` | Pending, attempt 1, empty reply |
| After restart without a provider key | Done, attempt 1 | Failed, attempt 1 |
| Explicit retry during keyless restart | HTTP 409, turn already done | HTTP 400, provider key missing |
| Final database after second restart | Done, attempt 1, `receipt-1` | Done, attempt 2, `receipt-2` |
| Original reply retained / targets | 1 / 1 | 0 / 1 |
| Completed targets / provider arrivals | 1 / 1 | 1 / 2 |

Each arm used a native CLI worker, a separate local HTTP peer, one persistent database and two sessions. The controller waited for a marker immediately after the real adapter returned the first reply. A public GET still showed the turn as pending six seconds later in both arms. This crossed the configured five-second SQLite timeout. The trace records lock ownership, adapter return and process exit times. It does not record individual busy exceptions or the count of internal SQLite attempts.

The target's original submit without consent to share earlier demo history returned HTTP 409. In both arms a confirmed submit sent exactly the seed question, the seed reply and the new question. Replaying the request ID returned the original turn. In the exit-first arm only the confirmed retry after the key was restored reached the peer again. Its body was byte-identical to the first. The independent session completed its own demo turn during the keyless restart and reported zero history turns. This is evidence about the tested sequence on one machine. It provides no estimate of recovery rates across workloads or of external provider billing.

## Timing and resource use

| Measurement | Commit before first exit | Exit before releasing writer |
| --- | ---: | ---: |
| Wall time per arm | 7.2084 s | 7.2513 s |
| Target completions per arm-second | 0.1387 | 0.1379 |
| Send to first observed completed answer | 6.2383 s | 6.8701 s |
| Send to final verification after two restarts | 6.8701 s | 6.8701 s |
| Public HTTP operations | 22 | 22 |
| Public HTTP p50 / p95 | 10.53 / 22.77 ms | 3.76 / 35.04 ms |
| Peak sampled controller + worker RSS | 61.81 MiB (230 samples) | 62.52 MiB (232 samples) |
| Relay request / response body bytes | 1,024 / 5,651 | 1,061 / 5,271 |
| Provider request / response body bytes | 475 / 77 | 950 / 154 |
| Three SQLite backups, total | 27.04 ms | 28.30 ms |
| Trace write | 1.60 ms | 1.62 ms |
| Sampler thread CPU reported | 0.0 ms | 0.0 ms |

Wall time includes the imposed six-second hold. HTTP percentiles include observation GETs. Byte counts cover message bodies. RSS samples can miss short peaks. The thread CPU clock showed no measurable advance during sampling despite recording hundreds of observations. The displayed 0.0 ms reflects the available timer resolution. Total observation overhead also includes polling, backup and recording work outside that thread. This single ordered pair used local CPU, synthetic text and a loopback peer.

## Reproduction

The published [protocol](../../research/protocols/relay-commit-cut-v1.json) fixes the arm order, assertions and per-arm limits. The driver used Python 3.12.13, SQLite 3.53.1 and psutil 7.2.2 on Windows 10 build 19045. From the research repository, use an unused output directory and a clean Relay checkout. The fixture supplies its own local credential.

```sh
git clone https://github.com/Linxiushen/relay-harness.git relay-checkout
git -C relay-checkout fetch origin 5c3cae5a4e789656203dd7d7412a010a8841388b
git -C relay-checkout checkout --detach 5c3cae5a4e789656203dd7d7412a010a8841388b
python -m pip install psutil==7.2.2
python experiments/relay_commit_cut.py relay-checkout relay-commit-cut-run
python experiments/audit_relay_commit_cut.py relay-commit-cut-run
```

The independent auditor verified 27 files, including six SQLite snapshots, HTTP and adapter traces, and process records. The receipt lists their SHA-256 digests, the pinned protocol and driver revisions, measurements and cut times. New executions produce their own timestamps, process IDs and raw hashes. [Machine-readable receipt](receipt.json)
