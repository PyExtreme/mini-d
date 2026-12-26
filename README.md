# mini-d

A small, end-to-end AI platform on Kubernetes, built one layer at a time to learn how inference stacks like [llm-d](https://github.com/llm-d/llm-d) fit together. Most of it runs on a laptop with kind and the llm-d inference simulator. The GPU pieces need a single NVIDIA node.

## What's here

| Path | What it is |
| --- | --- |
| `cluster/kind.yaml` | Local kind cluster (1 control plane, 2 workers) |
| `manifests/base`, `manifests/overlays/{sim,cpu-vllm,gpu-vllm}` | Model server in three variants via kustomize |
| `manifests/m1`, `m3`, `m4`, `m5` | Phase manifests: simulator, GPU time-slicing, Gateway + llm-d router, slow simulator for streaming tests |
| `picker` | Endpoint picker (Go): Envoy ext-proc server that routes on queue length, KV-cache use and prompt prefix |
| `bench` | Benchmark: plain Service vs picker vs picker with prefix affinity, and `stream_rollout.py`, which counts the scout streams that survive a rollout |
| `scout/agent` | Small RAG agent (Python) backed by Qdrant, answers over SSE at `/ask/stream` |
| `charts/scout`, `gitops/scout.yaml` | Helm chart and Argo CD Application for scout |

## Quick start

```bash
kind create cluster --config cluster/kind.yaml
kubectl apply -k manifests/overlays/sim
```

Each directory under `manifests/` maps to one phase, so you can apply them in order.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache License 2.0, see [LICENSE](LICENSE). Third-party content is listed in [NOTICE](NOTICE).
