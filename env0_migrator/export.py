"""Export a source env0 organization into a portable manifest: projects,
environments, configuration variables, templates, and configuration sets.

Design notes (grounded in the env0 API behavior):

* ``GET /configuration`` MERGES scopes: passing ``organizationId`` alone returns
  GLOBAL (org) vars; adding ``projectId``/``environmentId`` returns those scopes
  merged on top with lower scopes overriding higher ones. To capture only the
  variables *defined at* a given scope (and avoid duplicating inherited ones on
  every child), we filter each response by ``scope`` + ``scopeId``.
* Sensitive variables are never returned in cleartext — the API masks the value
  as 15 asterisks. We null those values out and record them in
  ``secretsToReEnter`` so the operator knows exactly what must be re-supplied in
  the target org.
* Environments carry no top-level ``blueprintId`` and no ``ttl``. Re-deploy info
  lives on ``latestDeploymentLog.blueprint*``; lifespan is ``lifespanEndAt`` +
  ``markedForAutoDestroy``.
* Templates (blueprints) expose VCS/credential material only by *reference*
  (token / ssh-key / installation ids), never secret values. Those references
  point at source-org resources and must be remapped in the target org.
* Configuration sets are enumerated by creation scope (org, then one call per
  project); each set's variables are fetched separately (via ``setId``) and its
  assignments are queried per scope (there is no bulk endpoint) and deduped.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

from . import __version__
from .client import Env0ApiError, Env0Client

logger = logging.getLogger(__name__)

# env0 configuration variable ``type`` is numeric on the wire.
VAR_TYPE = {0: "environment", 1: "terraform"}

_ENV_PAGE_SIZE = 100
_MAX_ENV_PAGES = 1000  # safety backstop against a misbehaving cursor


def _normalize_var(raw: dict[str, Any]) -> dict[str, Any]:
    is_sensitive = bool(raw.get("isSensitive"))
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "scope": raw.get("scope"),
        "scopeId": raw.get("scopeId"),
        "type": VAR_TYPE.get(raw.get("type"), raw.get("type")),
        # Sensitive values come back masked; never persist the mask as a value.
        "value": None if is_sensitive else raw.get("value"),
        "isSensitive": is_sensitive,
        "isReadonly": raw.get("isReadonly"),
        "isRequired": raw.get("isRequired"),
        "isOutput": raw.get("isOutput"),
        "regex": raw.get("regex"),
        "description": raw.get("description"),
        "schema": raw.get("schema"),
    }


def _fetch_scope_vars(
    client: Env0Client,
    org_id: str,
    scope: str,
    scope_id: str | None = None,
    scope_param: str | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"organizationId": org_id}
    if scope_param and scope_id:
        params[scope_param] = scope_id
    raw = client.get("configuration", params) or []
    out: list[dict[str, Any]] = []
    for item in raw:
        if item.get("scope") != scope:
            continue
        if scope_id is not None and item.get("scopeId") != scope_id:
            continue
        out.append(_normalize_var(item))
    return out


def _fetch_all_environments(client: Env0Client, org_id: str) -> list[dict[str, Any]]:
    """List the org's environments, paginating defensively.

    We deliberately do NOT pass ``includeSubEnvironments``: env0 returns HTTP 400
    for it unless ``isActive=true`` is also set, and workflow sub-environments
    must be recreated through their parent workflow's deployment rather than as
    standalone environments. So the export captures workflow *parents* only.
    Without the flag the API uses its ``displayedEnvironments`` scope, which
    returns all non-sub environments (active, inactive, and archived); archived
    ones are filtered out later unless ``--include-archived`` is set.

    Stops when a page returns fewer than a full page OR yields no new ids, so it
    terminates whether ``offset`` is numeric or a cursor.
    """
    seen: dict[str, dict[str, Any]] = {}
    offset = 0
    for _ in range(_MAX_ENV_PAGES):
        page = client.get(
            "environments",
            {
                "organizationId": org_id,
                "limit": _ENV_PAGE_SIZE,
                "offset": offset,
            },
        )
        if not isinstance(page, list):
            logger.warning("Unexpected /environments response shape; stopping paging")
            break
        new = 0
        for env in page:
            env_id = env.get("id")
            if env_id and env_id not in seen:
                seen[env_id] = env
                new += 1
        if len(page) < _ENV_PAGE_SIZE or new == 0:
            break
        offset += _ENV_PAGE_SIZE
    return list(seen.values())


def _project_out(project: dict[str, Any], variables: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": project.get("id"),
        "name": project.get("name"),
        "description": project.get("description"),
        "tags": project.get("tags"),
        "parentProjectId": project.get("parentProjectId"),
        "hierarchy": project.get("hierarchy"),
        "isArchived": project.get("isArchived"),
        "variables": variables,
    }


def _environment_out(env: dict[str, Any], variables: list[dict[str, Any]]) -> dict[str, Any]:
    deployment_log = env.get("latestDeploymentLog") or {}
    return {
        "id": env.get("id"),
        "name": env.get("name"),
        "projectId": env.get("projectId"),
        "workspaceName": env.get("workspaceName"),
        "isRemoteBackend": env.get("isRemoteBackend"),
        "status": env.get("status"),
        "isArchived": env.get("isArchived"),
        "lifespanEndAt": env.get("lifespanEndAt"),
        "markedForAutoDestroy": env.get("markedForAutoDestroy"),
        "requiresApproval": env.get("requiresApproval"),
        "continuousDeployment": env.get("continuousDeployment"),
        "pullRequestPlanDeployments": env.get("pullRequestPlanDeployments"),
        "autoDeployOnPathChangesOnly": env.get("autoDeployOnPathChangesOnly"),
        "k8sNamespace": env.get("k8sNamespace"),
        "terragruntWorkingDirectory": env.get("terragruntWorkingDirectory"),
        "workflowEnvironmentId": env.get("workflowEnvironmentId"),
        # Everything needed to re-deploy the environment fresh in the target org.
        "deployment": {
            "blueprintId": deployment_log.get("blueprintId"),
            "blueprintName": deployment_log.get("blueprintName"),
            "blueprintRepository": deployment_log.get("blueprintRepository"),
            "blueprintRevision": deployment_log.get("blueprintRevision"),
            "blueprintPath": deployment_log.get("blueprintPath"),
            "blueprintType": deployment_log.get("blueprintType"),
        },
        "variables": variables,
    }


def _blueprint_out(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a template (blueprint).

    No secret material is included: env0 exposes VCS/credential material only by
    reference (token / ssh-key / installation ids), so we record those under
    ``references`` for the operator to remap — they point at source-org resources
    that must already exist in the target org.
    """
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "description": raw.get("description"),
        "type": raw.get("type"),
        "repository": raw.get("repository"),
        "revision": raw.get("revision"),
        "path": raw.get("path"),
        "fileName": raw.get("fileName"),
        "helmChartName": raw.get("helmChartName"),
        "isHelmRepository": raw.get("isHelmRepository"),
        "terraformVersion": raw.get("terraformVersion"),
        "opentofuVersion": raw.get("opentofuVersion"),
        "terragruntVersion": raw.get("terragruntVersion"),
        "terragruntTfBinary": raw.get("terragruntTfBinary"),
        "pulumiVersion": raw.get("pulumiVersion"),
        "ansibleVersion": raw.get("ansibleVersion"),
        "isTerragruntRunAll": raw.get("isTerragruntRunAll"),
        "retry": raw.get("retry"),
        "runTestsOnPullRequest": raw.get("runTestsOnPullRequest"),
        "tagPrefix": raw.get("tagPrefix"),
        # Provider-type discriminators; these travel with the credential reference.
        "isGitLab": raw.get("isGitLab"),
        "isGitLabEnterprise": raw.get("isGitLabEnterprise"),
        "isGitHubEnterprise": raw.get("isGitHubEnterprise"),
        "isBitbucketServer": raw.get("isBitbucketServer"),
        "isAzureDevOps": raw.get("isAzureDevOps"),
        # Where the template lives, and which projects it is assigned to.
        "creationScope": raw.get("creationScope"),
        "creationScopeId": raw.get("creationScopeId"),
        "projectIds": raw.get("projectIds"),
        # References into source-org VCS/credentials. Never copyable — the
        # connection/token/key must already exist in the target org; recorded so
        # a future ``apply`` can remap them. No secret values are included.
        "references": {
            "tokenId": raw.get("tokenId"),
            "tokenName": raw.get("tokenName"),
            "githubInstallationId": raw.get("githubInstallationId"),
            "bitbucketClientKey": raw.get("bitbucketClientKey"),
            "vcsConnectionId": raw.get("vcsConnectionId"),
            "sshKeys": raw.get("sshKeys"),
        },
    }


