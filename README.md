# app-workflows

Shared GitHub Actions workflows that deploy and roll back the apps the app registry creates.
Each app repo calls them with its `PLATFORM` variable, which the registry's Terraform writes.
The workflows hold no app settings of their own, so one `v1` tag serves every app.

## Using the workflows

An app repo calls each workflow from a small workflow of its own.

`.github/workflows/deploy.yml`:

```yaml
name: Deploy

on:
  push:
    branches: [main, staging]
  workflow_dispatch:

permissions:
  contents: read
  id-token: write

concurrency:
  group: deploy-${{ github.ref }}
  cancel-in-progress: false

jobs:
  deploy:
    uses: <owner>/app-workflows/.github/workflows/deploy.yml@v1
    with:
      platform: ${{ vars.PLATFORM }}
```

`.github/workflows/rollback.yml`:

```yaml
name: Roll back

on: workflow_dispatch

permissions:
  id-token: write

concurrency:
  group: deploy-${{ github.ref }}
  cancel-in-progress: false

jobs:
  rollback:
    uses: <owner>/app-workflows/.github/workflows/rollback.yml@v1
    with:
      platform: ${{ vars.PLATFORM }}
```

An app whose staging branch has another name lists that branch instead of `staging`.
An app without a staging service can drop it, since a push to it fails the plan.
Both callers share one concurrency group per branch, so a rollback never runs alongside a deploy of main.
GitHub keeps only the newest pending run in a group, so a deploy queued behind a running one replaces a rollback that was waiting too.

## Optional inputs

`deploy.yml` accepts optional inputs alongside `platform`:

- `staging_release_evidence` (`boolean`, default `false`): attaches `staging-release-evidence.json` to the staging `app` digest before moving traffic.
- `skip_scan` (`boolean`, default `false`): skips the built-in gitleaks + `npm audit` step and uses a shallow checkout (`fetch-depth: 1`). Set this only when the caller's own CI job already ran equivalent secret and dependency scans on the same commit.
- `build_backend` (`string`, default `cloudbuild`): where container images are built and pushed:
  - `cloudbuild` *(default)*: submits a parallel regional GCP Cloud Build (`us-east1`, right next to Artifact Registry) using Artifact Registry `:buildcache` tags and running as the app's own scoped deploy service account (2,500 free build-min/month). Requires `cloudbuild.googleapis.com` and the Cloud Build IAM grants from `passiondev/apps`.
  - `github` *(opt-out)*: builds in parallel on the Actions runner **before** Google Cloud sign-in, using Docker Buildx with GitHub Actions layer caching (`type=gha`, or native local BuildKit cache on self-hosted runners).
