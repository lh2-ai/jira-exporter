# Jira Exporter

Exports everything a Jira Cloud site's REST API will give you, then optionally pushes it to S3.
That covers site settings, projects, and every issue with its complete change history, comments,
worklogs, links, watchers and attachments.

There are two ways to run it:

- **The web UI** (`app.py`): enter the credentials, check the login, start, stop, resume and push to S3.
- **Headless** (`run_headless.sh`): set environment variables, export, push. Good for EC2 and cron.

Both run the same exporter (`jira_export.py`, standard library only) and write the same output, so a
run started in one can be resumed from the other.

**There are no filters.** Every run exports every project the account can see, every issue,
every attachment file, remote links, watchers and the site settings. There is no option to
narrow it by project, JQL, date or data type. What a run can't reach is decided only by the
token's account and scopes (section 1).

---

## Quick start

Needs Python 3.9 or newer. The exporter uses only the standard library; `boto3` is needed only for the S3 push.

```bash
git clone https://github.com/lh2-ai/jira-exporter.git
cd jira-exporter
pip install -r requirements.txt   # boto3, only for S3
python3 app.py                    # web UI on http://127.0.0.1:8805
```

Or, without the UI:

```bash
export JIRA_SITE=https://yourcompany.atlassian.net JIRA_EMAIL=you@company.com JIRA_API_TOKEN=...
python3 jira_export.py --check    # confirm the login and count issues; exports nothing
python3 jira_export.py            # the full export
```

Exports are written to `./outputs/jira-export/<site>/`. Set `DATALABS_OUTPUTS_DIR` to use another
root, or pass `--out <dir>` to `jira_export.py`. Credentials are read from the environment or entered
in the UI; nothing is stored on disk.

---

## 1. What credentials you need

### Jira: an Atlassian API token

