# Training a two-input residual mixer on Pythia-14M

The two-input mixer passed 0 of four preregistered quality comparisons and 2 of four cost comparisons. The joint decision was **fail**. At equal training tokens, its worker peak working set differed from the full mixer by +0.844 and -24.289 MiB at seeds 1701 and 2903 respectively. At equal loop-time budgets it completed -1280 and +512 training targets relative to the full mixer.

The experiment fine-tuned all six native GPT-NeoX layers from one pretrained checkpoint. Dense used the original residual path. Full and last2 used identical learned parameters and mixed the inputs to all available layers or the two most recent layers, respectively. Both began with zero gates and queries. Each update sampled two 65-token blocks and predicted 128 targets with FP32 forward, backward and AdamW. The token budget was 24 updates per case. The time budget stopped after the first complete update crossing ten seconds. [Preregistration](../../research/protocols/pythia-depth-bank-v1.json)

All twelve fine-tuned endpoints scored worse than the initial model on the held-out addresses. Across the four registered comparisons, last2 increased NLL by 0.0522 to 0.0795 nats per target relative to initialization. Both mixer variants learned nonzero gate and query values in every run. The common loss increase also occurred with ordinary dense training.

## Matched decisions

Quality required lower evaluation NLL than the initial model and NLL at most as high as both trained controls. The number used for the decision was the target-weighted mean NLL across held-out documents. Training-job wall time and native peak memory both had to fall for the fixed-token cost gate. At fixed loop time, last2 had to complete at least as many targets as full. Signed differences below are last2 minus the comparison endpoint. Decisions use the unrounded values.

| Seed | Budget | NLL Δ vs initial | NLL Δ vs dense | NLL Δ vs full | Quality | Cost Δ vs full | Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1701 | token | 0.079547 | -0.001058 | 0.000048 | fail | +0.84 MiB, -4.624 s | fail |
| 1701 | time | 0.052169 | -0.045746 | -0.073353 | fail | -1280 targets | fail |
| 2903 | token | 0.078369 | 0.000041 | -0.000756 | fail | -24.29 MiB, -0.754 s | pass |
| 2903 | time | 0.075729 | -0.001299 | -0.023372 | fail | +512 targets | pass |

## Training and evaluation endpoints

The common pretrained model started at held-out NLL 4.45489569. Each row below reports first-batch training loss, final held-out NLL, wall time from launch through process exit, and time inside the train loop. Effective throughput uses completed next-token targets. Peak memory is the native model interpreter's Windows peak working set through saving the model and optimizer.

| Case | Updates | Targets | First loss | Final NLL | Job s | Loop s | Targets/job s | Targets/loop s | Peak MiB |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1701-token-dense | 24 | 3072 | 4.549753 | 4.535500 | 18.751 | 5.459 | 163.8 | 562.7 | 566.06 |
| 1701-token-full | 24 | 3072 | 4.549753 | 4.534395 | 19.382 | 5.224 | 158.5 | 588.0 | 592.45 |
| 1701-token-last2 | 24 | 3072 | 4.549753 | 4.534443 | 14.758 | 3.975 | 208.2 | 772.8 | 593.29 |
| 1701-time-last2 | 51 | 6528 | 4.549753 | 4.507065 | 19.530 | 10.019 | 334.3 | 651.5 | 569.98 |
| 1701-time-full | 61 | 7808 | 4.549753 | 4.580417 | 22.229 | 10.126 | 351.3 | 771.1 | 572.91 |
| 1701-time-dense | 60 | 7680 | 4.549753 | 4.552810 | 19.789 | 10.001 | 388.1 | 767.9 | 566.24 |
| 2903-token-last2 | 24 | 3072 | 4.965219 | 4.533264 | 16.892 | 4.187 | 181.9 | 733.7 | 569.81 |
| 2903-token-full | 24 | 3072 | 4.965219 | 4.534020 | 17.646 | 3.949 | 174.1 | 778.0 | 594.10 |
| 2903-token-dense | 24 | 3072 | 4.965219 | 4.533223 | 15.450 | 4.126 | 198.8 | 744.5 | 568.34 |
| 2903-time-dense | 64 | 8192 | 4.965219 | 4.531924 | 19.912 | 10.036 | 411.4 | 816.2 | 568.18 |
| 2903-time-full | 58 | 7424 | 4.965219 | 4.553996 | 19.888 | 10.124 | 373.3 | 733.3 | 572.95 |
| 2903-time-last2 | 62 | 7936 | 4.965219 | 4.530624 | 19.741 | 10.049 | 402.0 | 789.8 | 592.36 |

