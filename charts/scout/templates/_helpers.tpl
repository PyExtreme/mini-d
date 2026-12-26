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
