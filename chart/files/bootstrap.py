"""Reconcile declared workflows and secrets into a Tracecat workspace.

Run by the bootstrap Job (templates/bootstrap-job.yaml) inside the Tracecat
backend image, with the same environment as the API. It talks to the database
through Tracecat's own services (no REST API, no user token needed):

- workflows: every *.yaml / *.yml / *.json file under BOOTSTRAP_WORKFLOWS_DIR is
  a Git-sync style workflow document (RemoteWorkflowDefinition: id, alias,
  folder_path, tags, webhook, case_trigger, definition) plus two extensions:
  `status` (online|offline, applied to the workflow) and `schedules[].inputs`
  (schedule trigger inputs, which Git sync does not carry). Workflows are
  overwritten by id, schedules are replaced only when they differ.
- secrets: BOOTSTRAP_SECRETS_FILE lists workspace secrets; each key names the
  env var holding its value (injected from values or Kubernetes Secrets).
  Secrets are created or updated in place, never deleted.
- agent: BOOTSTRAP_AGENT_FILE lists the organization's custom LLM providers
  (OpenAI-compatible endpoints, matched by display name) and, optionally, the
  default model. Providers are created or updated in place, their models are
  discovered from the endpoint, and nothing is ever deleted. It also lists
  workspace skills (file trees under BOOTSTRAP_SKILLS_DIR, published when their
  content changes) and agent presets (matched by slug, created or updated).
- settings: BOOTSTRAP_SETTINGS_FILE carries workspace variables, lookup tables
  (columns added, rows upserted on the index column), the audit webhook of the
  organization and its custom actions repository. Nothing is ever deleted.

Idempotent: a re-run with the same inputs changes nothing but the workflow
definition version. Exits non-zero on any failure so the Job retries.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select

from tracecat.agent.provider.schemas import (
    AgentCustomProviderCreate,
    AgentCustomProviderUpdate,
)
from tracecat.agent.provider.service import AgentCustomProviderService
from tracecat.agent.preset.schemas import (
    AgentPresetCreate,
    AgentPresetSkillBindingBase,
    AgentPresetUpdate,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.service import AgentManagementService
from tracecat.agent.skill.library.service import SkillLibraryService
from tracecat.agent.skill.schemas import SkillUpload, SkillUploadFile
from tracecat.agent.skill.service import SkillService
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    SkillBlob,
    SkillVersionFile,
    Workflow,
    Workspace,
)
from tracecat.db.rls import set_rls_context_from_role
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.constants import REGISTRY_GIT_SSH_KEY_SECRET_NAME
from tracecat.registry.repositories.schemas import RegistryRepositoryCreate
from tracecat.registry.repositories.service import RegistryReposService
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretCreate, SecretKeyValue, SecretUpdate
from tracecat.secrets.service import SecretsService
from tracecat.settings.schemas import AuditSettingsUpdate, GitSettingsUpdate
from tracecat.settings.service import SettingsService
from tracecat.tables.schemas import TableColumnCreate, TableCreate
from tracecat.tables.service import TablesService
from tracecat.variables.schemas import VariableCreate, VariableUpdate
from tracecat.variables.service import VariablesService
from temporalio.service import RPCError, RPCStatusCode
from tracecat.workflow.schedules import bridge
from tracecat.workflow.schedules.schemas import ScheduleCreate
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workflow.store.import_service import WorkflowImportService
from tracecat.workflow.store.schemas import RemoteWorkflowDefinition

WORKSPACE_NAME = os.environ.get("BOOTSTRAP_WORKSPACE", "Default Workspace")
WORKFLOWS_DIR = Path(os.environ.get("BOOTSTRAP_WORKFLOWS_DIR", "/bootstrap/workflows"))
SECRETS_FILE = Path(os.environ.get("BOOTSTRAP_SECRETS_FILE", "/bootstrap/config/secrets.json"))
AGENT_FILE = Path(os.environ.get("BOOTSTRAP_AGENT_FILE", "/bootstrap/config/agent.json"))
SETTINGS_FILE = Path(os.environ.get("BOOTSTRAP_SETTINGS_FILE", "/bootstrap/config/settings.json"))
SKILLS_DIR = Path(os.environ.get("BOOTSTRAP_SKILLS_DIR", "/bootstrap/skills"))
# A ConfigMap key cannot hold "/": "<skill>__<path with __ for />".
SKILL_KEY_SEP = "__"
WAIT_SECONDS = int(os.environ.get("BOOTSTRAP_WAIT_SECONDS", "600"))
SCHEDULE_FIELDS = ("cron", "every", "offset", "start_at", "end_at", "timeout", "status", "inputs")


def log(msg: str) -> None:
    print(f"[bootstrap] {msg}", flush=True)


def load_workflow_docs() -> list[tuple[str, dict[str, Any]]]:
    if not WORKFLOWS_DIR.is_dir():
        return []
    docs = []
    for path in sorted(WORKFLOWS_DIR.iterdir()):
        # ConfigMap volumes also hold `..data` / `..<timestamp>` entries.
        if path.suffix not in (".yaml", ".yml", ".json") or path.name.startswith(".."):
            continue
        doc = yaml.safe_load(path.read_text())
        if not isinstance(doc, dict):
            raise ValueError(f"{path.name}: expected a mapping")
        docs.append((path.name, doc))
    return docs


def load_secret_specs() -> list[dict[str, Any]]:
    if not SECRETS_FILE.is_file():
        return []
    return json.loads(SECRETS_FILE.read_text())


def load_agent_spec() -> dict[str, Any]:
    if not AGENT_FILE.is_file():
        return {}
    return json.loads(AGENT_FILE.read_text())


def load_settings_spec() -> dict[str, Any]:
    if not SETTINGS_FILE.is_file():
        return {}
    return json.loads(SETTINGS_FILE.read_text())


def env_value(name: str, what: str) -> str:
    value = os.environ.get(name)
    if value is None:
        raise RuntimeError(f"{what}: env {name} is unset")
    return value


def load_skill_trees() -> dict[str, dict[str, bytes]]:
    """Skill name -> {path in the skill: content}, from the flat files of SKILLS_DIR."""
    trees: dict[str, dict[str, bytes]] = {}
    if not SKILLS_DIR.is_dir():
        return trees
    for path in sorted(SKILLS_DIR.iterdir()):
        if path.name.startswith("..") or not path.is_file() or SKILL_KEY_SEP not in path.name:
            continue
        name, _, rest = path.name.partition(SKILL_KEY_SEP)
        trees.setdefault(name, {})[rest.replace(SKILL_KEY_SEP, "/")] = path.read_bytes()
    for name, files in trees.items():
        if "SKILL.md" not in files:
            raise ValueError(f"skill {name}: no SKILL.md")
    return trees


async def resolve_role() -> Role:
    """Wait for the migrations and the API startup (which seeds the default
    workspace), then build a platform-superuser service role for the workspace."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            async with get_async_session_bypass_rls_context_manager() as session:
                ws = (
                    await session.execute(
                        select(Workspace)
                        .where(Workspace.name == WORKSPACE_NAME)
                        .order_by(Workspace.created_at)
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if ws is not None:
                break
            reason = f"workspace {WORKSPACE_NAME!r} not found yet"
        except Exception as e:  # DB not ready / tables not migrated yet
            reason = f"database not ready: {e.__class__.__name__}: {e}"
        if time.monotonic() > deadline:
            raise RuntimeError(f"gave up after {WAIT_SECONDS}s: {reason}")
        log(f"waiting: {reason}")
        await asyncio.sleep(10)
    log(f"workspace {ws.name!r} id={ws.id} org={ws.organization_id}")
    return Role(
        type="service",
        service_id="tracecat-bootstrap",
        organization_id=ws.organization_id,
        workspace_id=ws.id,
        is_platform_superuser=True,
        scopes=frozenset({"*"}),
    )


async def import_workflows(role: Role, docs: list[tuple[str, dict[str, Any]]]) -> None:
    remotes: list[RemoteWorkflowDefinition] = []
    extras: list[tuple[str, str | None, list[dict[str, Any]] | None]] = []
    for name, doc in docs:
        doc = dict(doc)
        status = doc.pop("status", None)
        schedules = doc.pop("schedules", None)
        remote = RemoteWorkflowDefinition.model_validate(doc)
        remotes.append(remote)
        extras.append((remote.id, status, schedules))
        log(f"workflow {remote.id} ({remote.definition.title}) <- {name}")

    async with get_async_session_bypass_rls_context_manager() as session:
        await set_rls_context_from_role(session, role)
        result = await WorkflowImportService(session=session, role=role).import_workflows_atomic(
            remotes, commit_sha="helm-bootstrap", sync_schedules=False
        )
    if not result.success:
        for d in result.diagnostics:
            log(f"ERROR {d.workflow_path} [{d.error_type}] {d.message} {d.details}")
        raise RuntimeError(result.message)
    log(result.message)

    for wf_id, status, schedules in extras:
        await apply_status_and_schedules(role, wf_id, status, schedules)
    await drain_after_commit_tasks()
    await ensure_temporal_schedules(
        role, [wf_id for wf_id, _, schedules in extras if schedules is not None]
    )


def _normalize(params: ScheduleCreate) -> dict[str, Any]:
    data = params.model_dump(include=set(SCHEDULE_FIELDS))
    data["inputs"] = data.get("inputs") or {}
    data["timeout"] = data.get("timeout") or 0
    return data


async def apply_status_and_schedules(
    role: Role, wf_id: str, status: str | None, schedules: list[dict[str, Any]] | None
) -> None:
    wf_uuid = WorkflowUUID.new(wf_id)
    async with get_async_session_bypass_rls_context_manager() as session:
        await set_rls_context_from_role(session, role)
        if status is not None:
            workflow = await session.scalar(
                select(Workflow).where(
                    Workflow.workspace_id == role.workspace_id, Workflow.id == wf_uuid
                )
            )
            if workflow is None:
                raise RuntimeError(f"workflow {wf_id} missing after import")
            if workflow.status != status:
                workflow.status = status
                session.add(workflow)
                log(f"workflow {wf_id} status -> {status}")
        # schedules absent = leave the workflow's schedules alone; [] = remove all.
        if schedules is not None:
            desired = [ScheduleCreate(workflow_id=wf_uuid, **s) for s in schedules]
            service = WorkflowSchedulesService(session=session, role=role)
            existing = await service.list_schedules(workflow_id=wf_uuid)
            current = sorted(
                (
                    _normalize(
                        ScheduleCreate(
                            workflow_id=wf_uuid,
                            **{f: getattr(s, f) for f in SCHEDULE_FIELDS if f != "timeout"},
                            timeout=s.timeout or 0,
                        )
                    )
                    for s in existing
                ),
                key=repr,
            )
            wanted = sorted((_normalize(p) for p in desired), key=repr)
            if current != wanted:
                await service.replace_schedules(wf_uuid, desired, commit=False)
                log(f"workflow {wf_id} schedules replaced ({len(desired)})")
        await session.commit()


async def drain_after_commit_tasks(timeout: float = 60) -> None:
    """Wait for the fire-and-forget after-commit callbacks (Temporal schedule
    create/delete). The service schedules them as loop tasks; exiting right after
    the last commit would cancel them and leave schedules in the DB only."""
    me = asyncio.current_task()
    await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


async def ensure_temporal_schedules(role: Role, wf_ids: list[str]) -> None:
    """Create the Temporal schedule of any DB schedule that lacks one (e.g. a
    callback lost by an earlier run), since the DB diff alone would skip it."""
    async with get_async_session_bypass_rls_context_manager() as session:
        await set_rls_context_from_role(session, role)
        service = WorkflowSchedulesService(session=session, role=role)
        for wf_id in wf_ids:
            wf_uuid = WorkflowUUID.new(wf_id)
            for s in await service.list_schedules(workflow_id=wf_uuid):
                try:
                    await (await bridge._get_handle(s.id)).describe()
                    continue
                except RPCError as e:
                    if e.status != RPCStatusCode.NOT_FOUND:
                        raise
                await bridge.create_schedule(
                    workflow_id=wf_uuid,
                    schedule_id=s.id,
                    cron=s.cron,
                    every=s.every,
                    offset=s.offset,
                    start_at=s.start_at,
                    end_at=s.end_at,
                    timeout=s.timeout,
                    status=s.status,
                    role=role.model_copy(
                        update={
                            "type": "service",
                            "service_id": "tracecat-schedule-runner",
                            "user_id": None,
                        }
                    ),
                )
                log(f"workflow {wf_id} temporal schedule {s.id} recreated")


async def reconcile_secrets(role: Role, specs: list[dict[str, Any]]) -> None:
    for spec in specs:
        name = spec["name"]
        environment = spec.get("environment") or "default"
        keys = []
        for k in spec["keys"]:
            value = os.environ.get(k["env"])
            if value is None:
                raise RuntimeError(f"secret {name}: env {k['env']} for key {k['key']} is unset")
            keys.append(SecretKeyValue(key=k["key"], value=value))
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, role)
            service = SecretsService(session=session, role=role)
            try:
                secret = await service.get_secret_by_name(name, environment=environment)
            except TracecatNotFoundError:
                secret = None
            if secret is None:
                await service.create_secret(
                    SecretCreate(
                        type=spec.get("type", "custom"),
                        name=name,
                        description=spec.get("description"),
                        keys=keys,
                        environment=environment,
                    )
                )
                log(f"secret {name} ({environment}) created")
                continue
            current = {
                kv.key: kv.value.get_secret_value()
                for kv in service.decrypt_keys(secret.encrypted_keys)
            }
            wanted = {kv.key: kv.value.get_secret_value() for kv in keys}
            if current == wanted and secret.description == spec.get("description"):
                log(f"secret {name} ({environment}) unchanged")
                continue
            await service.update_secret(
                secret, SecretUpdate(description=spec.get("description"), keys=keys)
            )
            log(f"secret {name} ({environment}) updated")


async def reconcile_agent(role: Role, spec: dict[str, Any]) -> None:
    """Custom LLM providers of the organization, its default model, then the workspace model subset."""
    # Organization-level objects: the role must not be scoped to a workspace.
    org_role = role.model_copy(update={"workspace_id": None})
    provider_ids: dict[str, Any] = {}
    for p in spec.get("customProviders") or []:
        name = p["name"]
        api_key = None
        if p.get("apiKeyEnv"):
            api_key = os.environ.get(p["apiKeyEnv"])
            if api_key is None:
                raise RuntimeError(f"agent provider {name}: env {p['apiKeyEnv']} is unset")
        fields = {
            "display_name": name,
            "base_url": p["baseUrl"],
            "passthrough": bool(p.get("passthrough", False)),
            "api_key_header": p.get("apiKeyHeader") or None,
            "api_key": api_key,
        }
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, org_role)
            service = AgentCustomProviderService(session=session, role=org_role)
            existing = (
                await session.execute(
                    select(AgentCustomProvider)
                    .where(
                        AgentCustomProvider.organization_id == org_role.organization_id,
                        AgentCustomProvider.display_name == name,
                    )
                    .order_by(AgentCustomProvider.created_at)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is None:
                provider_id = (
                    await service.create_provider(AgentCustomProviderCreate(**fields))
                ).id
                log(f"agent provider {name} created")
            else:
                provider_id = existing.id
                await service.update_provider(provider_id, AgentCustomProviderUpdate(**fields))
                log(f"agent provider {name} updated")
            if p.get("discoverModels", True):
                await service.refresh_provider_catalog(provider_id)
            models = (
                await session.execute(
                    select(AgentCatalog.model_name).where(
                        AgentCatalog.custom_provider_id == provider_id
                    )
                )
            ).scalars().all()
            log(f"agent provider {name}: models {sorted(models)}")
        provider_ids[name] = provider_id

    default = spec.get("defaultModel") or {}
    if default.get("model"):
        provider_id = provider_ids.get(default.get("provider"))
        if provider_id is None:
            raise RuntimeError(
                f"agent default model: provider {default.get('provider')!r} is not declared in customProviders"
            )
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, org_role)
            catalog_id = (
                await session.execute(
                    select(AgentCatalog.id).where(
                        AgentCatalog.custom_provider_id == provider_id,
                        AgentCatalog.model_name == default["model"],
                    )
                )
            ).scalar_one_or_none()
            if catalog_id is None:
                raise RuntimeError(
                    f"agent default model: {default['model']!r} is not served by {default['provider']!r}"
                )
            await AgentManagementService(session, role=org_role).set_default_model(catalog_id)
        log(f"agent default model: {default['model']} ({default['provider']})")

    # Models offered in the bootstrap workspace: absent leaves it alone, [] inherits every org model.
    if spec.get("workspaceModels") is not None:
        from tracecat.agent.access.schemas import WorkspaceAgentModelAccessUpdate
        from tracecat.agent.access.service import AgentModelAccessService

        wanted = spec["workspaceModels"]
        catalog_ids = []
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, org_role)
            for m in wanted:
                provider_id = provider_ids.get(m.get("provider"))
                if provider_id is None:
                    raise RuntimeError(
                        f"workspace models: provider {m.get('provider')!r} is not declared in customProviders"
                    )
                catalog_id = (
                    await session.execute(
                        select(AgentCatalog.id).where(
                            AgentCatalog.custom_provider_id == provider_id,
                            AgentCatalog.model_name == m["model"],
                        )
                    )
                ).scalar_one_or_none()
                if catalog_id is None:
                    raise RuntimeError(f"workspace models: {m['model']!r} is not served by {m['provider']!r}")
                catalog_ids.append(catalog_id)
            service = AgentModelAccessService(session, role=org_role)
            await service.set_workspace_model_access(
                role.workspace_id,
                WorkspaceAgentModelAccessUpdate(inherit_all=not catalog_ids, catalog_ids=catalog_ids),
            )
        names = ", ".join(m["model"] for m in wanted) or "every organization model"
        log(f"agent workspace models: {names}")


