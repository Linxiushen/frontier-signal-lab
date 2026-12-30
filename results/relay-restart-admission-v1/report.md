# Four local worker slots through two Relay restarts

When the model service kept processing after a client disconnect, four Relay worker slots allowed **12 simultaneous downstream requests** across two abrupt Relay restarts. With one uninterrupted Relay process, the maximum was four. The cross-restart limit of four failed its preregistered test.

We tested the public Relay Harness implementation of “stop waiting” at `ac5c033`. The actual Relay HTTP server, SQLite store, admission semaphore and all three chat adapters ran on one Windows machine. A separate loopback service held model requests until a barrier opened. Continuing to work after disconnect was a deliberate service behavior. We did not measure hosted DeepSeek, Kimi or MiniMax, token quality, usage or billing.

## What happened

Each arm submitted three waves of four distinct turns. We stopped the first admitted turn in each wave and sent a fifth admission probe. In the restart arm we killed the server after each of the first two waves and reopened the same SQLite database. The provider stayed alive. Once the third wave was accounted for, we released all held responses. There was one run per condition.

| Observation | No restart | Two restarts |
| --- | ---: | ---: |
| Downstream requests outstanding after waves 1 / 2 / 3 | 4 / 4 / 4 | 4 / 8 / 12 |
| Wave turns admitted / offered | 4 / 12 | 12 / 12 |
| Completed / stopped / failed in SQLite | 3 / 1 / 0 | 3 / 3 / 6 |
| Additional probes refused at capacity | 3 / 3 | 3 / 3 |
| Provider completions, including two follow-up controls | 6 | 14 |

Every server enforced its local limit. Each replacement server began with four available slots while jobs admitted by the previous process were still pending at the fixture. The three stopped turns in the restart arm kept their terminal state. Six previously pending turns became failed in SQLite and received no automatic retry. In both arms, replaying the original request ID returned the original turn ID with no extra model request. A fresh cross-provider continuation required consent and received exactly the completed question, its answer and the new question.

## Timing and resources

| Local observation | No restart | Two restarts |
| --- | ---: | ---: |
| Arm wall time, seconds | 4.216 | 3.147 |
| Completed wave turns per arm second | 0.712 | 0.953 |
| HTTP API calls | 57 | 69 |
| HTTP API latency, median / p95 / max, ms | 18.5 / 218.3 / 1296.6 | 15.7 / 51.2 / 65.4 |
| Time from wave submission to terminal observation, median / p95 / max, ms | 3213 / 3389 / 3389 | 1288 / 2421 / 2421 |
| Maximum sampled RSS of one Relay process, MiB | 38.6 | 38.5 |
| Maximum sampled RSS of driver and fixture together, MiB | 35.5 | 36.3 |
| Relay request / response body bytes | 2079 / 7102 | 2109 / 11558 |
| Provider request / attempted response body bytes | 789 / 491 | 1640 / 1147 |
| RSS samples | 135 | 101 |
| Trace size, bytes | 45667 | 60532 |
| Trace serialization and write, ms | 2.16 | 2.49 |

The throughput numerator excludes the two positive controls. The denominator includes startup, admissions, barriers, polling and those controls. The traces retain individual HTTP timestamps. The aggregate wall-time counter was saved without its two absolute endpoints. Terminal observation followed the barrier and includes polling delay. Single ordered runs with different rejection rates provide no basis for a speed comparison. RSS is sampled per process. Sampling-thread CPU registered zero at this timer's resolution, so its cost is unresolved. Provider response sizes include attempted writes to disconnected clients.

## Reproduction

The protocol and executable were committed locally at `bddd56bcbc56f0608e1118c33738cf8bff04dbe8` before launch. Use a clean Relay checkout and a new output directory. The driver binds loopback sockets and supplies fixture credentials to its child processes.

```sh
git clone https://github.com/Linxiushen/relay-harness.git relay-input
git -C relay-input checkout --detach ac5c033449280e6976d40653f3e75d384030882a
python -m pip install psutil==7.2.2
python experiments/relay_restart_admission.py relay-input local-results
python experiments/audit_relay_restart_admission.py local-results
```

The independent audit reconstructed the peak of 12 from overlapping dispatch-to-completion intervals and verified the turn counts against SQLite. Eight provider responses hit a connection reset after the fixture had completed its work. The fixture has no provider-side cancellation or idempotency API. A cross-process bound for such a service would need evidence that previously admitted work ended, or an explicit policy for outstanding work of unknown status.

[Frozen protocol](../../research/protocols/relay-restart-admission-v1.json) · [Experiment](../../experiments/relay_restart_admission.py) · [Hashes and metrics](receipt.json) · [Relay input commit](https://github.com/Linxiushen/relay-harness/commit/ac5c033449280e6976d40653f3e75d384030882a)
