# env0-org-migrator — design & roadmap

This document describes how `env0-org-migrator` migrates an entire env0
**organization** into a new (target) organization, what can and cannot be
copied, and the phased plan to get from today's export-only tool to a full
`export → plan → apply` migration.

It is grounded in the behavior of the env0 public REST API. Where the API
constrains the design, the relevant endpoint/behavior is noted inline.

---

## 1. Goals and non-goals

**Goal:** given an admin API key for a *source* org and one for a *target* org,
reproduce the source org's configuration in the target org with as little manual
work as the API allows, and state clearly what must be done by hand.

**Non-goals / hard limits (imposed by env0, not by this tool):**

- **Secrets are never copied.** Any value backed by env0's `AbstractSecret`
  (sensitive variables, cloud-credential secrets, SSH private keys, git tokens,
  webhook secrets, agent secrets) is returned masked as exactly 15 asterisks on
  read (`configuration-service .../to-response.ts`). The tool records the *name*
  and requires the operator to re-supply the value in the target org.
- **Identity/infra-bound resources cannot be recreated via API.** VCS OAuth/App
  connections, SSO, Auth0-backed users, and self-hosted agents must be
  re-established out of band in the target org.
- **Terraform state is not migrated.** Environments are meant to be **re-deployed
  fresh** in the target org against the same IaC. This tool never touches live
  state or cloud resources.

The migration therefore produces two things for the operator: **resources it can
recreate automatically**, and **a checklist of what it cannot** (secrets to
re-enter, trust to re-establish).

---

## 2. The three tiers of migratability

Every org-scoped resource falls into one of three tiers. This framing drives the
whole design and should be surfaced to customers verbatim.

| Tier | Meaning | Handling |
| --- | --- | --- |
| **Copyable** | Definition contains no secret and no external trust | Read from source, recreate in target (remapping any referenced IDs). |
| **Secret write-only** | Definition is copyable but carries a secret the API won't return | Recreate the *shell*; operator re-enters the secret value. |
| **Identity / infra-bound** | Bound to VCS/SSO/Auth0/agent identity that only exists per-org | Cannot be copied. Operator re-establishes it; the tool re-maps references. |

---

## 3. Resource inventory

Verified against the env0 service source. "Endpoint" is the REST resource on
`https://api.env0.com`. Priority is for the migration roadmap (§7).

### Currently exported

| Resource | Service | Endpoint | Tier |
| --- | --- | --- | --- |
| Projects (+ hierarchy) | project-service | `GET /projects` | Copyable |
| Environments (parents) | environment-service | `GET /environments` | Copyable (re-deploy) |
| Variables (org/project/env) | configuration-service | `GET /configuration` | Copyable / secret write-only |
| Templates / Blueprints | blueprint-service | `GET /blueprints` | Copyable — remap VCS + credential refs |
| Configuration sets + assignments | configuration-service | `GET /configuration-sets` (+ per-scope assignments) | Copyable — sensitive members re-entered |

### High priority (next)

| Resource | Service | Endpoint | Tier |
| --- | --- | --- | --- |
| Cloud credentials | **configuration-service** | `/credentials` | Secret write-only |
| VCS connections | vcs-service | `/vcs/connections`, `/vcs/oauth/*` | Identity-bound — **blocker** for templates/modules |
| Teams | team-service | `/teams`, `/teams/assignments` | Copyable — remap members |
| Roles / custom roles + assignments | role-service | `/roles`, `/roles/assignments/*` | Copyable — remap subject IDs |

### Medium / low priority

| Resource | Service | Endpoint | Tier |
| --- | --- | --- | --- |
| SSH keys | configuration-service | `/ssh-keys` | Secret write-only |
| Git tokens | configuration-service | `/tokens` | Secret write-only |
| Approval policies / custom flows | blueprint-service | `/approval-policy`, `/custom-flow(s)` | Copyable — remap VCS refs |
| Module registry | blueprint-service | `/modules`, `/modules/{id}/versions` | Copyable — remap VCS refs |
| Notifications / webhooks | notification-service | `/notifications/endpoints` | Copyable — secret/Slack re-auth |
| Self-hosted agents + assignments | agent-settings-service | `/agents`, `/agents/projects-assignments` | Agent infra-bound; assignments copyable |
| Users / memberships / SSO | organization/account-service | `/organizations/{id}/users`, `/scim/v2/*`, `/organizations/{id}/sso` | Identity-bound |
| Scheduling / drift / TTL | scheduling-service | `/scheduling/*` | Copyable (rides with env/project) |
| Cost budgets | cost-service | `/costs/project/{id}/budget` | Copyable |
| IP allowlist, org policy defaults | organization-service | `/organizations/{id}/ip-allowlist`, `/policies` | Copyable |
| Provider/module registry + GPG | provider-registry-service | `/providers`, `/gpg-keys` | Copyable; GPG private key not copyable |

