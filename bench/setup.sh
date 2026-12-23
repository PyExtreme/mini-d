#!/usr/bin/env bash
# Three identical, separate pools of 3 simulators, one namespace each:
#   bench-service  plain Kubernetes Service
#   bench-queue    picker, prefix matching off
#   bench-prefix   picker, prefix matching on
# Usage: bench/setup.sh        (KUBECONFIG points at the cluster)
#        kubectl delete ns bench-service bench-queue bench-prefix   when done
set -euo pipefail
cd "$(dirname "$0")/.."

for ns in bench-service bench-queue bench-prefix; do
  kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f -
  kubectl apply -n "$ns" -k bench/sim-kvcache
done
for ns in bench-queue bench-prefix; do
  kubectl apply -n "$ns" -f manifests/m4/picker/
done
kubectl patch -n bench-queue deploy/mini-picker --type=json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--w-prefix=0"}]'

for ns in bench-service bench-queue bench-prefix; do
  kubectl rollout status -n "$ns" deploy/sim-model-server --timeout=180s
done
for ns in bench-queue bench-prefix; do
  kubectl rollout status -n "$ns" deploy/mini-picker --timeout=180s
done