- `runs_on` (`string`, default `ubuntu-24.04`): runner label for the job (e.g. `self-hosted` for private repos using the org's GCP Spot runner; never use self-hosted runners on public repos).

## What the registry provides

`PLATFORM` is JSON with these fields:

- `app`, optional app name (falls back to the Artifact Registry repository name).
- `project`, `region` and `registry`, the app's project and its Artifact Registry repository.
- `cloudbuild_bucket`, optional regional Cloud Build source staging bucket (defaults to `<project>-cloudbuild-source`).
- `workload_identity_provider` and `service_account`, the app's deploy identity.
- `images`, each production image key and its Dockerfile path, where `app` is always `Dockerfile`.
- `staging_images`, optional companion artifacts to build and push alongside `app` on staging only.
  Keys cannot overlap `images`.
  This workflow does not run the companions; the registry manages their activation by digest.
- `staging_branch`, or null when the app has no staging service.
- `build_args`, the extra Docker build args for `production` and for `staging`.
- `services`, each service's name, environment, runtime service account, full environment, Cloud SQL connection, health path, URL and FinOps `labels` (may be `{}` for production jobs-only apps).
- `jobs`, each job's name, the image key it runs, FinOps `labels`, and its `command` and `args`, each null or a list.

The workload identity pool only issues tokens to runs of these two workflows at `refs/tags/v1`, from repositories in the organization.
The app's deploy service account only trusts its own repository.
It can push and tag images in the app's registry, run regional Cloud Builds for its own app, deploy the app's services, update the app's jobs, and run as the app's runtime service accounts, and nothing else.

### FinOps labels

`passiondev/apps` writes a `labels` object under each `services.<key>` and `jobs.<key>`. A production service or job could include the following field.

```json
{"labels": {"app": "store", "owner": "web-team", "dept": "engineering", "env": "prod"}}
```

Both workflows validate all entries before Google sign-in. Each non-null object must contain exactly these four keys.
`app`, `owner` and `dept` must match `^[a-z0-9][a-z0-9-]{0,62}$`. Use `prod` for production services and jobs and `staging` for staging services.
The label `env` is separate from the service's runtime environment variables.

`gcloud run deploy --update-labels` can skip the revision template when the service labels already match.
To ensure Cloud Run billing includes the labels, `deploy.yml` reads each live resource and applies the image and labels together with `gcloud run services replace` or `gcloud run jobs replace`.
It sets the four FinOps labels and removes `team`, `tier`, `cost-center` and `stack` from both `metadata.labels` and the revision or job execution template's `spec.template.metadata.labels`. It preserves out-of-band labels on the map where they were set.
While Terraform rolls out the updated `PLATFORM`, a missing or null `labels` field causes a warning. The resource still deploys with its existing FinOps and legacy labels.
Rollback only changes images and leaves labels in place.

## What a deploy does

A push to main deploys production, and a push to the staging branch deploys staging.
Any other ref fails.

Everything runs inside a single `Deploy` job (eliminating the 2-minute per-job billing rounding tax of separate `Plan` and `Scan` VMs) while keeping the exact pre-auth security boundary:

1. **Check PLATFORM** runs before checkout and before Google sign-in, validating `PLATFORM`, `build_backend`, and the branch, then computing the environment, images, services, and jobs to deploy.
2. **Scan** (unless `skip_scan: true`) runs before Google sign-in: gitleaks over the commit's full history and `npm audit --audit-level=critical` in every folder with a tracked `package-lock.json`.
3. **Build & Push**:
   - With `build_backend: cloudbuild` (default), after Google sign-in, `gcloud builds submit` builds and pushes all images in parallel from a clean `git archive HEAD` in the app's GCP region using `:buildcache` layers and the app's own deploy service account.
   - With `build_backend: github` (opt-out), images build in parallel **before** Google sign-in with Buildx GHA layer caching (or warm local BuildKit cache on self-hosted runners), then push after sign-in tagged `<commit>-<environment>`.
4. **Roll out**:
   1. It deploys each of the environment's services (if any) as a new revision without traffic, with the new image by digest, the runtime service account, the full environment, the Cloud SQL connection and a startup probe on the health path.
      An app without a health path gets Cloud Run's default TCP probe.
      Cloud Run waits for the probe, so a release that never gets healthy stops here, while the old revisions keep serving.
   2. In production, it points every job at its new image, with the job's `command` and `args`.
   3. It sends all traffic to the new revisions (skipped for jobs-only apps).
   4. It tags the release, as described below.
   5. It writes a summary with the build backend, services' URLs, jobs, and images' digests.

An app can set `staging_release_evidence: true` and upload `staging-release-evidence.json` in an Actions artifact named `staging-release-evidence` from its required checks in the same run.
The file must name the checked commit in `sourceSha` and be at most 2,010,000 bytes.
On staging only, Deploy attaches that file to the exact pushed `app` digest and confirms the attachment target and file hash before moving traffic.
An existing attachment is accepted only when it identifies the same digest and bytes.
Production and callers that do not opt in never download or publish this evidence.

Everything else about services and jobs, such as scaling, ingress, sign-in, schedules and job settings, belongs to the registry's Terraform.

## Releases and tags

Each push of an image is tagged `<commit>-<environment>`.
After a deploy, the tag `<environment>` marks the image the environment runs, and `<environment>-previous` the one it ran before.
The registry keeps every image tagged `production`, `production-previous`, `staging` or `staging-previous`, so the current and previous release of each environment stay available.
Other images are deleted once they are 30 days old, except the ten newest.
Rerunning a deploy of the commit an environment already runs only moves `<environment>`, so `<environment>-previous` still points at the release before it.

## Rolling back

To roll production back, run **Roll back** from main in the app repo's Actions tab.
It moves each image back to its `production-previous` tag, deploys that image to every production service and job that uses it, and moves `production` to it.
It changes the code only, so the services keep the environment, Cloud SQL connection and probe of the latest deploy, and the jobs keep its `command` and `args`.
`production-previous` stays where it is, so a second rollback in a row finds nothing to roll back to and fails.
To go back further, revert the change on main, which deploys like any other change.
The next deploy from main moves forward as usual.

To roll staging back, push the commit you want to the staging branch:

```sh
git push --force-with-lease origin <commit>:staging
```

## Security model

Every pre-auth gate (`Check PLATFORM`, `Scan`, and GitHub-hosted `Build images`) runs inside the job **before** `Sign in to Google Cloud`.
If `PLATFORM` validation or scanning fails, the workflow exits before minting any Google OIDC token.

For `build_backend: github`, Docker builds complete before Google sign-in, keeping Google credentials away from every Dockerfile step and dependency install and out of every build context.
For `build_backend: cloudbuild`, Cloud Build runs in GCP as the app's own scoped deploy service account (`serviceAccount` in the generated JSON config, with `CLOUD_LOGGING_ONLY` and zero shell interpolation of untrusted inputs).

`PLATFORM` is untrusted, since anyone who can change the app repo's variables can change it.
Plan checks every field the workflows use against a strict pattern and fails closed, with errors that name fields but never print values.
Values reach scripts only through environment variables and jq, never through expressions inside a script.

The real boundary is the deploy identity, which can only act for its own app.
A changed `PLATFORM` can at worst break that app's own deploys.
The branch checks only catch mistakes, since the staging branch itself comes from `PLATFORM`.
Likewise, the scans catch accidents, not the app's own maintainers.

Actions are pinned to full commit SHAs, checkouts don't keep the GitHub token, the gitleaks download is checked against a pinned SHA-256, and every job has a timeout.
Only the tech team can push to this repo or move `v1`, because every app's deploy identity trusts whatever `v1` points at.
This repo is public, so any repository can call its workflows, but Google issues a token only to runs from repositories in the organization.
That keeps the workflows free to share without an Actions access setting.

gitleaks honors a `.gitleaks.toml` and a `.gitleaksignore` in the app repo.
When it finds a real secret, rotate the secret first, then add the finding's fingerprint to `.gitleaksignore`, since the commit stays in the history.

## Releasing a change

Lint every change with [actionlint](https://github.com/rhysd/actionlint), with shellcheck installed so it checks the scripts too.
Then move `v1` to the reviewed commit on main:

```sh
git tag --force v1
git push --force origin v1
```

Every app picks up the change on its next deploy or rollback.
A breaking change needs a new major tag and a registry change, because the workload identity pool trusts `v1` only.

## Upgrades

To upgrade an action, pin the new release's full commit SHA and update the version comment beside it.
To upgrade gitleaks, set `GITLEAKS_VERSION`, and set `GITLEAKS_SHA256` to the `linux_x64` tarball's line in that release's checksums file.
The runner image is pinned to `ubuntu-24.04`, so moving to a newer one is a deliberate change.
Check that the new image still ships jq 1.7 or newer, bash 5, Docker, Node with npm, and the Google Cloud CLI.
