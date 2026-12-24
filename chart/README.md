# Tracecat Helm

Helm chart for [Tracecat](https://github.com/TracecatHQ/tracecat).

## Architecture

**Tracecat components** (single backend image, command-overridden):

| Component | Command | Notes |
|-----------|---------|-------|
| `api` | (default) | FastAPI, `:8000`, `/api/health` |
| `ui` | (default) | Next.js, `:3000` |
| `worker` | `tracecat.dsl.worker` | Temporal workflow worker |
| `executor` | `tracecat.executor.worker` | Action executor (runs integration code) |
| `agent-worker` | `tracecat.agent.worker` | Temporal worker for the agent queue |
| `agent-executor` | `tracecat.agent.executor_worker` | Agent action executor |
| `litellm` | `tracecat.agent.litellm` | LLM gateway, `:4000` |
| `mcp` | `tracecat.mcp` | MCP server, `:8099` (opt-in, requires OIDC) |

Plus a `migrations` Job (alembic) and a `temporal-setup` post-install hook.

**Bundled dependencies:** Temporal (subchart), 2× CloudNative-PG `Cluster` (app + temporal, PG 17), Redis (CloudPirates), S3 (RustFS, standalone).

## Prerequisites

- Kubernetes **1.25+**, Helm **3+**.
- **CloudNative-PG operator** installed cluster-wide (this chart ships only the `Cluster` CRs):
  ```sh
  helm repo add cnpg https://cloudnative-pg.github.io/charts
  helm upgrade --install cnpg cnpg/cloudnative-pg -n cnpg-system --create-namespace
  ```
- Optional, only if you enable the matching feature:
  - **KEDA** operator — for `keda.enabled` autoscaling.
  - **Prometheus Operator** CRDs — for anything under `metrics.*` (see [Metrics](#metrics)).
  - **Gateway API** CRDs + controller (Kubernetes 1.29+ for `v1`) — for `gatewayApi.enabled`.

## Install

```sh
helm dependency build
helm install tracecat . -n tracecat --create-namespace \
  --set tracecat.auth.superadminEmail=admin@example.com
```

Secrets are generated once and preserved across upgrades (see `bridgeSecrets` and [Argo CD / GitOps](#argo-cd--gitops)). On first sign-in, register the superadmin email to claim the admin account.

## Exposure (pick one)

| Mode | Key | Notes |
|------|-----|-------|
| Ingress | `ingress.enabled` | Path routing `/`→ui, `/api`→api, `/mcp`→mcp on one host (recommended). |
| Gateway API | `gatewayApi.enabled` | `HTTPRoute` (combined or `split`); set `parentRefs`. |
| Istio | `virtualService.enabled` | VirtualService(s). |

The UI enforces a same-origin CSP — serve UI and API on the **same host** (any of the above), not via split port-forwards.

## Metrics

Everything lives under the top-level `metrics.*` section, one block per app, all off by default. The chart only exposes endpoints and emits `ServiceMonitor`/`PodMonitor` CRs — it bundles no Prometheus or Grafana.

| App | Key | Endpoint | What you get |
|-----|-----|----------|--------------|
| Tracecat (api, worker, executor, agent-worker, agent-executor, mcp) | `metrics.tracecat.*` | `:9000/metrics` per pod | Temporal SDK metrics (workflow/activity/task-queue latencies, poller counts) |
| Temporal server | `metrics.temporal.enabled` | `:9090/metrics` on the subchart's headless Services | Server-side Temporal metrics |
| Redis | `metrics.redis.enabled` | `:9121/metrics` (`redis_exporter` sidecar) | Also needs `redis.metrics.enabled=true` |
| PostgreSQL (CNPG) | `metrics.cnpg.enabled` | operator-managed `PodMonitor` | Both clusters (app + temporal) |

Minimal opt-in:

```yaml
metrics:
  serviceMonitor:
    # kube-prometheus-stack only adopts ServiceMonitors carrying its release label.
    additionalLabels: { release: kube-prometheus-stack }
  tracecat:
    enabled: true
    serviceMonitor:
      enabled: true
  temporal: { enabled: true }
  cnpg: { enabled: true }
```

`metrics.serviceMonitor` holds the shared scrape defaults (`interval`, `scrapeTimeout`, `additionalLabels`); each block's own fields override them (labels are merged).

### How Tracecat metrics actually work

Tracecat serves **no** `/metrics` HTTP route. Its only Prometheus endpoint is the Temporal SDK exporter, armed per-process by `TEMPORAL__METRICS_PORT` — so every process that opens a Temporal client serves it. `metrics.tracecat.components.*` picks which ones; each enabled component gets a `metrics` container port, a `<release>-<component>-metrics` Service, and an endpoint on the shared ServiceMonitor.

- **`api`** binds the exporter during startup (its lifespan registers Temporal search attributes), so it is a reliable target.
- **`mcp`** opens its Temporal client only on the first Temporal-backed tool call, so the port does not bind at startup and the target stays down until traffic arrives. Off by default for that reason.
- The Temporal workers' `livenessProbe` is a TCP check on this port — it exists only when the component's exporter is enabled.

### NetworkPolicy

`networkPolicy` admits same-namespace pods only, so a Prometheus running elsewhere cannot scrape. Declare it explicitly — this opens the metrics port and nothing else:

```yaml
networkPolicy:
  metricsScrapeFrom:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
```

### Not covered

- **RustFS (S3)** exposes no Prometheus endpoint; it only pushes OTLP. Route it through an OTel Collector via `rustfs.config.rustfs.obs_endpoint.*`.
- **LiteLLM gateway.** LiteLLM does serve `/metrics` via its `prometheus` callback, but the Tracecat image ships no `prometheus_client` (not a dependency of `litellm[proxy]==1.89.1`) and LiteLLM imports it unguarded — enabling the callback crashes the gateway at config load. Needs an upstream image change.

### Migrating from `tracecat.temporal.metrics.*`

| Old | New |
|-----|-----|
| `tracecat.temporal.metrics.enabled` | `metrics.tracecat.enabled` |
| `tracecat.temporal.metrics.port` / `.path` / `.scrape` | `metrics.tracecat.port` / `.path` / `.scrape` |
| `tracecat.temporal.metrics.serviceMonitor.*` | `metrics.tracecat.serviceMonitor.*` |
| `cnpg.monitoring.enablePodMonitor` | `metrics.cnpg.enabled` |

The old keys are rejected with a migration message rather than silently ignored.

## Bootstrap (workflows and secrets as code)

`bootstrap.enabled=true` adds a Job that reconciles `bootstrap.workflows` and `bootstrap.secrets` into the `bootstrap.workspace` workspace (default `Default Workspace`). It runs the backend image with the API environment and goes through Tracecat's own services (Git sync importer, secrets and schedules services), so no API key is needed. The Job name hashes its inputs: under Argo CD it re-runs only when a workflow, secret or the image changes.

- **Workflows** use the Git sync format, keyed by id (`wf_...`). The id is kept, so a workflow exported from another instance keeps its id (and its references in other workflows). Two extensions: `status` (`online`/`offline`, the workflow toggle) and `schedules[].inputs` (schedule trigger inputs). Workflows are overwritten on each run; ones absent from values are never deleted. `schedules` absent = keep the existing ones, `[]` = remove them.
- **Secrets** are workspace secrets, created or updated in place, never deleted. Each key takes a literal `value` (rendered into the Job spec, so non-sensitive only) or a `secretKeyRef`.
- **Agent providers** (`bootstrap.agent`) are the organization's custom LLM providers (OpenAI-compatible endpoints: vLLM, Ollama, a LiteLLM gateway) and its default model. Providers are matched by `name`, created or updated in place, never deleted; their models are discovered from `<baseUrl>/models`. Tracecat refuses outbound calls to private addresses: list an in-cluster or RFC1918 endpoint in `TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS` (`extraEnv`).
- **Skills and agent presets** (`bootstrap.agent.skills`, `skillsConfigMap`, `presets`) are created in the bootstrap workspace only. A skill is a file tree with a root `SKILL.md`; it is published again when a file changes. A preset is matched by `slug`; it binds workspace skills by name, registry actions and per-tool human approvals. Nothing is deleted. Providers and the default model are organization-wide; skills, presets, workflows and secrets stay in their workspace. `bootstrap.agent.workspaceModels` narrows the models offered in the bootstrap workspace (unset: left alone, `[]`: every organization model).
- **Variables and tables** (`bootstrap.variables`, `bootstrap.tables`) belong to the bootstrap workspace. Variables are matched by name and environment; tables gain missing columns and rows are upserted on their `index` column. Nothing is deleted.
- **Audit webhook** (`bootstrap.audit`) and **custom actions repository** (`bootstrap.registry`, git+ssh with its deploy key) are organization settings. The repository is synced on every run.

```yaml
bootstrap:
  enabled: true
  workflows:
    sync-jira:
      id: wf_6fKoayVHJUnq0U9dq56wJC
      status: online
      webhook: {methods: [POST], status: online}
      schedules:
        - every: PT15M
          inputs: {mode: reconcile}
      definition:          # the `definition` of a UI export (YAML)
        title: Sync Jira
        description: ...
        entrypoint: {ref: fetch}
        actions: [...]
  secrets:
    - name: opensearch_api
      keys:
        - {key: URL, value: "https://indexer:9200"}
        - {key: PASSWORD, secretKeyRef: {name: tracecat-bootstrap, key: opensearch-password}}
  agent:
    customProviders:
      - name: internal-llm
        baseUrl: http://llm-gateway.llm.svc:8080/v1
        apiKey:
          secretKeyRef: {name: tracecat-bootstrap, key: llm-api-key}
    defaultModel: {provider: internal-llm, model: my-model}
```

A workflow export (YAML) maps to a document by keeping its `definition` and adding `id`, `status`, `webhook` and `schedules`. Its `layout` (node positions) is not imported: the canvas is laid out again.

Limits: the webhook URL secret derives from the webhook row id and `signingSecret`, so it differs per instance (read it back from the UI); webhook API keys, case fields, tables, variables and registry repositories are not covered. The Job waits up to `bootstrap.waitSeconds` for the migrations and the API's first start (which creates `Default Workspace`); other workspaces must exist beforehand.

## Upgrading to Tracecat 1.6

The database migration is one-way: going back to 1.5 means restoring a backup.

1. Remove `librarySkills` from `bootstrap.agent.presets` (Tracecat dropped the skills library; the chart refuses the key). Move the ones you use to `bootstrap.agent.skills`.
2. Take a fresh backup of the application database and check it.
3. Upgrade. New pods wait for the migrations Job, so the previous ones keep answering webhooks meanwhile. Workflows are then delayed while the new executors download the previous registry version from S3. Agents fail until the new pods are up.
4. Do not restart the API until its logs say `Promoted platform registry version` (it builds and uploads a ~500 MB artifact first). A restart before that leaves the previous registry version active, with no error. To recover, delete the inactive version (`DELETE /admin/registry/{repository_id}/versions/{version_id}`, superuser) and restart the API.

To roll back: stop the api, worker, executor and agent deployments, restore the database, deploy the previous chart, then delete the Temporal schedules (`sch-<id>`) that are not in the `schedule` table. The bootstrap Job recreates schedules, so the restored database does not know the latest ones and they would run twice.

## Test

```sh
helm test tracecat -n tracecat   # checks api /api/health
```

## Notes / gotchas

- Major PostgreSQL version changes are **not** in-place upgrades — recreate the cluster.
- The Temporal subchart's schema job runs as a **normal Job** (`temporal.schema.useHelmHooks=false`) to avoid a deadlock with async CNPG provisioning.
- Temporal SQL uses the modern `postgres12_pgx` (pgx) driver.
- `executor` / `agent-executor` (arbitrary integration code) and `litellm` (writes a runtime config under `/app`) run with a **writable** root filesystem; all other components are read-only.

## Argo CD / GitOps

The chart is safe to run under Argo CD (or any `helm template` flow) without leaking or rotating secrets — none of its persistent state depends on Helm's cluster-reading `lookup`, which is blind under `helm template`.

**Random secrets (core Fernet/keys + S3 creds) — generate-once Job.** Instead of a `lookup`-based template (which would re-roll on every sync, rotating the Fernet `dbEncryptionKey` and orphaning all encrypted data), a `pre-install`/`pre-upgrade` hook Job (`PreSync` under Argo) reads the live cluster and **creates each secret only if absent**. Re-running it on every sync is a no-op once the secrets exist. The secrets are created by `kubectl`, not rendered into the manifest, so neither Helm nor Argo tracks, diffs, prunes or overwrites them.

- The Job needs a namespaced Role granting `get`/`create` on secrets (never `update`/`delete`) and a kubectl-capable image. Override the image with `bridgeSecrets.generator.image.*`; on locked-down clusters set `bridgeSecrets.generator.rbac.create=false` and supply your own SA via `bridgeSecrets.generator.serviceAccountName`.
- It is excluded from the egress NetworkPolicy (it must reach the kube-apiserver).
- To change a bridge secret after install, delete it first — the Job never mutates an existing secret. Or pin values in Git via `bridgeSecrets.values.*` (optional now; used verbatim on first creation).

**Deterministic secrets & PVCs — plain resources with `keep`.** The redis URL secret is a pure function of values, so it stays a normal templated resource. Persistent volumes come from the CNPG `Cluster` CRs and the redis/rustfs subcharts — all **normal resources**, none rendered as Helm hooks, so Argo's PreSync hook deletion (`BeforeHookCreation`) never touches them. `helm.sh/resource-policy: keep` on the CNPG clusters (`cnpg.retainOnDelete`, default) is honoured because it sits on a non-hook resource — Argo won't prune it.

> **Upgrading from a chart version that rendered the secrets via `lookup`:** keep `bridgeSecrets.retain=true` (default) so the existing `keep`-annotated secrets survive the upgrade. With `retain=false` the old secret is not kept, and the generator would recreate it with fresh random values — annotate it with `helm.sh/resource-policy: keep` before upgrading, or pin `bridgeSecrets.values.*`.

**Prefer an external secret manager?** Set `bridgeSecrets.enabled=false` and point `secrets.existingSecret` at a Secret produced by [External Secrets Operator](https://external-secrets.io/), Sealed Secrets or Vault — the fully declarative GitOps path, no in-chart generation at all.

## Requirements

Kubernetes: `>=1.25.0-0`

| Repository | Name | Version |
|------------|------|---------|
| https://charts.rustfs.com | rustfs | 1.1.0 |
| https://go.temporal.io/helm-charts | temporal | 1.10.0 |
| oci://registry-1.docker.io/cloudpirates | redis | 0.42.10 |

## Values

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| agentExecutor.backend | string | `"direct"` |  |
| agentExecutor.contextCompression.enabled | bool | `false` |  |
| agentExecutor.contextCompression.thresholdKb | int | `16` |  |
| agentExecutor.llmGateway.connectTimeoutSeconds | string | `""` |  |
| agentExecutor.llmGateway.credentialCacheTtlSeconds | string | `"60"` |  |
| agentExecutor.llmGateway.failureThreshold | string | `"3"` |  |
| agentExecutor.llmGateway.healthcheckIntervalSeconds | string | `"30"` |  |
| agentExecutor.llmGateway.healthcheckTimeoutSeconds | string | `"2"` |  |
| agentExecutor.llmGateway.poolTimeoutSeconds | string | `""` |  |
| agentExecutor.llmGateway.readTimeoutSeconds | string | `""` |  |
| agentExecutor.llmGateway.statusLogIntervalSeconds | string | `"30"` |  |
| agentExecutor.llmGateway.writeTimeoutSeconds | string | `""` |  |
| agentExecutor.llmProxyReadTimeout | string | `"300"` |  |
| agentExecutor.maxConcurrentActivities | string | `"1"` |  |
| agentExecutor.queue | string | `"shared-agent-executor-queue"` |  |
| agentExecutor.replicas | int | `2` |  |
| agentExecutor.resources.limits.cpu | string | `"4000m"` |  |
| agentExecutor.resources.limits.memory | string | `"16384Mi"` |  |
| agentExecutor.resources.requests.cpu | string | `"2000m"` |  |
| agentExecutor.resources.requests.memory | string | `"4096Mi"` |  |
| agentExecutor.serviceAccount.annotations | object | `{}` |  |
| agentExecutor.serviceAccount.create | bool | `false` |  |
| agentExecutor.serviceAccount.name | string | `""` |  |
| agentExecutor.workerPoolSize | string | `""` |  |
| agentWorker.contextCompression.enabled | bool | `false` |  |
| agentWorker.contextCompression.thresholdKb | int | `16` |  |
| agentWorker.executorClientTimeout | string | `"300"` |  |
| agentWorker.queue | string | `"shared-agent-queue"` |  |
| agentWorker.replicas | int | `2` |  |
| agentWorker.resources.limits.cpu | string | `"2000m"` |  |
| agentWorker.resources.limits.memory | string | `"2048Mi"` |  |
| agentWorker.resources.requests.cpu | string | `"1000m"` |  |
| agentWorker.resources.requests.memory | string | `"2048Mi"` |  |
| agentWorker.serviceAccount.annotations | object | `{}` |  |
| agentWorker.serviceAccount.create | bool | `false` |  |
| agentWorker.serviceAccount.name | string | `""` |  |
| api.replicas | int | `2` |  |
| api.resources.limits.cpu | string | `"2000m"` |  |
| api.resources.limits.memory | string | `"4096Mi"` |  |
| api.resources.requests.cpu | string | `"2000m"` |  |
| api.resources.requests.memory | string | `"4096Mi"` |  |
| autoscaling.agentExecutor.enabled | bool | `true` |  |
| autoscaling.agentExecutor.maxReplicas | int | `5` |  |
| autoscaling.agentExecutor.minReplicas | int | `1` |  |
| autoscaling.agentExecutor.queueTypes | string | `""` |  |
| autoscaling.agentExecutor.targetQueueSize | int | `5` |  |
| autoscaling.agentWorker.enabled | bool | `true` |  |
| autoscaling.agentWorker.maxReplicas | int | `5` |  |
| autoscaling.agentWorker.minReplicas | int | `1` |  |
| autoscaling.agentWorker.queueTypes | string | `""` |  |
| autoscaling.agentWorker.targetQueueSize | int | `5` |  |
| autoscaling.executor.enabled | bool | `true` |  |
| autoscaling.executor.maxReplicas | int | `10` |  |
| autoscaling.executor.minReplicas | int | `1` |  |
| autoscaling.executor.queueTypes | string | `""` |  |
| autoscaling.executor.targetQueueSize | int | `5` |  |
| autoscaling.worker.enabled | bool | `true` |  |
| autoscaling.worker.maxReplicas | int | `10` |  |
| autoscaling.worker.minReplicas | int | `1` |  |
| autoscaling.worker.queueTypes | string | `""` |  |
| autoscaling.worker.targetQueueSize | int | `5` |  |
| bootstrap.agent.customProviders | list | `[]` |  |
| bootstrap.agent.defaultModel | object | `{}` |  |
| bootstrap.agent.presets | list | `[]` |  |
| bootstrap.agent.skills | object | `{}` |  |
| bootstrap.agent.skillsConfigMap | string | `""` |  |
| bootstrap.audit | object | `{}` |  |
| bootstrap.backoffLimit | int | `6` |  |
| bootstrap.enabled | bool | `false` |  |
| bootstrap.existingConfigMap | string | `""` |  |
| bootstrap.registry | object | `{}` |  |
| bootstrap.resources.limits.memory | string | `"768Mi"` |  |
| bootstrap.resources.requests.cpu | string | `"100m"` |  |
| bootstrap.resources.requests.memory | string | `"384Mi"` |  |
| bootstrap.revision | string | `""` |  |
| bootstrap.secrets | list | `[]` |  |
| bootstrap.tables | list | `[]` |  |
| bootstrap.ttlSecondsAfterFinished | int | `2592000` |  |
| bootstrap.variables | list | `[]` |  |
| bootstrap.waitSeconds | int | `600` |  |
| bootstrap.workflows | object | `{}` |  |
| bootstrap.workspace | string | `"Default Workspace"` |  |
| bridgeSecrets.coreSecretName | string | `"tracecat-secrets"` |  |
| bridgeSecrets.enabled | bool | `true` |  |
| bridgeSecrets.generator.image.pullPolicy | string | `"IfNotPresent"` |  |
| bridgeSecrets.generator.image.repository | string | `"alpine/k8s"` |  |
| bridgeSecrets.generator.image.tag | string | `"1.36.2"` |  |
| bridgeSecrets.generator.rbac.create | bool | `true` |  |
| bridgeSecrets.generator.serviceAccountName | string | `""` |  |
| bridgeSecrets.redisPort | int | `6379` |  |
| bridgeSecrets.redisSecretName | string | `"tracecat-redis-url"` |  |
| bridgeSecrets.redisServiceName | string | `""` |  |
| bridgeSecrets.retain | bool | `true` |  |
| bridgeSecrets.s3SecretName | string | `"tracecat-s3"` |  |
| bridgeSecrets.values.dbEncryptionKey | string | `""` |  |
| bridgeSecrets.values.litellmMasterKey | string | `""` |  |
| bridgeSecrets.values.s3AccessKeyId | string | `""` |  |
| bridgeSecrets.values.s3SecretAccessKey | string | `""` |  |
| bridgeSecrets.values.serviceKey | string | `""` |  |
| bridgeSecrets.values.signingSecret | string | `""` |  |
| bridgeSecrets.values.userAuthSecret | string | `""` |  |
| cnpg.app.database | string | `"tracecat"` |  |
| cnpg.app.ensurePgvector.enabled | bool | `true` |  |
| cnpg.app.ensurePgvector.image.pullPolicy | string | `"IfNotPresent"` |  |
| cnpg.app.ensurePgvector.image.repository | string | `"alpine/k8s"` |  |
| cnpg.app.ensurePgvector.image.tag | string | `"1.31.1"` |  |
| cnpg.app.ensurePgvector.rbac.create | bool | `true` |  |
| cnpg.app.ensurePgvector.serviceAccountName | string | `""` |  |
| cnpg.app.imageName | string | `"ghcr.io/cloudnative-pg/postgresql:17.4"` |  |
| cnpg.app.instances | int | `1` |  |
| cnpg.app.name | string | `"tracecat-pg-app"` |  |
| cnpg.app.owner | string | `"tracecat"` |  |
| cnpg.app.postInitApplicationSQL[0] | string | `"CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"` |  |
| cnpg.app.postgresql | object | `{}` |  |
| cnpg.app.resources.limits.memory | string | `"1Gi"` |  |
| cnpg.app.resources.requests.cpu | string | `"250m"` |  |
| cnpg.app.resources.requests.memory | string | `"512Mi"` |  |
| cnpg.app.storage.size | string | `"5Gi"` |  |
| cnpg.app.storage.storageClass | string | `""` |  |
| cnpg.backup.destinationPath | string | `"s3://tracecat-pg-backups"` |  |
| cnpg.backup.enabled | bool | `false` |  |
| cnpg.backup.endpointURL | string | `""` |  |
| cnpg.backup.retentionPolicy | string | `"30d"` |  |
| cnpg.backup.s3Credentials.accessKeyIdKey | string | `"accessKeyId"` |  |
| cnpg.backup.s3Credentials.secretAccessKeyKey | string | `"secretAccessKey"` |  |
| cnpg.backup.s3Credentials.secretName | string | `"tracecat-s3"` |  |
| cnpg.backup.scheduledBackup.enabled | bool | `true` |  |
| cnpg.backup.scheduledBackup.immediate | bool | `true` |  |
| cnpg.backup.scheduledBackup.schedule | string | `"0 0 3 * * *"` |  |
| cnpg.backup.walCompression | string | `"gzip"` |  |
| cnpg.enablePodAntiAffinity | bool | `true` |  |
| cnpg.enabled | bool | `true` |  |
| cnpg.retainOnDelete | bool | `true` |  |
| cnpg.temporal.backup.retentionPolicy | string | `"7d"` |  |
| cnpg.temporal.database | string | `"temporal"` |  |
| cnpg.temporal.imageName | string | `"ghcr.io/cloudnative-pg/postgresql:17.4"` |  |
| cnpg.temporal.instances | int | `1` |  |
| cnpg.temporal.name | string | `"tracecat-pg-temporal"` |  |
| cnpg.temporal.owner | string | `"temporal"` |  |
| cnpg.temporal.postInitSQL[0] | string | `"ALTER ROLE temporal CREATEDB;"` |  |
| cnpg.temporal.postInitSQL[1] | string | `"GRANT CONNECT ON DATABASE postgres TO temporal;"` |  |
| cnpg.temporal.resources.limits.memory | string | `"1Gi"` |  |
| cnpg.temporal.resources.requests.cpu | string | `"250m"` |  |
| cnpg.temporal.resources.requests.memory | string | `"512Mi"` |  |
| cnpg.temporal.storage.size | string | `"5Gi"` |  |
| cnpg.temporal.storage.storageClass | string | `""` |  |
| commonLabels | object | `{}` |  |
| containerSecurityContext.allowPrivilegeEscalation | bool | `false` |  |
| containerSecurityContext.capabilities.drop[0] | string | `"ALL"` |  |
| containerSecurityContext.readOnlyRootFilesystem | bool | `true` |  |
| containerSecurityContext.runAsNonRoot | bool | `true` |  |
| containerSecurityContext.seccompProfile.type | string | `"RuntimeDefault"` |  |
| enterprise.featureFlags | string | `""` |  |
| enterprise.multiTenant | bool | `false` |  |
| executor.backend | string | `"direct"` |  |
| executor.contextCompression.enabled | bool | `false` |  |
| executor.contextCompression.thresholdKb | int | `16` |  |
| executor.queue | string | `"shared-action-queue"` |  |
| executor.replicas | int | `4` |  |
| executor.resources.limits.cpu | string | `"4000m"` |  |
| executor.resources.limits.memory | string | `"8192Mi"` |  |
| executor.resources.requests.cpu | string | `"4000m"` |  |
| executor.resources.requests.memory | string | `"8192Mi"` |  |
| executor.serviceAccount.annotations | object | `{}` |  |
| executor.serviceAccount.create | bool | `false` |  |
| executor.serviceAccount.name | string | `""` |  |
| executor.workerPoolSize | string | `""` |  |
| externalPostgres.auth.existingSecret | string | `"tracecat-pg-app-app"` |  |
| externalPostgres.auth.username | string | `""` |  |
| externalPostgres.database | string | `"tracecat"` |  |
| externalPostgres.host | string | `"tracecat-pg-app-rw"` |  |
| externalPostgres.port | int | `5432` |  |
| externalPostgres.sslMode | string | `"require"` |  |
| externalPostgres.tls.caCert | string | `""` |  |
| externalPostgres.tls.verifyCA | bool | `false` |  |
| externalRedis.auth.existingSecret | string | `"tracecat-redis-url"` |  |
| externalS3.auth.existingSecret | string | `"tracecat-s3"` |  |
| externalS3.endpoint | string | `""` |  |
| externalS3.region | string | `"us-east-1"` |  |
| externalTemporal.auth.existingSecret | string | `nil` |  |
| externalTemporal.clusterNamespace | string | `""` |  |
| externalTemporal.clusterQueue | string | `"tracecat-task-queue"` |  |
| externalTemporal.clusterUrl | string | `""` |  |
| externalTemporal.enabled | bool | `false` |  |
| extraEnv | list | `[]` |  |
| extraEnvFrom | list | `[]` |  |
| gatewayApi.annotations | object | `{}` |  |
| gatewayApi.api.annotations | object | `{}` |  |
| gatewayApi.apiVersion | string | `"gateway.networking.k8s.io/v1"` |  |
| gatewayApi.enabled | bool | `false` |  |
| gatewayApi.hostnames | list | `[]` |  |
| gatewayApi.mcp.annotations | object | `{}` |  |
| gatewayApi.parentRefs | list | `[]` |  |
| gatewayApi.split | bool | `false` |  |
| gatewayApi.ui.annotations | object | `{}` |  |
| image.digest | string | `""` |  |
| image.pullPolicy | string | `"IfNotPresent"` |  |
| image.repository | string | `"ghcr.io/tracecathq/tracecat"` |  |
| imagePullSecrets | list | `[]` |  |
| ingress.annotations | object | `{}` |  |
| ingress.api.annotations | object | `{}` |  |
| ingress.className | string | `""` |  |
| ingress.enabled | bool | `true` |  |
| ingress.host | string | `"tracecat.example.com"` |  |
| ingress.mcp.annotations | object | `{}` |  |
| ingress.split | bool | `false` |  |
| ingress.tls | list | `[]` |  |
| ingress.ui.annotations | object | `{}` |  |
| initImage.digest | string | `""` |  |
| initImage.pullPolicy | string | `"IfNotPresent"` |  |
| initImage.repository | string | `"busybox"` |  |
| initImage.tag | string | `"1.36"` |  |
| keda.cooldownPeriod | int | `300` |  |
| keda.enabled | bool | `false` |  |
| keda.pollingInterval | int | `30` |  |
| litellm.baseUrl | string | `""` |  |
| litellm.enabled | bool | `true` |  |
| litellm.numWorkers | int | `2` |  |
| litellm.port | int | `4000` |  |
| litellm.replicas | int | `1` |  |
| litellm.resources.limits.cpu | string | `"4000m"` |  |
| litellm.resources.limits.memory | string | `"8192Mi"` |  |
| litellm.resources.requests.cpu | string | `"4000m"` |  |
| litellm.resources.requests.memory | string | `"8192Mi"` |  |
| litellm.serviceAccount.annotations | object | `{}` |  |
| litellm.serviceAccount.create | bool | `false` |  |
| litellm.serviceAccount.name | string | `""` |  |
| mcp.enabled | bool | `false` |  |
| mcp.port | int | `8099` |  |
| mcp.replicas | int | `2` |  |
| mcp.resources.limits.cpu | string | `"1000m"` |  |
| mcp.resources.limits.memory | string | `"1024Mi"` |  |
| mcp.resources.requests.cpu | string | `"1000m"` |  |
| mcp.resources.requests.memory | string | `"1024Mi"` |  |
| metrics.cnpg.enabled | bool | `false` |  |
| metrics.redis.additionalLabels | object | `{}` |  |
| metrics.redis.enabled | bool | `false` |  |
| metrics.redis.interval | string | `""` |  |
| metrics.redis.path | string | `"/metrics"` |  |
| metrics.redis.scrapeTimeout | string | `""` |  |
| metrics.serviceMonitor.additionalLabels | object | `{}` |  |
| metrics.serviceMonitor.interval | string | `"30s"` |  |
| metrics.serviceMonitor.scrapeTimeout | string | `""` |  |
| metrics.temporal.additionalLabels | object | `{}` |  |
| metrics.temporal.enabled | bool | `false` |  |
| metrics.temporal.interval | string | `""` |  |
| metrics.temporal.path | string | `"/metrics"` |  |
| metrics.temporal.scrapeTimeout | string | `""` |  |
| metrics.tracecat.components.agentExecutor | bool | `true` |  |
| metrics.tracecat.components.agentWorker | bool | `true` |  |
| metrics.tracecat.components.api | bool | `true` |  |
| metrics.tracecat.components.executor | bool | `true` |  |
| metrics.tracecat.components.mcp | bool | `false` |  |
| metrics.tracecat.components.worker | bool | `true` |  |
| metrics.tracecat.enabled | bool | `false` |  |
| metrics.tracecat.path | string | `"/metrics"` |  |
| metrics.tracecat.port | int | `9000` |  |
| metrics.tracecat.scrape | bool | `true` |  |
| metrics.tracecat.serviceMonitor.additionalLabels | object | `{}` |  |
| metrics.tracecat.serviceMonitor.enabled | bool | `false` |  |
| metrics.tracecat.serviceMonitor.interval | string | `""` |  |
| metrics.tracecat.serviceMonitor.scrapeTimeout | string | `""` |  |
| migrations.ttlSecondsAfterFinished | int | `2592000` |  |
| networkPolicy.allowExternalHttps | bool | `true` |  |
| networkPolicy.enabled | bool | `true` |  |
| networkPolicy.extraEgress | list | `[]` |  |
| networkPolicy.ingressControllerNamespaceSelector | object | `{}` |  |
| networkPolicy.metricsScrapeFrom | list | `[]` |  |
| podAnnotations | object | `{}` |  |
| podDisruptionBudget.enabled | bool | `true` |  |
| podDisruptionBudget.maxUnavailable | string | `""` |  |
| podDisruptionBudget.minAvailable | int | `1` |  |
| redis.auth.enabled | bool | `false` |  |
| redis.auth.metrics | bool | `false` |  |
| redis.enabled | bool | `true` |  |
| redis.metrics.enabled | bool | `false` |  |
| redis.persistence.enabled | bool | `true` |  |
| redis.persistence.size | string | `"2Gi"` |  |
| reloader.enabled | bool | `false` |  |
| revisionHistoryLimit | int | `3` |  |
| rustfs.config.rustfs.console_enable | string | `"false"` |  |
| rustfs.config.rustfs.log_level | string | `"warn"` |  |
| rustfs.config.rustfs.log_rotation.keep_files | int | `3` |  |
| rustfs.config.rustfs.log_rotation.size | int | `100` |  |
| rustfs.config.rustfs.log_rotation.time | string | `"day"` |  |
| rustfs.config.rustfs.obs_environment | string | `"production"` |  |
| rustfs.enabled | bool | `true` |  |
| rustfs.ingress.enabled | bool | `false` |  |
| rustfs.mode.distributed.enabled | bool | `false` |  |
| rustfs.mode.standalone.enabled | bool | `true` |  |
| rustfs.replicaCount | int | `1` |  |
| rustfs.secret.existingSecret | string | `"tracecat-s3"` |  |
| rustfs.storageclass.dataStorageSize | string | `"5Gi"` |  |
| rustfs.storageclass.logStorageSize | string | `"1Gi"` |  |
| rustfs.storageclass.name | string | `"local-path"` |  |
| scheduling.affinity | object | `{}` |  |
| scheduling.architecture | string | `""` |  |
| scheduling.nodeSelector | object | `{}` |  |
| scheduling.podAntiAffinity.enabled | bool | `true` |  |
| scheduling.podAntiAffinity.topologyKey | string | `"kubernetes.io/hostname"` |  |
| scheduling.tolerations | list | `[]` |  |
| scheduling.topologySpreadConstraints | list | `[]` |  |
| secrets.create.postgres.enabled | bool | `false` |  |
| secrets.create.postgres.name | string | `"tracecat-postgres-credentials"` |  |
| secrets.create.postgres.password | string | `""` |  |
| secrets.create.postgres.username | string | `""` |  |
| secrets.create.redis.enabled | bool | `false` |  |
| secrets.create.redis.name | string | `"tracecat-redis-credentials"` |  |
| secrets.create.redis.url | string | `""` |  |
| secrets.create.tracecat.dbEncryptionKey | string | `""` |  |
| secrets.create.tracecat.enabled | bool | `false` |  |
| secrets.create.tracecat.name | string | `"tracecat-secrets"` |  |
| secrets.create.tracecat.serviceKey | string | `""` |  |
| secrets.create.tracecat.signingSecret | string | `""` |  |
| secrets.create.tracecat.userAuthSecret | string | `""` |  |
| secrets.existingSecret | string | `"tracecat-secrets"` |  |
| securityContext.fsGroup | int | `1001` |  |
| securityContext.runAsGroup | int | `1001` |  |
| securityContext.runAsNonRoot | bool | `true` |  |
| securityContext.runAsUser | int | `1001` |  |
| securityContext.seccompProfile.type | string | `"RuntimeDefault"` |  |
| serviceAccount.annotations | object | `{}` |  |
| serviceAccount.automountServiceAccountToken | bool | `false` |  |
| serviceAccount.create | bool | `true` |  |
| serviceAccount.name | string | `""` |  |
| temporal.admintools.image.tag | string | `"1.31.1"` |  |
| temporal.clusterQueue | string | `"tracecat-task-queue"` |  |
| temporal.enabled | bool | `true` |  |
| temporal.schema.useHelmHooks | bool | `false` |  |
| temporal.server.config.namespaces.create | bool | `true` |  |
| temporal.server.config.namespaces.namespace[0].name | string | `"default"` |  |
| temporal.server.config.namespaces.namespace[0].retention | string | `"720h"` |  |
| temporal.server.config.persistence.datastores.default.sql.connectAddr | string | `"tracecat-pg-temporal-rw:5432"` |  |
| temporal.server.config.persistence.datastores.default.sql.connectProtocol | string | `"tcp"` |  |
| temporal.server.config.persistence.datastores.default.sql.createDatabase | bool | `true` |  |
| temporal.server.config.persistence.datastores.default.sql.databaseName | string | `"temporal"` |  |
| temporal.server.config.persistence.datastores.default.sql.existingSecret | string | `"tracecat-pg-temporal-app"` |  |
| temporal.server.config.persistence.datastores.default.sql.manageSchema | bool | `true` |  |
| temporal.server.config.persistence.datastores.default.sql.maxConns | int | `20` |  |
| temporal.server.config.persistence.datastores.default.sql.maxIdleConns | int | `10` |  |
| temporal.server.config.persistence.datastores.default.sql.pluginName | string | `"postgres12_pgx"` |  |
| temporal.server.config.persistence.datastores.default.sql.secretKey | string | `"password"` |  |
| temporal.server.config.persistence.datastores.default.sql.user | string | `"temporal"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.connectAddr | string | `"tracecat-pg-temporal-rw:5432"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.connectProtocol | string | `"tcp"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.createDatabase | bool | `true` |  |
| temporal.server.config.persistence.datastores.visibility.sql.databaseName | string | `"temporal_visibility"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.existingSecret | string | `"tracecat-pg-temporal-app"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.manageSchema | bool | `true` |  |
| temporal.server.config.persistence.datastores.visibility.sql.maxConns | int | `20` |  |
| temporal.server.config.persistence.datastores.visibility.sql.maxIdleConns | int | `10` |  |
| temporal.server.config.persistence.datastores.visibility.sql.pluginName | string | `"postgres12_pgx"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.secretKey | string | `"password"` |  |
| temporal.server.config.persistence.datastores.visibility.sql.user | string | `"temporal"` |  |
| temporal.server.config.persistence.defaultStore | string | `"default"` |  |
| temporal.server.config.persistence.numHistoryShards | int | `512` |  |
| temporal.server.config.persistence.visibilityStore | string | `"visibility"` |  |
| temporal.server.image.tag | string | `"1.31.1"` |  |
| temporal.server.replicaCount | int | `1` |  |
| temporal.web.additionalEnvSecretName | string | `""` |  |
| temporal.web.enabled | bool | `false` |  |
| temporal.web.image.tag | string | `"2.51.0"` |  |
| tracecat.agentFs.archiveCacheMaxBytes | string | `""` |  |
| tracecat.allowOrigins | string | `""` |  |
| tracecat.appEnv | string | `"production"` |  |
| tracecat.auth.allowedDomains | string | `""` |  |
| tracecat.auth.minPasswordLength | int | `16` |  |
| tracecat.auth.superadminEmail | string | `""` |  |
| tracecat.auth.types | string | `"basic"` |  |
| tracecat.blobStorage.buckets.agent | string | `""` |  |
| tracecat.blobStorage.buckets.attachments | string | `""` |  |
| tracecat.blobStorage.buckets.registry | string | `""` |  |
| tracecat.blobStorage.buckets.workflow | string | `""` |  |
| tracecat.blobStorage.endpoint | string | `""` |  |
| tracecat.blobStorage.maxAttempts | string | `""` |  |
| tracecat.executorTokenTtlSeconds | string | `""` |  |
| tracecat.externalization.collectionManifestsEnabled | string | `""` |  |
| tracecat.externalization.resultEnabled | string | `""` |  |
| tracecat.externalization.resultThresholdBytes | string | `""` |  |
| tracecat.localRepository.enabled | string | `""` |  |
| tracecat.localRepository.path | string | `""` |  |
| tracecat.logLevel | string | `"INFO"` |  |
| tracecat.mcp.fileTransferUrlExpirySeconds | int | `300` |  |
| tracecat.mcp.maxInputSizeBytes | int | `524288` |  |
| tracecat.mcp.rateLimitBurst | int | `10` |  |
| tracecat.mcp.rateLimitRps | float | `2` |  |
| tracecat.mcp.startupMaxAttempts | int | `3` |  |
| tracecat.mcp.startupRetryDelaySeconds | int | `2` |  |
| tracecat.mcp.toolTimeoutSeconds | int | `120` |  |
| tracecat.oauth.clientId | string | `""` |  |
| tracecat.oauth.clientSecret | string | `""` |  |
| tracecat.oauth.existingSecret | string | `""` |  |
| tracecat.oauth.existingSecretKey | string | `"clientSecret"` |  |
| tracecat.oidc.clientId | string | `""` |  |
| tracecat.oidc.clientSecret | string | `""` |  |
| tracecat.oidc.existingSecret | string | `""` |  |
| tracecat.oidc.existingSecretKey | string | `"clientSecret"` |  |
| tracecat.oidc.issuer | string | `""` |  |
| tracecat.oidc.scopes | string | `""` |  |
| tracecat.registrySync.builtinUseInstalledSitePackages | bool | `true` |  |
| tracecat.saml.acceptedTimeDiff | string | `""` |  |
| tracecat.saml.allowUnsolicited | string | `"false"` |  |
| tracecat.saml.authnRequestsSigned | string | `"false"` |  |
| tracecat.saml.caCerts | string | `""` |  |
| tracecat.saml.enabled | bool | `false` |  |
| tracecat.saml.idpMetadataUrl | string | `""` |  |
| tracecat.saml.publicAcsUrl | string | `""` |  |
| tracecat.saml.verifySslEntity | string | `"true"` |  |
| tracecat.saml.verifySslMetadata | string | `"true"` |  |
| tracecat.sandbox.disableNsjail | bool | `true` |  |
| tracecat.sentryDsn | string | `""` |  |
| tracecat.temporal.adminToolsImage | string | `"temporalio/admin-tools:1.31.1"` |  |
| tracecat.temporal.payloadEncryption.cacheMaxItems | string | `"128"` |  |
| tracecat.temporal.payloadEncryption.cacheTtlSeconds | string | `"3600"` |  |
| tracecat.temporal.payloadEncryption.enabled | bool | `false` |  |
| tracecat.temporal.payloadEncryption.existingSecret | string | `""` |  |
| tracecat.temporal.payloadEncryption.existingSecretKey | string | `"keyring"` |  |
| tracecat.temporal.payloadEncryption.keyring | string | `""` |  |
| tracecat.temporal.payloadEncryption.keyringArn | string | `""` |  |
| tracecat.temporal.searchAttributes.TracecatAlias | string | `"Keyword"` |  |
| tracecat.temporal.searchAttributes.TracecatExecutionType | string | `"Keyword"` |  |
| tracecat.temporal.searchAttributes.TracecatTriggerType | string | `"Keyword"` |  |
| tracecat.temporal.searchAttributes.TracecatTriggeredByUserId | string | `"Keyword"` |  |
| tracecat.temporal.searchAttributes.TracecatWorkspaceId | string | `"Keyword"` |  |
| tracecat.workflowArtifactRetentionDays | string | `""` |  |
| ui.replicas | int | `1` |  |
| ui.resources.limits.cpu | string | `"500m"` |  |
| ui.resources.limits.memory | string | `"1024Mi"` |  |
| ui.resources.requests.cpu | string | `"500m"` |  |
| ui.resources.requests.memory | string | `"512Mi"` |  |
| uiImage.digest | string | `""` |  |
| uiImage.pullPolicy | string | `"IfNotPresent"` |  |
| uiImage.repository | string | `"ghcr.io/tracecathq/tracecat-ui"` |  |
| urls.publicApi | string | `""` |  |
| urls.publicApp | string | `""` |  |
| urls.publicMcp | string | `""` |  |
| urls.publicS3 | string | `""` |  |
| virtualService.apiVersion | string | `"networking.istio.io/v1beta1"` |  |
| virtualService.enabled | bool | `false` |  |
| virtualService.temporal.configs | list | `[]` |  |
| virtualService.temporal.enabled | bool | `false` |  |
| virtualService.tracecat.configs | list | `[]` |  |
| virtualService.tracecat.enabled | bool | `true` |  |
| virtualService.webhooks.configs | list | `[]` |  |
| virtualService.webhooks.enabled | bool | `false` |  |
| virtualService.webhooks.timeout | string | `"5s"` |  |
| worker.contextCompression.enabled | bool | `false` |  |
| worker.contextCompression.thresholdKb | int | `16` |  |
| worker.replicas | int | `4` |  |
| worker.resources.limits.cpu | string | `"2000m"` |  |
| worker.resources.limits.memory | string | `"2048Mi"` |  |
| worker.resources.requests.cpu | string | `"2000m"` |  |
| worker.resources.requests.memory | string | `"2048Mi"` |  |
