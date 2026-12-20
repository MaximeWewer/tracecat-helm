{{/*
Bootstrap helpers (templates/bootstrap-*.yaml).

Each declared secret key gets an env var TC_BOOTSTRAP_S<i>_K<j>: either a
literal `value` (rendered into the Job spec, so non-sensitive data only) or a
`secretKeyRef` to a Kubernetes Secret. The spec handed to the script only
carries the env var names, never the values.
*/}}
{{- define "tracecat.bootstrap.secretsSpec" -}}
{{- $specs := list }}
{{- range $i, $s := .Values.bootstrap.secrets }}
{{- $keys := list }}
{{- range $j, $k := $s.keys }}
{{- $keys = append $keys (dict "key" $k.key "env" (printf "TC_BOOTSTRAP_S%d_K%d" $i $j)) }}
{{- end }}
{{- $spec := dict "name" $s.name "keys" $keys "environment" ($s.environment | default "default") "type" ($s.type | default "custom") }}
{{- with $s.description }}{{ $_ := set $spec "description" . }}{{ end }}
{{- $specs = append $specs $spec }}
{{- end }}
{{- toJson $specs }}
{{- end -}}

{{- define "tracecat.bootstrap.secretsEnv" -}}
{{- range $i, $s := .Values.bootstrap.secrets }}
{{- range $j, $k := $s.keys }}
{{- if eq (hasKey $k "value") (hasKey $k "secretKeyRef") }}
{{- fail (printf "bootstrap.secrets[%d] (%s) key %q: set exactly one of value, secretKeyRef" $i $s.name $k.key) }}
{{- end }}
- name: {{ printf "TC_BOOTSTRAP_S%d_K%d" $i $j }}
  {{- if hasKey $k "secretKeyRef" }}
  valueFrom:
    secretKeyRef:
      name: {{ required (printf "bootstrap.secrets[%d].keys[%d].secretKeyRef.name" $i $j) $k.secretKeyRef.name }}
      key: {{ required (printf "bootstrap.secrets[%d].keys[%d].secretKeyRef.key" $i $j) $k.secretKeyRef.key }}
      {{- if hasKey $k.secretKeyRef "optional" }}
      optional: {{ $k.secretKeyRef.optional }}
      {{- end }}
  {{- else }}
  value: {{ $k.value | toString | quote }}
  {{- end }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Custom LLM providers of the agents: the API key of provider <i> travels in the
env var TC_BOOTSTRAP_P<i>_KEY, the spec only carries its name.
*/}}
{{- define "tracecat.bootstrap.agentSpec" -}}
{{- $providers := list }}
{{- range $i, $p := .Values.bootstrap.agent.customProviders }}
{{- $spec := dict "name" (required (printf "bootstrap.agent.customProviders[%d].name" $i) $p.name) "baseUrl" (required (printf "bootstrap.agent.customProviders[%d].baseUrl" $i) $p.baseUrl) "passthrough" ($p.passthrough | default false) }}
{{- with $p.apiKeyHeader }}{{ $_ := set $spec "apiKeyHeader" . }}{{ end }}
{{- if hasKey $p "discoverModels" }}{{ $_ := set $spec "discoverModels" $p.discoverModels }}{{ end }}
{{- if $p.apiKey }}{{ $_ := set $spec "apiKeyEnv" (printf "TC_BOOTSTRAP_P%d_KEY" $i) }}{{ end }}
{{- $providers = append $providers $spec }}
{{- end }}
{{- $out := dict "customProviders" $providers }}
{{- with .Values.bootstrap.agent.defaultModel }}{{- if .model }}{{ $_ := set $out "defaultModel" (dict "provider" .provider "model" .model) }}{{ end }}{{- end }}
{{- if and (hasKey .Values.bootstrap.agent "workspaceModels") (not (kindIs "invalid" .Values.bootstrap.agent.workspaceModels)) }}{{ $_ := set $out "workspaceModels" .Values.bootstrap.agent.workspaceModels }}{{ end }}
{{- with .Values.bootstrap.agent.presets }}{{ $_ := set $out "presets" . }}{{ end }}
{{- toJson $out }}
{{- end -}}

