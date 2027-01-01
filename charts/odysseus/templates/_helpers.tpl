{{/* Chart name, overridable. */}}
{{- define "odysseus.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Release-qualified resource name. */}}
{{- define "odysseus.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "odysseus.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Common labels for every resource. */}}
{{- define "odysseus.labels" -}}
helm.sh/chart: {{ include "odysseus.chart" . }}
{{ include "odysseus.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Labels shared by selectors and pods. */}}
{{- define "odysseus.selectorLabels" -}}
app.kubernetes.io/name: {{ include "odysseus.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Per-component resource names. */}}
{{- define "odysseus.app.fullname" -}}{{ include "odysseus.fullname" . }}{{- end -}}
{{- define "odysseus.chromadb.fullname" -}}{{ printf "%s-chromadb" (include "odysseus.fullname" .) | trunc 63 | trimSuffix "-" }}{{- end -}}
{{- define "odysseus.searxng.fullname" -}}{{ printf "%s-searxng" (include "odysseus.fullname" .) | trunc 63 | trimSuffix "-" }}{{- end -}}
{{- define "odysseus.ntfy.fullname" -}}{{ printf "%s-ntfy" (include "odysseus.fullname" .) | trunc 63 | trimSuffix "-" }}{{- end -}}

{{- define "odysseus.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "odysseus.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Render an image reference with an optional digest. */}}
{{- define "odysseus.image" -}}
{{- $image := . -}}
{{- if $image.digest -}}
{{- printf "%s:%s@%s" $image.repository $image.tag $image.digest -}}
{{- else -}}
{{- printf "%s:%s" $image.repository $image.tag -}}
{{- end -}}
{{- end -}}

{{/* Application Secret name (created or existing). */}}
{{- define "odysseus.app.secretName" -}}
{{- if .Values.odysseus.secrets.existingSecret -}}
{{- .Values.odysseus.secrets.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "odysseus.app.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* TLS Secret shared by the Certificate and Traefik IngressRoute. */}}
{{- define "odysseus.tlsSecretName" -}}
{{- $name := .Values.ingressRoute.tls.secretName | default (printf "%s-tls" (include "odysseus.fullname" .)) -}}
{{- $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* issuerRef.name defaulting to the Let's Encrypt issuer name. */}}
{{- define "odysseus.issuerName" -}}
{{- .Values.certificate.issuerRef.name | default .Values.letsencrypt.name -}}
{{- end -}}

{{/* Name of the HTTP->HTTPS redirect middleware. */}}
{{- define "odysseus.redirectMiddlewareName" -}}
{{- printf "%s-redirect-https" (include "odysseus.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
