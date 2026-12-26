# Sandboxed code execution (M5.4)

scout's `run_python` tool runs each snippet in its own [Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) under gVisor. The tool lives in `scout-sandbox`, an MCP server in the scout chart (`tools.sandbox.enabled`). A call goes like this:

1. It creates a `SandboxClaim` against the `python` warm pool and waits for it to be Ready.
2. It posts the code to the runtime in the sandbox (`scout/sandbox-runtime`, port 8888).
3. It deletes the claim, which deletes the sandbox, and the pool starts a new one.

Nothing carries over from one snippet to the next. If `scout-sandbox` dies mid-call, the claim expires after 5 minutes and the controller deletes it.

| File | What it is |
| --- | --- |
| `install-gvisor.sh` | Installs runsc on a k3s node and adds it to k3s's containerd |
| `runtimeclass.yaml` | RuntimeClass `gvisor`, handler `runsc` |
| `namespace.yaml` | Namespace `sandboxes`: Pod Security `restricted` and a default-deny NetworkPolicy |
| `python.yaml` | SandboxTemplate and SandboxWarmPool `python` (2 warm sandboxes) |

## Install

```bash
# on the node, as root (restarts k3s)
bash manifests/m5/sandbox/install-gvisor.sh

kubectl apply -f manifests/m5/sandbox/runtimeclass.yaml
kubectl apply --server-side -f https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.15/sandbox-with-extensions.yaml
kubectl apply -f manifests/m5/sandbox/namespace.yaml -f manifests/m5/sandbox/python.yaml

helm upgrade -i scout charts/scout --set tools.sandbox.enabled=true   # add --set gateway.enabled=true for M5.3
```

Check that a sandbox really runs under gVisor: its kernel is `4.19.0-gvisor`, while a normal pod sees the host's kernel.

## What a sandbox can't do

The template is where the limits live. The tool server's code doesn't enforce any of them.

- Run on the host kernel. gVisor handles its system calls.
- Talk to anything. The template replaces Agent Sandbox's default NetworkPolicy, which allows egress to the public internet. It has no egress rules at all. Even DNS fails. The only ingress is from `scout-sandbox` on 8888. `namespace.yaml` adds a default deny for the whole namespace on top of that.
- Talk to the Kubernetes API. It has no ServiceAccount token, and the network rules block the API's address. The `KUBERNETES_*` env vars are still set, because Kubernetes always sets them.
- Keep files or escalate. It runs as uid 10001 with a read-only root and all capabilities dropped. It can write only to a 64 Mi `/workspace`.
- Run forever or eat the node. Code is cut off after 10 s (exit code 124). The pod is limited to 1 CPU and 256 Mi.

`scout-sandbox` itself can only create, get and delete `sandboxclaims` in `sandboxes`. It can't touch pods, exec into them or read Secrets.

## Things to know

- agentgateway cuts an MCP call at 10 s by default. A sandbox call is a claim plus up to 10 s of code. `manifests/m5/ai-gateway/mcp.yaml` gives the sandbox route 30 s, the same as scout's tool timeout.
- Running out of memory kills the whole sandbox. gVisor and the runtime share the pod's limit. The pod gets OOMKilled, and the connection hangs instead of being reset. The tool gives up after 15 s and says the sandbox may have been killed for memory.
- Claims are fast. A claim takes about 0.2 s with a warm sandbox and 1 to 2 s with the pool empty.
- The runtime is not Agent Sandbox's sample image. That image is only published to a staging registry as `latest-main`, and it ships pandas, scikit-learn and lightgbm. `scout/sandbox-runtime` is `python:3.12-slim` and one file using only the standard library, with the same `/execute` API. The sample image still works in its place.