def _export_blueprints(
    client: Env0Client, org_id: str, guard: Callable[..., Any]
) -> list[dict[str, Any]]:
    """List every template in the org. ``GET /blueprints`` is a bare array with
    no pagination (the server walks all pages) and returns both org-level and
    project-scoped templates, each carrying its ``projectIds`` assignments."""
    raw = guard(
        "Failed to list templates",
        lambda: client.get("blueprints", {"organizationId": org_id}) or [],
        [],
    )
    return [_blueprint_out(bp) for bp in raw]


def _set_out(
    raw: dict[str, Any],
    variables: list[dict[str, Any]],
    assignments: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": raw.get("id"),
        "name": raw.get("name"),
        "description": raw.get("description"),
        "creationScope": raw.get("creationScope"),
        "creationScopeId": raw.get("creationScopeId"),
        "variables": variables,
        "assignments": assignments,
    }


def _fetch_set_assignments(
    client: Env0Client,
    org_id: str,
    projects_out: list[dict[str, Any]],
    templates_out: list[dict[str, Any]],
    guard: Callable[..., Any],
) -> dict[str, list[dict[str, Any]]]:
    """Map each set id -> the copyable scopes it is assigned to.

    env0 has no cross-org assignment listing, so we query
    ``/configuration-sets/assignments/{scope}/{scopeId}`` for the org and for
    each project and template. That endpoint also merges in higher-scope
    assignments, so rows are deduped by (setId, scope, scopeId). ENVIRONMENT and
    DEPLOYMENT assignments are written automatically at deploy time (ephemeral)
    and are intentionally not enumerated.
    """
    targets: list[tuple[str, str]] = [("organization", org_id)]
    targets += [("project", p["id"]) for p in projects_out if p.get("id")]
    targets += [("template", t["id"]) for t in templates_out if t.get("id")]

    assignments: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[Any, Any, Any]] = set()
    for scope, scope_id in targets:
        rows = guard(
            f"Failed to read configuration-set assignments for {scope} {scope_id}",
            lambda scope=scope, scope_id=scope_id: client.get(
                f"configuration-sets/assignments/{scope}/{scope_id}"
            )
            or [],
            [],
        )
        for row in rows:
            set_id = row.get("id")
            a_scope = row.get("assignmentScope")
            a_scope_id = row.get("assignmentScopeId")
            key = (set_id, a_scope, a_scope_id)
            # Skip the canonical/creation row (assignmentScopeId "ROOT") and dups.
            if not set_id or not a_scope or a_scope_id == "ROOT" or key in seen:
                continue
            seen.add(key)
            assignments.setdefault(set_id, []).append(
                {"scope": a_scope, "scopeId": a_scope_id}
            )
    return assignments


