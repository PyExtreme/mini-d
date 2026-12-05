# Kubernetes for AI Engineers: Build Models, Agents and llm-d

Nov 22, 2026 · @Ankit Jha

## How to use this guide

Learn Kubernetes by building a small but complete AI platform, one layer per phase: the models, the services and agents that use them, and the inference layer underneath, where llm-d lives. You already know inference (batching, KV cache, prefill vs decode, parallelism) and AI applications; what you need is the Kubernetes vocabulary both are deployed in. Every phase ends with a working build milestone you commit to one repo, so by the end you have a stack you understand down to the YAML.

The phases form two tracks on one shared foundation. The **AI engineering track** (Phases 2, 5 and 7) covers shipping AI services and agents and running the model lifecycle: what most AI engineers deploy day to day. The **inference track** (Phases 3, 4, 6 and 8) builds toward llm-d. Phases 0, 1, 9 and 10 serve both.

Three rules make this work:

1. **Build first, read second.** Each phase lists the concepts, but start by trying the milestone. Read docs when you get stuck; the stuck points are what you actually need to learn.
2. **Map everything back to production.** Each phase has a "Where this shows up" note pointing at llm-d, KServe or the agent tooling you will meet at work, so you recognise the pattern rather than learn it cold.
3. **Stay cheap.** Most phases run on a laptop with the llm-d inference simulator or a hosted model API. Rent a GPU only for Phases 3, 8 and 9, and batch the hours.

The mental model to hold throughout: Kubernetes is a database of desired state (the API server and etcd) plus a set of control loops (controllers) that keep pushing reality toward that state. llm-d is a set of extra control loops and a smart router that teach Kubernetes how LLM traffic behaves; agent platforms apply the same idea to tools, sessions and sandboxes. This space moves fast: the guide reflects llm-d v1.0 (released October 20, 2026) and KServe's LLMInferenceService, so check each project's docs when an API name looks different.

## The capstone: build mini-d and scout

You will build two things that stack. **mini-d** is a small llm-d look-alike: the model-serving layer. **scout** is an agent that runs on top of it and answers questions about your cluster and your docs, using retrieval, tools served over MCP, and sandboxed code execution. Together they cover both halves of AI engineering on Kubernetes. Building the toy router also makes llm-d's codebase readable later: once you have written a bad endpoint picker yourself, the llm-d Endpoint Picker's Filter-Score-Pick pipeline stops being abstract.

What you will have by the end:

- **mini-d serves models.** An OpenAI-compatible model (vLLM on GPU, or the llm-d inference simulator on a laptop) runs as several replicas behind a Gateway API gateway, with your own endpoint picker routing by queue depth and prefix-cache affinity.
- **An operator wraps it.** A `ModelDeployment` custom resource creates the Deployment, Service and InferencePool for you.
- **scout runs on top.** A Python agent service calls mini-d through an AI gateway, retrieves context from a vector database, calls tools served by MCP servers, and runs generated code in isolated sandboxes.
- **It ships like real software.** Your own Helm charts, secrets handled properly, a batch ingestion Job feeding the vector database, the same model also served through KServe, and everything deployed by Argo CD from Git.
- **You can see and measure it.** Prometheus metrics, a trace of every agent run, autoscaling with KEDA, and a benchmark comparing round-robin, your picker and the real llm-d router.

