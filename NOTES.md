# Notes

What I've built so far, how, and why each piece is there. Each section has the commands I ran and the numbers I got, so I can redo any step from here without the guide.

Where things live:

- `docs/Kubernetes for AI Engineers Build Models, Agents and llm-d.md` is the plan (phases and milestones).
- `cluster/kind.yaml` is the laptop cluster.
- `cluster/aws/` has the GPU and dev box scripts and the cost guard. It's git-ignored because `config.env` has account details (so does the Argo CD deploy key in there).
- `manifests/m1/` has the Phase 1 manifests. `manifests/base/` and `manifests/overlays/{sim,cpu-vllm,gpu-vllm}/` are the model server in three variants.
- `scout/agent/` is the scout RAG service. `manifests/scout/` and `manifests/qdrant/` deploy it and its vector store by hand, `charts/scout/` is the Helm chart, and `gitops/scout.yaml` is the Argo CD Application.
- `manifests/m3/` (GPU test pod, time-slicing) and `manifests/m4/` (Gateway, llm-d router values) are Phases 3 and 4.

---

## Phase 0: the lab

### Laptop cluster (Milestone 0)

kind runs a whole Kubernetes cluster as Docker containers. One control-plane node and two workers, from `cluster/kind.yaml`. Two workers so I can see the scheduler spread pods across nodes, which a single-node cluster hides.

```bash
open -a Docker                                   # Docker Desktop: 6 CPUs, ~4.8 GB for the VM
kind create cluster --config cluster/kind.yaml
kubectl get nodes                                # 3 Ready, Kubernetes v1.37.0
```

After a reboot or quitting Docker, the cluster comes back on its own once Docker starts. No need to recreate it. `kubectl` errors with `connection refused` on 127.0.0.1 just mean Docker isn't running.

### GPU box on AWS (Milestone 0b)

Most of the course runs on the laptop. The GPU is only for Phases 3, 8 and 9, and credits are limited (about $74 left on 2026-11-24), so the account is locked down before anything launches.

**Guardrails** (IAM policy `cost-guardrails`, attached to everyone by an hourly Lambda):

- GPU instances only in us-east-1, only g4dn.xlarge (T4), g6.xlarge or g6.2xlarge (L4), and only with the tag `project=k8s-learning`.
- GPU instances must be Spot. On-Demand is denied (`DenyGpuOnDemand`). When I tried On-Demand it failed with `UnauthorizedOperation`, which looks like a permissions bug but is this rule working.
- Anything 4xlarge or bigger is denied, along with reservations, savings plans, EKS clusters and other expensive services.

**The cost guard** (Lambda `cost-guard`, runs hourly): terminates lab GPU instances running longer than 4.5 h, deletes unattached lab volumes, and freezes the whole account if credits drop under $15. `gpu-up.sh` refuses to launch under $20.

**Three ways a forgotten box dies:**

1. Idle check, every 5 min, installed by `gpu-up.sh`. If there's no SSH session and GPU use is 5% or less for 2 hours (`IDLE_MINUTES` in `config.env`), it runs `shutdown -h now`.
2. `shutdown -h +240` in user data, 4 hours after boot no matter what.
3. The cost guard at 4.5 h.

Lab instances use `--instance-initiated-shutdown-behavior terminate`, so a shutdown from inside the box deletes it and billing stops. Plain "stop" would keep charging for the disk.

**Using it:**

```bash
cluster/aws/gpu-up.sh g4dn.xlarge [zone]   # checks credits + freeze, fixes SSH rule to my current IP, launches Spot
cluster/aws/gpu-up.sh m7i.2xlarge          # CPU box: plain Ubuntu, 40 GB disk. MARKET=ondemand allowed for CPU types only
cluster/aws/gpu-status.sh
cluster/aws/gpu-down.sh                    # terminates, cancels leftover Spot requests, prints anything still billable
```

**Smoke test, 2026-11-24.** Goal: prove quota, key pair, security group and the safety nets work before Phase 3 needs them.

- g4dn.xlarge Spot had no capacity in any us-east-1 zone for two days (`InsufficientInstanceCapacity`). `aws ec2 get-spot-placement-scores` scored every zone 1 out of 10, so retrying the same zone was pointless.
- g6.2xlarge in us-east-1c launched on the 13th type/zone combination. It's an L4 instead of a T4, which is fine since Phase 8 needs the L4 anyway.
- `nvidia-smi`: NVIDIA L4, 23034 MiB, driver 620.70.06, CUDA 13.5. The Deep Learning Base AMI ships the driver, so nothing to install.
- Right after SSH came up, neither safety net was installed yet. cloud-init runs user data a few seconds after sshd starts. `sudo cloud-init status --wait` waits for it.
- Idle shutdown test: I backdated the idle check's "last active" file by 3 hours and logged out. Next 5-minute run, the box shut itself down. AWS recorded `Client.InstanceInitiatedShutdown` and it went from running to terminated in about 7 minutes.
- After termination the one-time Spot request still showed `active` for a while. It can't relaunch anything, but `gpu-down.sh` now cancels these so the leftovers check comes back empty.
- Cost: about $0.16, which includes everything else in the account that day.

When Spot is dry: check placement scores first, try the other allowed types, and leave the zone out so AWS picks one.

---

## Phase 1: Kubernetes core, by serving a model

The model is the [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim) (`ghcr.io/llm-d/llm-d-inference-sim:v1.2.0`). It speaks vLLM's OpenAI-compatible API and exports vLLM's Prometheus metrics, but generates no real tokens, so it runs on a laptop with about 14 MiB of memory. llm-d uses it in its own tests.

Its image has no shell and no `cat`, so `kubectl exec` is useless for debugging it. Everything I learn about it comes from `describe`, events, logs and its HTTP endpoints, which is the habit M1.4 is about anyway.

### M1.1 Hello pod