async def reconcile_variables(role: Role, variables: list[dict[str, Any]]) -> None:
    """Workspace variables, matched by name and environment."""
    for v in variables:
        name, environment = v["name"], v.get("environment") or "default"
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, role)
            service = VariablesService(session=session, role=role)
            try:
                existing = await service.get_variable_by_name(name, environment=environment)
            except TracecatNotFoundError:
                existing = None
            if existing is None:
                await service.create_variable(
                    VariableCreate(
                        name=name,
                        description=v.get("description"),
                        values=v["values"],
                        environment=environment,
                    )
                )
                log(f"variable {name} ({environment}) created")
            elif existing.values == v["values"] and existing.description == v.get("description"):
                log(f"variable {name} ({environment}) unchanged")
            else:
                await service.update_variable(
                    existing,
                    VariableUpdate(description=v.get("description"), values=v["values"]),
                )
                log(f"variable {name} ({environment}) updated")


async def reconcile_tables(role: Role, tables: list[dict[str, Any]]) -> None:
    """Lookup tables: created, missing columns added, rows upserted on the index column."""
    for spec in tables:
        name = spec["name"]
        columns = spec.get("columns") or []
        index = spec.get("index")
        rows = spec.get("rows") or []
        if rows and not index:
            raise RuntimeError(f"table {name}: rows need an `index` column to be upserted")
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, role)
            service = TablesService(session=session, role=role)
            try:
                table = await service.get_table_by_name(name)
            except TracecatNotFoundError:
                table = None
            if table is None:
                table = await service.create_table(
                    TableCreate(name=name, columns=[TableColumnCreate(**c) for c in columns])
                )
                log(f"table {name} created ({len(columns)} column(s))")
            else:
                have = {c.name for c in table.columns}
                for c in columns:
                    if c["name"] not in have:
                        await service.create_column(table, TableColumnCreate(**c))
                        log(f"table {name}: column {c['name']} added")
                table = await service.get_table_by_name(name)
            if index and index not in await service.get_index(table):
                await service.create_unique_index(table, index)
            for start in range(0, len(rows), 500):
                await service.batch_insert_rows(table, rows[start : start + 500], upsert=True)
            if rows:
                await session.commit()
            log(f"table {name}: {len(rows)} row(s) upserted")


