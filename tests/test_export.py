"""Functional tests for the export logic using a fake API (no network).

The fake client mirrors the REAL env0 API constraints that a permissive fake
would miss — the same constraints that let two bugs through an earlier version:

* ``GET /environments`` returns HTTP 400 for ``includeSubEnvironments=true``
  unless ``isActive=true`` is also set.
* ``GET /projects`` treats ``isArchived`` as an EQUALITY filter, not "include
  archived": omitted -> active + archived; ``"true"`` -> archived only;
  ``"false"`` -> active only.
* Configuration-set variables are NOT embedded in the set; they are fetched via
  ``GET /configuration?setId=`` and sensitive values are masked.

Runnable with pytest (`python -m pytest`) or directly (`python tests/test_export.py`).
"""

from __future__ import annotations

from typing import Any

from env0_migrator.client import Env0ApiError
from env0_migrator.export import export_org

ORG_ID = "org-1"
PROJECT_ID = "proj-1"
ARCHIVED_PROJECT_ID = "proj-archived"
ENV_ID = "env-1"
SET_ID = "set-1"
TEMPLATE_ID = "bp-tmpl-1"

MASK = "***************"  # env0 masks sensitive values with 15 asterisks


class FakeClient:
    """Stands in for Env0Client.get, enforcing the same constraints as the real API."""

    base_url = "https://api.env0.com"

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        if path == f"organizations/{ORG_ID}":
            return {"id": ORG_ID, "name": "Acme"}
        if path == "projects":
            return self._projects(params)
        if path == "environments":
            return self._environments(params)
        if path == "blueprints":
            return self._blueprints(params)
        if path == "configuration-sets":
            return self._configuration_sets(params)
        if path.startswith("configuration-sets/assignments/"):
            return self._assignments(path)
        if path == "configuration":
            return self._configuration(params)
        raise AssertionError(f"unexpected path {path}")

    def _projects(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        active = {
            "id": PROJECT_ID,
            "name": "Payments",
            "hierarchy": PROJECT_ID,
            "parentProjectId": None,
            "isArchived": False,
        }
        archived = {
            "id": ARCHIVED_PROJECT_ID,
            "name": "Legacy",
            "hierarchy": ARCHIVED_PROJECT_ID,
            "parentProjectId": None,
            "isArchived": True,
        }
        # Equality filter. None (param dropped by the real client) means "all".
        is_archived = params.get("isArchived")
        if is_archived is None:
            return [active, archived]
        if is_archived == "true":
            return [archived]
        return [active]  # "false"

    def _environments(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        # Mirror the real API's 400: sub-environments require isActive=true.
        if params.get("includeSubEnvironments") == "true" and params.get("isActive") != "true":
            raise Env0ApiError(
                "GET",
                "https://api.env0.com/environments",
                400,
                '"includeSubEnvironments" may be set to "true" only when "isActive" is also "true"',
            )
        if params.get("offset", 0) != 0:
            return []  # single page; ensures pagination terminates
        return [
            {
                "id": ENV_ID,
                "name": "prod",
                "projectId": PROJECT_ID,
                "workspaceName": "prod",
                "isRemoteBackend": True,
                "status": "ACTIVE",
                "isArchived": False,
                "lifespanEndAt": None,
                "latestDeploymentLog": {
                    "blueprintId": "bp-1",
                    "blueprintName": "vpc",
                    "blueprintRepository": "https://github.com/acme/iac.git",
                    "blueprintRevision": "main",
                    "blueprintPath": "vpc",
                    "blueprintType": "terraform",
                    "output": "HUGE",  # must NOT leak into manifest
                },
            }
        ]

    def _blueprints(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        # env0 returns a bare array; VCS/credential material is by reference only.
        return [
            {
                "id": TEMPLATE_ID,
                "name": "vpc-template",
                "type": "terraform",
                "repository": "https://github.com/acme/iac.git",
                "revision": "main",
                "path": "vpc",
                "creationScope": "ORGANIZATION",
                "creationScopeId": ORG_ID,
                "projectIds": [PROJECT_ID],
                "tokenId": "tok-1",
                "tokenName": "acme-github",
                "sshKeys": [{"id": "ssh-1", "name": "deploy-key"}],
                "githubInstallationId": 12345,
            }
        ]

    def _configuration_sets(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        # Org-level sets in one call; the per-project scope has none here.
        if params.get("scope") == "organization":
            return [
                {
                    "id": SET_ID,
                    "name": "common",
                    "description": "shared vars",
                    "creationScope": "organization",
                    "creationScopeId": ORG_ID,
                }
            ]
        return []

    def _assignments(self, path: str) -> list[dict[str, Any]]:
        # The org set is assigned to the project; other scopes have none.
        if path == f"configuration-sets/assignments/project/{PROJECT_ID}":
            return [
                {
                    "id": SET_ID,
                    "assignmentScope": "project",
                    "assignmentScopeId": PROJECT_ID,
                }
            ]
        return []

    def _configuration(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        org_var = {
            "id": "v-global",
            "name": "TF_LOG",
            "scope": "GLOBAL",
            "scopeId": ORG_ID,
            "type": 0,
            "value": "INFO",
            "isSensitive": False,
        }
        if "projectId" in params:
            # env0 MERGES scopes: the org var is returned alongside the project var.
            return [
                org_var,
                {
                    "id": "v-proj",
                    "name": "REGION",
                    "scope": "PROJECT",
                    "scopeId": PROJECT_ID,
                    "type": 1,
                    "value": "us-east-1",
                    "isSensitive": False,
                },
            ]
        if "environmentId" in params:
            return [
                org_var,
                {
                    "id": "v-env-secret",
                    "name": "DB_PASSWORD",
                    "scope": "ENVIRONMENT",
                    "scopeId": ENV_ID,
                    "type": 0,
                    "value": MASK,  # masked by the API
                    "isSensitive": True,
                },
            ]
        if "setId" in params:
            # setId short-circuits to only that set's SET-scope variables.
            return [
                {
                    "id": "v-set-plain",
                    "name": "LOG_LEVEL",
                    "scope": "SET",
                    "scopeId": SET_ID,
                    "type": 0,
                    "value": "info",
                    "isSensitive": False,
                },
                {
                    "id": "v-set-secret",
                    "name": "NPM_TOKEN",
                    "scope": "SET",
                    "scopeId": SET_ID,
                    "type": 0,
                    "value": MASK,
                    "isSensitive": True,
                },
            ]
        # organizationId only -> GLOBAL scope
        return [org_var]


def _run() -> dict[str, Any]:
    return export_org(FakeClient(), ORG_ID)


def test_no_warnings_on_happy_path() -> None:
    assert _run()["warnings"] == []


def test_org_variables_captured() -> None:
    manifest = _run()
    names = [v["name"] for v in manifest["organizationVariables"]]
    assert names == ["TF_LOG"]


def test_project_scope_filtering_excludes_inherited_global() -> None:
    # The merged GLOBAL var must NOT be duplicated onto the project.
    project = _run()["projects"][0]
    names = [v["name"] for v in project["variables"]]
    assert names == ["REGION"]


def test_terraform_var_type_normalized() -> None:
    project = _run()["projects"][0]
    assert project["variables"][0]["type"] == "terraform"


def test_sensitive_value_redacted_and_indexed() -> None:
    manifest = _run()
    env = manifest["environments"][0]
    secret_var = next(v for v in env["variables"] if v["name"] == "DB_PASSWORD")
    assert secret_var["isSensitive"] is True
    assert secret_var["value"] is None  # mask never persisted
    assert any(
        s["name"] == "DB_PASSWORD" and s["scope"] == "ENVIRONMENT"
        for s in manifest["secretsToReEnter"]
    )


def test_environment_deployment_fields_extracted() -> None:
    env = _run()["environments"][0]
    assert env["deployment"]["blueprintRepository"] == "https://github.com/acme/iac.git"
    assert env["isRemoteBackend"] is True
    # Heavy deployment-log fields must not leak into the manifest.
    assert "output" not in env["deployment"]


def test_environments_listed_without_sub_env_400() -> None:
    # Regression: the export must NOT send includeSubEnvironments (env0 400s on it
    # without isActive=true). If it did, the fake would raise and export_org's
    # guard would yield zero environments plus a warning.
    manifest = _run()
    assert len(manifest["environments"]) == 1
    assert manifest["warnings"] == []


def test_default_export_excludes_archived_projects() -> None:
    # Regression: default must request active-only, not "all" (and not archived-only).
    names = [p["name"] for p in _run()["projects"]]
    assert names == ["Payments"]  # "Legacy" is archived


def test_include_archived_returns_active_and_archived_projects() -> None:
    # Regression: --include-archived must return BOTH, never archived-only.
    manifest = export_org(FakeClient(), ORG_ID, include_archived=True)
    names = sorted(p["name"] for p in manifest["projects"])
    assert names == ["Legacy", "Payments"]


def test_templates_exported() -> None:
    templates = _run()["templates"]
    assert len(templates) == 1
    assert templates[0]["name"] == "vpc-template"
    assert templates[0]["type"] == "terraform"
    assert templates[0]["projectIds"] == [PROJECT_ID]


def test_template_references_captured_without_secrets() -> None:
    refs = _run()["templates"][0]["references"]
    assert refs["tokenId"] == "tok-1"
    assert refs["githubInstallationId"] == 12345
    assert refs["sshKeys"] == [{"id": "ssh-1", "name": "deploy-key"}]
    # references carry ids/names only — never secret material.
    assert set(refs) == {
        "tokenId",
        "tokenName",
        "githubInstallationId",
        "bitbucketClientKey",
        "vcsConnectionId",
        "sshKeys",
    }


def test_configuration_set_exported_with_variables() -> None:
    sets = _run()["configurationSets"]
    assert len(sets) == 1
    cs = sets[0]
    assert cs["name"] == "common"
    names = sorted(v["name"] for v in cs["variables"])
    assert names == ["LOG_LEVEL", "NPM_TOKEN"]
    plain = next(v for v in cs["variables"] if v["name"] == "LOG_LEVEL")
    assert plain["value"] == "info"


def test_configuration_set_sensitive_var_redacted_and_indexed() -> None:
    manifest = _run()
    cs = manifest["configurationSets"][0]
    secret = next(v for v in cs["variables"] if v["name"] == "NPM_TOKEN")
    assert secret["isSensitive"] is True
    assert secret["value"] is None
    assert any(
        s["name"] == "NPM_TOKEN" and s["scope"] == "CONFIGURATION_SET"
        for s in manifest["secretsToReEnter"]
    )


def test_configuration_set_assignment_captured() -> None:
    cs = _run()["configurationSets"][0]
    assert cs["assignments"] == [{"scope": "project", "scopeId": PROJECT_ID}]


def test_manifest_version_and_scope() -> None:
    meta = _run()["meta"]
    assert meta["manifestVersion"] == 2
    assert "templates" in meta["scope"]
    assert "configurationSets" in meta["scope"]


if __name__ == "__main__":
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
    for fn in tests:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(tests)} passed")
