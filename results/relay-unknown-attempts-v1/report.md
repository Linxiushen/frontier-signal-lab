# Four unacknowledged attempts across two Relay restarts

The opt-in policy held downstream work to four simultaneous calls across two forced CLI restarts. All four calls later finished at the loopback service. Relay had lost the workers that could observe their results, so it still refused the next external request. Local demo chat continued working. The default Relay preview reached twelve simultaneous calls and accepted new work after the fixture drained.

Each arm ran the same three waves through Relay's HTTP routes, SQLite store and model adapters. Ten offers were new messages and two were explicit retries. The fixture deliberately kept working after a disconnected client. On the guarded path, SQLite reserved a ticket in the transaction that admitted each external attempt. A worker removed its own ticket after the adapter returned a complete reply. Unknown tickets survived stop and restart. The policy ran only on its own fresh experiment database. [Frozen protocol](../../research/protocols/relay-unknown-attempts-v1.json) · [Opt-in policy](../../experiments/relay_unknown_policy.py)

| Observed on one Windows host | Default preview | Durable tickets |
| --- | ---: | ---: |
| Outstanding calls after each wave | 4 / 8 / 12 | 4 / 4 / 4 |
| Admitted attempts / 12 offers | 12 | 4 |
| Completed user replies / 12 offers | 4 | 0 |
| Attempt outcomes, completed / failed / stopped | 4 / 7 / 1 | 0 / 3 / 1 |
| Fresh external request after the peer drained | 202, completed | 503, four tickets retained |
| Local demo after drain | Completed | Completed |

The independent check reconstructed overlap from the peer's request-arrival and reply-ready timestamps. It also read the stopped SQLite databases and reconciled each admission, retry, replay and terminal observation with the recorded HTTP exchanges. Both arms rejected an unconfirmed retry, a confirmed retry with a missing model key, and replay with conflicting content. Each identical request replay returned the original turn ID. The initial cross-model continuation required an explicit grant. [Outcome and evidence hashes](receipt.json)

## Cost observations

| Measured endpoint | Default preview | Durable tickets |
| --- | ---: | ---: |
| Workload wall time, seconds | 2.843 | 1.611 |
| Completed wave replies per wall second | 1.407 | 0 |
| HTTP response latency p50 / p95 / max, ms | 9.4 / 39.0 / 85.7 | 3.0 / 12.7 / 64.9 |
| Admitted attempt to observed terminal state p50 / p95 / max, ms | 462.3 / 646.7 / 646.7 | 415.4 / 571.7 / 571.7 |
| Driver and fixture combined sampled peak RSS, bytes | 38,027,264 | 39,374,848 |
| API request / response body bytes | 2,597 / 13,921 | 2,596 / 9,323 |
| Provider request / attempted response body bytes | 1,999 / 1,252 | 804 / 502 |
| RSS samples / trace bytes / trace write time, ms | 105 / 68,999 / 2.89 | 62 / 49,129 / 2.08 |

There was one ordered run per condition. The wall includes startup, recovery checks, rejected offers and the post-drain probe. Rejection rates differ, so these timings do not establish a speedup. Terminal latency includes polling and reopens. The provider interval ends when the local computation has prepared its reply. A hosted provider's cancellation and billing boundaries remain unmeasured.

**The service-memory acceptance condition is unverified.** The published driver samples the PID returned by the subprocess launcher. A separate process-identity check confirmed that this Windows virtual environment launches Python in a child PID. The recorded peaks of 4,210,688 and 4,227,072 bytes belong to the launcher. The sampler's thread CPU timer read zero at its available resolution. No real model quality, multi-host result or production throughput was measured.

For this caller, retaining unknown attempts bounds overlap at the cost of locking out new external work. Reopening admission while keeping that bound requires evidence that old work has ended. The experiment did not establish such a signal for any hosted provider.

## Reproduction

Use Python 3.11 or newer, install psutil 7.2.2, and check out the linked Relay revision in a separate clean directory. The output path must be new. Each arm creates its own database and uses loopback endpoints with fixture credentials. [Relay input](https://github.com/Linxiushen/relay-harness/commit/12de6fac36c156a03f1ee98a1288a0726dfb15bd) · [Frozen experiment code](https://github.com/Linxiushen/frontier-signal-lab/tree/34599c844142b4d02cda4ce1f0168e65e00831e6/experiments)

```sh
python experiments/relay_unknown_attempts.py /path/to/relay /path/to/new-results
```
