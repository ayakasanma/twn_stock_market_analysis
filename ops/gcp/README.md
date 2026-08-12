# Google Cloud Run fallback

This directory is the capacity-independent fallback for the Oracle A1
migration.  It keeps Cloudflare Pages as the public site and moves only the
scheduled SQLite writer/exporter to Cloud Run Jobs.

The production authority remains transactional:

1. Cloud Scheduler calls one authenticated dispatcher service every five
   minutes.
2. The dispatcher starts only due Cloud Run Jobs and uses immutable dispatch
   markers for idempotency.
3. A writer acquires `authority/writer-lease.json` with a Cloud Storage
   generation precondition.
4. It restores the exact DB/site/state pointer to the job's dedicated 10 GiB
   ephemeral ext4 volume, validates hashes and the full 1,800-stock/8358 site
   contract, and runs the existing candidate pipeline.
5. Valid artifacts are uploaded under a new immutable release prefix.  The
   `authority/current.json` pointer advances only with compare-and-swap.  If
   that final commit loses its generation race after a Pages upload, the prior
   Pages release is redeployed and hash/browser checked.

Do not use the Cloud Storage FUSE mount as a live SQLite filesystem.  It is not
fully POSIX compliant and has last-writer-wins semantics.  SQLite always runs
on the dedicated ext4 volume and Cloud Storage stores only closed compressed
artifacts plus JSON evidence.

Terraform intentionally creates secret containers but no secret versions.
`bootstrap_enabled=true` creates only the authority seed job and does not need
Cloudflare credentials. Add Cloudflare and optional FinMind values with
`gcloud secrets versions add` only before `runtime_enabled=true`, so credentials
never enter Terraform state or Git. R2 is disabled by default and is not a
cutover prerequisite.

The Pages project and exact preview URL are variables. During the 2026-07-29
rollout the signed-in student account did not own the existing production
project, so shadow evidence uses `twn-stock-market-analysis-gcp` and
`https://gcp-shadow.twn-stock-market-analysis-gcp.pages.dev`. This does not
transfer or replace the original public project; recover its account access
before production cutover unless an explicit URL migration is approved.

Shadow and production Cloudflare credentials use separate Secret Manager
containers. The established shadow versions remain in
`twn-stock-cloudflare-api-token` / `twn-stock-cloudflare-account-id`;
production uses `twn-stock-cloudflare-production-api-token` /
`twn-stock-cloudflare-production-account-id`. The pipeline service account is
not granted access to the production pair until `cutover_enabled=true` (or the
already-cut-over `publish_target="production"`). Repository secrets may be
copied only by the reviewed one-shot trusted-runner handoff. Initial transfer
run `30562587105` first proved the token owns the exact original Pages project,
subdomain and `main` production branch, streamed the values to Secret Manager
without printing or persisting them, and created enabled version 1 in each
production container. Its PR-only approval trigger was then removed. The
retained workflow is owner-only `workflow_dispatch` on `main` for future
rotation and runs only on a freshly registered ephemeral
`cf-secret-handoff` runner; deregister and delete that runtime afterward.

Writer resources are intentionally stage-specific. The full refresh/export
job uses 2 vCPU and 8 GiB; the other writer jobs use 1 vCPU and 4 GiB. The
five-session acceptance reader checks those exact memory limits, a maximum
90% memory peak, and zero OOM events. Cloud Run does not currently expose
cgroup `memory.peak` at the container root. Only terminal-success Cloud Run
jobs with exactly zero host swap may therefore use the labelled conservative
parent-maxRSS plus maximum-waited-child-maxRSS upper bound. The reader verifies
its arithmetic and requires unavailable cgroup/OOM counters to remain
unclaimed; OCI continues to require unit-wide cgroup-v2 evidence. A 6 GiB full run was killed with `-9`
as static export began, so do not reduce the full limit without a complete
successful shadow benchmark.

Artifact Registry cleanup is cost-bounded with an active `DELETE` policy whose
`tag_state="ANY"` covers tagged and untagged versions plus a higher-priority
`KEEP` policy for the newest two versions of the pipeline package. This retains
the live image and one rollback image without holding every image built during
the five-session observation. Do not reintroduce an age floor on the delete
policy: it allowed twelve roughly 899 MB images to accumulate before the
seven-day threshold while the runbook promised two-version retention.

The project must not rely on Google-created default service-account grants.
Cloud Build uses `twn-stock-builder`, Cloud Run Jobs use `twn-stock-pipeline`,
the dispatcher uses `twn-stock-dispatcher`, and Scheduler uses
`twn-stock-scheduler`. The default Compute Engine service account had its
automatic project-level `roles/editor` grant removed on 2026-07-31 after all
live resources and the available audit logs queried over 30 days showed no
use. Do not restore that
broad role; assign a narrowly scoped dedicated service account to any future
resource instead. The authority bucket additionally requires uniform
bucket-level access and enforced public-access prevention.
Terraform keeps this durable with
`google_project_default_service_accounts.deprivilege`; its action must remain
`DEPRIVILEGE`, never `DELETE` or `DISABLE`.