def _export_configuration_sets(
    client: Env0Client,
    org_id: str,
    projects_out: list[dict[str, Any]],
    templates_out: list[dict[str, Any]],
    guard: Callable[..., Any],
) -> list[dict[str, Any]]:
    """Export configuration-set definitions, their variables, and assignments.

    Sets are enumerated by *creation* scope: org-level in one call, then one call
    per project (there is no single "all sets" endpoint). A set's variables are
    not embedded in the set object, so they are fetched separately as SET-scoped
    variables via ``GET /configuration?setId=``.
    """
    sets_raw: dict[str, dict[str, Any]] = {}

    org_sets = guard(
        "Failed to list organization configuration sets",
        lambda: client.get(
            "configuration-sets", {"scope": "organization", "scopeId": org_id}
        )
        or [],
        [],
    )
    for cs in org_sets:
        if cs.get("id"):
            sets_raw.setdefault(cs["id"], cs)

    for project in projects_out:
        project_id = project.get("id")
        if not project_id:
            continue
        project_sets = guard(
            f"Failed to list configuration sets for project {project_id}",
            lambda pid=project_id: client.get(
                "configuration-sets", {"scope": "project", "scopeId": pid}
            )
            or [],
            [],
        )
        for cs in project_sets:
            if cs.get("id"):
                sets_raw.setdefault(cs["id"], cs)

    assignments = _fetch_set_assignments(
        client, org_id, projects_out, templates_out, guard
    )

    out: list[dict[str, Any]] = []
    for set_id, cs in sets_raw.items():
        variables = guard(
            f"Failed to read variables for configuration set {set_id}",
            lambda sid=set_id: _fetch_scope_vars(client, org_id, "SET", sid, "setId"),
            [],
        )
        out.append(_set_out(cs, variables, assignments.get(set_id, [])))
    return out


