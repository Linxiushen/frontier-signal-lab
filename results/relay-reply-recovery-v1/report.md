# A finished provider reply can outlive Relay's attempt to save it

On Relay Harness main `338b4f2`, a local provider returned a complete answer while another connection held a SQLite write lock. Relay's worker timed out writing the answer and exited. Releasing the lock left the turn pending until restart. Across two forced restarts and two explicitly confirmed retries, the peer returned three numbered answers for the same request body. Only the third answer reached the conversation. [Pinned Relay code](https://github.com/Linxiushen/relay-harness/blob/338b4f230733278460781b2b05c9b0b368d75ca5/relay.py)

## What the user could recover

| Observation | Control | Writer held through the first two replies |
| --- | --- | --- |
| Before the first kill | Done, answer 1 | Pending, attempt 1, no answer |
| After the first restart | Done, answer 1 | Failed, attempt 1, no answer |
| Before the second kill | Done, answer 1 | Pending, attempt 2, no answer |
| After the second restart | Done, answer 1 | Failed, attempt 2, no answer |
| Final database | Done, answer 1, attempt 1 | Done, answer 3, attempt 3 |
| Completed provider replies / saved target answers | 1 / 1 | 3 / 1 |

The control released its writer before delivering the first reply. In the blocked arm the provider wrote a successful HTTP response, then the terminal worker's `BEGIN IMMEDIATE` raised `sqlite3.OperationalError: database is locked`. Those exceptions were observed 5.517 and 5.490 seconds after the peer sent its response. The controller released the lock on observing each exception and waited one second before reading the still-pending turn. An independent demo session completed a new turn in each of the six Relay processes.

In both arms, reusing the original request ID returned the original turn ID. Reopening the service, replaying the initial send, submitting a stale attempt or withholding retry confirmation produced no additional peer requests. Only an explicit retry of a failed attempt sent the same body again. The local peer completed every arrival separately. This experiment measures the gap between provider completion and local persistence. The earlier Relay study measured work still running at the peer after a disconnect. [Earlier experiment](https://github.com/Linxiushen/frontier-signal-lab/blob/040c1fec3bf33dc057f99f4ab242e52899d4bbf9/results/relay-restart-admission-v1/report.md)

A separate product patch keeps the worker slot and its completed provider outcome while retrying a busy SQLite write. In the patch's loopback regression, both a successful answer and a provider error became visible after the writer released the database. Each called the fixture once. Terminating the worker before it commits can still lose that in-memory outcome. The two-restart study above ran on unmodified main. [Relay Harness #8](https://github.com/Linxiushen/relay-harness/pull/8)

## Cost of this fixture

| Measurement | Control | Blocked |
| --- | ---: | ---: |
| Arm wall time, including both restarts | 6.214 s | 17.400 s |
| Initial submission to first HTTP observation of a saved answer | 1.160 s | 16.986 s |
| Saved target answers per arm-second | 0.161 | 0.057 |
| Public HTTP exchanges, including observation reads | 26 | 28 |
| HTTP exchange p50 / p95 | 9.65 / 19.55 ms | 9.41 / 25.81 ms |
| Largest sampled controller + Relay RSS | 62.48 MiB | 63.02 MiB |
| Samples | 200 | 562 |
| Request / response entity bytes at Relay | 910 / 5,629 | 984 / 5,809 |
| Request / response entity bytes at provider | 152 / 77 | 456 / 231 |
| Five SQLite backup operations, total | 40.90 ms | 47.22 ms |
| Trace serialization | 1.68 ms | 2.60 ms |

The controller also hosted the loopback provider. Its sampler reported 15.625 ms and 0 ms of thread CPU at the clock's available resolution. Short-lived memory peaks could fall between samples. HTTP byte counts exclude headers. Wall times include the imposed synchronization, and the two arms ran once in a fixed order. They describe the cost of this fixture. They do not estimate production tail latency, general model throughput or billable requests.

## Reproduction and evidence

The public workload and acceptance conditions were committed before execution. The experiment used the native CLI, SQLite transactions and DeepSeek HTTP adapter on Windows with Python 3.12.16, SQLite 3.55.0 and psutil 7.2.2. Only the endpoint and credentials were replaced. The local peer returned deterministic numbered answers. No hosted model was called. [Preregistration](../../research/protocols/relay-reply-recovery-v1.json) · [Frozen driver and auditor](https://github.com/Linxiushen/frontier-signal-lab/commit/f2c333a7a5baeea8af7e0dbbe4550ad039633c45)

From this research checkout, use an unmodified Relay checkout at the pinned revision and a new output directory.

```sh
git clone https://github.com/Linxiushen/relay-harness.git relay-input
git -C relay-input checkout --detach 338b4f230733278460781b2b05c9b0b368d75ca5
python -m pip install psutil==7.2.2
python -B experiments/relay_reply_recovery.py relay-input relay-reply-run
python -B -S experiments/audit_relay_reply_recovery.py relay-reply-run
```

The independent auditor reconciled five online backups and the stopped database per arm with the HTTP reads, process lifetimes, provider payloads and native worker errors. The receipt records the workload and code hashes, per-epoch timeline, measurements and hashes for all 31 raw files. New runs will have different timestamps, process IDs, session IDs and raw-file hashes. [Machine-readable receipt](receipt.json)
