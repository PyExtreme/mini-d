{{- define "scout.labels" -}}
app.kubernetes.io/part-of: scout
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{/* Host headers an MCP server accepts: its Service name, short and full, any port. */}}
{{- define "scout.mcpAllowedHosts" -}}
{{- $ns := .root.Release.Namespace -}}
{{- $hosts := list -}}
{{- range list .name (printf "%s.%s" .name $ns) (printf "%s.%s.svc" .name $ns) (printf "%s.%s.svc.cluster.local" .name $ns) -}}
{{- $hosts = append (append $hosts .) (printf "%s:*" .) -}}
{{- end -}}
{{- join "," $hosts -}}
{{- end }}

{{/* Environment shared by scout and its background workers. */}}
{{- define "scout.agentEnv" -}}
{{- if .Values.gateway.enabled }}
- name: SCOUT_MODEL_BASE_URL
  value: {{ printf "%s/v1" .Values.gateway.url | quote }}
- name: SCOUT_MODEL_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.gateway.keySecret }}
      key: key
- name: SCOUT_MCP_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.gateway.keySecret }}
      key: key
{{- else }}
- name: SCOUT_MODEL_BASE_URL
  value: {{ .Values.agent.model.baseUrl | quote }}
{{- end }}
- name: SCOUT_MODEL_NAME
  value: {{ .Values.agent.model.name | quote }}
- name: SCOUT_TOP_K
  value: {{ .Values.agent.topK | quote }}
- name: SCOUT_MAX_TOKENS
  value: {{ .Values.agent.maxTokens | quote }}
- name: SCOUT_MCP_SERVERS
  {{- $sandbox := "" }}
  {{- if .Values.gateway.enabled }}
  {{- if .Values.tools.sandbox.enabled }}{{ $sandbox = printf ",sandbox=%s/mcp/sandbox" .Values.gateway.url }}{{ end }}
  value: {{ printf "docs=%[1]s/mcp/docs,cluster=%[1]s/mcp/cluster%[2]s" .Values.gateway.url $sandbox | quote }}
  {{- else }}
  {{- if .Values.tools.sandbox.enabled }}{{ $sandbox = ",sandbox=http://scout-sandbox/mcp" }}{{ end }}
  value: {{ printf "docs=http://scout-docs/mcp,cluster=http://scout-cluster/mcp%s" $sandbox | quote }}
  {{- end }}
- name: SCOUT_TOOL_ROUNDS
  value: {{ .Values.agent.toolRounds | quote }}
- name: SCOUT_TOOL_CHOICE
  value: {{ .Values.agent.toolChoice | quote }}
- name: SCOUT_TOOL_TIMEOUT_SECONDS
  value: {{ .Values.agent.toolTimeoutSeconds | quote }}
{{- if .Values.tasks.enabled }}
- name: SCOUT_REDIS_URL
  value: "redis://scout-redis:6379"
{{- end }}
{{- end }}
