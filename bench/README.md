# Does the picker make responses faster?

The same chat requests go to three setups at the same moments: a plain Kubernetes Service, the picker scoring queue and KV-cache use only (`--w-prefix=0`), and the picker with prefix affinity. Every request is one of a few long system prompts (about 2000 tokens) plus a new question.

![Time to first token for each setup](ttft.svg)

| Load | Setup | p50 | p90 | p99 | Cache hits |
| --- | --- | --- | --- | --- | --- |
| 16 prompts, 9 req/s | Service | 445 ms | 617 ms | 1079 ms | 45% |
| | Picker, queue + KV | 445 ms | 447 ms | 711 ms | 46% |
| | Picker + prefix | 46 ms | 226 ms | 530 ms | 94% |
| 16 prompts, 14 req/s | Service | 1113 ms | 2819 ms | 3803 ms | 46% |
| | Picker, queue + KV | 946 ms | 1783 ms | 2265 ms | 45% |
| | Picker + prefix | 180 ms | 663 ms | 1034 ms | 90% |
| 4 prompts, 9 req/s | Service | 45 ms | 254 ms | 570 ms | 93% |
| | Picker, queue + KV | 46 ms | 48 ms | 447 ms | 93% |
| | Picker + prefix | 46 ms | 271 ms | 737 ms | 96% |

3 runs of 300 requests per row, none failed. Cache hits are the share of prompt tokens the simulators reported as already cached.

- **More prompts than one pod can cache:** prefix affinity wins clearly. A prompt keeps going back to a pod that has it cached, so about 90% of prompt tokens are hits instead of about 45%.
- **Few prompts:** it doesn't help, and p99 is worse. Every pod ends up with every prompt anyway, and queueing behind a pod that has it costs more than it saves.

## The queue limit is a trade-off

`--prefix-max-queue` is how long a pod's queue may get before its prefix match stops counting. A separate set of runs:

| Load | p99, limit 1 | p99, limit 5 (default) | Cache hits, limit 1 / 5 |
| --- | --- | --- | --- |
| 16 prompts, 9 req/s | 448 ms | 557 ms | 89% / 92% |
| 16 prompts, 14 req/s | 1730 ms | 1025 ms | 62% / 90% |
| 4 prompts, 9 req/s | 447 ms | 748 ms | 95% / 96% |

## What this doesn't show

The model servers are simulators ([llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim)), 3 pods per setup on one 4-vCPU node. Time to first token is a formula, `30 ms + 0.2 ms x uncached tokens`, and each pod caches 16k tokens (`sim-kvcache/config.yaml`). A different cache size or prompt length moves the numbers, and real GPUs will differ. The result is about routing, not about how fast vLLM is.

## Run it

Load the `mini-d-picker` image onto the node first. `load.py` has to run on the node, because it uses ClusterIPs and pod IPs.

```bash
bench/setup.sh
python3 load.py --tenants 16 --rate 9  --seed 1 --runs 3 --requests 300 --out many.json
python3 load.py --tenants 16 --rate 14 --seed 2 --runs 3 --requests 300 --out busy.json
python3 load.py --tenants 4  --rate 9  --seed 3 --runs 3 --requests 300 --out few.json
python3 bench/plot.py    # reads bench/results/, writes bench/ttft.svg
kubectl delete ns bench-service bench-queue bench-prefix
```

Use a new `--seed` when you repeat a run on the same pods, or the prompts are already cached.