**What:** the simulator as a bare Pod (`manifests/m1/sim-pod.yaml`), reached with port-forward.

```bash
kubectl apply -f manifests/m1/sim-pod.yaml
kubectl get pod sim -o wide          # which node, which IP
kubectl describe pod sim             # Events at the bottom: Scheduled, Pulling, Pulled, Created, Started
kubectl port-forward pod/sim 8000:8000
curl -s localhost:8000/v1/models
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"Qwen/Qwen3-0.6B","messages":[{"role":"user","content":"hello from M1.1"}]}'
```

`--mode=echo` returns the last user message as the reply, so I can tell my request was the one answered. `--model` is only a name, nothing is loaded. The image tag is pinned (`v1.2.0`). With `latest` I wouldn't know what I'm running.

**Why a bare Pod isn't enough:** `kubectl delete pod sim` and it's gone for good. No controller owns it, so nothing recreates it.

### M1.2 Replicas (2026-11-28)

**What:** a Deployment with 3 replicas (`sim-deployment.yaml`) and a ClusterIP Service in front (`sim-service.yaml`).

**How the objects fit together:**

- The Deployment doesn't create pods. It creates a ReplicaSet, and the ReplicaSet creates the pods and keeps the count at 3. The Deployment sits on top so a rollout can bring up a new ReplicaSet and scale the old one down.
- `selector.matchLabels` and the pod template's labels have to match, otherwise `apply` rejects it.
- The Service finds pods by label only. It doesn't care who created them. The bare M1.1 pod also had `app: sim`, so if I'd left it running it would have been a fourth backend. I deleted it first.
- Service port 80 goes to `targetPort: http`, the named container port (8000), so renaming the number later doesn't break the Service.
- The EndpointSlice is the actual list of pod IPs behind the Service, and it changes as pods come and go:

```bash
kubectl get endpointslices -l kubernetes.io/service-name=sim
```

