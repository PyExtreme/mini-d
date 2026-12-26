#!/usr/bin/env bash
# Install gVisor (runsc) on a k3s node and add it to k3s's containerd as the
# "runsc" runtime. Run on the node as root, then apply runtimeclass.yaml.
set -euo pipefail
apt-get update -qq
apt-get install -y -qq apt-transport-https ca-certificates curl gnupg >/dev/null
curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor --yes -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  > /etc/apt/sources.list.d/gvisor.list
apt-get update -qq
apt-get install -y -qq runsc >/dev/null

# k3s writes containerd's config from this template when it starts.
cat > /var/lib/rancher/k3s/agent/etc/containerd/config-v3.toml.tmpl <<'TOML'
{{ template "base" . }}

[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
TOML
systemctl restart k3s
runsc --version | head -1