def export_org(
    client: Env0Client,
    org_id: str,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Build the export manifest for ``org_id``.

    Individual resource failures are captured in ``warnings`` rather than
    aborting the whole export, so a permission gap on one feature doesn't lose
    everything else.
    """
    warnings: list[str] = []

    def warn(message: str) -> None:
        logger.warning(message)
        warnings.append(message)

    def guarded(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Env0ApiError as err:
            warn(f"{label}: {err}")
            return default

    organization = guarded(
        "Failed to read organization",
        lambda: client.get(f"organizations/{org_id}"),
        None,
    )
    organization_variables = guarded(
        "Failed to read organization (GLOBAL) variables",
        lambda: _fetch_scope_vars(client, org_id, "GLOBAL"),
        [],
    )

    # env0's isArchived is an EQUALITY filter, not "include archived": omitting it
    # returns active + archived, "false" returns active only, and "true" would
    # return archived ONLY (dropping every active project). So to include archived
    # we drop the param; otherwise we ask for active only.
    projects_raw = guarded(
        "Failed to list projects",
        lambda: client.get(
            "projects",
            {"organizationId": org_id, "isArchived": None if include_archived else "false"},
        )
        or [],
        [],
    )
    projects_out: list[dict[str, Any]] = []
    for project in projects_raw:
        project_id = project.get("id")
        variables = guarded(
            f"Failed to read variables for project {project_id}",
            lambda pid=project_id: _fetch_scope_vars(client, org_id, "PROJECT", pid, "projectId"),
            [],
        )
        projects_out.append(_project_out(project, variables))

    environments_raw = guarded(
        "Failed to list environments",
        lambda: _fetch_all_environments(client, org_id),
        [],
    )
    environments_out: list[dict[str, Any]] = []
    for env in environments_raw:
        if not include_archived and env.get("isArchived"):
            continue
        env_id = env.get("id")
        variables = guarded(
            f"Failed to read variables for environment {env_id}",
            lambda eid=env_id: _fetch_scope_vars(
                client, org_id, "ENVIRONMENT", eid, "environmentId"
            ),
            [],
        )
        environments_out.append(_environment_out(env, variables))

    templates_out = _export_blueprints(client, org_id, guarded)
    configuration_sets_out = _export_configuration_sets(
        client, org_id, projects_out, templates_out, guarded
    )

    org_name = organization.get("name") if isinstance(organization, dict) else None
    secrets = _collect_secrets(
        org_name,
        organization_variables,
        projects_out,
        environments_out,
        configuration_sets_out,
    )

    return {
        "meta": {
            "tool": "env0-org-migrator",
            "version": __version__,
            "manifestVersion": 2,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "apiUrl": client.base_url,
            "sourceOrganization": {"id": org_id, "name": org_name},
            "scope": [
                "projects",
                "environments",
                "variables",
                "templates",
                "configurationSets",
            ],
            "includeArchived": include_archived,
        },
        "organizationVariables": organization_variables,
        "projects": projects_out,
        "environments": environments_out,
        "templates": templates_out,
        "configurationSets": configuration_sets_out,
        "secretsToReEnter": secrets,
        "warnings": warnings,
    }


def _collect_secrets(
    org_name: str | None,
    org_vars: list[dict[str, Any]],
    projects_out: list[dict[str, Any]],
    environments_out: list[dict[str, Any]],
    configuration_sets_out: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    secrets: list[dict[str, Any]] = []

    def add(scope: str, scope_id: str | None, scope_name: str | None, variables: list[dict[str, Any]]) -> None:
        for var in variables:
            if var["isSensitive"]:
                secrets.append(
                    {
                        "scope": scope,
                        "scopeId": scope_id,
                        "scopeName": scope_name,
                        "name": var["name"],
                        "varType": var["type"],
                    }
                )

    add("GLOBAL", None, org_name, org_vars)
    for project in projects_out:
        add("PROJECT", project["id"], project["name"], project["variables"])
    for env in environments_out:
        add("ENVIRONMENT", env["id"], env["name"], env["variables"])
    for config_set in configuration_sets_out:
        add("CONFIGURATION_SET", config_set["id"], config_set["name"], config_set["variables"])
    return secrets


def render_summary(manifest: dict[str, Any]) -> str:
    """A human-readable Markdown summary of an export manifest."""
    meta = manifest["meta"]
    projects = manifest["projects"]
    environments = manifest["environments"]
    templates = manifest.get("templates", [])
    configuration_sets = manifest.get("configurationSets", [])
    secrets = manifest["secretsToReEnter"]
    warnings = manifest["warnings"]

    project_var_count = sum(len(p["variables"]) for p in projects)
    env_var_count = sum(len(e["variables"]) for e in environments)
    org_var_count = len(manifest["organizationVariables"])
    set_var_count = sum(len(s["variables"]) for s in configuration_sets)

    lines: list[str] = []
    lines.append(f"# env0 org export — {meta['sourceOrganization'].get('name') or meta['sourceOrganization']['id']}")
    lines.append("")
    lines.append(f"- Source org id: `{meta['sourceOrganization']['id']}`")
    lines.append(f"- API: `{meta['apiUrl']}`")
    lines.append(f"- Exported at: {meta['exportedAt']}")
    lines.append(f"- Tool version: {meta['version']}")
    lines.append("")
    lines.append("## Counts")
    lines.append("")
    lines.append(f"- Projects: **{len(projects)}**")
    lines.append(f"- Environments: **{len(environments)}**")
    lines.append(f"- Templates: **{len(templates)}**")
    lines.append(
        f"- Configuration sets: **{len(configuration_sets)}** ({set_var_count} variables)"
    )
    lines.append(
        f"- Variables: **{org_var_count + project_var_count + env_var_count}** "
        f"(org {org_var_count}, project {project_var_count}, environment {env_var_count})"
    )
    lines.append(f"- Sensitive variables to re-enter: **{len(secrets)}**")
    lines.append("")

    if secrets:
        lines.append("## Secrets to re-enter in the target org")
        lines.append("")
        lines.append("Sensitive variable *values* cannot be read out of env0, so the export")
        lines.append("records only their names. These must be re-supplied when recreating:")
        lines.append("")
        lines.append("| Scope | Scope name | Variable | Type |")
        lines.append("| --- | --- | --- | --- |")
        for secret in secrets:
            lines.append(
                f"| {secret['scope']} | {secret['scopeName'] or ''} "
                f"| `{secret['name']}` | {secret['varType']} |"
            )
        lines.append("")

    references = [
        (t.get("name"), [k for k, v in (t.get("references") or {}).items() if v])
        for t in templates
    ]
    references = [(name, used) for name, used in references if used]
    if references:
        lines.append("## Templates — VCS/credential references to re-establish")
        lines.append("")
        lines.append("These templates reference source-org VCS connections, tokens, or SSH")
        lines.append("keys. The referenced resource cannot be copied; it must already exist in")
        lines.append("the target org and be re-mapped when the template is recreated:")
        lines.append("")
        lines.append("| Template | References |")
        lines.append("| --- | --- |")
        for name, used in references:
            lines.append(f"| {name or ''} | {', '.join(used)} |")
        lines.append("")

    if warnings:
        lines.append("## Warnings")
        lines.append("")
        for warning in warnings:
            lines.append(f"- {warning}")
        lines.append("")

    return "\n".join(lines)
