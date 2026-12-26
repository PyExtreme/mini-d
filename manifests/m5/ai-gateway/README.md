# AI gateway (M5.3)

scout's model calls and MCP tool calls all go through [agentgateway](https://agentgateway.dev) v1.8.1. It listens on port 8090 in `agentgateway-system` and does four things:

- Model traffic goes to mini-d first. If mini-d fails, the gateway moves it to a fallback.
- Every route needs an API key.
- Each key gets 20000 tokens a minute.
- Both MCP servers sit behind it, on `/mcp/docs` and `/mcp/cluster`.

| File | What it is |
| --- | --- |
| `gateway.yaml` | The Gateway and the API key policy |
| `llm.yaml` | Model backend (mini-d, then the fallback), failover, retry and the token limit |
| `mcp.yaml` | One backend and route per MCP server |
| `fallback/` | A second simulator that stands in for a hosted API |
| `make-key.sh` | Makes a key for one client |

## Install

```bash
helm upgrade -i agentgateway-crds oci://cr.agentgateway.dev/charts/agentgateway-crds \
  --create-namespace -n agentgateway-system --version v1.8.1
helm upgrade -i agentgateway oci://cr.agentgateway.dev/charts/agentgateway \
  -n agentgateway-system --version v1.8.1 --wait

kubectl apply -k manifests/m5/sim-slow             # mini-d
kubectl apply -k manifests/m5/ai-gateway/fallback  # the fallback
kubectl apply -f manifests/m5/ai-gateway/
manifests/m5/ai-gateway/make-key.sh scout default

helm upgrade -i scout charts/scout --set gateway.enabled=true
```

`make-key.sh` puts the key in a Secret in the client's namespace, here `gateway-key-scout` in `default`. The gateway only gets a ConfigMap with the key's SHA-256 and the client name. The token limit counts per client name.

To call the gateway yourself, make a key for yourself and read it from its Secret:

```bash
manifests/m5/ai-gateway/make-key.sh me default
KEY=$(kubectl get secret gateway-key-me -o jsonpath='{.data.key}' | base64 -d)
curl http://<gateway address>:8090/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"model":"x","messages":[{"role":"user","content":"hi"}]}'
```

The gateway replaces `model` with the provider's model. The response's `model` field shows which group answered: `Qwen/Qwen3-0.6B` is mini-d and `fallback/Qwen3-0.6B` is the fallback.

## Kill mini-d

```bash
kubectl scale deploy/sim-model-server --replicas=0
# send requests: they come back from fallback/Qwen3-0.6B
kubectl scale deploy/sim-model-server --replicas=3
# once the sims are Ready, they come back from Qwen/Qwen3-0.6B
```

While mini-d is down, one request fails with a 503 every ~30 s. The rest go to the fallback. That's because a failed provider is evicted for 30 s, and when the 30 s are up the next real request is the one that finds out it's still down. The retry in `llm.yaml` doesn't save it, because it goes to the same provider. The connect timeout is 1 s, so that request fails after 2 s. With the default timeout it took 12 s or more.

## A hosted API as the fallback

The fallback is a simulator because that tests failover with no key and no cost. To use a hosted model instead, replace the second group in `llm.yaml` and create its key yourself:

```yaml
      - providers:
          - name: anthropic
            anthropic:
              model: claude-haiku-5-5
            policies:
              auth:
                secretRef:
                  name: anthropic-secret
```

```bash
read -rs ANTHROPIC_KEY && kubectl -n agentgateway-system create secret generic anthropic-secret \
  --from-literal=Authorization="$ANTHROPIC_KEY"; unset ANTHROPIC_KEY
```

This variant is untested. Untested points: converting OpenAI-style requests to Anthropic's API (streaming and tool calls), and whether the model's thinking fits in scout's `max_tokens` of 300.