Each terminal writer also creates one immutable
`evidence/writer-attempts/<run-id>.json` object. This journal is separate from
the movable authority pointer, ensuring that a failed candidate remains in
the five-session audit even though it correctly cannot publish DB/site bytes.

The market-close event is a single 13:45 Taipei persistent writer with a
ten-minute dispatch catch-up window. That writer performs up to three source
attempts five minutes apart before it becomes terminal. Do not split the early
source probes into separate Cloud Run Jobs: a normal pre-publication miss would
then become immutable failed-writer evidence and reset the five-session gate
even if a later job publishes before the 14:30 deadline.

Mainforce likewise has one 16:20 persistent execution, but its coordinator is
held outside the GCS writer lease until 17:55 Taipei because the exact-date
Sinotrade tables publish gradually. The common absolute-window supervisor
refuses a child start at or after 17:57, terminates the complete child process
group at 18:18, and gives the GCS lease an explicit same-day 18:19 expiry. The
child performs exactly one existing strict all-market refresh and validation;
previous-session repair remains owned by `mainforce-backfill`. Because the
outer waiter is not part of the child's process rusage tree, the supervisor
passes its PID and the child accepts Cloud Run's process-only memory fallback
only after that PID equals its live parent and `/proc/<pid>/status` supplies a
positive kernel `VmHWM`. That supervisor peak is added to coordinator self and
waited-child peaks; missing identity or inconsistent arithmetic fails closed.

Catch-up windows retain the original Taipei schedule date even when they cross
midnight. In particular, a weekday 23:30 `mainforce-backfill` that cannot start
before midnight because the writer lease is active remains eligible through
01:30 under the prior day's marker; it expires before 01:31 and never becomes a
new-day core-session event.

## Bootstrap and shadow rollout

Use a dedicated project with billing enabled.  The authority bucket must be in
`us-west1` (or another documented GCS Always Free US region); keep the Cloud
Run jobs in the same region.

```powershell
cd ops/gcp/terraform
Copy-Item terraform.tfvars.example terraform.tfvars
# Set project_id, billing_account_id, runtime_enabled=false and
# scheduler_enabled=false.  Never put credential values in this file.
terraform init
terraform apply
```

Build with the Terraform-created service account, then set the immutable image
digest in `terraform.tfvars` and enable only `bootstrap_enabled`:

```powershell
$project = '<project-id>'
$region = 'us-west1'
$tag = (git rev-parse --short=12 HEAD)
gcloud builds submit ../../.. --project $project `
  --service-account "projects/$project/serviceAccounts/twn-stock-builder@$project.iam.gserviceaccount.com" `
  --config ../../../ops/gcp/cloudbuild.pipeline.yaml `
  --substitutions "_REGION=$region,_REPOSITORY=twn-stock,_TAG=$tag"
```

Upload only the verified portable bundle's four regular files, preserving the
names exactly:

```powershell
$bucket = terraform output -raw authority_bucket
gcloud storage cp ../../../.artifacts/authority-transfer-29864530639/SHA256SUMS `
  ../../../.artifacts/authority-transfer-29864530639/authority.json `
  ../../../.artifacts/authority-transfer-29864530639/chip_strategy.db.zst `
  ../../../.artifacts/authority-transfer-29864530639/site.tar.zst `
  "gs://$bucket/bootstrap/preloaded/"
