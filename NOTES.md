# Notes

What I've built so far, how, and why each piece is there. Each section has the commands I ran and the numbers I got, so I can redo any step from here without the guide.

Where things live:

- `docs/Kubernetes for AI Engineers Build Models, Agents and llm-d.md` is the plan (phases and milestones).
- `cluster/kind.yaml` is the laptop cluster.
- `cluster/aws/` has the GPU scripts and cost guard. It's git-ignored because `config.env` has account details.
- `manifests/m1/` has the Phase 1 manifests.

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

## Up next

- **M1.4 Break it on purpose.** Not done yet. Break the live Deployment one way at a time and fix each with `kubectl apply -f manifests/m1/sim-deployment.yaml`. What a test run showed:
  - `kubectl set resources deploy/sim --limits=memory=8Mi --requests=memory=8Mi`: shows `CrashLoopBackOff`, not OOMKilled. The cause is only in `Last State: OOMKilled, Exit Code: 137`. `logs --previous` is empty.
  - readiness path typo (`/health/readyz`): `0/1 Running`, 0 restarts, `Readiness probe failed ... statuscode: 404`.
  - startup `failureThreshold: 6` (30 s budget for a 60 s load): restarts every 30 s, `Last State` says `Completed` (misleading), the cause is the `Killing ... failed startup probe` event.
  - `kubectl set image deploy/sim sim=ghcr.io/llm-d/llm-d-inference-sim:v1.2.9`: `ErrImagePull`/`ImagePullBackOff`, `code = NotFound`.
- **Move the laptop to the sim overlay.** `kubectl delete -f manifests/m1/sim-deployment.yaml -f manifests/m1/sim-service.yaml -f manifests/m1/sim-config.yaml`, then `kubectl apply -k manifests/overlays/sim`, then try the config change and undo myself.
- **Phase 2:** scout v0, a Python RAG service calling the model server, deployed from Git.
- **Before Phase 9:** the plan prices benchmarks at On-Demand rates, but the guardrails only allow Spot GPUs. Decide whether to relax that for one session or benchmark on Spot.
