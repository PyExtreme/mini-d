#!/usr/bin/env bash
# Make a gateway API key for one client. The key goes into a Secret in the
# client's namespace, and only its SHA-256 hash into a ConfigMap the gateway
# reads. Nothing is printed and nothing is written to disk.
# Usage: manifests/m5/ai-gateway/make-key.sh <client name> [client namespace]
set -euo pipefail
NAME=${1:?client name}; NS=${2:-default}
KEY=$(openssl rand -hex 32)
HASH=$(printf '%s' "$KEY" | openssl dgst -sha256 | awk '{print $NF}')
kubectl -n "$NS" create secret generic "gateway-key-$NAME" --from-literal=key="$KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n agentgateway-system create configmap "gateway-key-$NAME" \
  --from-literal=api-key="{\"keyHash\": \"sha256:$HASH\", \"metadata\": {\"client\": \"$NAME\"}}" \
  --dry-run=client -o yaml | kubectl label --local -f - mini-d/gateway-key=true -o yaml | kubectl apply -f -