The request path you are recreating (it matches llm-d's router design):

1. Client sends `POST /v1/chat/completions` to the Gateway.
2. The Gateway's proxy (Envoy) matches an HTTPRoute whose backend is an InferencePool.
3. The proxy pauses the request and asks the endpoint picker over `ext-proc`: which pod?
4. The picker reads live metrics (queue length, KV cache usage, cached prefixes), scores the pods, and returns one.
5. The proxy forwards the request to that vLLM pod and streams tokens back.

Suggested repo layout:

```
platform/
  cluster/        # kind configs, GPU node setup, helm values
  manifests/      # one kustomize overlay per phase
  mini-d/
    picker/       # your endpoint picker (Go, gRPC ext-proc server)
    operator/     # kubebuilder project: ModelDeployment CRD + controller
  scout/
    agent/        # FastAPI agent service (Python, uv)
    mcp-tools/    # MCP servers: read-only cluster tool, docs search
    ingest/       # batch Job: chunk, embed, load the vector DB
  charts/         # your Helm charts
  gitops/         # Argo CD Applications
  bench/          # load scripts, results CSVs, plots
  NOTES.md        # what broke, why, and how you fixed it
```

Keep NOTES.md honest. The list of things that broke is the best record of what you learned, and it often turns into your first llm-d docs PRs.

## Phase 0: Set up your lab (1 to 2 days)

You need two environments: a free kind cluster on your laptop for most phases, and one AWS GPU instance (quota approved: 8 vCPUs of G-family instances) for Phases 3, 8 and 9 and for reproducing GPU bugs. Most of the learning happens on the laptop. GPU hours are scarce, so spend them only on what the simulator cannot show you.

**Laptop cluster.** Install Docker, [kind](https://kind.sigs.k8s.io/) (Kubernetes in Docker), `kubectl`, `helm`, `kustomize` (built into `kubectl -k`), and [k9s](https://k9scli.io/) for a terminal UI. Go 1.22+ too, since llm-d's router and most Kubernetes tooling is Go, plus Python 3.12 and uv for the agent and service code. Create a multi-node cluster from a config file so you can practise scheduling across nodes:

```yaml
# cluster/kind.yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
  - role: worker
```

**A model that runs without a GPU.** Use the [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim) (`ghcr.io/llm-d/llm-d-inference-sim`). It mimics vLLM's OpenAI-compatible API and its Prometheus metrics, including the queue and KV-cache gauges the router reads, with configurable latency and even simulated P/D KV-transfer delay. It is what llm-d and the Gateway API Inference Extension use in their own tests, so it is exactly the right toy. When you want real tokens on CPU, the llm-d optimized-baseline guide has a CPU variant serving `meta-llama/Llama-3.2-3B-Instruct`.

**GPU box on AWS.** Your quota fits one GPU machine at a time, which is all this path needs. Run a single EC2 instance with k3s rather than EKS, whose control plane alone costs about $73 a month. Work in us-east-1 (the cheapest region for these instances), launch from an AWS Deep Learning Base GPU AMI (Ubuntu) so the NVIDIA driver is preinstalled, and keep model weights on a 60 GB gp3 EBS volume you reattach each session. Stop the instance whenever you step away, and delete the volume between Phase 3 and Phase 8.

Plan the $50 of credits as four GPU sessions:

| Session | Instance | GPU hours | Cost on-demand |
| --- | --- | --- | --- |
| Phase 3: GPU plumbing | g4dn.xlarge (T4, 16 GB) | 6 | \~$3 |
| Phase 8: llm-d well-lit paths | g6.2xlarge (L4, 24 GB; 32 GiB RAM for KV-cache offload) | 20 | \~$20 |
| Phase 9: benchmarks | g6.xlarge (L4, 24 GB) | 10 | \~$8 |
| Reserve: vLLM and llm-d GPU issue repros | g6.xlarge | 8 | \~$6.50 |
| Storage: 60 GB gp3 for about 2 active months |  |  | \~$10 |

That totals about $47 at on-demand prices. Use Spot for everything except final benchmark runs, and the total drops to roughly $25 to $30, leaving room for mistakes. Use the T4 only for plumbing: it is an older generation with no bf16, FP8 or FlashAttention-2, so most vLLM and llm-d GPU bugs will not reproduce on it. The L4 supports all of these.

**Guardrails before the first launch:** AWS Budgets alerts at $15, $30 and $40, the Paid-plan spend limit, a `project=k8s-learning` tag on every resource, and two auto-stop safety nets in the instance's user data: `shutdown -h +240`, and an idle check every 5 minutes that powers the box off after 2 hours with no SSH session and no GPU use (`IDLE_MINUTES` in `cluster/aws/config.env`). Lab instances shut down into terminate, so either one ends billing. Launch with `cluster/aws/gpu-up.sh`, which installs both, and clean up with `cluster/aws/gpu-down.sh`, which also cancels leftover Spot requests.

**Other accounts.** A Hugging Face token (llm-d guides read it from a `llm-d-hf-token` secret), a GitHub account with the DCO sign-off configured (`git commit -s`), and the [llm-d Slack](https://llm-d.ai/slack).

**Milestone 0:** `kind create cluster --config cluster/kind.yaml` works, `kubectl get nodes` shows three Ready nodes, and you can open k9s and navigate pods, logs and events without looking anything up.

**Milestone 0b:** launch a g4dn.xlarge Spot instance from the Deep Learning Base GPU AMI, SSH in, run `nvidia-smi`, and terminate it within 15 minutes, for a few cents. This proves your quota, key pair, security group and budget alerts all work before Phase 3 needs them. If every zone returns `InsufficientInstanceCapacity`, check `aws ec2 get-spot-placement-scores` and try g6.xlarge or g6.2xlarge, which the guardrails also allow. The guardrails block On-Demand GPUs, so Spot is the only path.

## Phase 1: Kubernetes core, by serving a model (1 to 2 weeks)

Learn the core objects by serving the simulator, then making it behave like a real, slow-to-start, memory-hungry model server. Write every manifest by hand; do not use Helm yet.

**Concepts, in the order you will hit them:**

| Concept | Why it matters for LLM serving |
| --- | --- |
| Pod, container, image | One vLLM process per pod is the unit llm-d routes to. |
| Deployment, ReplicaSet | Keeps N model replicas alive; rolling updates swap model versions. |
| Labels and selectors | How Services, InferencePools and the router find pods. Everything in llm-d is glued by labels. |
| Service (ClusterIP), DNS | The "dumb" round-robin baseline llm-d is measured against. |
| ConfigMap, Secret | vLLM args, router config, the Hugging Face token. |
| Requests and limits | Memory sizing; later, `nvidia.com/gpu: 1`. |
| Startup, readiness, liveness probes | A 70B model can take 10+ minutes to load. Wrong probes mean a crash loop. |
| Volumes, PVC, emptyDir | Model weight caches; shared memory (`/dev/shm`) for tensor parallelism. |
| Namespaces, RBAC, ServiceAccounts | llm-d guides install per namespace; the router needs RBAC to watch pods. |
| Events, logs, `kubectl describe` | Your main debugging tools. |

**Build milestones:**

1. **M1.1 Hello pod.** Run the simulator as a bare Pod, `kubectl port-forward` to it, and `curl /v1/models` and `/v1/chat/completions`.
2. **M1.2 Replicas.** Turn it into a Deployment with 3 replicas and a Service. Send 100 requests and confirm from the logs that they spread across pods.
3. **M1.3 Behave like a real model.** Configure the simulator for realistic time-to-first-token and inter-token latency. Add a startup probe with a long `failureThreshold`, a readiness probe on `/health`, and memory requests and limits. Put the args in a ConfigMap.
4. **M1.4 Break it on purpose.** Set the memory limit too low (OOMKilled), the readiness probe too strict (never Ready), and a bad image tag (ImagePullBackOff). Diagnose each from `kubectl describe` and events alone. Write each one up in NOTES.md.
5. **M1.5 Package it.** Convert the manifests into a kustomize base with overlays for `sim` and `cpu-vllm`. llm-d's guides are kustomize-first, so this is directly useful.

**Where this shows up in llm-d:** the model server manifests under `guides/optimized-baseline/modelserver/` are exactly these objects, organised as kustomize bases and overlays per accelerator.

**Read alongside:** the official [Kubernetes concepts docs](https://kubernetes.io/docs/concepts/) (Workloads, Services, Configuration sections), and *Kubernetes Up & Running* for the narrative version.

## Phase 2: Deploying AI services (2 weeks)

Learn to ship the kind of service most AI engineers deploy every week: a Python app that calls a model, keeps state somewhere, and is released from Git. You will build **scout v0**, a retrieval-augmented Q&A service over the Kubernetes and llm-d docs, calling the simulator (or a hosted model API) through its OpenAI-compatible endpoint.

**Concepts:**

| Concept | Why it matters for AI services |
| --- | --- |
| Container images for Python ML apps | CUDA and PyTorch base images run to many gigabytes; multi-stage builds, slim bases and uv keep pulls and cold starts fast. |
| Helm charts (writing your own) | How AI services are packaged and configured per environment; llm-d, KServe and most vector databases ship as charts. |
| Secrets and config | Model API keys, Hugging Face tokens and database credentials; never baked into images. Learn the External Secrets Operator pattern. |
| StatefulSets, PVCs, headless Services | Vector databases (Qdrant, pgvector, Milvus) and Redis need stable identity and storage, unlike stateless model replicas. |
| Jobs, CronJobs, indexed Jobs | Document ingestion, embedding backfills and nightly re-indexing are batch work, not services. |
| Horizontal Pod Autoscaler | API services scale on CPU or request rate, even when the model behind them scales differently. |
| GitOps with Argo CD | Desired state lives in Git; Argo CD syncs the cluster to it, so rollbacks are a `git revert`. |

**Build milestones:**

1. **M2.1 Containerise the agent.** Write a FastAPI service with `/ask` that embeds the question, retrieves chunks and calls the model. Build a small, non-root image with uv and a multi-stage Dockerfile; aim for under 300 MB without GPU libraries.
2. **M2.2 Stateful store.** Run Qdrant (or Postgres with pgvector) as a StatefulSet with a PVC. Delete its pod and confirm the data survives.
3. **M2.3 Ingestion as a Job.** Package chunk-embed-load as a Job, then as a nightly CronJob. Use an indexed Job to split a large corpus across parallel pods.
4. **M2.4 Your own Helm chart.** Chart the agent, the store and the Job with `values-dev.yaml` and `values-gpu.yaml`. Pull API keys from a Secret, and add readiness probes that check the store connection.
5. **M2.5 GitOps.** Install Argo CD, point an `Application` at `gitops/`, and ship a change by merging a PR. Then break a release and roll it back with `git revert`.

**Where this shows up:** this is the shape of nearly every production AI app, and the same Helm, Secret and GitOps patterns are how llm-d's guides and KServe get installed in real clusters.

**Read alongside:** the [Helm docs](https://helm.sh/docs/) (Chart Template Guide), the [Argo CD getting started guide](https://argo-cd.readthedocs.io/en/stable/getting_started/), and the StatefulSet and Job pages in the Kubernetes concepts docs.

## Phase 3: GPUs and accelerators on Kubernetes (1 week)

Learn how Kubernetes discovers, allocates and places accelerators, then move mini-d onto a real GPU with real vLLM. This is the first phase that costs money, so batch your GPU hours.

**Concepts:**

- **Device plugins and extended resources.** The NVIDIA device plugin advertises `nvidia.com/gpu` on each node; pods request whole GPUs. Understand why this model is coarse (no topology, no sharing by default).
- **NVIDIA GPU Operator.** Installs drivers, container toolkit, device plugin, DCGM exporter and GPU feature discovery as one Helm chart. Learn what each piece does, since you will debug them.
- **Scheduling controls.** Node labels and `nodeSelector`, node affinity, taints and tolerations (GPU nodes are usually tainted), and pod anti-affinity to spread replicas.
- **Sharing.** Time-slicing and MIG: when it makes sense for small models and dev clusters.
- **Dynamic Resource Allocation (DRA).** The newer API (`ResourceClaim`, `DeviceClass`) that lets workloads ask for devices by attributes and topology. This is where accelerator scheduling is heading; llm-d v1.0 added a DRA and DRANET well-lit path for topology-aware placement, and uses NVIDIA's DRA ComputeDomain for GB200 NVL72 racks.
- **Multi-GPU pods.** Tensor parallelism inside one pod (`--tensor-parallel-size`), shared memory sizing, and why NCCL wants `/dev/shm` and fast interconnect.

**Build milestones:**

1. **M3.1 GPU node.** Launch a g4dn.xlarge (Spot) from the Deep Learning Base GPU AMI, install k3s, then install the NVIDIA GPU Operator with its driver component disabled, since the AMI already has the driver. Run `nvidia-smi` in a pod that requests `nvidia.com/gpu: 1`.
2. **M3.2 Real vLLM.** Swap the simulator image for `vllm/vllm-openai`, serving a model of 3B parameters or less in fp16 (the T4 has no bf16). Cache weights on the EBS-backed PVC so restarts do not re-download. Tune the startup probe to the real load time you measure.
3. **M3.3 Placement (free, on kind).** A one-node GPU box cannot show scheduling, so practise on kind: label one worker as a GPU node, advertise a fake `nvidia.com/gpu` capacity with a node status patch, and taint it. Confirm GPU pods land only there and CPU-only pods (your future picker, Prometheus) never do.
4. **M3.4 Read the GPU metrics.** Scrape the DCGM exporter and vLLM's `/metrics`. Find `vllm:num_requests_waiting` and the KV-cache usage gauge; those two numbers drive most routing decisions in Phase 4.
5. **M3.5 Two replicas, one GPU.** Enable GPU time-slicing in the GPU Operator (2 replicas per GPU), then run two vLLM pods with `--gpu-memory-utilization 0.4` each and confirm both serve. This is how the routers in Phases 4 and 8 get a real choice to make on a single GPU.
6. **M3.6 (optional) DRA.** On a cluster with DRA enabled, request the GPU through a `ResourceClaim` instead of the extended resource and compare.

**Where this shows up in llm-d:** accelerator-specific overlays (NVIDIA, AMD, Intel, TPU, CPU) in each guide, the [Supported Accelerators](https://llm-d.ai/docs/getting-started/accelerators) page, and the Infrastructure section of the docs.

## Phase 4: Networking for inference, and your own endpoint picker (2 weeks)

This is the heart of llm-d, and the phase most worth your time. You will learn why round-robin is wrong for LLMs, wire up Gateway API, and write a working endpoint picker that Envoy consults on every request.

**Why plain Services fail for LLMs.** A ClusterIP Service balances connections at L4, blind to request cost. LLM requests vary 1000x in cost (prompt length, output length), and a replica that already holds a prompt's prefix in its KV cache can skip most of the prefill. Routing needs to be load-aware and cache-aware, per request, at L7.

**Concepts:**

- **Ingress vs Gateway API.** Gateway API (`GatewayClass`, `Gateway`, `HTTPRoute`) is the successor to Ingress, with role separation between platform and app teams. llm-d builds on it.
- **Envoy and `ext-proc`.** Envoy's External Processing filter streams request headers and body to a gRPC service that can mutate them or choose the upstream. This is the hook the llm-d Endpoint Picker (EPP) uses.
- **[Gateway API Inference Extension](https://gateway-api-inference-extension.sigs.k8s.io/) (GAIE).** A Kubernetes SIG project adding the `InferencePool` CRD: a set of model server pods (by label selector) plus a reference to the EPP that picks among them. An `HTTPRoute` can point at an InferencePool instead of a Service.
- **llm-d deployment modes.** *Standalone* bundles its own Envoy proxy with the EPP (the quickstart uses this). *Gateway mode* plugs the EPP into a conformant gateway (Istio, agentgateway, Envoy AI Gateway, or a cloud load balancer).
- **The EPP scheduling pipeline.** Filter (drop ineligible pods), Score (weight each pod on queue depth, KV-cache usage, prefix-cache affinity, predicted latency), Pick (choose one). Plus flow control: per-tenant, per-priority queues in the router.

**Build milestones:**

1. **M4.1 Gateway first.** Install a Gateway API implementation (Envoy Gateway or Istio) on kind, and route to your Phase 1 Service with an `HTTPRoute`.
2. **M4.2 Use the reference picker.** Install the GAIE CRDs, create an `InferencePool` over your simulator pods, and deploy the upstream EPP. Point the HTTPRoute at the pool. Confirm requests flow.
3. **M4.3 Write your own picker (the big one).** In Go, implement an `ext-proc` gRPC server that: polls each pod's `/metrics` every 50 to 100 ms; parses `vllm:num_requests_waiting` and KV-cache usage; scores pods with `score = w1 * (1 - queue_norm) + w2 * (1 - kv_usage)`; and returns the chosen pod through the destination header GAIE defines. Swap it in for the reference EPP.
4. **M4.4 Add prefix affinity.** Hash the first N tokens (or characters) of the prompt into blocks, remember which pod served each block hash, and add a prefix-match score. Make it "sticky until saturated": prefer the cache-holding pod unless its queue is above a threshold.
5. **M4.5 Measure.** With the simulator configured for prefix-dependent TTFT, run a workload with shared system prompts. Compare round-robin Service, your queue-only picker, and queue + prefix. Plot p50 and p99 TTFT in `bench/`.

**Where this shows up in llm-d:** your picker is a miniature of the EPP. Read the router docs in this order after M4.5, and you will recognise every part: [Router overview](https://llm-d.ai/docs/architecture/router), [InferencePool](https://llm-d.ai/docs/architecture/router/inferencepool), [EPP](https://llm-d.ai/docs/architecture/router/epp), [Request Scheduling](https://llm-d.ai/docs/architecture/router/scheduling), [Data Layer](https://llm-d.ai/docs/architecture/router/datalayer), [Flow Control](https://llm-d.ai/docs/architecture/router/flow-control), and [prefix-cache aware routing](https://llm-d.ai/docs/architecture/kv-management/prefix-cache-aware-routing). The "precise" variant replaces your guessed hash table with KV-cache events streamed from vLLM.

## Phase 5: Agents on Kubernetes (2 weeks)

Turn scout from a Q&A service into an agent: it plans, calls tools, runs code it writes, and works on long tasks in the background. Agents break assumptions that web services rely on (short requests, stateless replicas, trusted code), and this phase is about the Kubernetes patterns that fix each one.

**Concepts:**

- **Long-lived streaming.** Agent runs stream tokens over SSE for minutes. Gateway, proxy and load balancer idle timeouts, connection draining on rollout, and `terminationGracePeriodSeconds` all decide whether a run survives a deploy.
- **Session state.** Keep conversation and run state outside the pod (Redis or Postgres), so any replica can resume a session; use session affinity only as a cache-locality optimisation. This mirrors why llm-d routes multi-turn conversations to the replica holding their KV cache.
- **Tools as services.** Each tool is an MCP server deployed as its own Deployment and Service, with its own ServiceAccount and least-privilege RBAC. A read-only "cluster inspector" tool is a good first one.
- **AI gateways.** One choke point for model and tool traffic: provider routing and fallback (self-hosted mini-d first, hosted API second), per-key rate limits and token budgets, credential injection, and audit. Options include [agentgateway](https://agentgateway.dev/) (which also governs MCP and agent-to-agent traffic), Envoy AI Gateway, and LiteLLM.
- **Sandboxed code execution.** Code an agent generates is untrusted. The [Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) project (a SIG Apps subproject) adds a `Sandbox` CRD: a single stateful pod with stable identity, run under gVisor or Kata Containers via RuntimeClass, with warm pools for fast starts. Pair it with NetworkPolicies that deny egress by default.
- **Background agents.** Long tasks go on a queue (Redis Streams, NATS or SQS) and are drained by worker Deployments that KEDA scales on queue depth, including to zero.
- **Agent platforms.** Projects such as [kagent](https://kagent.dev/) package agents, MCP servers and model configs as CRDs. Worth studying after you have built the pieces yourself, so you know what they abstract.

**Build milestones:**

1. **M5.1 Streaming that survives a deploy.** Stream scout's answers over SSE through your Phase 4 gateway. Roll out a new version mid-stream and tune timeouts, preStop hooks and grace periods until in-flight runs finish cleanly.
2. **M5.2 Tools as services.** Build two MCP servers (docs search over your vector store, and a read-only cluster inspector bound to a narrow Role) and deploy them with your Helm chart. scout discovers and calls them.
3. **M5.3 AI gateway in front.** Route all of scout's model and MCP traffic through agentgateway (or your chosen gateway): mini-d as the primary backend, a hosted API as fallback, and a per-key token rate limit. Kill mini-d and watch the fallback kick in.
4. **M5.4 Sandboxed code execution.** Install Agent Sandbox with gVisor, and give scout a "run Python" tool that executes each snippet in a claimed `Sandbox`. Add a default-deny egress NetworkPolicy.
5. **M5.5 Background agents.** Move long research tasks to a queue with KEDA-scaled workers that scale to zero when idle. Store run state so a task survives a worker restart.
6. **M5.6 Red-team it.** Feed scout a document with a prompt injection that tries to read Secrets, call the Kubernetes API from a sandbox, and exfiltrate data. Show which layer (RBAC, NetworkPolicy, gateway policy, sandbox isolation) stops each attempt, and write it up in NOTES.md.

**Where this shows up:** agent-aware serving is a v1.0 theme in llm-d (session-aware routing, turn priority), Agent Sandbox and agentgateway are where much of the cloud-native agent work is happening, and the security layering in M5.6 is what platform teams will ask you about first.

## Phase 6: Extending Kubernetes with CRDs and controllers (2 weeks)

Write a small operator so that one `ModelDeployment` object stands up a whole mini-d model. This is the skill that unlocks reading llm-d's Go code, GAIE, LeaderWorkerSet and DisaggregatedSet, which are all controllers.

**Concepts:**

- **The reconcile loop.** Watch objects, compare desired vs actual, act, requeue. Level-triggered, not edge-triggered: your code must be idempotent and safe to re-run at any time.
- **CRDs.** Schema (OpenAPI v3), `spec` vs `status`, the status subresource, printer columns, versioning and conversion (llm-d's config API graduated to v1 in v1.0, so versioning matters).
- **controller-runtime and kubebuilder.** Managers, informers and caches, owner references and garbage collection, finalizers, conditions, events, leader election.
- **Watching pods efficiently.** How an EPP-style component keeps an in-memory view of pods via informers rather than polling the API server.
- **Multi-pod workloads.** [LeaderWorkerSet](https://lws.sigs.k8s.io/) (LWS) runs a model that spans several nodes as one unit: a leader plus workers, gang-scheduled and restarted together. llm-d uses it for wide expert parallelism. **DisaggregatedSet** (new in llm-d v1.0) manages prefill and decode replicas as one versioned unit so they roll forward in lockstep.
- **Admission webhooks** (validating and mutating), briefly: you will meet them in operators.

**Build milestones:**

1. **M6.1 Scaffold.** `kubebuilder init` and `kubebuilder create api` for `ModelDeployment` with fields `model`, `replicas`, `engine` (`sim` or `vllm`), `accelerator`, and `picker` (`roundrobin` or `mini`).
2. **M6.2 Reconcile children.** The controller creates and owns a Deployment, a Service, an `InferencePool`, and your picker Deployment. Delete the parent and confirm garbage collection removes everything.
3. **M6.3 Status.** Report `readyReplicas` and a `Ready` condition, with a printer column so `kubectl get modeldeployments` is useful.
4. **M6.4 Test.** Write envtest-based tests for the reconciler. llm-d and its sister projects expect tests with PRs.
5. **M6.5 (stretch) Multi-node.** Add `tensorParallel` and `nodes` fields; when `nodes > 1`, create a LeaderWorkerSet instead of a Deployment.

**Where this shows up in llm-d:** the GAIE and LWS repos are textbook controller-runtime projects, and DisaggregatedSet is the same pattern applied to P/D. Read the [Model Server Orchestration](https://llm-d.ai/docs/architecture/model-server-orchestration) docs after M6.5.

**Read alongside:** [The Kubebuilder Book](https://book.kubebuilder.io/) (do the CronJob tutorial first), and *Programming Kubernetes* (Hausenblas and Schimanski) for informers and client-go internals.

## Phase 7: Model lifecycle and platform (2 weeks)

Step up from "I deployed a model" to "I run models as a platform": a standard serving layer, batch work, fine-tuning, and fair sharing of scarce GPUs. This is where your Phase 6 operator meets the production-grade ones.

**Concepts:**

- **KServe.** The CNCF model-serving platform. `InferenceService` serves classic and embedding models with scale-to-zero, canary rollouts and storage initialisers. `LLMInferenceService`, production-ready since KServe v0.17, is built on llm-d: it creates the vLLM pods, the InferencePool and llm-d's Endpoint Picker for you, and can do P/D disaggregation. Learn when to reach for KServe (many models, many teams, governance) versus a hand-rolled llm-d install (maximum control).
- **Model storage.** Weights from Hugging Face, S3 or PVCs; caching to cut cold starts; packaging models as OCI images; and versioning which weights a deployment points at.
- **Batch inference.** Offline jobs (embedding a corpus, evaluating a dataset, generating synthetic data) run as Jobs that saturate GPUs, unlike latency-bound online serving. llm-d's Batch and Async area brings an OpenAI Batch API on top of the same pools.
- **Fine-tuning on Kubernetes.** A LoRA fine-tune as a Job (or a Kubeflow Trainer `TrainJob`), checkpoints to object storage, then hot-loading the adapter into a running vLLM server.
- **Kueue.** Job queueing and quotas for shared GPUs: ClusterQueues, LocalQueues, fair sharing and preemption, so a batch job waits its turn instead of starving online serving.
- **KubeRay.** Ray clusters as Kubernetes resources, for distributed data processing, training and Ray Serve. Worth knowing since many AI teams already use Ray.

**Build milestones:**

1. **M7.1 KServe basics.** Install KServe and serve scout's embedding model as an `InferenceService` with scale-to-zero. Point scout at it and measure the cold-start penalty.
2. **M7.2 LLMInferenceService.** Serve the same chat model through KServe's `LLMInferenceService`. Compare the objects it creates with what your `ModelDeployment` operator creates, and note every place it reuses llm-d.
3. **M7.3 Batch inference.** Re-embed the full corpus with a GPU batch Job, and run an eval set through the model as a second Job. Record throughput versus your online path.
4. **M7.4 Kueue.** Install Kueue with one ClusterQueue for the GPU node and two LocalQueues (online, batch). Submit both jobs and watch admission, queuing and preemption.
5. **M7.5 Fine-tune and hot-load.** Train a small LoRA adapter as a Job, save it to a PVC or object store, and load it into the running vLLM server without a restart. Route a test tenant to it.
6. **M7.6 (stretch) KubeRay.** Run the corpus embedding as a Ray job on a KubeRay cluster and compare it with the plain Job.

**Where this shows up:** KServe is the most common way enterprises consume llm-d, so understanding the KServe-to-llm-d boundary makes you more effective in both communities. Kueue and LoRA hot-loading are everyday tools for teams sharing a handful of GPUs.

**Read alongside:** the [KServe docs](https://kserve.github.io/website/) (start with the v0.17 release post on LLMInferenceService), the [Kueue docs](https://kueue.sigs.k8s.io/), and the [KubeRay docs](https://docs.ray.io/en/latest/cluster/kubernetes/index.html).

## Phase 8: Run llm-d itself, path by path (2 to 3 weeks)

Now replace mini-d's parts with the real ones, following llm-d's "well-lit paths": tested, documented recipes, each adding one capability. Work through them in order, and for each one write down which mini-d part it replaces and what it does better.

**llm-d's seven areas (v1.0), as one-line summaries:**

| Area | What it is | Your mini-d equivalent |
| --- | --- | --- |
| [Router](https://llm-d.ai/docs/architecture/router) | Proxy + Endpoint Picker + InferencePool, with flow control and a latency predictor | Your Phase 4 picker |
| [Model servers](https://llm-d.ai/docs/architecture/model-servers) | vLLM (default), SGLang, TensorRT-LLM | Your Phase 3 vLLM Deployment |
| [Disaggregation](https://llm-d.ai/docs/architecture/disaggregation) | Prefill/decode split with RDMA KV transfer; wide expert parallelism for MoE | None yet |
| [KV cache management](https://llm-d.ai/docs/architecture/kv-management) | Prefix-aware routing, KV indexer, CPU/SSD offload, P2P cache sharing | Your prefix hash table |
| [Orchestration](https://llm-d.ai/docs/architecture/model-server-orchestration) | LeaderWorkerSet, DisaggregatedSet | Your Phase 6 operator |
| [Autoscaling](https://llm-d.ai/docs/architecture/autoscaling) | KEDA on EPP metrics, SLO-aware scaling | Phase 9 |
| [Batch and async](https://llm-d.ai/docs/architecture/batch) | OpenAI Batch API gateway, queue-driven async processor | None |

**Build milestones:**

1. **M8.1 Quickstart on kind.** Follow the [Quickstart](https://llm-d.ai/docs/getting-started/quickstart) (standalone mode, `release-1.0` branch) using the CPU or simulator model server overlay. Read every values file and kustomize file it applies; you can now explain each object.
2. **M8.2 Optimized baseline on GPU.** On a g6.2xlarge, deploy the [optimized baseline](https://llm-d.ai/docs/well-lit-paths/foundations/optimized-baseline) with two time-sliced replicas (M3.5), overriding the model to one small enough for two copies in 24 GB, such as a 3B model in bf16. Re-run your Phase 4 benchmark against it and against your own picker over the same pods. Explain the gap.
3. **M8.3 Precise prefix-cache routing.** Enable [precise prefix-cache aware routing](https://llm-d.ai/docs/well-lit-paths/foundations/precise-prefix-cache-routing), where vLLM publishes KV-cache events and the router indexes them. Compare cache hit rate against the heuristic version.
4. **M8.4 Tiered prefix cache.** Add [CPU offload](https://llm-d.ai/docs/well-lit-paths/foundations/tiered-prefix-cache) and watch effective cache capacity grow on a long multi-turn workload. The g6.2xlarge's 32 GiB of system RAM is what makes this milestone possible.
5. **M8.5 Predicted latency.** Turn on [predicted-latency routing](https://llm-d.ai/docs/well-lit-paths/foundations/predicted-latency) and set TTFT/TPOT SLOs.
6. **M8.6 Multi-tenant flow control.** Configure two tenants with different priority bands under the `flowControl` config, overload the pool, and show that the premium tier's p99 holds while best-effort absorbs the burst.
7. **M8.7 P/D disaggregation, rehearsed.** The [P/D guide](https://llm-d.ai/docs/well-lit-paths/foundations/pd-disaggregation) needs multiple GPUs and ideally RDMA, which a single-GPU quota cannot provide. Rehearse it on kind with the simulator's P/D mode and simulated KV-transfer latency so you understand the request flow, and run it for real only if you later get a multi-GPU node.

**Read, do not necessarily run:** [wide expert parallelism](https://llm-d.ai/docs/well-lit-paths/foundations/wide-expert-parallelism) and the model-specific guides (DeepSeek-V4, GLM-5.2, Qwen3.5-397B). They need multi-node clusters, but reading them teaches you LWS, DRA topology and NIXL in practice.

## Phase 9: Observability, autoscaling and benchmarking (1 to 2 weeks)

Learn to see, scale and measure an inference stack. Most llm-d discussions (and PR reviews) come down to benchmark numbers, so being able to produce trustworthy ones is a contributor superpower.

**Concepts:**

- **Prometheus and Grafana.** kube-prometheus-stack, `ServiceMonitor` and `PodMonitor`, PromQL for histograms (`histogram_quantile` over TTFT and inter-token latency buckets).
- **The metrics that matter.** From vLLM: running and waiting requests, KV-cache usage, prefix-cache hit rate, TTFT, TPOT, tokens per second. From the EPP: queue depth, pool saturation, scheduling latency, per-flow queue sizes.
- **Autoscaling.** HPA on CPU is useless for GPUs. Learn HPA with custom and external metrics, then [KEDA](https://keda.sh/) with Prometheus triggers, which is what llm-d uses. Understand why scaling on queue depth beats scaling on GPU utilisation, and how slow model start-up forces you to scale early.
- **Tracing.** OpenTelemetry spans across proxy, EPP and vLLM, to see where a slow request spent its time.
- **Benchmarking discipline.** Realistic workloads (shared prefixes, multi-turn, agent traces), warm-up, steady-state windows, reporting p50/p90/p99 not means, and sweeping request rate to find the saturation knee.

**Build milestones:**

1. **M9.1 Dashboards.** Install kube-prometheus-stack, scrape vLLM and the EPP, and build one Grafana dashboard: request rate, TTFT p50/p99, queue depth per pod, KV-cache usage, prefix hit rate.
2. **M9.2 KEDA autoscaling.** Scale the model Deployment from 1 to 4 replicas on EPP queue depth, following llm-d's [KEDA + EPP metrics](https://llm-d.ai/docs/architecture/autoscaling/keda-epp) design. Measure how long a burst waits for new replicas, then add a model-weight cache to shorten cold start.
3. **M9.3 Benchmark harness.** Use [inference-perf](https://github.com/kubernetes-sigs/inference-perf) or [GuideLLM](https://github.com/vllm-project/guidellm) to sweep request rates against: round-robin Service, your picker, llm-d optimized baseline, llm-d with precise prefix routing. Commit the CSVs and plots.
4. **M9.4 Write it up.** A short blog-style README in `bench/` with method, results and caveats. This is the artefact that earns credibility when you propose changes upstream.

**Where this shows up in llm-d:** the [Autoscaling](https://llm-d.ai/docs/architecture/autoscaling) docs, the Operations section of the docs, and the project's reproducible benchmark workflows (introduced in v0.5).

**For the agent layer:** trace every scout run end to end with OpenTelemetry, one span per model call, tool call and sandbox execution, following the OpenTelemetry GenAI semantic conventions so token counts and model names land in standard attributes. Send traces to Jaeger or Tempo, or to an LLM-focused tool such as Langfuse or Arize Phoenix. Track cost per run from the gateway's token metrics. Finally, run a small eval set as a Job in CI (the M7.3 pattern), so a prompt or model change that lowers answer quality fails the pipeline before Argo CD ships it. Include a traced agent run and the eval results in your M9.4 write-up.

## Phase 10: Contributing to llm-d effectively (ongoing)

Start contributing during Phase 8, not after. The fastest route in is fixing what tripped you up while following the guides, then growing into the component that matches your strength. As a staff engineer, your leverage is design judgment and benchmark rigour, not volume of PRs.

**How the project works** (from [CONTRIBUTING.md](https://llm-d.ai/community/contribute)):

- Decisions run on lazy consensus. Anything touching public APIs, behaviour between core components, or new components needs an approved proposal under `./proposals` using the template.
- New features, new testing methodologies, new dependencies and renames go smoother with an issue or SIG discussion first. Maintainers may decline speculative hardening and abstractions with no caller.
- Every commit needs a DCO sign-off (`git commit -s`). Experimental features must be off by default with `experimental` in the flag name.
- AI-assisted PRs are welcome, but you are the author of record and must defend the change on substance.
- Code lives in the `llm-d` org (core, production) and `llm-d-incubation` (experimental). Docs under `docs/` in the main repo are the source of truth for llm-d.ai.

**A sensible on-ramp:**

1. **Week 1: listen.** Join Slack and the bi-weekly project call, pick the [SIG](https://llm-d.ai/community/sigs) closest to your interest, and read recent meeting notes and open proposals.
2. **First PRs: docs and guides.** Every unclear step in your NOTES.md is a candidate fix. Guide fixes are low-risk, high-value, and teach you the review process.
3. **Reproduce issues.** Pick bugs labelled for newcomers in the router or guides repos, reproduce them on kind with the simulator, and post the minimal reproducer. Maintainers value this enormously.
4. **Router plugins.** With Phase 4 behind you, the EPP's Filter-Score-Pick plugin interface is the natural place for a first code contribution: a scorer, a filter, or tests for an existing plugin.
5. **Benchmarks and e2e tests.** Your Phase 9 harness skills map to the project's need for e2e coverage and regression benchmarks.
6. **Proposals.** Once you know a component, write a proposal for something you have measured a need for. Data from your benchmarks is what gets proposals approved.

**Local dev loop for router work:** kind cluster, GAIE CRDs, simulator pods with tuned latency, your locally built EPP image loaded with `kind load docker-image`, and a scripted load test. Aim for under 2 minutes from code change to measured result.

**Where your AI background fits best:** KV-cache management and prefix routing, the latency predictor (online regression for TTFT and TPOT), flow control and fairness, disaggregation tuning, and agent-aware serving (session routing, turn priority). These need people who understand both the model server and the scheduler.

**Beyond llm-d.** The same on-ramp works for the neighbouring projects this guide touches: vLLM (kernels, model support, KV-cache events), KServe (LLMInferenceService), the Gateway API Inference Extension, Agent Sandbox, and Kueue. Contributions that cross a boundary, such as a KServe feature that exposes a new llm-d capability, are often the most valuable and the least crowded.

## Suggested timeline and checkpoints

Plan on about 19 weeks to finish Phase 9 at 8 to 10 hours a week, with contribution continuing from there. If llm-d work is urgent, run the inference track first (Phases 3, 4, 6 and 8) and come back to Phases 2, 5 and 7 afterwards; the two tracks only share the foundation.

&#91;embedded content: learning roadmap · 11 phases over about 22 weeks\]

Checkpoints to hold yourself to:

- **End of week 3:** you can diagnose any pod failure from events and logs alone (M1.4).
- **End of week 5:** scout v0 deploys from Git with Argo CD: agent service, vector database and ingestion Job (M2.5).
- **End of week 8:** your own endpoint picker beats round-robin on p99 TTFT with a shared-prefix workload (M4.5).
- **End of week 10:** scout calls tools over MCP, runs generated code in sandboxes, and reaches models only through the AI gateway (M5.4).
- **End of week 12:** one `kubectl apply` of a `ModelDeployment` brings up model, pool and picker (M6.2).
- **End of week 14:** the same model served through KServe, and a GPU batch Job queued and admitted by Kueue (M7.4).
- **Week 15:** first llm-d code PR open (docs and guide fixes can come any time before).
- **End of week 17:** llm-d optimized baseline running on GPU and benchmarked against mini-d (M8.2).
- **End of week 19:** benchmark and agent-tracing write-up published in `bench/` (M9.4).

## Reference resources

| Resource | Use it for | Phase |
| --- | --- | --- |
| [Kubernetes concepts docs](https://kubernetes.io/docs/concepts/) | Authoritative reference for every core object | 1 to 4 |
| [kind](https://kind.sigs.k8s.io/) | Local multi-node clusters | 0 onward |
| [llm-d inference simulator](https://github.com/llm-d/llm-d-inference-sim) | GPU-free vLLM stand-in with realistic metrics | 1, 3, 7 |
| [Gateway API Inference Extension](https://gateway-api-inference-extension.sigs.k8s.io/) | InferencePool, EPP, conformance | 3 |
| [The Kubebuilder Book](https://book.kubebuilder.io/) | Writing controllers and CRDs | 4 |
| [LeaderWorkerSet](https://lws.sigs.k8s.io/) | Multi-node model groups | 4, 5 |
| [llm-d architecture docs](https://llm-d.ai/docs/architecture) | The seven functional areas, in depth | 3 to 5 |
| [llm-d well-lit paths](https://llm-d.ai/docs/well-lit-paths) | Tested deployment recipes | 5 |
| [llm-d v1.0 release post](https://llm-d.ai/blog/llm-d-v1.0-state-of-the-art-inference-ready-for-day-2) | What is new: flow control, DisaggregatedSet, router HA, agent-aware serving | 5 |
| [llm-d blog](https://llm-d.ai/blog) | Deep dives on routing, KV sharing, tracing, P/D | Throughout |
| [KEDA](https://keda.sh/) | Event-driven autoscaling | 6 |
| [inference-perf](https://github.com/kubernetes-sigs/inference-perf), [GuideLLM](https://github.com/vllm-project/guidellm) | Load testing and benchmarks | 6 |
| [Contributing guide](https://llm-d.ai/community/contribute), [SIGs](https://llm-d.ai/community/sigs), [Slack](https://llm-d.ai/slack) | How to land changes upstream | 7 |
| [Helm docs](https://helm.sh/docs/), [Argo CD](https://argo-cd.readthedocs.io/) | Packaging services as charts and shipping them from Git | 2 |
| [Agent Sandbox](https://agent-sandbox.sigs.k8s.io/) | Isolated, stateful sandboxes for agent-generated code | 5 |
| [agentgateway](https://agentgateway.dev/), [kagent](https://kagent.dev/) | AI gateway for model, MCP and agent traffic; agents as CRDs | 5 |
| [KServe](https://kserve.github.io/website/) | Model serving platform; LLMInferenceService is built on llm-d | 7 |
| [Kueue](https://kueue.sigs.k8s.io/), [KubeRay](https://docs.ray.io/en/latest/cluster/kubernetes/index.html) | GPU job queueing and quotas; Ray on Kubernetes | 7 |

Books worth owning: *Kubernetes Up & Running* (core concepts), *Programming Kubernetes* (controllers and client-go), and *Kubernetes Patterns* (the vocabulary of sidecars, operators and controllers).