## Costs within each training case

Step percentiles use nearest ranks after excluding the first update. Pack measures choosing block IDs and constructing the input tensor. Forward includes the mixer hook. The mixer column measures candidate stacking, normalization, scoring and mixing together. Backward time covers the entire model. Checkpoint hashing took place after worker exit and is reported separately from training-job wall time.

| Case | First ms | Later p50 ms | Later p95 ms | Pack s | Forward s | Mixer s | Backward s | AdamW s | Save s | Hash s |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1701-token-dense | 1310.4 | 182.0 | 216.6 | 0.0321 | 1.7849 | 0.0000 | 1.4455 | 2.0677 | 0.387 | 0.334 |
| 1701-token-full | 770.5 | 181.6 | 237.8 | 0.0014 | 1.3831 | 0.3875 | 1.7355 | 2.0563 | 3.981 | 0.327 |
| 1701-token-last2 | 201.5 | 161.7 | 192.8 | 0.0013 | 0.8797 | 0.0543 | 1.2434 | 1.8129 | 1.131 | 0.314 |
| 1701-time-last2 | 232.1 | 195.2 | 241.1 | 0.0031 | 2.2003 | 0.1414 | 3.2881 | 4.4432 | 0.499 | 0.364 |
| 1701-time-full | 193.1 | 164.5 | 189.0 | 0.0030 | 2.2189 | 0.1695 | 3.2852 | 4.5236 | 2.794 | 0.372 |
| 1701-time-dense | 198.0 | 166.3 | 203.1 | 0.0039 | 2.1612 | 0.0000 | 3.1968 | 4.5623 | 0.697 | 0.323 |
| 2903-token-last2 | 249.7 | 167.8 | 223.0 | 0.0012 | 0.9144 | 0.0554 | 1.3642 | 1.8720 | 3.814 | 0.349 |
| 2903-token-full | 250.0 | 159.5 | 201.6 | 0.0012 | 0.8736 | 0.0649 | 1.2839 | 1.7534 | 4.705 | 0.344 |
| 2903-token-dense | 177.0 | 163.2 | 201.6 | 0.0016 | 0.8552 | 0.0000 | 1.3604 | 1.8796 | 2.008 | 0.330 |
| 2903-time-dense | 195.6 | 151.6 | 199.3 | 0.0040 | 2.1324 | 0.0000 | 3.2052 | 4.6180 | 1.160 | 0.321 |
| 2903-time-full | 223.2 | 169.5 | 214.1 | 0.0030 | 2.2358 | 0.1714 | 3.3858 | 4.4085 | 1.301 | 0.345 |
| 2903-time-last2 | 232.1 | 158.3 | 190.7 | 0.0031 | 2.2107 | 0.1336 | 3.2701 | 4.4785 | 0.853 | 0.339 |

The parent sampled the launcher and worker tree approximately every 50 ms. Peaks between samples may be higher. The worker also queried its own OS memory counters after each update. The times below cover these observation calls. Estimating their effect on model throughput would require a separate run without instrumentation.

| Case | Samples | Sampled tree peak MiB | Worker observer ms | Parent observer ms |
| --- | --- | --- | --- | --- |
| 1701-token-dense | 304 | 581.82 | 5.02 | 3390.69 |
| 1701-token-full | 314 | 608.22 | 5.28 | 3507.47 |
| 1701-token-last2 | 239 | 609.05 | 4.80 | 2669.51 |
| 1701-time-last2 | 305 | 585.73 | 10.73 | 4124.05 |
| 1701-time-full | 358 | 588.68 | 11.66 | 4105.05 |
| 1701-time-dense | 321 | 582.02 | 12.39 | 3569.38 |
| 2903-token-last2 | 278 | 585.57 | 4.55 | 2837.39 |
| 2903-token-full | 287 | 609.86 | 4.74 | 3139.15 |
| 2903-token-dense | 251 | 584.03 | 4.91 | 2767.87 |
| 2903-time-dense | 325 | 583.95 | 12.02 | 3498.92 |
| 2903-time-full | 325 | 588.71 | 10.56 | 3465.10 |
| 2903-time-last2 | 323 | 608.11 | 11.39 | 3421.49 |

