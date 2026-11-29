{{/* Common labels for every resource of this chart. */}}
{{- define "postgres.labels" -}}
app.kubernetes.io/name: postgres
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: lakehouse
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* Pinned operand image: <repository>:<tag>@<digest> (ADR-0003). */}}
{{- define "postgres.image" -}}
{{- $i := .Values.cluster.image -}}
{{- if not (hasPrefix "sha256:" $i.digest) -}}
{{- fail "cluster.image.digest must be a sha256 digest (ADR-0003)" -}}
{{- end -}}
{{- printf "%s:%s@%s" $i.repository $i.tag $i.digest -}}
{{- end -}}

{{/* Full DNS name of the read-write Service. */}}
{{- define "postgres.rwHost" -}}
{{- printf "%s-rw.%s.svc.cluster.local" .Values.cluster.name .Values.namespace -}}
{{- end -}}