gcloud run jobs execute twn-stock-bootstrap --region $region --project $project --wait
```

The four `bootstrap/preloaded/` objects are not disposable bootstrap scratch.
They are the permanent generation-pinned archive for every source row that a
rebuilt current-state cache may later supersede. Do not overwrite, prune or
delete them after bootstrap. Keep the E2 and local same-hash copies through
production cutover and rollback verification as additional recovery copies.

Read back `authority/current.json`, its immutable DB/site artifacts and their
object generations before the first writer. Then create Cloudflare secret
versions from a hidden/temporary input mechanism, enable `runtime_enabled`, and
keep the scheduler disabled. Run all six jobs manually in shadow and inspect
their Cloud Run logs, GCS pointer, exact `gcp-shadow` Pages manifest and
Chromium smoke. The backup job always uploads/downloads a four-file GCS backup
release and commits byte-identical evidence plus an independent final-guard
marker; an R2 third copy is optional via `r2_backup_enabled=true`. Only after
manual smoke may `scheduler_enabled=true` collect shadow evidence. The
scheduler is not cutover approval: five consecutive official sessions and
their next-morning restore evidence must pass before production switch or
hosted schedule removal.

## Transactional production cutover

`cutover_enabled=false` and `publish_target="shadow"` are the safe defaults.
After five official sessions are ready, first recover a Pages Write token for
the exact production account/project (or explicitly approve a new URL). Set
the production project and HTTPS origin, enable only the manual cutover job,
and apply while persistent writers still publish to shadow.

The cutover job also proves migration scope is complete rather than only five
days. While it holds the global writer lease, it re-downloads the exact four
source objects, verifies the before/after generation set, safely restores the
portable DB/site, and runs the schema-v2 full-history audit against the latest
accepted pointer. All historical source primary keys and published per-stock
D/W/M/analysis assets must be present in the candidate. Superseded
`stock_segment_map` and rolling-five `strategy_lab_snapshot` keys may remain
only in the verified source archive. The immutable v2 report is bound by
generation and SHA-256 into the schema-v2 production marker; recurring
production writers refuse the lease if either that report or any source object
generation changes.

The live ignored `terraform.tfvars` intentionally does not persist the
root-controlled production project or URL. Pass both values on every fresh
cutover plan; omitting either must fail closed. For the existing production
site, prepare the one-shot cutover resources with:

Before that plan, drain every GitHub-hosted writer and capture one final
default-branch production authority. The five-session observation does not
freeze the still-live hosted caches, so this final checkpoint is required even
when an earlier checkpoint has already been reconciled. Dispatch the owner-only
workflow on `main`, wait for terminal success, download its private artifact,
and stage the extracted four-file directory with the local authenticated GCP
identity:

```sh
python -m pip install -r requirements-gcp-ops.txt
gcloud auth application-default print-access-token >/dev/null
gh workflow run capture-hosted-authority.yml \
  --repo ayakasanma/twn_stock_market_analysis --ref main
gh run watch HOSTED_CAPTURE_RUN_ID \
  --repo ayakasanma/twn_stock_market_analysis --exit-status
gh run download HOSTED_CAPTURE_RUN_ID \
  --repo ayakasanma/twn_stock_market_analysis \
  --name hosted-production-authority-HOSTED_CAPTURE_RUN_ID-1 \
  --dir .artifacts/hosted-authority-HOSTED_CAPTURE_RUN_ID
python -m scripts.ops.gcp_pipeline \
  --bucket twn-stock-market-20260728-twn-stock-authority \
  stage-hosted-checkpoint \
  --bundle .artifacts/hosted-authority-HOSTED_CAPTURE_RUN_ID
```

The ADC probe must succeed without printing or persisting its token. Ordinary
`gcloud auth login` state is not a substitute for Application Default
Credentials used by the Python Storage client. If the probe fails, run the
interactive `gcloud auth application-default login` before the maintenance
window and repeat the read-only probe; never export a service-account key.

`stage-hosted-checkpoint` independently seals, SHA-checks and restores the
bundle, derives `bootstrap/hosted-checkpoints/<run>-<attempt>` from its signed
provenance, uploads all four objects with generation zero, then downloads and
hashes each object again. It prints the exact prefix and four
`NAME=GENERATION` values required by `reconcile-hosted`. A pre-existing prefix
is immutable. A failed or indeterminate upload removes only byte-verified
objects created by that attempt at their exact generations; it never deletes a
previous checkpoint. Run the existing manual Cloud Run bootstrap job once with
the printed prefix and all four `--checkpoint-generation` values, wait for
terminal success, and prove the new `hosted-reconcile` pointer/evidence binding
before planning cutover. Do not let any hosted writer start after this final
capture; if one does, discard the maintenance window and repeat drain,
capture, stage and reconciliation with a new workflow run.

Use the prefix and generations printed by the staging report in this exact
execution override (the bootstrap job's stored `seed-preloaded` arguments must
not be changed persistently):

```sh
CHECKPOINT_PREFIX='bootstrap/hosted-checkpoints/HOSTED_CAPTURE_RUN_ID-1'
SHA256SUMS_GENERATION='...'
AUTHORITY_GENERATION='...'
DATABASE_GENERATION='...'
SITE_GENERATION='...'
gcloud run jobs execute twn-stock-bootstrap \
  --project=twn-stock-market-20260728 \
  --region=us-west1 \
  --wait \
  --args="--bucket,twn-stock-market-20260728-twn-stock-authority,reconcile-hosted,--checkpoint-prefix,${CHECKPOINT_PREFIX},--checkpoint-generation,SHA256SUMS=${SHA256SUMS_GENERATION},--checkpoint-generation,authority.json=${AUTHORITY_GENERATION},--checkpoint-generation,chip_strategy.db.zst=${DATABASE_GENERATION},--checkpoint-generation,site.tar.zst=${SITE_GENERATION}"
gcloud storage cat \
  gs://twn-stock-market-20260728-twn-stock-authority/authority/current.json
