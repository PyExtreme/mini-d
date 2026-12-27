# mini-d

A small, end-to-end AI platform on Kubernetes, built one layer at a time to learn how inference stacks like [llm-d](https://github.com/llm-d/llm-d) fit together. Most of it runs on a laptop with kind and the llm-d inference simulator. The GPU pieces need a single NVIDIA node.

## What's here

| Path | What it is |
| --- | --- |
| `cluster/kind.yaml` | Local kind cluster (1 control plane, 2 workers) |
| `manifests/base`, `manifests/overlays/{sim,cpu-vllm,gpu-vllm}` | Model server in three variants via kustomize |
| `manifests/m1`, `m3`, `m4`, `m5` | Phase manifests: simulator, GPU time-slicing, Gateway + llm-d router, slow simulator for streaming tests |
| `manifests/m5/ai-gateway` | agentgateway in front of scout's model and MCP traffic: API keys, a token limit per key, fallback when mini-d is down |
| `manifests/m5/sandbox` | gVisor and Agent Sandbox for scout's `run_python`: template, warm pool, no network in or out |
| `manifests/m5/redteam` | A poisoned doc and the calls it asks for, run through scout's tools, with what stopped each one |
| `picker` | Endpoint picker (Go): Envoy ext-proc server that routes on queue length, KV-cache use and prompt prefix |
| `bench` | Benchmark: plain Service vs picker vs picker with prefix affinity, and `stream_rollout.py`, which counts the scout streams that survive a rollout |
| `scout/agent` | Small agent (Python): searches the docs, calls tools over MCP, answers over SSE at `/ask/stream`, or in the background through `/tasks` and a queue worker (`app/worker.py`) |
| `scout/mcp-tools` | MCP servers scout calls: `docs` (semantic search over the docs), `cluster` (read-only pods, deployments and events) and `sandbox` (`run_python`, each snippet in its own sandbox) |
| `scout/sandbox-runtime` | What runs inside each sandbox: Python and a small HTTP server that runs the code |
| `charts/scout`, `gitops/scout.yaml` | Helm chart (scout, the tool servers and their RBAC, optional route through the AI gateway, Redis and KEDA-scaled workers for background tasks) and Argo CD Application |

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