async def reconcile_audit(role: Role, audit: dict[str, Any]) -> None:
    """Audit webhook of the organization."""
    org_role = role.model_copy(update={"workspace_id": None})
    headers = {
        h["name"]: env_value(h["env"], f"audit header {h['name']}") if h.get("env") else h["value"]
        for h in audit.get("headers") or []
    }
    fields: dict[str, Any] = {"audit_webhook_url": audit["url"]}
    if headers:
        fields["audit_webhook_custom_headers"] = headers
    if audit.get("payload"):
        fields["audit_webhook_custom_payload"] = audit["payload"]
    if audit.get("payloadAttribute"):
        fields["audit_webhook_payload_attribute"] = audit["payloadAttribute"]
    if "verifySsl" in audit:
        fields["audit_webhook_verify_ssl"] = bool(audit["verifySsl"])
    async with get_async_session_bypass_rls_context_manager() as session:
        await set_rls_context_from_role(session, org_role)
        await SettingsService(session, role=org_role).update_audit_settings(
            AuditSettingsUpdate(**fields)
        )
    log(f"audit webhook set ({len(headers)} header(s))")


async def reconcile_registry(role: Role, registry: dict[str, Any]) -> None:
    """Custom actions repository of the organization: settings, SSH key, repository, sync."""
    org_role = role.model_copy(update={"workspace_id": None})
    origin = registry["repoUrl"]
    git: dict[str, Any] = {"git_repo_url": origin}
    if registry.get("packageName"):
        git["git_repo_package_name"] = registry["packageName"]
    if registry.get("allowedDomains"):
        git["git_allowed_domains"] = registry["allowedDomains"]
    async with get_async_session_bypass_rls_context_manager() as session:
        await set_rls_context_from_role(session, org_role)
        await SettingsService(session, role=org_role).update_git_settings(GitSettingsUpdate(**git))
        if registry.get("sshKeyEnv"):
            key = SecretKeyValue(
                key="PRIVATE_KEY",
                value=env_value(registry["sshKeyEnv"], "registry SSH key"),
            )
            secrets = SecretsService(session=session, role=org_role)
            try:
                current = await secrets.get_registry_ssh_key_secret()
            except TracecatNotFoundError:
                current = None
            def plain(v: Any) -> str:
                return v.get_secret_value() if hasattr(v, "get_secret_value") else str(v)

            # SSH key secrets are write-once: keep an identical key, replace a different one.
            if current is not None:
                stored = secrets.decrypt_keys(current.encrypted_keys)
                if [plain(k.value) for k in stored if k.key == "PRIVATE_KEY"] == [plain(key.value)]:
                    log("registry SSH key unchanged")
                else:
                    await secrets.delete_org_secret(current)
                    current = None
                    log("registry SSH key replaced")
            if current is None:
                await secrets.create_org_secret(
                    SecretCreate(
                        type=SecretType.SSH_KEY,
                        name=REGISTRY_GIT_SSH_KEY_SECRET_NAME,
                        keys=[key],
                    )
                )
                log("registry SSH key created")
        repos = RegistryReposService(session, role=org_role)
        repository = await repos.get_repository(origin)
        if repository is None:
            repository = await repos.create_repository(RegistryRepositoryCreate(origin=origin))
            log(f"registry repository {origin} created")
        if registry.get("sync", True):
            await repos.sync_repository(repository)
            log(f"registry repository {origin} synced")