```

The execution must be terminal-success, the new pointer must remain
`publish_target=shadow` with stage `hosted-reconcile`, its `history_sources`
must append exactly this prefix/four generations plus immutable reconciliation
evidence, and the writer lease must be absent afterward. A command submission
or running LRO is not success.

Then prepare the one-shot cutover resources:

```sh
terraform -chdir=ops/gcp/terraform plan -out=prep-cutover.tfplan \
  -var='cutover_enabled=true' \
  -var='publish_target=shadow' \
  -var='cloudflare_production_project=twn-stock-market-analysis' \
  -var='cloudflare_production_url=https://twn-stock-market-analysis.pages.dev'
terraform -chdir=ops/gcp/terraform show prep-cutover.tfplan
```

Review the saved plan before applying it. From the current shadow state it must
contain exactly five creates and no updates, deletes, or replacements: the
manual cutover job, its Scheduler read role and binding, and the two production
secret accessors. Do not reuse this plan after any state change; generate a
fresh plan with the same four explicit variables.

Pause `twn-stock-dispatcher`, wait for every Cloud Run job and the global
writer lease to quiesce, then execute `twn-stock-cutover` once. The job proves
the scheduler is `PAUSED`, holds the global lease, reruns the five-session
collector without nesting a second lease, fingerprints the exact authority
pointer and acceptance generations, and deploys those exact site bytes. It
records the newest successful production deployment and manifest before the
upload. An indeterminate upload or any HTTP/data/Chromium/post-deploy
fingerprint failure calls the Cloudflare Pages rollback API for that exact
prior deployment and waits for its manifest to return. Only a verified new
production deployment may create generation-zero
`evidence/cutover/production.json`.

The preparatory `cutover_enabled=true` apply adds only the manual cutover job,
its scheduler-read permission and production-secret access. It must not revise
the six shadow writer templates merely to expose the production URL. That URL,
production project, production secret pair and `--publish production` all move
into writer revisions together only after the cutover marker commits.

Do not set `publish_target="production"` until that marker exists. Recurring
writers independently validate its schema, five-session suffix, production
project and exact URL before taking the writer lease, so a Terraform variable
change alone cannot bypass cutover. Keep the dispatcher paused after the
cutover job and its production manifest/8358/ETF/Chromium smoke pass. Merge PR
#45 at that point to remove only the seven hosted schedules, prove those
default-branch triggers are absent, preserve every manual rescue plus the OCI
mirror schedule, and drain hosted writer queues. Only then apply the production
writer target, verify its exact project/URL/secret/argument revisions, resume
the dispatcher, and require one automatic HTTP 200 tick plus the production
contract again. This ordering prevents a GCP/hosted dual-writer window. A
second cutover is deliberately rejected; rollback/re-cutover requires an
explicit incident procedure, not deletion of the marker during ordinary
operation.

After the production marker, smoke, PR #45 merge, trigger removal and queue
drain are all proven, create another fresh plan:

```sh
terraform -chdir=ops/gcp/terraform plan -out=production-cutover.tfplan \
  -var='cutover_enabled=false' \
  -var='publish_target=production' \
  -var='cloudflare_production_project=twn-stock-market-analysis' \
  -var='cloudflare_production_url=https://twn-stock-market-analysis.pages.dev'
terraform -chdir=ops/gcp/terraform show production-cutover.tfplan
```

It may update only the six writer templates to the production project, exact
URL, production secret pair and `--publish production`; remove the two shadow
secret accessors; and retire the one-shot cutover job plus its dedicated
Scheduler-read resources while retaining both production accessors. Any
replacement or unrelated change is a stop condition. Apply only that freshly
reviewed plan, then explicitly resume Scheduler and verify the automatic tick.

The dispatcher service needs an explicit `GOOGLE_CLOUD_PROJECT` environment
value in addition to the bucket, region and job prefix. Cloud Run does not
guarantee that project ID variable automatically. If the first authenticated
scheduler request returns 500, pause the scheduler, restore the Terraform env
contract, apply, and manually trigger one no-event request before resuming;
never make the endpoint public to work around dispatcher errors.

Job-level `roles/run.invoker` starts a Cloud Run Job but does not grant
`run.operations.get` on the regional long-running operation returned by
`RunJob`. Terraform therefore binds the dispatcher to the project custom role
`twnStockDispatcherOperationViewer`, containing only `run.operations.get`.
Without it, the first dispatch can start the writer while later reconciliation
calls return HTTP 500; do not treat a successful start as terminal success.

Backup retention runs only after the independent marker is durable. It keeps
the newest backup for each of the latest eight authority target dates, so a
manual rerun of one unchanged target cannot evict a different session. The
acceptance reader also requires all four recorded object generations to still
exist; evidence JSON without its restorable GCS release is invalid.