Shared preparation took 0.904 s, including input hashing and train-block preparation. The separate final evaluation took 28.364 s and had a sampled process-tree peak of 530.89 MiB. Parent sampling took 0.111 s during preparation and 4.739 s during final evaluation. The suite took 257.449 s through completion of the final worker. It used one CPU worker at a time, two intra-op threads and one inter-op thread. Inter-worker tensor communication was zero.

## Held-out NLL by inaugural address

The evaluator first opened the held-out split after the controller sealed all twelve checkpoint hashes. For each of the seven addresses it scored the first eight complete blocks, or all complete blocks when fewer were available. The table gives natural-log loss per target. The overall result uses all 3,584 targets. The year headings give each document's target count.

| Endpoint | 2001 (512) | 2005 (512) | 2009 (512) | 2013 (512) | 2017 (512) | 2021 (512) | 2025 (512) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| initial | 4.56576 | 4.82229 | 4.60595 | 4.45304 | 4.18306 | 4.46309 | 4.09109 |
| 1701-token-dense | 4.64613 | 4.87492 | 4.71715 | 4.50855 | 4.32814 | 4.45159 | 4.22202 |
| 1701-token-full | 4.64158 | 4.87633 | 4.71711 | 4.50706 | 4.32725 | 4.45020 | 4.22122 |
| 1701-token-last2 | 4.64120 | 4.87611 | 4.71830 | 4.50562 | 4.32681 | 4.45147 | 4.22158 |
| 1701-time-last2 | 4.57338 | 4.87236 | 4.68731 | 4.53540 | 4.22215 | 4.47120 | 4.18765 |
| 1701-time-full | 4.62705 | 4.90970 | 4.77076 | 4.52345 | 4.33239 | 4.61311 | 4.28646 |
| 1701-time-dense | 4.61763 | 4.89855 | 4.75665 | 4.51303 | 4.30010 | 4.50719 | 4.27652 |
| 2903-token-last2 | 4.63445 | 4.82502 | 4.71535 | 4.44747 | 4.29918 | 4.52852 | 4.28286 |
| 2903-token-full | 4.63534 | 4.82566 | 4.71972 | 4.44636 | 4.30112 | 4.52938 | 4.28055 |
| 2903-token-dense | 4.63489 | 4.82493 | 4.71558 | 4.44719 | 4.29885 | 4.52836 | 4.28276 |
| 2903-time-dense | 4.63946 | 4.88006 | 4.72877 | 4.44878 | 4.29424 | 4.51246 | 4.21970 |
| 2903-time-full | 4.66540 | 4.91945 | 4.74700 | 4.47357 | 4.33805 | 4.48035 | 4.25416 |
| 2903-time-last2 | 4.63782 | 4.88944 | 4.75027 | 4.43829 | 4.27790 | 4.50807 | 4.21259 |

## Scope and reproduction

These measurements cover two seeds, one local Windows CPU machine, Transformers 4.57.3, PyTorch 2.9.1+cpu, one checkpoint and a short fine-tuning workload. The corpus is public and may overlap Pythia pretraining. The two-input bound applies to the explicit residual history. Autograd can retain other tensors until backward. Larger models, accelerator memory, distributed throughput and production latency require separate measurements.

Use a local snapshot of EleutherAI/pythia-14m and the inaugural ZIP matching the four asset digests in the protocol. From the frozen research checkout, supply the Python executable from an environment with the recorded Torch and Transformers versions plus psutil and tokenizers. Use a fresh output directory. [Model](https://huggingface.co/EleutherAI/pythia-14m) · [Pinned corpus](https://raw.githubusercontent.com/nltk/nltk_data/550b6625bcef1f2abff2ff770a5a0d272c9c6b2a/packages/corpora/inaugural.zip)

```sh
python -B experiments/run_pythia_depth_bank.py /path/to/worker/python /path/to/pythia-14m /path/to/inaugural.zip /path/to/new-run
python -B experiments/audit_pythia_depth_bank.py /path/to/new-run
```

The standard-library auditor checked 85 raw files, seed-derived block IDs, per-process measurements, terminal hashes and per-document totals. SHA-256 of this run's raw manifest is `b5fbbb990e720f98661f0b16ee9199f4b2b7d44735505236383d3fd430c539f5`. The machine-readable receipt preserves full precision and the 12 endpoint hashes. [Receipt](receipt.json) · [Frozen execution code](https://github.com/Linxiushen/frontier-signal-lab/commit/e0369d2ee3a3b0539610ab9f7c7d24c5ea17f422)