| You need | Where |
|---|---|
| **Site URL** | `https://<yourcompany>.atlassian.net` |
| **Email** | The email of the Atlassian account the token belongs to |
| **API token** | [id.atlassian.com → Security → API tokens](https://id.atlassian.com/manage-profile/security/api-tokens) |

**Create API token** (recommended) gives a plain token. It can do whatever its account can do. Give
it a short expiry and revoke it after the export.

**Create API token with scopes** gives a token limited to the scopes you tick. The exporter detects a
scoped token and sends its requests through Atlassian's gateway (`api.atlassian.com/ex/jira/<cloudId>`)
automatically. For a read-only export, tick:

| For | Scopes |
|---|---|
| Issues, comments, worklogs, attachments, history, filters, dashboards | `read:jira-work` |
| Users and groups | `read:jira-user` |
| Workflows, schemes, screens, field configurations, custom field options | `manage:jira-configuration` (Atlassian has no read-only scope for these) |
| Project roles, project permission and notification schemes | `manage:jira-project` |
| Boards, board configuration, sprints | Jira Software scopes: `read:board-scope:jira-software`, `read:board-scope.admin:jira-software`, `read:sprint:jira-software` |
| Service desks | Jira Service Management read scopes (only if the site uses JSM) |

Atlassian renames scopes from time to time. If one of these isn't offered, pick the closest read
scope the token screen shows.

### The account matters more than the token

A token can never do more than its account is allowed to. What a regular user's token gets and
what it misses:

| Data | Regular user | Project admin | **Jira admin** |
|---|---|---|---|
| Issues they can browse, with history, comments, worklogs, attachments | yes | yes | yes (all projects) |
| Users, groups, filters, dashboards, fields | yes | yes | yes |
| Project roles, permission and notification schemes | no | their projects | yes |
| Workflows, schemes, screens, field configurations, custom field options, security schemes | no | no | yes |

On a regular account the refused sections are logged to `errors.jsonl` and skipped. The export
still completes.

**For a complete export, use a Jira admin's plain API token.**

### AWS (only if you push to S3)

- **On EC2**: give the instance an IAM role (an instance profile) and leave the key fields blank.
  Nothing secret then exists on the box.
- **Elsewhere**: an access key ID and secret key, plus a session token for temporary credentials.
  Enter them in the UI, or set the usual `AWS_*` environment variables for headless runs.

The minimum IAM policy is in [ec2/iam-policy.json](ec2/iam-policy.json): list the bucket, write
objects under your prefix. If the bucket uses SSE-KMS, also allow `kms:GenerateDataKey` on its key.

---

## 2. Running it

### Web UI on your machine

```bash
pip install boto3          # only needed for S3; the export itself is stdlib
python3 app.py             # then open http://127.0.0.1:8805
```

1. **Jira** section: fill in the site, email and token, then click **Check login & count issues**.
   This exports nothing; it confirms the login and shows each project's issue count.
2. **Export** section: nothing to choose about the data. Workers and requests per second only
   change speed; **Refresh** rescans everything for changes.
3. **S3** section (optional): bucket, region and prefix. Click **Test bucket access**, then tick
   **Push the export to S3 when it finishes**.
4. Click **Start / resume export**. **Stop** saves progress; **Start** again with the same site
   resumes. **Push existing export to S3 now** uploads what is already on disk.

### Headless

```bash
export JIRA_SITE=https://yourcompany.atlassian.net JIRA_EMAIL=you@company.com JIRA_API_TOKEN=...
export S3_BUCKET=my-bucket S3_PREFIX=jira-exports AWS_REGION=ap-south-1   # optional
./run_headless.sh
```

To pass extra exporter flags, set `EXPORT_ARGS`, for example `EXPORT_ARGS="--refresh --max-rps 5"`.
The only flags are `--refresh`, `--workers` and `--max-rps`; none of them leaves data out.

### On EC2

**1. Launch an instance.**
- AMI: Amazon Linux 2023 or Ubuntu 22.04+.
- Size: `t3.small` is plenty. The export is network-bound and capped by Jira's rate limit.
- Disk: enough EBS for the attachments, plus headroom.
- Security group: inbound SSH only. The UI is never exposed to the internet.
- IAM role: attach one carrying [ec2/iam-policy.json](ec2/iam-policy.json), with your bucket and
  prefix filled in.

**2. Copy the tool up and install it.** `setup.sh` installs Docker, builds the image, and runs the
UI as a container that restarts on reboot.

```bash
scp -r jira-exporter ec2-user@<ip>:~
ssh ec2-user@<ip> 'sudo bash ~/jira-exporter/ec2/setup.sh'
```

**3. Open the UI through an SSH tunnel.**

```bash
ssh -L 8805:127.0.0.1:8805 ec2-user@<ip>
```

Then browse to http://localhost:8805. Leave the AWS key fields blank, and the instance role is used.

Exports live in `/opt/jira-exporter/data/jira-export/<site>/` on the instance and survive container
restarts. The UI keeps working through long runs, and closing the tunnel doesn't stop a running
export.

**Headless on EC2, without the UI:**

```bash
sudo docker run --rm -v /opt/jira-exporter/data:/data \
  -e JIRA_SITE -e JIRA_EMAIL -e JIRA_API_TOKEN -e S3_BUCKET -e S3_PREFIX -e AWS_REGION \
  jira-exporter ./run_headless.sh
```

To protect the UI with a password as well, set `UI_PASSWORD=...` when you run `setup.sh`. The UI
will then ask for it through HTTP basic auth; any username works.

---

## 3. What you get

```
jira-export/<site>/
  config/*.json               site settings (whatever the account may read)
  projects/<KEY>/*.json       project, components, versions, roles, statuses, schemes
  issues/<KEY>/<ISSUE>.json   one file per issue (see below)
  attachments/<KEY>/<ISSUE>/<attachment-id>__<filename>
  issues.csv                  one row per issue: key, type, status, summary, people, dates, counts
  summary.json                counts, errors, HTTP and rate-limit stats for the last run
  state.json                  resume cursor per project
  export.log, errors.jsonl, ratelimit.log
```

Each issue file contains these keys:

| Key | Contents |
|---|---|
| `issue` | The issue as Jira returns it with `fields=*all`, minus `comment` and `worklog` (see the next rows) |
| `changelog` | The complete change history, oldest first |
| `comments` | Every comment |
| `worklogs` | Every worklog |
| `remote_links` | External links on the issue |
| `watchers` | Who watches the issue |
| `attachments` | Each attachment's ID, filename, size and type, plus its local path |
| `complete` | `false` if anything for this issue failed; the next run retries it |
| `problems` | What failed, when `complete` is `false` |

Jira's search returns only the first page of comments and worklogs with each issue, so the exporter
removes those partial lists from `fields` and stores the full ones as `comments` and `worklogs`.

In S3 the same tree is stored under `s3://<bucket>/<prefix>/<site>/`.

---

## 4. Rate limits, resuming, re-running

**Rate limits.** Jira Cloud enforces three limits:
- an hourly points quota (default 65,000 points per hour; up to 500,000 on a per-site pool),
- a per-second burst limit for each endpoint,
- a per-issue write limit (an export doesn't write).

All three answer HTTP 429. When that happens, the exporter pauses every worker for the time Jira's
`Retry-After` header gives, and logs each 429 with Jira's `RateLimit-Reason` to `ratelimit.log`.
`--max-rps` (default 8) sets the ceiling across all workers.

**Cost of an export.** About 1 request per 100 issues for search, plus about 1 per 1,000 issues for
change history, plus 2 per issue for remote links and watchers (unless you turn them off), plus 1
per attachment. A 5,000-issue site takes about half an hour, not counting attachments.

**Resuming.** Run the same thing again: finished projects are skipped, and an interrupted project
continues after its last saved issue.

**Re-running for updates.** Tick **Refresh**, or pass `--refresh`, to rescan every project. Issues
whose `updated` timestamp hasn't changed are not fetched again.

**S3 push.** Re-running the push uploads only new or changed files. A file is unchanged when its
MD5 matches the object's ETag; files of 64 MB and over are compared by size. On SSE-KMS buckets
the ETag isn't an MD5, so small files are re-uploaded every time.

---

## 5. What the REST API cannot export

- Issues in **archived** projects. Restore the project first, or use the backup.
- **Jira Automation** rules.
- Deleted issues.
- Jira Service Management customers and organizations.

**Settings → System → Backup manager** (a Jira admin, attachments ticked) produces a full site
backup that includes all of these. It can be run once every 48 hours.

---

## 6. Troubleshooting

| Symptom | Cause |
|---|---|
| `FATAL: 401 Unauthorized` | Wrong email or token, or a revoked or expired token. Only a failing `/myself` check produces this. |
| `refused (401: token scope or permission), skipped` | A scoped token without that scope ("scope does not match"), or Jira saying "you cannot edit the configuration of this project". |
| 403 on workflows, schemes or screens | The account isn't a Jira admin. |
| 400 "Selected project does not exist" on a project's notification scheme | The same permission refusal, worded differently by Jira. |
| Many `429 rate limited` lines | Expected on big sites. Lower `--max-rps`, or turn off per-issue extras. |
| Fewer issues than the count in the check | The count is approximate, and issues you cannot browse are invisible to the API. `export.log` notes the difference per project. |

## Files

| File | Role |
|---|---|
| `jira_export.py` | The exporter (CLI). `python3 jira_export.py --help` lists every flag. |
| `s3_sync.py` | Pushes an export directory to S3 (CLI and library). |
| `app.py` + `ui.html` | The web UI, on 127.0.0.1:8805 by default. |
| `run_headless.sh` | Export, then push, from environment variables. |
| `Dockerfile` | `python:3.12-slim` + boto3. Runs the UI by default. |
| `ec2/setup.sh` | Installs Docker on EC2, builds the image, and starts the UI on 127.0.0.1. |
| `ec2/iam-policy.json` | The minimum S3 policy for the instance role or user. |
| `tests/mock_jira.py` | A mock Jira Cloud (paging, 429s, attachments) used to test all of the above. |