{{/*
Variables, tables, audit webhook and custom registry. Header values and the
registry SSH key travel in env vars (TC_BOOTSTRAP_AUDIT_H<i>, TC_BOOTSTRAP_REGISTRY_KEY).
*/}}
{{- define "tracecat.bootstrap.settingsSpec" -}}
{{- $b := .Values.bootstrap }}
{{- $out := dict "variables" ($b.variables | default list) "tables" ($b.tables | default list) }}
{{- with $b.audit }}{{- if .url }}
{{- $headers := list }}
{{- range $i, $h := .headers }}
{{- if hasKey $h "secretKeyRef" }}{{ $headers = append $headers (dict "name" $h.name "env" (printf "TC_BOOTSTRAP_AUDIT_H%d" $i)) }}
{{- else }}{{ $headers = append $headers (dict "name" $h.name "value" ($h.value | toString)) }}{{ end }}
{{- end }}
{{- $audit := dict "url" .url "headers" $headers }}
{{- with .payload }}{{ $_ := set $audit "payload" . }}{{ end }}
{{- with .payloadAttribute }}{{ $_ := set $audit "payloadAttribute" . }}{{ end }}
{{- if hasKey . "verifySsl" }}{{ $_ := set $audit "verifySsl" .verifySsl }}{{ end }}
{{- $_ := set $out "audit" $audit }}
{{- end }}{{- end }}
{{- with $b.registry }}{{- if .repoUrl }}
{{- $reg := dict "repoUrl" .repoUrl "sync" (ne .sync false) }}
{{- with .packageName }}{{ $_ := set $reg "packageName" . }}{{ end }}
{{- with .allowedDomains }}{{ $_ := set $reg "allowedDomains" . }}{{ end }}
{{- if .sshKey }}{{ $_ := set $reg "sshKeyEnv" "TC_BOOTSTRAP_REGISTRY_KEY" }}{{ end }}
{{- $_ := set $out "registry" $reg }}
{{- end }}{{- end }}
{{- toJson $out }}
{{- end -}}

{{- define "tracecat.bootstrap.settingsEnv" -}}
{{- $b := .Values.bootstrap }}
{{- with $b.audit }}{{- range $i, $h := .headers }}{{- if hasKey $h "secretKeyRef" }}
- name: {{ printf "TC_BOOTSTRAP_AUDIT_H%d" $i }}
  valueFrom:
    secretKeyRef:
      name: {{ required (printf "bootstrap.audit.headers[%d].secretKeyRef.name" $i) $h.secretKeyRef.name }}
      key: {{ required (printf "bootstrap.audit.headers[%d].secretKeyRef.key" $i) $h.secretKeyRef.key }}
{{- end }}{{- end }}{{- end }}
{{- with $b.registry }}{{- with .sshKey }}
- name: TC_BOOTSTRAP_REGISTRY_KEY
  valueFrom:
    secretKeyRef:
      name: {{ required "bootstrap.registry.sshKey.secretKeyRef.name" .secretKeyRef.name }}
      key: {{ required "bootstrap.registry.sshKey.secretKeyRef.key" .secretKeyRef.key }}
{{- end }}{{- end }}
{{- end -}}

{{- define "tracecat.bootstrap.agentEnv" -}}
{{- range $i, $p := .Values.bootstrap.agent.customProviders }}
{{- with $p.apiKey }}
{{- if eq (hasKey . "value") (hasKey . "secretKeyRef") }}
{{- fail (printf "bootstrap.agent.customProviders[%d] (%s) apiKey: set exactly one of value, secretKeyRef" $i $p.name) }}
{{- end }}
- name: {{ printf "TC_BOOTSTRAP_P%d_KEY" $i }}
  {{- if hasKey . "secretKeyRef" }}
  valueFrom:
    secretKeyRef:
      name: {{ required (printf "bootstrap.agent.customProviders[%d].apiKey.secretKeyRef.name" $i) .secretKeyRef.name }}
      key: {{ required (printf "bootstrap.agent.customProviders[%d].apiKey.secretKeyRef.key" $i) .secretKeyRef.key }}
  {{- else }}
  value: {{ .value | toString | quote }}
  {{- end }}
{{- end }}
{{- end }}
{{- end -}}