async def reconcile_skills(role: Role, trees: dict[str, dict[str, bytes]]) -> dict[str, Any]:
    """Workspace skills: created, or republished when a file differs. Returns name -> id."""
    ids: dict[str, Any] = {}
    for name, files in trees.items():
        wanted = {path: hashlib.sha256(content).hexdigest() for path, content in files.items()}
        upload = SkillUpload(
            name=name,
            files=[
                SkillUploadFile(path=path, content_base64=base64.b64encode(content).decode())
                for path, content in sorted(files.items())
            ],
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, role)
            service = SkillService(session=session, role=role)
            skill = await service.get_skill_by_identifier(name)
            if skill is None:
                skill_id = (await service.upload_skill(upload)).id
                await service.publish_skill(skill_id)
                log(f"skill {name} created ({len(files)} file(s))")
            else:
                skill_id = skill.id
                current: dict[str, str] = {}
                if skill.current_version_id is not None:
                    rows = await session.execute(
                        select(SkillVersionFile.path, SkillBlob.sha256)
                        .join(SkillBlob, SkillBlob.id == SkillVersionFile.blob_id)
                        .where(SkillVersionFile.skill_version_id == skill.current_version_id)
                    )
                    current = {path: sha for path, sha in rows.all()}
                if current == wanted:
                    log(f"skill {name} unchanged")
                else:
                    await service.replace_skill_draft(skill_id=skill_id, params=upload)
                    await service.publish_skill(skill_id)
                    log(f"skill {name} published ({len(files)} file(s))")
        ids[name] = skill_id
    return ids