**Not migratable (no org resource):** discovery-service (drift engine),
registry-metrics-service (internal metrics), org/personal API keys (secret shown
once at creation — recreate, don't migrate).

---

## 4. Dependency ordering

Resources reference each other by ID, so `apply` must run in dependency order,
and some prerequisites are **manual** (identity-bound) and must exist in the
target org *before* apply runs.

```
Phase 0  MANUAL prerequisites in target org
         VCS connections · cloud credentials · SSH keys · git tokens
         · self-hosted agents · SSO / users
                    │  (apply reads their target IDs to build the remap)
                    ▼
Phase 1  Templates / Blueprints        (ref: VCS connection, credentials)
                    ▼
Phase 2  Projects                       (parents before children — see §hierarchy)
                    ▼
Phase 3  Configuration sets + variables (org → project → environment scope)
                    ▼
Phase 4  Environments                   (ref: project, template) — recreate,
         then optionally re-deploy. Workflow parents drive sub-envs.
                    ▼
Phase 5  Teams · roles · assignments    (ref: projects, users, teams)
                    ▼
Phase 6  Notifications · scheduling · policies · cost budgets
```

**Project hierarchy:** projects form a tree via `parentProjectId`; `hierarchy` is
a server-computed `|`-delimited ancestor path and is **not** a create input.
Apply must create parents before children and pass only `parentProjectId`.

---

## 5. Command architecture

Three commands over one versioned manifest. `export` exists; `plan` and `apply`
are the build-out.

### `export` (source org → manifest) — implemented

Read-only. Produces `manifest.json` (structured) + `SUMMARY.md` (counts, secrets
to re-enter, warnings). Per-resource failures are collected as warnings, never
abort the run.

### `plan` (manifest + target org → plan) — proposed

Read-only against the target org. For each resource in the manifest:

- **create** — no equivalent exists in the target (matched by natural key, e.g.
  project name / variable name+scope / template name).
- **skip** — already exists in the target (idempotent re-runs).
- **manual** — identity-bound or secret-required; emit into a checklist.

Output: `plan.json` (ordered operation list) + a human-readable summary and a
**secrets checklist**. No writes. `plan` is also the pre-flight that verifies the
Phase-0 prerequisites exist (e.g. a VCS connection / credential the templates
reference is present in the target).

### `apply` (manifest + target org → creates) — proposed

Executes the plan in dependency order (§4). Key properties:

- **Idempotent & resumable** via a persisted state file (§6): re-running skips
  already-created resources and continues after a failure.
- **Secrets are injected, never stored** (§6): from an operator-supplied secrets
  file, env vars, or interactive prompt, matched against `secretsToReEnter`.
- **Environments** are recreated and then either left undeployed or deployed
  (`--deploy`). TTL must be converted from the exported `lifespanEndAt` back into
  a `TTLRequest {type: INFINITE|HOURS|DATE}` — the write side does not accept
  `lifespanEndAt` directly.
- **Dry-run parity:** `apply --dry-run` re-runs `plan` and stops.

---

## 6. State, idempotency, and secrets

**ID remapping / state file (`migration-state.json`).** Source and target orgs
use different UUIDs, so apply maintains a map:

```jsonc
{
  "sourceOrg": "…", "targetOrg": "…",
  "map": {
    "project:proj-src-1": { "targetId": "proj-tgt-9", "status": "created" },
    "template:bp-src-1":  { "targetId": "bp-tgt-4",   "status": "created" },
    "credential:src-cred": { "targetId": "tgt-cred",  "status": "manual" }
  }
}
```

Every reference in the manifest (a variable's `scopeId`, an environment's
`projectId`/`blueprintId`, a role assignment's subject) is resolved through this
map before a create. The map also records manually-established Phase-0 resources
so their target IDs can be substituted — `plan`/`apply` accept a
`--credential-map` / `--vcs-map` (or discover by name) to seed those.

**Secrets.** `apply` reads secret *values* only from an operator-controlled
source (`--secrets-file`, env vars, or prompt), keyed by the
`{scope, scopeName, name}` tuples in `secretsToReEnter`. Values are used
transiently and never written to the manifest or state. The manifest itself
still contains **non-sensitive** variable values in cleartext, so it must be
treated as sensitive (already git-ignored via `export-*/`).

**Manifest versioning.** Add `meta.manifestVersion`; `plan`/`apply` validate it
and refuse incompatible manifests rather than mis-creating resources.

---

## 7. Roadmap

Each phase is shippable on its own and expands either export coverage or the
`plan`/`apply` pipeline.

1. **v1 — `export`** ✅ projects, environments, org/project/env variables.
2. **Export coverage: templates + configuration sets** ✅ Blueprints (with their
   `projectIds` assignments and VCS/credential *references*) plus configuration-set
   definitions, variables, and scope assignments are now in the manifest
   (`manifestVersion: 2`). Follow-up: module-registry assignment targets, and
   surfacing credential/VCS references as an explicit target-org prerequisite list.
3. **`plan`.** Target-org diff (create / skip / manual), secrets checklist,
   Phase-0 prerequisite verification. Read-only. Introduce `manifestVersion` and
   the natural-key matching rules.
4. **`apply` core.** State file + ID remap + dependency ordering for the copyable
   tiers: templates → projects → variables/sets. Idempotent and resumable.
5. **`apply` environments.** Recreate environments (TTL conversion, missing
   fidelity fields — `vcsCommandsAlias`, `autoDeployByCustomGlob`,
   `isSingleUseBlueprint`, `isRemoteApplyEnabled`, `vcsPrCommentsEnabled`),
   optional `--deploy`, and **workflow** handling (recreate parents, drive
   sub-environments through the workflow deploy path rather than standalone).
6. **RBAC + integrations.** Teams, roles, assignments; then notifications,
   scheduling/drift, policies, cost budgets.

---

## 8. Open decisions

- **Inactive environments.** The export currently includes `status == INACTIVE`
  (destroyed-but-not-archived) environments and filters only on `isArchived`.
  Decide whether migration should skip INACTIVE by default.
- **Config-set vs. inline variables.** When a variable arrives via an assigned
  configuration set, prefer recreating the *set* and re-assigning it over
  inlining the value at the target scope.
- **Natural keys for idempotency.** Confirm uniqueness assumptions (project name
  within parent; variable name+type+scope; template name) against the API's own
  uniqueness constraints before relying on them for skip/create.
- **Partial-failure policy for `apply`.** Continue-on-error (like export) vs.
  stop-at-first-failure, and how that interacts with the resumable state file.

---

## Appendix — verified env0 API notes

Behaviors confirmed against the env0 source that constrain this tool:

- **`GET /projects` `isArchived` is an equality filter.** Omitted → active +
  archived; `"true"` → archived only; `"false"` → active only. To include
  archived, omit the param.
- **`GET /environments` `includeSubEnvironments=true` requires `isActive=true`**
  (else HTTP 400). Without the flag the API uses `displayedEnvironments`
  (all non-sub environments); workflow sub-environments are excluded and are
  recreated via their parent's workflow deployment.
- **`GET /configuration` merges scopes**; the tool reads once per scope and
  filters by `scope`+`scopeId` to capture own-scope variables only. Overridden
  higher-scope values are nested under `overwrites` (captured in their own pass).
- **Sensitive values** are masked as exactly 15 asterisks; **variable `type`** is
  numeric (`0` = environment, `1` = terraform).
- **Environments** carry no top-level `blueprintId`/`ttl`; re-deploy info is on
  `latestDeploymentLog.blueprint*`, lifespan on `lifespanEndAt` +
  `markedForAutoDestroy` (write side uses `TTLRequest`).
- **Auth** is HTTP Basic (`keyId:keySecret`); API keys are org-scoped and admin
  keys can read the whole org.
