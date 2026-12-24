{{/*
Workload shaping: scheduling, securityContext, init, extra env for the Tracecat chart.
This file is loaded by Helm alongside the other templates/*.tpl files.
*/}}

{{/*
Global extra env (appended to every container's env list). Escape hatch.
*/}}
{{- define "tracecat.extraEnv" -}}
{{- with .Values.extraEnv }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Global extra envFrom — renders the whole `envFrom:` key when set.
Place at container level (sibling of env:).
*/}}
{{- define "tracecat.extraEnvFrom" -}}
{{- with .Values.extraEnvFrom }}
envFrom:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Hardened container securityContext (drop ALL caps, no privilege escalation).
*/}}
{{- define "tracecat.containerSecurityContext" -}}
{{- with .Values.containerSecurityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Same hardening but with a writable root filesystem — for the executor and
agent-executor, which run arbitrary integration/action code that may write
outside /tmp.
*/}}
{{- define "tracecat.containerSecurityContextExec" -}}
{{- $sc := omit .Values.containerSecurityContext "readOnlyRootFilesystem" -}}
securityContext:
  readOnlyRootFilesystem: false
  {{- with $sc }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- end }}

{{/*
Liveness probe for the Temporal workers (no HTTP server) — uses the SDK metrics
port, so it only exists when that component's exporter is enabled. Place at the
container level.
  include "tracecat.workerLivenessProbe" (dict "root" $ "component" "worker")
*/}}
{{- define "tracecat.workerLivenessProbe" -}}
{{- if include "tracecat.metrics.enabledFor" . }}
livenessProbe:
  tcpSocket:
    port: metrics
  initialDelaySeconds: 30
  periodSeconds: 20
  failureThreshold: 3
{{- end }}
{{- end }}

{{/*
Shared initContainer that blocks until the app PostgreSQL is reachable.
Use inside an `initContainers:` list.
*/}}
{{- define "tracecat.initWaitPostgres" -}}
- name: wait-for-postgres
  image: "{{ include "tracecat.initImageRef" . }}"
  imagePullPolicy: {{ .Values.initImage.pullPolicy }}
  command: ['sh', '-c']
  resources:
    requests:
      cpu: 10m
      memory: 16Mi
    limits:
      memory: 32Mi
  args:
    - |
      HOST="{{ include "tracecat.postgres.host" . }}"
      PORT="{{ include "tracecat.postgres.port" . }}"
      echo "Waiting for PostgreSQL at $HOST:$PORT ..."
      until nc -z -w3 "$HOST" "$PORT"; do
        echo "PostgreSQL not ready, waiting 5s..."
        sleep 5
      done
      echo "PostgreSQL is ready"
  securityContext:
    allowPrivilegeEscalation: false
    runAsNonRoot: true
    runAsUser: 1001
    readOnlyRootFilesystem: true
    capabilities:
      drop:
        - ALL
    seccompProfile:
      type: RuntimeDefault
{{- end }}

{{/*
Pod scheduling helpers (nodeSelector, affinity, tolerations, topology spread)
*/}}
{{- define "tracecat.topologySpreadConstraints" -}}
{{- $root := .root -}}
{{- $component := .component -}}
{{- $constraints := .constraints -}}
{{- if $constraints }}
topologySpreadConstraints:
{{- range $c := $constraints }}
  - maxSkew: {{ $c.maxSkew | default 1 }}
    topologyKey: {{ $c.topologyKey | quote }}
    whenUnsatisfiable: {{ $c.whenUnsatisfiable | default "ScheduleAnyway" }}
    {{- if $c.minDomains }}
    minDomains: {{ $c.minDomains }}
    {{- end }}
    labelSelector:
      matchLabels:
        {{- include "tracecat.selectorLabels" $root | nindent 8 }}
        app.kubernetes.io/component: {{ $component }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Pod-spec preamble shared by every workload: imagePullSecrets,
automountServiceAccountToken, nodeSelector/affinity/tolerations/topologySpread,
and a default soft pod anti-affinity (spread replicas across nodes).
*/}}
{{- define "tracecat.podScheduling" -}}
{{- $root := .root -}}
{{- $component := .component -}}
{{- $scheduling := $root.Values.scheduling -}}
{{- with $root.Values.imagePullSecrets }}
imagePullSecrets:
{{ toYaml . | nindent 2 }}
{{- end }}
automountServiceAccountToken: {{ $root.Values.serviceAccount.automountServiceAccountToken }}
{{- if $scheduling }}
{{- $nodeSelector := dict -}}
{{- with $scheduling.nodeSelector }}
{{- range $key, $value := . }}
{{- $_ := set $nodeSelector $key $value -}}
{{- end }}
{{- end }}
{{- if and $scheduling.architecture (not (hasKey $nodeSelector "kubernetes.io/arch")) }}
{{- $_ := set $nodeSelector "kubernetes.io/arch" $scheduling.architecture -}}
{{- end }}
{{- if $nodeSelector }}
nodeSelector:
{{ toYaml $nodeSelector | nindent 2 }}
{{- end }}
{{- if $scheduling.affinity }}
affinity:
{{ toYaml $scheduling.affinity | nindent 2 }}
{{- else if $scheduling.podAntiAffinity.enabled }}
affinity:
  podAntiAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          topologyKey: {{ $scheduling.podAntiAffinity.topologyKey | default "kubernetes.io/hostname" }}
          labelSelector:
            matchLabels:
              {{- include "tracecat.selectorLabels" $root | nindent 14 }}
              app.kubernetes.io/component: {{ $component }}
{{- end }}
{{- with $scheduling.tolerations }}
tolerations:
{{ toYaml . | nindent 2 }}
{{- end }}
{{- if $scheduling.topologySpreadConstraints }}
{{ include "tracecat.topologySpreadConstraints" (dict "root" $root "component" $component "constraints" $scheduling.topologySpreadConstraints) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Shared initContainer that blocks until the database schema matches the image.
Without it, new pods serve requests against a half-migrated schema (webhooks
answer 500). A schema newer than the image (rollback) does not block.
Use inside an `initContainers:` list, after wait-for-postgres.
*/}}
{{- define "tracecat.initWaitMigrations" -}}
- name: wait-for-migrations
  image: "{{ include "tracecat.backendImage" . }}"
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  {{- include "tracecat.containerSecurityContext" . | nindent 2 }}
  command: ["/bin/sh", "-c"]
  args:
    - |
      export PGSSLMODE="${TRACECAT__DB_SSLMODE:-require}"
      while true; do
        out="$(python3 -m alembic current 2>&1)"
        case "$out" in
          *"(head)"*) echo "Database schema is up to date"; exit 0 ;;
          *"Can't locate revision"*) echo "Database schema is newer than this image, starting anyway"; exit 0 ;;
        esac
        echo "Waiting for the migrations Job ..."
        echo "$out" | tail -n 1
        sleep 5
      done
  env:
    {{- include "tracecat.env.migrations" . | nindent 4 }}
    {{- include "tracecat.env.postgres" . | nindent 4 }}
  {{- include "tracecat.extraEnvFrom" . | nindent 2 }}
  resources:
    requests:
      cpu: 50m
      memory: 256Mi
    limits:
      memory: 512Mi
  volumeMounts:
    - name: tmp
      mountPath: /tmp
    {{- include "tracecat.postgres.caVolumeMount" . | nindent 4 }}
{{- end }}