async def reconcile_presets(
    role: Role, presets: list[dict[str, Any]], skill_ids: dict[str, Any]
) -> None:
    """Agent presets of the workspace, matched by slug."""
    for p in presets:
        slug = p["slug"]
        async with get_async_session_bypass_rls_context_manager() as session:
            await set_rls_context_from_role(session, role)
            fields: dict[str, Any] = {
                "name": p["name"],
                "description": p.get("description"),
                "instructions": p.get("instructions"),
                "use_in_chat": bool(p.get("useInChat", True)),
                "actions": p.get("actions") or [],
                "tool_approvals": p.get("toolApprovals") or {},
                "library_skills": p.get("librarySkills") or [],
                "enable_thinking": bool(p.get("enableThinking", True)),
                "enable_internet_access": bool(p.get("enableInternetAccess", False)),
            }
            model = p.get("model") or {}
            if model.get("customProvider"):
                catalog = (
                    await session.execute(
                        select(AgentCatalog)
                        .join(
                            AgentCustomProvider,
                            AgentCustomProvider.id == AgentCatalog.custom_provider_id,
                        )
                        .where(
                            AgentCustomProvider.organization_id == role.organization_id,
                            AgentCustomProvider.display_name == model["customProvider"],
                            AgentCatalog.model_name == model["name"],
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if catalog is None:
                    raise RuntimeError(
                        f"agent preset {slug}: model {model['name']!r} is not served by "
                        f"{model['customProvider']!r}"
                    )
                fields.update(
                    catalog_id=catalog.id,
                    model_name=catalog.model_name,
                    model_provider=catalog.model_provider,
                )
            else:
                fields.update(model_name=model["name"], model_provider=model["provider"])
            if "skills" in p:
                bindings = []
                for name in p["skills"] or []:
                    skill_id = skill_ids.get(name)
                    if skill_id is None:
                        found = await SkillService(session=session, role=role).get_skill_by_identifier(name)
                        if found is None:
                            raise RuntimeError(f"agent preset {slug}: skill {name!r} not found")
                        skill_id = found.id
                    bindings.append(AgentPresetSkillBindingBase(skill_id=skill_id))
                fields["skills"] = bindings
            if fields["library_skills"]:
                # Idempotent: a preset can only bind installed library skills.
                await SkillLibraryService(session, role=role).batch_install(fields["library_skills"])
            service = AgentPresetService(session, role=role)
            existing = await service.get_preset_by_slug(slug)
            if existing is None:
                await service.create_preset(AgentPresetCreate(slug=slug, **fields))
                log(f"agent preset {slug} created")
            else:
                await service.update_preset(existing, AgentPresetUpdate(**fields))
                log(f"agent preset {slug} updated")


async def main() -> int:
    docs = load_workflow_docs()
    specs = load_secret_specs()
    agent = load_agent_spec()
    log(
        f"{len(docs)} workflow(s), {len(specs)} secret(s), "
        f"{len(agent.get('customProviders') or [])} agent provider(s) declared"
    )
    role = await resolve_role()
    ctx_role.set(role)
    # Secrets first: workflows may reference them, and they never fail validation.
    await reconcile_secrets(role, specs)
    if docs:
        await import_workflows(role, docs)
    # Last: an unreachable LLM endpoint must not keep workflows from being imported.
    if agent:
        await reconcile_agent(role, agent)
    settings = load_settings_spec()
    # The repository first: presets and workflows may use its actions.
    if settings.get("registry"):
        await reconcile_registry(role, settings["registry"])
    if settings.get("variables"):
        await reconcile_variables(role, settings["variables"])
    if settings.get("tables"):
        await reconcile_tables(role, settings["tables"])
    if settings.get("audit"):
        await reconcile_audit(role, settings["audit"])
    trees = load_skill_trees()
    presets = agent.get("presets") or []
    if trees or presets:
        log(f"{len(trees)} skill(s), {len(presets)} agent preset(s) declared")
        skill_ids = await reconcile_skills(role, trees)
        await reconcile_presets(role, presets, skill_ids)
    log("done")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as e:
        log(f"FAILED: {e.__class__.__name__}: {e}")
        sys.exit(1)
