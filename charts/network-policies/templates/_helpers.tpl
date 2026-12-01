{{/* Common labels for every NetworkPolicy. */}}
{{- define "netpol.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: lakehouse
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{/* namespaceSelector for one namespace, by its immutable name label. */}}
{{- define "netpol.ns" -}}
namespaceSelector:
  matchLabels:
    kubernetes.io/metadata.name: {{ . }}
{{- end -}}

{{/* TCP port list: include "netpol.tcp" (list 8333 9333). */}}
{{- define "netpol.tcp" -}}
{{- range . }}
- protocol: TCP
  port: {{ . }}
{{- end }}
{{- end -}}

{{/*
API server endpoints as a list of {ip, port}: values apiServer.endpoints,
else the live EndpointSlice default/kubernetes (Helm lookup, empty under
`helm template`), else apiServer.fallback.
*/}}
{{- define "netpol.apiServerEndpoints" -}}
{{- $eps := list -}}
{{- if .Values.apiServer.endpoints -}}
{{- $eps = .Values.apiServer.endpoints -}}
{{- else -}}
{{- $slice := lookup "discovery.k8s.io/v1" "EndpointSlice" "default" "kubernetes" -}}
{{- if $slice -}}
{{- $port := 0 -}}
{{- range $slice.ports -}}{{- if eq (.name | default "") "https" -}}{{- $port = .port -}}{{- end -}}{{- end -}}
{{- if not $port -}}
{{- fail "network-policies: EndpointSlice default/kubernetes has no port named https; set apiServer.endpoints (ip and port) explicitly" -}}
{{- end -}}
{{- range $slice.endpoints -}}
{{- range .addresses -}}
{{- $eps = append $eps (dict "ip" . "port" $port) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $eps -}}
{{- $eps = .Values.apiServer.fallback -}}
{{- end -}}
{{- end -}}
{{- toJson (dict "items" $eps) -}}
{{- end -}}

{{/* Egress rules to the API server endpoints. */}}
{{- define "netpol.apiServerEgress" -}}
{{- range (include "netpol.apiServerEndpoints" . | fromJson).items }}
- to:
    - ipBlock:
        cidr: {{ .ip }}/32
  ports:
    - protocol: TCP
      port: {{ int .port }}
{{- end }}
{{- end -}}

{{/* Ingress peers for traffic from the API server (its node address). */}}
{{- define "netpol.apiServerPeers" -}}
{{- range (include "netpol.apiServerEndpoints" . | fromJson).items }}
- ipBlock:
    cidr: {{ .ip }}/32
{{- end }}
{{- end -}}