**Load test:** 100 requests from a throwaway curl pod inside the cluster, to `http://sim` (the Service's DNS name). Port-forward to `svc/sim` is no good for this. It attaches to a single pod and skips the load balancing entirely.

```bash
kubectl run curl --image=curlimages/curl:8.11.1 --restart=Never --rm -i --quiet --command -- sh -c '
for i in $(seq 1 100); do
  curl -s -o /dev/null -w "%{http_code}\n" http://sim/v1/chat/completions \
    -H "Content-Type: application/json" \
    -d "{\"model\":\"Qwen/Qwen3-0.6B\",\"messages\":[{\"role\":\"user\",\"content\":\"req $i\"}]}"
done | sort | uniq -c'

kubectl logs -l app=sim --prefix --tail=-1 | grep "chat completion request" | cut -d' ' -f1 | sort | uniq -c
```

Counts: 43, 31, and 26 on the pod I later deleted (that one is worked out as 100 minus the other two, since its logs went with it). Not an even split. kube-proxy picks a backend at random per connection, there's no round robin and no idea of how busy a pod is. Phase 4 replaces this with routing on queue depth.

Three ways to get wrong numbers without any error:

- The simulator doesn't log requests unless it runs with `--v=4`.
- `kubectl logs -l` only shows the last 10 lines per pod unless you add `--tail=-1`.
- `curl -o /dev/null` hides failures. Always print `%{http_code}`. In a test run, the first request sent a second after creating a Service failed, before kube-proxy had set up routing for it.

**Self-healing:** deleted `sim-d8db8d574-dkgkt`, and the ReplicaSet created `sim-d8db8d574-5cjsl` within seconds (event `SuccessfulCreate`). Its IP showed up in the EndpointSlice without me touching the Service.

**Logs die with the pod.** `kubectl logs` can't read a deleted pod, and the per-pod `/metrics` counters (`vllm:request_success_total`) start from zero in the replacement. Anything worth keeping has to leave the pod before the pod goes. That's what Phase 9's observability stack is for.

### M1.3 Behave like a real model (2026-11-28)

**What:** realistic latency and slow startup, probes, memory sizing, and config moved into a ConfigMap.

**The ConfigMap** (`sim-config.yaml`) holds a whole file under one key, `config.yaml`. It's mounted into the pod at `/etc/sim/`, and the container runs with `--config=/etc/sim/config.yaml --v=4`. Keys are the simulator's flag names without `--`. Keeping config out of the Deployment is how llm-d passes vLLM arguments, and it's what the M1.5 overlays will swap.

| Setting | Value | Stands in for |
| --- | --- | --- |
| `mode` | random | Real replies vary in length. Echo mode doesn't. |
| `max-num-seqs` | 5 | vLLM's batch limit. Extra requests queue, and the queue length is what llm-d's router reads. |
| `time-to-first-token` | 200ms ± 50ms | Prefill: the model reading the prompt. |
| `inter-token-latency` | 30ms ± 5ms | Decode: one token at a time, about 33 tokens/s. |
| `startup-duration` | 60s | Loading weights onto the GPU. `/health/ready` returns 503 until it's done. |

**Probes.** Each one answers a different question:

| Probe | Endpoint | Settings | Question | On failure |
| --- | --- | --- | --- | --- |
| startup | `/health/ready` | every 5s, 60 failures allowed (5 min) | Has it finished loading? | Keeps waiting. Liveness and readiness don't run until it passes. |
| readiness | `/health/ready` | every 5s, 2 failures | Should it get traffic right now? | Removed from the Service, not restarted. |
| liveness | `/health` | every 10s, 3 failures | Is the process stuck? | Container restarted. |

Without the startup probe, liveness would kill a slow-loading model before it finished, then start it again, forever. That's the crash loop the plan warns about. For a 70B model that takes 10+ minutes to load, raise `failureThreshold` to fit.

The doc says readiness on `/health`, but I tested it: `/health` returns 200 from the first second while `/health/ready` returns 503 until loading finishes. Readiness on `/health` would send traffic to a model that can't answer yet.

Every probe also gets `timeoutSeconds: 1` by default (visible in `kubectl diff`). A busy real model server can take longer than that to answer `/health`, so that's the first thing to check if probes fail under load.

**Resources:** request 64Mi memory and 50m CPU (what the scheduler reserves on a node), limit 128Mi memory (go over and the kernel kills it, OOMKilled). The simulator uses about 14 MiB idle. No CPU limit on purpose: a CPU limit throttles instead of killing, which shows up as latency spikes that are hard to trace back.

**Rollout, as it happened** (from `kubectl get events`):

| UTC | Event |
| --- | --- |
| 03:55:24 | New ReplicaSet scaled 0 to 1, first new pod created. 3 old pods still serving. |
| 03:55:30 to 03:56:25 | `Startup probe failed: HTTP probe failed with statuscode: 503`, 12 times (12 × 5s = 60s). |
| 03:56:30 | First new pod Ready, then one old pod deleted and the next new one created. |
| 03:57:36 | Same again. |
| 03:58:41 | Last old pod deleted. Rollout done in 3 min 17 s. |

While loading, the new pod showed `0/1 Running` and was in the EndpointSlice as `ready=false`. The Service knew about it but sent it nothing.

It goes one pod at a time because the defaults (`maxSurge: 25%`, `maxUnavailable: 25%`) round to "1 extra pod, 0 unavailable" with 3 replicas. So rollout time is roughly replicas × load time. With real 10-minute loads, that's 30 minutes per rollout. Never fewer than 3 Ready pods though, so no downtime.

**Latency after** (10 streamed requests, `max_tokens: 50`, measured with curl's `time_starttransfer`):

- TTFT median about 210 ms, range 161 to 392 ms. The extra 10 ms over 200 is the Service hop and a fresh TCP connection per request. The 392 ms one is the kind of tail you chase as p99 in Phase 9.
- Time per token after the first: 30 to 34 ms.
- Total time 0.33 to 1.73 s, because random mode returned anywhere from 2 to 50 tokens. Total ≈ TTFT + tokens × 31 ms. That spread is why round robin is a bad fit for LLM serving. A pod that draws a few long replies stays busy far longer than its neighbours.

**ConfigMap changes don't restart pods.** Set `time-to-first-token: 1s`, applied only the ConfigMap at 04:28:52, waited 75 s:

| | TTFT |
| --- | --- |
| ConfigMap changed, no restart | 0.216, 0.210, 0.199, 0.220, 0.160 s (no change) |
| After `kubectl rollout restart deploy/sim` (196 s) | 1.010, 1.032, 1.125, 1.021, 1.011 s |
| Set back to 200ms, restarted again (197 s) | 0.223, 0.122, 0.159, 0.261, 0.263 s |

Kubernetes does update the mounted file, but the simulator (like vLLM) reads its config once at startup. `rollout restart` works by stamping a timestamp on the pod template, which counts as a template change and triggers a normal rollout, 3 minutes again here.

Each restart leaves an old ReplicaSet at 0 replicas (`kubectl get rs` shows four now). That's what `kubectl rollout undo` uses. But undo only rolls back the pod template, not the ConfigMap, so code and config aren't versioned together. M1.5's `configMapGenerator` fixes both: it puts a content hash in the ConfigMap's name, so a config change is a template change and gets its own rollout and its own undo.

One request failed right after a rollout restart in a test run and worked on retry. Most likely a terminating pod was still in rotation for a moment. M5.1 (streaming that survives a deploy) is about exactly this.

### M1.5 Package it (2026-12-03)

**The problem.** The simulator and real vLLM are both "a model server on port 8000 behind a Service". Most of the YAML is the same and a handful of fields differ: image, args, memory, which endpoint means ready, how long startup takes. Copying the folder per variant means every shared change has to be made twice, and the copies drift.

**The fix.** kustomize (built into kubectl) lets me write the shared part once as a base and keep each variant as an overlay that only lists what's different. This is how llm-d lays out `guides/optimized-baseline/modelserver/`: one base Deployment with the image set to the placeholder `REPLACE_MODEL_SERVER_IMAGE`, and an overlay per accelerator that fills it in.

```
manifests/
  base/               deployment.yaml  service.yaml  kustomization.yaml
  overlays/sim/       kustomization.yaml  patch-sim.yaml  config.yaml
  overlays/cpu-vllm/  kustomization.yaml  patch-vllm.yaml
```

`manifests/m1/` stays as the record of M1.1 to M1.4.

```bash
kubectl kustomize manifests/overlays/sim        # print the final YAML, change nothing
kubectl diff -k manifests/overlays/sim          # what would change in the cluster
kubectl apply -k manifests/overlays/sim         # build and apply
```

**What lives where:**

| | base | overlays/sim | overlays/cpu-vllm |
| --- | --- | --- | --- |
| Image | placeholder | `llm-d-inference-sim:v1.2.0` | `vllm/vllm-openai-cpu:v0.34.0` (same image llm-d's CPU guide uses) |
| Args | none | `--config=/etc/sim/config.yaml --v=4` | `vllm serve Qwen/Qwen3-0.6B --max-model-len=2048 ...` |
| Replicas | 3 | 3 | 1 |
| Memory | none | 64Mi request, 128Mi limit | 8Gi request and limit |
| Startup and readiness path | `/v1/models` | `/health/ready` | `/v1/models` (from base) |
| Probe timings | defaults | 5s period, 60 startup failures | 30s period, 40 startup failures, longer timeouts |
| Config | none | `configMapGenerator` from `config.yaml` | env vars (`VLLM_CPU_KVCACHE_SPACE=1`) |
| Rollout | default rolling | default rolling | `Recreate` |

**How the pieces work:**

- `labels` with `includeSelectors` puts the label on the metadata, the Deployment selector, the pod template and the Service selector in one go. I don't write selectors by hand anymore, so they can't get out of sync (the M1.2 mistake).
- Patches are partial Deployments merged into the base, matching the container by `name: model-server`. The sim patch only sets the probe `path` and timings, and `port: http` comes from the base.
- `images:` swaps the placeholder. A version bump is one line.
- `namePrefix` makes everything `sim-...` or `cpu-vllm-...`, and kustomize updates every reference to those names, including the volume's ConfigMap name. The Service is now `sim-model-server`, so curl `http://sim-model-server`, not `http://sim`.
- The probe path is different per variant on purpose. vLLM doesn't answer anything until the model is loaded, so `/v1/models` returning 200 means ready. The simulator answers `/v1/models` with 200 during its fake 60s load, so it needs `/health/ready` (tested in M1.3).

**configMapGenerator fixes both M1.3 problems.** It builds the ConfigMap from `config.yaml` and puts a hash of the contents in the name (`sim-config-6b4g6ccc27`). Tested in a throwaway namespace on kind:

| | Volume points at | TTFT |
| --- | --- | --- |
| Start | `sim-config-6b4g6ccc27` | 0.28, 0.23, 0.21 s |
| Set `time-to-first-token: 1s`, `apply -k` only | `sim-config-f84mkm589h` | 1.09, 1.03, 1.05 s (rolled out by itself, no restart) |
| `kubectl rollout undo` | `sim-config-6b4g6ccc27` | 0.19, 0.25, 0.26 s (old config came back too) |

A config change is now a change to the pod template, so it gets its own rollout and its own undo. The catch is old ConfigMaps pile up (`kubectl get cm`), because undo needs them. Delete old ones now and then.

**cpu-vllm on a real box.** It can't run on the laptop: llm-d's own CPU variant asks for 64 CPUs and 64 GiB, and even scaled down to Qwen3-0.6B it needs more than the 4.8 GB Docker VM has. So I ran it on an m7i.2xlarge Spot box (8 vCPU Intel Xeon Platinum 8488C with AVX-512, bf16 and AMX, 30 GB) with k3s v1.37.2. About 31 minutes, about 7 cents.

It took three tries, and each failure was an M1.4-style diagnosis:

1. **CrashLoopBackOff.** `Last State: Error, exit code 1`. `kubectl logs --previous` ended in `Engine core initialization failed. See root cause above`, so the real error was further up: `Available memory on node 0 (0.59/6.0 GiB) on kv cache allocation is less than requested memory for kv (1.0 GiB)`. vLLM reads the pod's memory limit, loading took 3.41 GiB, warmup took more, and only 0.59 GiB was left for the 1 GiB KV cache. My 6Gi guess was too low. Raised to 8Gi.
2. **Pending.** `0/1 nodes are available: 1 Insufficient cpu`. A rolling update keeps the old pod until the new one is Ready. The old (crashing) pod held 4 CPUs, k3s's system pods 0.2, leaving 3.8 of 8 for a new pod that needs 4. Neither could move. Fix: `strategy: Recreate`, which stops the old pod first and takes a short outage. A single-replica model server on a full node needs this, and it'll be the same on the GPU box, where the new pod can't get the GPU while the old one holds it.
3. **Ready.** Pod running to Ready in about 1 min 45 s.

Measured on the working run:

| | |
| --- | --- |
| Image pull | 39 s, 1.8 GB |
| Weights download | 13 s (every start, nothing caches them yet. That's what a PVC is for in Phase 3) |
| Model load | 3.41 GiB, 15 s |
| Memory in use | 5,380 MiB (so 6Gi never had a chance) |
| KV cache, 1 GiB | 9,344 tokens, about 4.5 requests at the full 2,048 tokens |
| TTFT | 115 ms mean |
| Time per output token | 50 ms, about 20 tokens/s for one request |
| 1 request, 100 tokens | about 4.7 s |
| 8 requests at once, 100 tokens each | about 5.3 s each, about 150 tokens/s in total |

The last row is the big one. Eight requests took barely longer than one because vLLM batches them through the model together. That's why serving cares about how many requests each pod is running, and why llm-d's router reads queue and KV-cache metrics from every pod instead of picking at random like a Service does.

Measuring trap: curl's `time_starttransfer` showed about 2 ms. That isn't TTFT here. vLLM sends a first streaming chunk (just the role, no token) right away. For the simulator curl's number was fine, for real vLLM use its metrics: `vllm:time_to_first_token_seconds` and `vllm:inter_token_latency_seconds` (`_sum` divided by `_count` gives the mean).

The model's answer to "what is a Kubernetes Pod?" was wrong ("a container that runs a set of applications ... managed by the Kubernetes operating system"). That's a 0.6B model. Fine for plumbing, not for scout.

**A bug I shipped on the way.** Adding CPU types to `gpu-up.sh`, I passed `--tag-specifications` twice. The AWS CLI keeps only the last one, so the instance and its disk launched with no `project` tag. `gpu-down.sh` finds lab instances by that tag, so it printed "No lab instances" while the box was still running. I caught it by checking the instance state after cleanup, terminated it by ID, and scanned every region. Fix: one `--tag-specifications` with all three entries. A `--dry-run --debug` showed the old form sent 1 tag specification and the new one sends 3. The on-box shutdowns (2 h idle, 4 h) don't depend on tags, so it would have died on its own anyway, but the guard would only have stopped it, not terminated it, because it didn't look like a lab instance. Lesson: after any cleanup, check the instance state directly instead of trusting the script's summary.

---

## Phase 2: deploying an AI service

### Moving to a cloud dev box

scout plus three simulator pods plus Docker Desktop pushed the Mac to 8 GB of swap, and Docker Desktop died. So Phase 2 and later run on a cheap Spot box with k3s, and kubectl on the laptop talks to it through an SSH tunnel.

```bash
cluster/aws/devbox-up.sh [m7i.xlarge|g4dn.xlarge] [zone]   # Spot box, k3s, Docker, tunnel on 127.0.0.1:16443, repo synced to ~/mini-d
export KUBECONFIG=~/.kube/mini-d-aws.yaml
cluster/aws/devbox-sync.sh                                 # push code changes (rsync, skips .git, .venv, cluster/aws)
cluster/aws/devbox-build.sh scout/agent scout-agent:0.1.1  # docker build on the box, then import into k3s
cluster/aws/devbox-tunnel.sh                               # reopen the tunnel if kubectl says connection refused
cluster/aws/devbox-down.sh                                 # close the tunnel and terminate
```

There's no registry. `devbox-build.sh` does `docker save | k3s ctr -n k8s.io images import -`, and the manifests use `imagePullPolicy: IfNotPresent` so the node uses its local copy. An m7i.xlarge (4 vCPU, 16 GB) is about $0.075/hr.

Things that went wrong with the box itself:

- **AWS took it back.** The first dev box was terminated after about 2 h with `Server.SpotInstanceTermination`. That's Spot: AWS can reclaim it any time. Everything on it was gone (images, pods, k3s). Since M2.5 the desired state lives in Git, so rebuilding is mostly `devbox-up.sh` plus a few installs.
- **My IP changed** and the tunnel died with `ssh: connect to host ... port 22: Operation timed out`. The security group only allows SSH from one IP. Fix: revoke the old /32 and authorize the current one, the same thing `gpu-up.sh` does at launch, then `devbox-tunnel.sh`.

### M2.1 Containerise the agent (2026-12-04)

**What scout does:** at startup it reads the 7 docs in `scout/agent/data/` (k8s Pods, Deployment, Service, ConfigMap, Probes pages and two llm-d READMEs), splits them into 182 chunks of about 1,200 characters, and embeds each chunk with `BAAI/bge-small-en-v1.5` through fastembed (ONNX, no PyTorch). `POST /ask` embeds the question, takes the top 4 chunks by cosine similarity, and sends them with the question to the model server's OpenAI API. The answer comes back with its sources.

Settings are env vars (`SCOUT_MODEL_BASE_URL`, `SCOUT_TOP_K`, ...), so the same image works against the simulator, CPU vLLM or GPU vLLM. In the cluster the model is `http://sim-model-server/v1`, the overlay's Service name.

**The image** (`scout/agent/Dockerfile`), two stages:

- Build stage: `python:3.12-slim-bookworm` plus uv, `uv sync --frozen` for the dependencies, and the embedding model downloaded into `/app/models`.
- Runtime stage: copies only `.venv`, the model, the code and the data. No uv, no caches. 189 MB compressed, 491 MB unpacked. The plan's target was under 300 MB.
- Runs as uid 10001 with `HF_HUB_OFFLINE=1`, so it never reaches out to Hugging Face at runtime.

**The Deployment** (`manifests/scout/deployment.yaml`) adds what M1 didn't have:

- `securityContext`: non-root, `readOnlyRootFilesystem`, all Linux capabilities dropped, no privilege escalation, seccomp `RuntimeDefault`. If the app is broken into, there's very little the attacker can do. A read-only root needs an `emptyDir` on `/tmp`.
- `/readyz` returns 503 until indexing is done, `/healthz` is always 200. Startup and readiness use `/readyz`, liveness uses `/healthz`. Same idea as the simulator's two endpoints.

**OOMKilled on kind.** The pod kept restarting with `Last State: OOMKilled, 137` under a 768Mi limit. fastembed embeds in batches of 256 by default, and the peak memory during indexing was the problem, not the steady state. Measured peaks: about 950 MiB at batch 16, 435 MiB at batch 4. Default batch is now 4 (`SCOUT_EMBED_BATCH`), shipped as image `0.1.1`. New code, new tag, never reuse a tag.

**On AWS:** indexed in 16.9 s, about 394 MiB in use, `/ask` working through the tunnel. The answers are nonsense because the simulator makes up text, but the sources are right.

### M2.2 Stateful store (started)

**What:** Qdrant `v1.20.2-unprivileged` as a StatefulSet (`manifests/qdrant/`). It's open source (Apache 2.0) and free to self-host. Only the box costs money.

- **StatefulSet, not Deployment:** the pod gets a fixed name (`qdrant-0`, not a random suffix) and its own disk that follows it.
- `volumeClaimTemplates` asks for a 1Gi disk per pod. Kubernetes made the PVC `data-qdrant-0`, and k3s's built-in `local-path` storage class made a folder on the node for it. It stays `Pending` until the pod is scheduled (`WaitForFirstConsumer`), then goes `Bound`. On EKS the same YAML would get an EBS volume.
- `fsGroup: 1000` makes the disk writable by Qdrant's non-root user.
- **Headless Service** (`clusterIP: None`): no virtual IP. The DNS name returns the pod addresses directly, and each pod gets its own name (`qdrant-0.qdrant`). Databases want this because clients need a specific copy, not a random one.

The split once scout uses it: scout still embeds the question (Qdrant doesn't run models), Qdrant stores the vectors and does the search. Then scout stops re-indexing on every start and several scout pods can share one index.

Not done yet: write data, delete `qdrant-0`, check the data survived. Then scout `0.2.0` searching Qdrant.

### M2.4 Helm chart (started)

**What:** `charts/scout/` for the agent. Helm turns YAML into templates with blanks, and fills the blanks from a values file. It also tracks each install as a numbered release, so `helm upgrade`, `helm history` and `helm rollback` work on the whole app at once.

- `values.yaml` holds the knobs: image tag, replicas, model URL, `topK`, resources. `topK` used to need a code change and a new image. Now it's `SCOUT_TOP_K` from a value.
- `{{ .Values.agent.topK | quote }}` fills a blank (env values must be strings). `{{- toYaml .Values.agent.resources | nindent 12 }}` pastes a whole YAML block. `_helpers.tpl` defines the standard labels once.

```bash
helm lint charts/scout
helm template scout charts/scout                      # print the YAML, change nothing
helm template scout charts/scout --set agent.topK=3   # override one knob
```

Not done yet: Qdrant and the ingestion Job in the chart, `values-dev.yaml` / `values-gpu.yaml`, and a Secret for a model API key.

### M2.5 GitOps with Argo CD (2026-12-05)

**What:** Argo CD v3.6.3 in the cluster, watching the private GitHub repo. The cluster deploys whatever `main` says.

- First commit pushed to the private repo. Argo CD reads it with a **read-only deploy key**. The private half is in `cluster/aws/` (git-ignored), the cluster copy is a Secret labelled `argocd.argoproj.io/secret-type=repository`.
- `gitops/scout.yaml` is the Application: render `charts/scout` from `main` and keep the `default` namespace equal to it. `selfHeal: true` undoes manual changes, `prune: true` deletes what's removed from Git.
- Argo CD took over the scout I'd applied by hand (its labels now say `managed-by: Helm`).

**Self-heal test:** `kubectl scale deploy scout --replicas=0` at 10:16:32. Argo CD logged `Synced -> OutOfSync` and `Initiated automated sync` at 10:16:34, 2 seconds later, and put it back to 1. It watches the cluster live. But scout was still down about 25 s, because the new pod had to re-index before `/readyz` passed. Self-heal isn't free, and that re-index is what Qdrant removes.

**Shipping by PR:** PR #1 set `topK: 4 → 3`. I merged at 10:59:01, Argo CD synced the merge commit at 10:59:49, and the rollout finished at 11:00:09. `/ask` came back with 3 sources instead of 4. Argo CD polls GitHub about every 3 minutes, because GitHub can't reach the box to notify it. The **Refresh** button, or `kubectl -n argocd annotate app scout argocd.argoproj.io/refresh=normal --overwrite`, makes it check now. A real setup adds a webhook.

The rule from here: don't `kubectl apply` anything Argo CD owns. Change Git.

**Watcher trap:** my script waited for "revision is not the old one". When the tunnel dropped, kubectl returned nothing, nothing was "not the old one", and it reported a deploy that never happened. Check for an empty value before comparing.

Not done yet: break a release (bad image tag) and roll it back with `git revert`, and push the scout image to a registry (GHCR) so a fresh cluster can rebuild from Git alone.

---

## Phase 3: GPUs on Kubernetes (2026-12-06)

All on a g4dn.xlarge Spot box (Tesla T4 15 GB, 4 vCPU, 16 GB), about $0.22/hr. Placement score was 9 this time. us-east-1a still said `InsufficientInstanceCapacity` and suggested other zones, so it launched in us-east-1b. Two fixes to `devbox-up.sh` for this: it takes a zone, and it skips installing Ubuntu's Docker when the AMI already has one (the Deep Learning AMI ships Docker plus NVIDIA's container toolkit, and a second Docker would break both).

### M3.1 GPU node

**Before:** `nvidia-smi` on the host showed the T4 (driver 620.70.06), `nvidia-container-runtime` was installed, and k3s had made a RuntimeClass called `nvidia` on its own. But the node's `allocatable` was only `cpu`, `memory` and `pods`. Kubernetes didn't know there was a GPU, so a pod asking for one would sit `Pending` forever.

**The GPU Operator** (Helm chart v26.7.2) installs everything a GPU node needs. The AMI already has the driver and toolkit, so those are off:

```bash
helm install gpu-operator nvidia/gpu-operator --version v26.7.2 -n gpu-operator --create-namespace \
  --set driver.enabled=false --set toolkit.enabled=false
```

About 2 minutes later the node had `nvidia.com/gpu: 1`. The pieces:

- **device plugin:** tells Kubernetes the node has 1 GPU. This is the one that matters.
- **GPU feature discovery:** labels the node, e.g. `nvidia.com/gpu.product=Tesla-T4`, `gpu.memory=15360`, `gpu.family=turing`, `gpu.compute.major=7`. Pods can select on these.
- **DCGM exporter:** GPU metrics for M3.4.
- **validators:** a small CUDA program ran and `Completed`.

**Test pod** (`manifests/m3/gpu-smi.yaml`): `runtimeClassName: nvidia` plus `limits: nvidia.com/gpu: 1`, image `nvidia/cuda:13.5.0-base-ubuntu24.04`, runs `nvidia-smi`. It saw the T4. The image has no driver; the NVIDIA runtime mounts the host's driver into the container.

A second copy of the pod stayed `Pending` with `0/1 nodes are available: 1 Insufficient nvidia.com/gpu`, and started a few seconds after I deleted the first. GPUs are whole units: one pod gets the whole T4 even if it uses 0 MiB and 0%.

### M3.2 Real vLLM (overlay `gpu-vllm`)

**Disk first.** The 75 GB root disk had 20 GB free, not enough for the vLLM image plus weights. Grew it to 120 GB without stopping anything: `aws ec2 modify-volume --size 120`, then `growpart` and `resize2fs` on the box.

**The overlay** (`manifests/overlays/gpu-vllm/`), the third variant of the same base:

| | Why |
| --- | --- |
| `vllm/vllm-openai:v0.34.0` | CUDA build of vLLM, 11.3 GB compressed |
| `runtimeClassName: nvidia`, `nvidia.com/gpu: 1` | M3.1 |
| `--dtype=half` | the T4 has no bf16, Qwen3's default |
| PVC `model-cache` 10Gi at `/models`, `HF_HOME=/models/hf`, `VLLM_CACHE_ROOT=/models/vllm` | weights and compiled code survive restarts |
| `Recreate` | the new pod can't get the GPU while the old one holds it |

**First start, where the time went:**

| Stage | Took |
| --- | --- |
| Image pull (10 GB) | 3 min 15 s, doesn't count against probes |
| Python and engine start | about 36 s |
| Weights download into the PVC | 13.3 s |
| Weights onto the GPU (1.12 GiB) | 1.9 s |
| `torch.compile` | 25.8 s |
| KV cache profiling | about 10 s |
| CUDA graph capture | 8 s |
| **Container start to Ready** | **2 min 42 s** |

The compile cache was going to `/root/.cache/vllm`, inside the container, so it was lost on every restart. With `VLLM_CACHE_ROOT` on the PVC:

| Run | Weights | Compile | Start to Ready |
| --- | --- | --- | --- |
| First ever | downloaded | 25.8 s | 2 min 42 s |
| Cache moved to PVC | from PVC | 25.3 s (cold) | 2 min 00 s |
| Plain restart | from PVC | 1.25 s (`Directly load AOT compilation`) | 1 min 19 s |

The PVC holds 1.5 GB of weights and 41 MB of compiled code. Startup probe went from 60 to 30 failures × 10 s (5 min), about 2× the cold start. It has to cover the worst normal start, not the best one. Too tight and a cold start becomes a crash loop.

**GPU vs CPU, same model:**

| | CPU (M1.5) | T4 |
| --- | --- | --- |
| KV cache | 9,344 tokens | 105,472 tokens |
| Full 4,096-token requests at once | about 4 | about 25 |
| Time per output token | 50 ms | 6.8 ms (about 147 tokens/s) |
| GPU memory used | | 13.5 of 15.4 GB, vLLM takes it all for KV on purpose |

Log lines that look bad but aren't: `ERROR ... FA2 is only supported on devices with compute capability >= 8` (the T4 is 7.5, so vLLM uses Triton attention), and hundreds of `Attempted to load weight ... bfloat16 into ... float16` (that's `--dtype=half` working).

### M3.4 GPU metrics

Loaded it with 120 requests × 2,048 tokens at once and sampled both metric sources every 2 s.

| Time | running | waiting | KV | preempted |
| --- | --- | --- | --- | --- |
| +3 s | 120 | 0 | 15% | 0 |
| +1 min 53 s | 120 | 0 | 95% | 0 |
| +2 min 13 s | 117 | 3 | 100% | 3 |
| +5 min | 68 | 52 | 99% | 52 |

When the KV cache is full, vLLM **preempts**: it throws away a running request's KV and puts it back in the queue to recompute later. The KV cache fills before anything queues. Total throughput about 530 tokens/s.

| Metric | Verdict |
| --- | --- |
| `vllm:num_requests_waiting` | the clearest overload signal |
| `vllm:kv_cache_usage_perc` | how close to preempting, rises first |
| `vllm:num_requests_running`, `vllm:num_preemptions_total` | batch size, wasted work |
| `DCGM_FI_DEV_GPU_UTIL` | useless for routing: 100% with 1 request and with 120. It means "some kernel ran" |
| `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE` | 1 to 4%. Decode is memory-bandwidth bound, the tensor cores sit idle |
| `DCGM_FI_DEV_FB_USED` | flat, vLLM reserves the memory up front |
| `DCGM_FI_DEV_POWER_USAGE` | 41 W idle, 64 to 72 W loaded (70 W cap) |

So a router has to read vLLM's own metrics, which is what llm-d's EPP does. DCGM values only changed about every 30 s, and vLLM's move in steps, so a router always acts on slightly old numbers. DCGM tags each metric with the pod holding the GPU.

When the clients disconnected, vLLM dropped their requests within seconds. Also: `pkill -f v1/completions` over SSH killed my own SSH session, because the pattern matched the command line of the session running it. Use `pkill -x curl`.

### M3.5 Two replicas, one GPU

**Time-slicing** (`manifests/m3/time-slicing.yaml`): a ConfigMap saying `replicas: 2` for `nvidia.com/gpu`, and the ClusterPolicy pointed at it:

```bash
kubectl apply -f manifests/m3/time-slicing.yaml
kubectl patch clusterpolicies.nvidia.com/cluster-policy --type merge \
  -p '{"spec":{"devicePlugin":{"config":{"name":"time-slicing-config","default":"any"}}}}'
```

14 s later the node had `nvidia.com/gpu: 2`, labelled `Tesla-T4-SHARED`, `gpu.count=1`. Same T4, advertised twice.

Two problems on the way:

1. **`Insufficient cpu`.** The second pod never scheduled. 2 pods × 2 CPUs plus 2.5 CPUs of system pods is more than 4. I'd sliced the GPU but not the CPU. vLLM on a GPU hardly uses CPU, so the request is 1 now. Every resource a pod asks for has to fit.
2. **Startup race.** vLLM sizes its KV cache by measuring free GPU memory as it starts. Two pods starting together on one GPU saw each other's memory. One crashed (`ValueError: ... 0.44 GiB KV cache is needed, which is larger than the available KV cache memory (0.27 GiB)`), the other counted the first one's memory as its own and gave itself 14,848 tokens instead of 34,304. Fix, which vLLM's own log suggested: `--kv-cache-memory=4294967296`, a fixed 4 GiB per pod instead of measuring. Both came up in 81 s, 0 restarts, 37,440 tokens each, 6.3 GB each. Time-slicing has no memory isolation; the pods just have to behave.

**Load through the Service,** 40 requests × 1,500 tokens at once: one pod got 24, the other 16. The busy one reached 99% KV, the other sat idle for its last 25 s. Total about 380 tokens/s, lower than one pod alone. Time-slicing switches the GPU between processes; it doesn't add capacity. It's here to give Phase 4 two pods to choose between.

M3.3 (taints, tolerations, a fake GPU node on kind) is skipped for now. It doesn't need a GPU, so it's cheaper on the laptop or a CPU box.

---

## Phase 4: routing (2026-12-06, on the same GPU box)

### M4.1 Gateway

**What:** Envoy Gateway v1.10.0, then a Gateway API route to the vLLM Service (`manifests/m4/gateway.yaml`).

| Object | Who owns it | Says |
| --- | --- | --- |
| GatewayClass `envoy` | cluster admin | gateways of this class are run by Envoy Gateway |
| Gateway `mini-d` | platform team | one entry point, HTTP on 8080. Envoy Gateway created an Envoy pod and a LoadBalancer Service for it |
| HTTPRoute `llm` | app team | `/v1/*` goes to the model server |

`GET /v1/models` through the gateway is 200, `GET /health` is 404 because nothing routes it. 20 sequential requests split 11/9.

Envoy works per request at L7 (it can read path, headers, body), while a Service works per connection at L4. It still doesn't know about KV cache or queues, though.

Two snags:

- k3s's own `gateway-api-crd` chart (Traefik) had already installed the Gateway API CRDs, v1.7.0. Envoy Gateway's chart refused to overwrite them. Fix: keep them, install only Envoy Gateway's CRDs (`gateway-crds-helm` with `crds.gatewayAPI.enabled=false`), then the controller with `--skip-crds`.
- Traefik holds ports 80 and 443 on the node, so the gateway listens on 8080.

### M4.2 The reference picker (llm-d router)

**The project moved under me.** In GAIE v1.6 (Aug 2026) the full Endpoint Picker moved into llm-d as **llm-d-router**. GAIE now only defines the `InferencePool` API and a tiny conformance picker (`lwepp`). The plan's "deploy the upstream EPP from GAIE" is out of date. The charts are `oci://ghcr.io/llm-d/charts/llm-d-router-{gateway,standalone}`.

**Envoy Gateway can't use an InferencePool as a backend.** Istio, kgateway, agentgateway and GKE can. So I used llm-d's **standalone mode** (EPP with its own Envoy sidecar, the llm-d quickstart's setup) and pointed the M4.1 HTTPRoute at it:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/manifests.yaml
helm install mini-d-router oci://ghcr.io/llm-d/charts/llm-d-router-standalone --version v1.0.0 -f manifests/m4/router-values.yaml
```

The chart defaults ask for 8 CPUs for the EPP and 4 for Envoy, sized for production. On a 4-CPU box both would have stayed `Pending`, so `router-values.yaml` cuts them to 200m and 100m. Always `helm template` a chart and read its requests before installing.

```
client → Gateway mini-d (8080) → HTTPRoute /v1 → mini-d-router-epp:8081
   → Envoy sidecar ── ext-proc gRPC :9002 ──► EPP: "which pod?"
   → the vLLM pod the EPP picked (from InferencePool mini-d-router)
```

The InferencePool is "pods labelled `mini-d/variant=gpu-vllm`, port 8000, picked by `mini-d-router-epp`". The EPP's default scorers are `queue-scorer`, `kv-cache-utilization-scorer` and `prefix-cache-scorer`, the M3.4 signals plus prefix affinity.

**Service vs EPP,** 40 requests × 1,500 tokens, one every 0.5 s, unique prompts:

| | Plain Service | llm-d EPP |
| --- | --- | --- |
| Split | 16 / 24 | 19 / 21 |
| Peak KV per pod | 46% / 73% | 58% / 64% |
| One pod idle at the end | about 30 s | about 5 s |
| Total time | 173 s | 179 s |

The EPP balanced much better. Total time didn't improve, and that's expected here: both pods share one GPU, so the total GPU work is the same however it's split, and neither run reached 100% KV, so the imbalance never caused preemption. With one GPU per pod, the busy pod is slower and the idle GPU is wasted, so the balance would show up as lower latency. Measuring that properly (p50 and p99 TTFT) is M4.5.

Box shut down after M4.2 on 2026-12-06. About 3.5 h of g4dn.

---

## Up next

- **M1.4 Break it on purpose.** Not done yet. Break the live Deployment one way at a time and fix each with `kubectl apply -f manifests/m1/sim-deployment.yaml`. What a test run showed:
  - `kubectl set resources deploy/sim --limits=memory=8Mi --requests=memory=8Mi`: shows `CrashLoopBackOff`, not OOMKilled. The cause is only in `Last State: OOMKilled, Exit Code: 137`. `logs --previous` is empty.
  - readiness path typo (`/health/readyz`): `0/1 Running`, 0 restarts, `Readiness probe failed ... statuscode: 404`.
  - startup `failureThreshold: 6` (30 s budget for a 60 s load): restarts every 30 s, `Last State` says `Completed` (misleading), the cause is the `Killing ... failed startup probe` event.
  - `kubectl set image deploy/sim sim=ghcr.io/llm-d/llm-d-inference-sim:v1.2.9`: `ErrImagePull`/`ImagePullBackOff`, `code = NotFound`.
- **Move the laptop to the sim overlay.** `kubectl delete -f manifests/m1/sim-deployment.yaml -f manifests/m1/sim-service.yaml -f manifests/m1/sim-config.yaml`, then `kubectl apply -k manifests/overlays/sim`, then try the config change and undo myself.
- **Finish Phase 2.** Break a release and `git revert` it (M2.5), push the scout image to GHCR, Qdrant survival test and scout `0.2.0` on Qdrant (M2.2), ingestion as a Job and CronJob (M2.3), Qdrant + Job + values files + Secret in the chart (M2.4).
- **M3.3 Placement** on a multi-node cluster: fake GPU node, taint, toleration, selector.
- **M4.3 Write my own picker** in Go: ext-proc server, poll `/metrics` every 50 to 100 ms, score `w1·(1 − queue) + w2·(1 − kv)`, return the destination header. Swap it in for the llm-d EPP. No GPU needed, the simulator exposes the same metrics.
- **M4.4 prefix affinity** and **M4.5 measure** (Service vs my picker vs picker with prefix, p50/p99 TTFT).
- **Before Phase 9:** the plan prices benchmarks at On-Demand rates, but the guardrails only allow Spot GPUs. Decide whether to relax that for one session or benchmark on Spot.
