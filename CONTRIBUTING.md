# Contributing to mini-d

Thanks for helping out. Bug fixes, new phases, better manifests and doc fixes are all welcome.

## Getting started

1. Open an issue first for anything bigger than a small fix, so we can agree on the approach before you write code.
2. Fork the repo and branch off `main`.
3. Keep each pull request to one change. Match the style of the files around it.
4. Say in the PR what you ran and on what (kind on a laptop, a GPU node, etc.).

## Running things locally

- Cluster: `kind create cluster --config cluster/kind.yaml`
- Model server variants: `kubectl apply -k manifests/overlays/sim` (no GPU needed), `cpu-vllm` or `gpu-vllm`
- Scout agent: see `scout/agent/` (Python, managed with `uv`)

## Never commit secrets

No API keys, tokens, kubeconfigs, private keys, `.env` files or cloud account details, including in tests and docs. Read your staged diff before you commit. Cloud-specific scripts and credentials belong in a git-ignored folder (`cluster/aws/` is already ignored).

## Sign your commits (DCO)

By contributing you agree that your work is licensed under the [Apache License 2.0](LICENSE), and you certify the [Developer Certificate of Origin](https://developercertificate.org/). Add a `Signed-off-by` line to each commit with `git commit -s`.
