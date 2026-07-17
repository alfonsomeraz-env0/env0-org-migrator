# env0-org-migrator

Tooling to migrate resources between [env0](https://env0.com) organizations.

env0 has no built-in org-to-org migration, but nearly every org-scoped resource
can be **read** from a source org and **recreated** in a target org through the
public REST API. This tool does that.

> **Scope — export only (for now).** The tool reads a source org and writes a
> portable manifest of its **projects**, **environments**, **configuration
> variables**, **templates** (blueprints), and **configuration sets**. Recreating
> them in a target org (`plan` / `apply`) is the planned next step. See
> [Roadmap](#roadmap).

## What can and cannot be migrated

env0's data model puts hard limits on any migration approach (this tool or a
Terraform-provider one alike):

| Tier | Examples | How it's handled |
| --- | --- | --- |
| **Copyable** | projects, environment definitions, non-sensitive variables | Exported in full; recreated automatically (in a future `apply`). |
| **Secret is write-only** | `isSensitive` variables, cloud-credential values, SSH keys, VCS tokens | env0 never returns the secret value (sensitive vars come back masked). The export records the **name only**; the value must be re-entered in the target org. |
| **Identity / infra-bound** | OIDC & assumed-role trust, VCS OAuth connections, SSO, self-hosted agents, **live Terraform state** | Cannot be copied. Environments are meant to be **re-deployed fresh** in the target org, and cloud/VCS/SSO trust re-established manually. |

Because of the middle tier, the export deliberately **never captures secret
values**. It produces a `secretsToReEnter` list so you know exactly what has to
be supplied later.

## Install

```bash
cd env0-org-migrator
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
```

(Only dependency is `requests`.)

## Authentication

Create an **organization API key** (Organization Settings → API Keys) with
admin/read access. env0 shows the key once as `keyId:keySecret` — that whole
string is the credential (used as HTTP Basic auth). Prefer the env var so it
stays out of your shell history:

```bash
export ENV0_API_KEY='<keyId>:<keySecret>'
export ENV0_ORG_ID='<source-org-uuid>'
# Self-hosted only:
# export ENV0_API_URL='https://<your-env0-host>/api'   # default: https://api.env0.com
```

## Usage

```bash
env0-migrate export                         # uses ENV0_API_KEY / ENV0_ORG_ID
env0-migrate export --org-id <uuid> --out ./my-export
env0-migrate export --include-archived -v
```

Outputs into the `--out` directory (default `./export-<orgId>/`):

- **`manifest.json`** — the full structured export.
- **`SUMMARY.md`** — human-readable counts, the secrets-to-re-enter table, and any warnings.

Individual resource failures (e.g. a feature your key can't read) are collected
into `warnings` rather than aborting the whole export.

## Manifest shape

```jsonc
{
  "meta": { "manifestVersion", "sourceOrganization": { "id", "name" }, "apiUrl", "exportedAt", "scope": [...] },
  "organizationVariables": [ { "name", "scope": "GLOBAL", "value", "isSensitive", "type", ... } ],
  "projects":     [ { "id", "name", "hierarchy", "parentProjectId", "variables": [ ... ] } ],
  "environments": [ {
    "id", "name", "projectId", "workspaceName", "isRemoteBackend", "status",
    "lifespanEndAt", "markedForAutoDestroy",
    "deployment": { "blueprintId", "blueprintName", "blueprintRepository", "blueprintRevision", "blueprintPath", "blueprintType" },
    "variables": [ ... ]
  } ],
  "templates":    [ { "id", "name", "type", "repository", "revision", "path", "creationScope", "projectIds",
                      "references": { "tokenId", "tokenName", "githubInstallationId", "bitbucketClientKey", "vcsConnectionId", "sshKeys" } } ],
  "configurationSets": [ { "id", "name", "creationScope", "creationScopeId",
                           "variables": [ ... ], "assignments": [ { "scope", "scopeId" } ] } ],
  "secretsToReEnter": [ { "scope", "scopeId", "scopeName", "name", "varType" } ],
  "warnings": [ ]
}
```

Notes grounded in the env0 API:

- `GET /configuration` **merges** scopes (org → project → environment). The
  export filters each response to the variables *defined at* that scope, so
  inherited variables aren't duplicated onto every child.
- Sensitive variable values are masked by the API; the export stores `value: null`
  and `isSensitive: true`, and lists them in `secretsToReEnter`.
- Environments have no top-level `blueprintId` or `ttl`; re-deploy info comes from
  `latestDeploymentLog.blueprint*`, and lifespan from `lifespanEndAt` +
  `markedForAutoDestroy`.
- Templates expose VCS/credential material only by *reference* (`tokenId`,
  `sshKeys`, `githubInstallationId`, …) — no secret values are read. Those
  references point at source-org resources that must be re-established in the
  target org, so they're surfaced in `SUMMARY.md`.
- Configuration sets are enumerated by creation scope (org + each project); each
  set's variables and its scope `assignments` are captured. Sensitive set values
  are masked like any other secret.

## Roadmap

1. **`export`** — projects, environments, variables ✅
2. **`export` (extended)** — templates/blueprints, configuration sets, credential *references* ✅
3. **`plan`** — diff a manifest against a target org (dry-run, no writes).
4. **`apply`** — recreate in a target org in dependency order, prompting for
   secrets, then re-deploy environments. Idempotent via a persisted source→target id map.

See **[docs/DESIGN.md](docs/DESIGN.md)** for the full architecture: the three
migratability tiers, the complete org-resource inventory, dependency ordering,
the `plan`/`apply` state model, and the phased build-out plan.
