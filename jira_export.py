#!/usr/bin/env python3
"""Complete Jira Cloud export over the REST API. Resumable and rate-limit aware.

Run (Python 3.9+, stdlib only; see README.md for the UI, Docker and EC2):
    python3 jira_export.py --check     # auth + size estimate, exports nothing
    python3 jira_export.py             # full export

There are deliberately no filters: every project the account can see, every issue,
every attachment, the site configuration, remote links and watchers, every run.

Credentials come from the environment (inside the DataLabs workspace, also DataLabs/.env):
    JIRA_SITE=https://acme.atlassian.net     (or just "acme")
    JIRA_EMAIL=you@company.com
    JIRA_API_TOKEN=...                        (id.atlassian.com -> Security -> API tokens)

What it writes, under outputs/jira-export/<site-host>/ (or --out):
    config/*.json              site configuration: fields (+ custom field contexts/options),
                               issue types, statuses, priorities, resolutions, link types,
                               workflows and every scheme, screens, filters, dashboards,
                               users, groups (+ members), boards (+ config, sprints),
                               service desks, archived projects
    projects/<KEY>/*.json      project, components, versions, roles, statuses
    issues/<KEY>/<ISSUE>.json  one file per issue: every field, the full changelog, all
                               comments, all worklogs, remote links, watchers, attachment
                               index ("comment" and "worklog" are moved out of fields into
                               the full top-level lists, since fields only holds a page)
    attachments/<KEY>/<ISSUE>/<id>__<filename>
    issues.csv                 one row per issue, for a quick look
    summary.json, state.json, export.log, errors.jsonl, ratelimit.log

Resuming: run the same command again. Projects already finished are skipped; an
interrupted project continues after the last issue key it saved. Issues whose file is
already complete and whose `updated` timestamp has not changed are not re-fetched, so
`--refresh` (rescan everything) only pays for the search pages plus changed issues.
Issues deleted in Jira since an earlier run stay on disk.

Rate limits: a 429 pauses every worker for Retry-After (or an exponential backoff when
the header is missing); 5xx and network errors retry with backoff. Every 429 and every
near-limit warning is logged with its RateLimit-Reason to ratelimit.log. --max-rps caps
the request rate across all workers.

Not covered by the public REST API, so not exported: issues in archived projects,
Jira Automation rules, issue-level history of deleted issues, and Jira Service Management
customer/organization data beyond the service desk list. For those, use Settings ->
System -> Backup manager.
"""
from __future__ import annotations

import argparse
import base64
import csv
import http.client
import json
import os
import random
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

# Inside the DataLabs workspace this honours its .env and outputs/ invariants; standalone
# (EC2, Docker) it reads the environment and writes under $DATALABS_OUTPUTS_DIR or ./outputs.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    from datalabs_paths import env, outputs_for  # noqa: E402
except ImportError:
    def env(*names: str, default: str = "") -> str:
        for name in names:
            if os.environ.get(name):
                return os.environ[name]
        return default

    def outputs_for(component: str, *parts: str) -> Path:
        root = os.environ.get("DATALABS_OUTPUTS_DIR") or str(Path(__file__).resolve().parent / "outputs")
        return Path(root).joinpath(component, *parts)

COMPONENT = "jira-export"
API = "/rest/api/3"
AGILE = "/rest/agile/1.0"
RL_HEADERS = (
    "Retry-After", "RateLimit-Reason", "X-RateLimit-Limit", "X-RateLimit-Remaining",
    "X-RateLimit-Reset", "X-RateLimit-NearLimit", "Beta-Retry-After",
)
SELECT_FIELD_MARKERS = ("select", "radiobuttons", "multicheckboxes", "cascading")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_name(name: str, limit: int = 150) -> str:
    cleaned = re.sub(r"[^\w.\- ]", "_", name or "file").strip(" .") or "file"
    return cleaned[:limit]


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class JiraError(Exception):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} {url}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class Fatal(Exception):
    pass


# ── HTTP client ──────────────────────────────────────────────────────────────

class Client:
    def __init__(self, base: str, email: str, token: str, max_rps: float, out: Path,
                 log, max_retries: int = 8, max_429: int = 200):
        self.base = base.rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self.min_interval = 1.0 / max_rps if max_rps > 0 else 0.0
        self.max_retries = max_retries
        self.max_429 = max_429
        self.log = log
        self.rl_path = out / "ratelimit.log"
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self._paused_until = 0.0
        self.stats = {"requests": 0, "http_429": 0, "http_5xx": 0, "net_errors": 0,
                      "bytes_downloaded": 0, "last_remaining": None}

    # one global gate: spacing between requests, plus a pause every worker honours
    def _throttle(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                wait = max(self._paused_until - now, self._next_slot - now)
                if wait <= 0:
                    self._next_slot = now + self.min_interval
                    return
            time.sleep(min(wait, 5.0))

    def _pause(self, seconds: float) -> None:
        with self._lock:
            self._paused_until = max(self._paused_until, time.monotonic() + seconds)

    def _note(self, status: int, headers, path: str) -> None:
        with self._lock:
            self.stats["requests"] += 1
            remaining = headers.get("X-RateLimit-Remaining") if headers else None
            if remaining is not None:
                self.stats["last_remaining"] = remaining
        if headers is None:
            return
        near = (headers.get("X-RateLimit-NearLimit") or "").lower() == "true"
        if status == 429 or near:
            found = {h: headers.get(h) for h in RL_HEADERS if headers.get(h) is not None}
            line = json.dumps({"at": now_iso(), "status": status, "path": path.split("?")[0],
                               **found})
            with self._lock:
                with self.rl_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

    @staticmethod
    def _retry_after(headers, attempt: int) -> float:
        for name in ("Retry-After", "Beta-Retry-After"):
            value = headers.get(name) if headers else None
            if value:
                try:
                    return max(1.0, float(value))
                except ValueError:
                    pass
        return min(120.0, 2.0 ** attempt) * random.uniform(0.8, 1.2)

    def request(self, method: str, path: str, params=None, body=None, stream_to: Path | None = None):
        url = path if path.startswith("http") else self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        attempt = 0
        throttled = 0
        while True:
            self._throttle()
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", self.auth)
            req.add_header("Accept", "*/*" if stream_to else "application/json")
            req.add_header("User-Agent", "datalabs-jira-export/1.0")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    self._note(resp.status, resp.headers, path)
                    if stream_to is not None:
                        return self._stream(resp, stream_to)
                    payload = resp.read()
                    return json.loads(payload) if payload.strip() else None
            except urllib.error.HTTPError as exc:
                headers = exc.headers
                text = exc.read()[:4000].decode("utf-8", errors="replace")
                self._note(exc.code, headers, path)
                if exc.code == 429:
                    throttled += 1
                    with self._lock:
                        self.stats["http_429"] += 1
                    if throttled > self.max_429:
                        raise JiraError(exc.code, url, text)
                    delay = self._retry_after(headers, throttled)
                    reason = headers.get("RateLimit-Reason") if headers else None
                    self.log(f"  429 rate limited ({reason or 'no reason header'}); "
                             f"pausing all workers {delay:.0f}s")
                    self._pause(delay)
                    continue
                if exc.code in (500, 502, 503, 504) and attempt < self.max_retries:
                    attempt += 1
                    with self._lock:
                        self.stats["http_5xx"] += 1
                    time.sleep(self._retry_after(headers, attempt))
                    continue
                # Jira also answers 401 for "scope does not match" (scoped tokens) and for
                # some permission refusals, so only a failing /myself means a bad login.
                if exc.code == 401 and not self._login_ok(path):
                    raise Fatal("401 Unauthorized: check JIRA_EMAIL / JIRA_API_TOKEN") from None
                raise JiraError(exc.code, url, text) from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                    http.client.HTTPException) as exc:
                if attempt >= self.max_retries:
                    raise JiraError(0, url, f"network error: {exc}") from None
                attempt += 1
                with self._lock:
                    self.stats["net_errors"] += 1
                time.sleep(min(30.0, 2.0 ** attempt))  # 8 tries ~ 2.5 min, then give up

    def _login_ok(self, failed_path: str) -> bool:
        if failed_path.rstrip("/").endswith("/myself"):
            return False
        req = urllib.request.Request(self.base + f"{API}/myself")
        req.add_header("Authorization", self.auth)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def _stream(self, resp, dest: Path) -> int:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        size = 0
        with tmp.open("wb") as fh:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                size += len(chunk)
        os.replace(tmp, dest)
        with self._lock:
            self.stats["bytes_downloaded"] += size
        return size

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, body, params=None):
        return self.request("POST", path, params=params, body=body)

    # Jira has three paging styles; this handles all of them.
    def paged(self, path, params=None, key="values", page=50):
        out, start = [], 0
        while True:
            p = dict(params or {})
            p.update(startAt=start, maxResults=page)
            resp = self.get(path, p)
            if isinstance(resp, list):                       # e.g. /users/search
                if not resp:
                    return out
                out.extend(resp)
                start += len(resp)
                continue
            items = (resp or {}).get(key) or []
            out.extend(items)
            if not items or resp.get("isLast") is True:
                return out
            start = int(resp.get("startAt", start)) + len(items)
            total = resp.get("total")
            if total is not None and start >= int(total):
                return out

    def paged_sd(self, path, params=None):                   # servicedeskapi style
        out, start = [], 0
        while True:
            p = dict(params or {})
            p.update(start=start, limit=50)
            resp = self.get(path, p) or {}
            items = resp.get("values") or []
            out.extend(items)
            if not items or resp.get("isLastPage", True):
                return out
            start += len(items)


# ── export context ───────────────────────────────────────────────────────────

def full_record(rec: dict) -> bool:
    """False for an issue file written by an older, filtered run (remote links skipped or
    attachments only indexed), so the issue is fetched again rather than kept."""
    return "remote_links" in rec and all(a.get("path") for a in rec.get("attachments") or [])


# Bumped when an earlier run's state can no longer be trusted as a complete export; a
# state.json without it came from a version that allowed filters, so it is rescanned.
STATE_FORMAT = 2


class Exporter:
    def __init__(self, client: Client, out: Path, args, log):
        self.c = client
        self.out = out
        self.args = args
        self.log = log
        self.state_path = out / "state.json"
        self.state = read_json(self.state_path, {}) or {}
        self.state.setdefault("projects", {})
        self._state_lock = threading.Lock()
        self._err_lock = threading.Lock()
        self.errors = 0
        self.bulk_changelog = True
        self.counts = {"issues_written": 0, "issues_unchanged": 0, "issues_incomplete": 0,
                       "attachments_downloaded": 0, "attachments_skipped": 0}
        self._count_lock = threading.Lock()

    def bump(self, name: str):
        with self._count_lock:
            self.counts[name] += 1

    def save_state(self):
        with self._state_lock:
            write_json(self.state_path, self.state)

    def error(self, where: str, exc: Exception):
        self.errors += 1
        rec = {"at": now_iso(), "where": where, "error": str(exc)[:1000],
               "status": getattr(exc, "status", None)}
        with self._err_lock:
            with (self.out / "errors.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")

    def try_fetch(self, name: str, fn, quiet_statuses=(403, 404)):
        try:
            return fn()
        except JiraError as exc:
            self.error(name, exc)
            if exc.status == 401:
                self.log(f"  - {name}: refused (401: token scope or permission), skipped")
            elif exc.status not in quiet_statuses:
                self.log(f"  ! {name}: {exc}")
            return None

    # ── site configuration ──────────────────────────────────────────────────

    def export_config(self):
        cfg = self.out / "config"
        c = self.c
        simple = {
            "server_info": lambda: c.get(f"{API}/serverInfo"),
            "myself": lambda: c.get(f"{API}/myself", {"expand": "groups,applicationRoles"}),
            "fields": lambda: c.get(f"{API}/field"),
            "issue_types": lambda: c.get(f"{API}/issuetype"),
            "statuses": lambda: c.get(f"{API}/status"),
            "status_categories": lambda: c.get(f"{API}/statuscategory"),
            "priorities": lambda: c.paged(f"{API}/priority/search"),
            "resolutions": lambda: c.paged(f"{API}/resolution/search"),
            "issue_link_types": lambda: c.get(f"{API}/issueLinkType"),
            "project_categories": lambda: c.get(f"{API}/projectCategory"),
            "project_roles": lambda: c.get(f"{API}/role"),
            "projects_archived": lambda: c.paged(f"{API}/project/search", {
                "status": "archived", "expand": "description,lead,issueTypes,url,insight"}),
            "workflows": self._workflows,
            "workflow_schemes": lambda: c.paged(f"{API}/workflowscheme"),
            "issue_type_schemes": lambda: c.paged(f"{API}/issuetypescheme"),
            "issue_type_scheme_mappings": lambda: c.paged(f"{API}/issuetypescheme/mapping"),
            "issue_type_screen_schemes": lambda: c.paged(f"{API}/issuetypescreenscheme"),
            "screens": lambda: c.paged(f"{API}/screens"),
            "screen_schemes": lambda: c.paged(f"{API}/screenscheme"),
            "field_configurations": lambda: c.paged(f"{API}/fieldconfiguration"),
            "field_configuration_schemes": lambda: c.paged(f"{API}/fieldconfigurationscheme"),
            "permission_schemes": lambda: c.get(f"{API}/permissionscheme", {"expand": "all"}),
            "notification_schemes": lambda: c.paged(f"{API}/notificationscheme", {"expand": "all"}),
            "issue_security_schemes": lambda: c.get(f"{API}/issuesecurityschemes"),
            "filters": lambda: c.paged(f"{API}/filter/search", {
                "expand": "description,jql,owner,sharePermissions,editPermissions,"
                          "subscriptions,viewUrl,favouritedCount"}),
            "dashboards": lambda: c.paged(f"{API}/dashboard/search", {
                "expand": "description,owner,sharePermissions,editPermissions,viewUrl"}),
            "users": lambda: c.paged(f"{API}/users/search", page=1000),
            "groups": lambda: c.paged(f"{API}/group/bulk"),
            "boards": lambda: c.paged(f"{AGILE}/board"),
            "service_desks": lambda: c.paged_sd("/rest/servicedeskapi/servicedesk"),
        }
        got = {}
        for name, fn in simple.items():
            data = self.try_fetch(f"config/{name}", fn)
            if data is not None:
                write_json(cfg / f"{name}.json", data)
                got[name] = data
        self.log(f"  config: {len(got)}/{len(simple)} sections exported")

        # dependent sections
        groups = got.get("groups") or []
        members = {}
        for g in groups:
            gid = g.get("groupId")
            if gid:
                m = self.try_fetch(f"config/group_members/{g.get('name')}", lambda gid=gid: c.paged(
                    f"{API}/group/member", {"groupId": gid, "includeInactiveUsers": "true"}))
                members[g.get("name") or gid] = m
        if groups:
            write_json(cfg / "group_members.json", members)

        contexts = {}
        for f in got.get("fields") or []:
            if not f.get("custom"):
                continue
            fid = f["id"]
            ctxs = self.try_fetch(f"config/field_contexts/{fid}",
                                  lambda fid=fid: c.paged(f"{API}/field/{fid}/context"))
            if ctxs is None:
                continue
            entry = {"contexts": ctxs}
            ctype = ((f.get("schema") or {}).get("custom") or "").lower()
            if any(m in ctype for m in SELECT_FIELD_MARKERS):
                entry["options"] = {}
                for ctx in ctxs:
                    cid = ctx.get("id")
                    entry["options"][cid] = self.try_fetch(
                        f"config/field_options/{fid}/{cid}",
                        lambda fid=fid, cid=cid: c.paged(f"{API}/field/{fid}/context/{cid}/option"))
            contexts[fid] = entry
        if contexts:
            write_json(cfg / "custom_field_contexts.json", contexts)

        boards = {}
        for b in got.get("boards") or []:
            bid = b.get("id")
            detail = {"board": b}
            detail["configuration"] = self.try_fetch(
                f"config/board/{bid}/configuration", lambda bid=bid: c.get(f"{AGILE}/board/{bid}/configuration"))
            if (b.get("type") or "").lower() == "scrum":
                detail["sprints"] = self.try_fetch(
                    f"config/board/{bid}/sprints", lambda bid=bid: c.paged(f"{AGILE}/board/{bid}/sprint"),
                    quiet_statuses=(400, 403, 404))
            boards[str(bid)] = detail
        if boards:
            write_json(cfg / "boards_detail.json", boards)

    def _workflows(self):
        try:
            return self.c.paged(f"{API}/workflow/search", {
                "expand": "transitions,transitions.rules,transitions.properties,statuses,"
                          "statuses.properties,default,schemes,projects,hasDraftWorkflow,operations"})
        except JiraError as exc:
            if exc.status not in (404, 410):
                raise
            return self.c.paged(f"{API}/workflows/search", {"expand": "values.transitions"})

    # ── projects ────────────────────────────────────────────────────────────

    def list_projects(self):
        return self.c.paged(f"{API}/project/search", {
            "expand": "description,lead,issueTypes,url,projectKeys,insight"})

    def export_project_meta(self, p):
        key, c = p["key"], self.c
        pdir = self.out / "projects" / key
        write_json(pdir / "project.json", p)
        parts = {
            "components": lambda: c.get(f"{API}/project/{key}/components"),
            "versions": lambda: c.get(f"{API}/project/{key}/versions", {"expand": "operations"}),
            "statuses": lambda: c.get(f"{API}/project/{key}/statuses"),
            "roles": lambda: self._project_roles(key),
            "permission_scheme": lambda: c.get(f"{API}/project/{key}/permissionscheme"),
            "notification_scheme": lambda: c.get(f"{API}/project/{key}/notificationscheme"),
            "properties": lambda: c.get(f"{API}/project/{key}/properties"),
        }
        for name, fn in parts.items():
            data = self.try_fetch(f"projects/{key}/{name}", fn)
            if data is not None:
                write_json(pdir / f"{name}.json", data)

    def _project_roles(self, key):
        roles = self.c.get(f"{API}/project/{key}/role") or {}
        out = {}
        for name, url in roles.items():
            out[name] = self.try_fetch(f"projects/{key}/role/{name}", lambda url=url: self.c.get(url))
        return out

    # ── issues ──────────────────────────────────────────────────────────────

    def approx_count(self, jql: str):
        try:
            return (self.c.post(f"{API}/search/approximate-count", {"jql": jql}) or {}).get("count")
        except JiraError as exc:
            self.error("approximate-count", exc)
            return None

    @staticmethod
    def base_jql(key: str) -> str:
        return f'project = "{key}"'

    def export_project_issues(self, p, pool: ThreadPoolExecutor):
        key = p["key"]
        st = self.state["projects"].setdefault(key, {})
        if st.get("done"):
            self.log(f"[{key}] already complete ({st.get('issues', 0)} issues) - skipping")
            return
        base = self.base_jql(key)
        expected = self.approx_count(base)
        st["expected"] = expected
        cursor = st.get("cursor")
        seen = st.get("issues", 0) if cursor else 0
        self.log(f"[{key}] {expected if expected is not None else '?'} issues"
                 + (f", resuming after {cursor}" if cursor else ""))
        token = None
        while True:
            jql = base + (f' AND key > "{cursor}"' if cursor else "") + " ORDER BY key ASC"
            body = {"jql": jql, "fields": ["*all"], "maxResults": 100, "fieldsByKeys": False}
            if token:
                body["nextPageToken"] = token
            try:
                resp = self.c.post(f"{API}/search/jql", body) or {}
            except JiraError as exc:
                if exc.status == 400 and cursor and not token:
                    # the cursor issue was deleted or moved; rescan, unchanged issues are skipped
                    self.log(f"[{key}] resume cursor {cursor} rejected; rescanning project")
                    cursor, seen = None, 0
                    continue
                raise
            issues = resp.get("issues") or []
            if issues:
                self.process_page(key, issues, pool)
                seen += len(issues)
                st["cursor"] = issues[-1]["key"]
                st["issues"] = seen
                self.save_state()
                self.log(f"[{key}] {seen}/{expected if expected is not None else '?'} issues  "
                         f"(requests {self.c.stats['requests']}, 429s {self.c.stats['http_429']})")
            token = resp.get("nextPageToken")
            if not issues or resp.get("isLast", not token) or not token:
                break
        st["done"] = True
        st["finished_at"] = now_iso()
        if expected is not None and seen != expected:
            self.log(f"[{key}] note: exported {seen}, approximate count said {expected}")
        self.save_state()

    def issue_path(self, pkey: str, ikey: str) -> Path:
        return self.out / "issues" / pkey / f"{ikey}.json"

    def process_page(self, pkey, issues, pool):
        todo = []
        for issue in issues:
            path = self.issue_path(pkey, issue["key"])
            old = read_json(path) if path.exists() else None
            if (old and old.get("complete") and full_record(old)
                    and (old.get("issue") or {}).get("fields", {}).get("updated")
                    == issue.get("fields", {}).get("updated")):
                self.bump("issues_unchanged")
                continue
            todo.append(issue)
        if not todo:
            return
        histories = self.fetch_changelogs([i["id"] for i in todo]) if self.bulk_changelog else {}
        results = pool.map(lambda i: self.process_issue(pkey, i, histories.get(str(i["id"]))), todo)
        for _ in results:
            pass

    def fetch_changelogs(self, ids):
        out: dict[str, list] = {}
        token = None
        try:
            while True:
                body = {"issueIdsOrKeys": [str(i) for i in ids], "maxResults": 10000}
                if token:
                    body["nextPageToken"] = token
                resp = self.c.post(f"{API}/changelog/bulkfetch", body) or {}
                for entry in resp.get("issueChangeLogs") or []:
                    out.setdefault(str(entry.get("issueId")), []).extend(entry.get("changeHistories") or [])
                token = resp.get("nextPageToken")
                if not token:
                    return out
        except JiraError as exc:
            if exc.status in (400, 403, 404, 405):
                self.log(f"  bulk changelog unavailable ({exc.status}); using per-issue changelog")
                self.bulk_changelog = False
                self.error("changelog/bulkfetch", exc)
                return {}
            raise

    def process_issue(self, pkey, issue, histories):
        ikey, iid = issue["key"], issue["id"]
        c = self.c
        problems = []
        fields = issue.setdefault("fields", {})

        def collect(name, fn):
            try:
                return fn()
            except JiraError as exc:
                self.error(f"issues/{ikey}/{name}", exc)
                problems.append(f"{name}: HTTP {exc.status}")
                return None

        if histories is None:
            histories = collect("changelog", lambda: c.paged(
                f"{API}/issue/{iid}/changelog", page=100))
        histories = sorted(histories or [], key=lambda h: (h.get("created") or "", str(h.get("id"))))

        inline = fields.pop("comment", None) or {}
        comments = inline.get("comments") or []
        if (inline.get("total") or 0) > len(comments):
            comments = collect("comments", lambda: c.paged(
                f"{API}/issue/{iid}/comment", key="comments", page=100)) or comments

        inline = fields.pop("worklog", None) or {}
        worklogs = inline.get("worklogs") or []
        if (inline.get("total") or 0) > len(worklogs):
            worklogs = collect("worklogs", lambda: c.paged(
                f"{API}/issue/{iid}/worklog", key="worklogs", page=5000)) or worklogs

        record = {
            "exported_at": now_iso(),
            "issue": issue,
            "changelog": histories,
            "comments": comments,
            "worklogs": worklogs,
        }
        record["remote_links"] = collect("remotelink", lambda: c.get(f"{API}/issue/{iid}/remotelink"))
        if ((fields.get("watches") or {}).get("watchCount") or 0) > 0:
            record["watchers"] = collect("watchers", lambda: c.get(f"{API}/issue/{iid}/watchers"))

        atts = []
        for a in fields.get("attachment") or []:
            rel = Path("attachments") / pkey / ikey / f"{a.get('id')}__{safe_name(a.get('filename'))}"
            entry = {"id": a.get("id"), "filename": a.get("filename"), "size": a.get("size"),
                     "mimeType": a.get("mimeType"), "created": a.get("created"),
                     "author": (a.get("author") or {}).get("accountId"), "path": str(rel)}
            dest = self.out / rel
            if dest.exists() and a.get("size") is not None and dest.stat().st_size == a["size"]:
                self.bump("attachments_skipped")
            else:
                got = collect(f"attachment/{a.get('id')}", lambda: c.request(
                    "GET", f"{API}/attachment/content/{a.get('id')}",
                    params={"redirect": "false"}, stream_to=dest))
                if got is None:
                    entry["path"] = None
                else:
                    self.bump("attachments_downloaded")
                    if a.get("size") is not None and got != a["size"]:
                        problems.append(f"attachment {a.get('id')}: got {got} bytes, expected {a['size']}")
            atts.append(entry)
        record["attachments"] = atts
        record["problems"] = problems
        record["complete"] = not problems
        write_json(self.issue_path(pkey, ikey), record)
        self.bump("issues_written")
        if problems:
            self.bump("issues_incomplete")

    # ── index ───────────────────────────────────────────────────────────────

    def write_index(self):
        cols = ["project", "key", "id", "issuetype", "status", "summary", "priority", "assignee",
                "reporter", "created", "updated", "resolution", "resolutiondate", "labels",
                "parent", "comments", "worklogs", "changelog_entries", "attachments",
                "attachment_bytes", "complete"]
        n = 0
        tmp = self.out / "issues.csv.tmp"
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            for path in sorted((self.out / "issues").glob("*/*.json")):
                rec = read_json(path)
                if not rec:
                    continue
                f = (rec.get("issue") or {}).get("fields") or {}
                name = lambda o, k="name": (o or {}).get(k) if isinstance(o, dict) else None  # noqa: E731
                w.writerow([
                    path.parent.name, rec["issue"].get("key"), rec["issue"].get("id"),
                    name(f.get("issuetype")), name(f.get("status")), f.get("summary"),
                    name(f.get("priority")), name(f.get("assignee"), "displayName"),
                    name(f.get("reporter"), "displayName"), f.get("created"), f.get("updated"),
                    name(f.get("resolution")), f.get("resolutiondate"),
                    ";".join(f.get("labels") or []), name(f.get("parent"), "key"),
                    len(rec.get("comments") or []), len(rec.get("worklogs") or []),
                    len(rec.get("changelog") or []), len(rec.get("attachments") or []),
                    sum((a.get("size") or 0) for a in rec.get("attachments") or []),
                    rec.get("complete"),
                ])
                n += 1
        os.replace(tmp, self.out / "issues.csv")
        return n


# ── CLI ──────────────────────────────────────────────────────────────────────

def site_cloud_id(site: str):
    try:
        with urllib.request.urlopen(f"{site}/_edge/tenant_info", timeout=30) as resp:
            return json.loads(resp.read()).get("cloudId")
    except (OSError, ValueError):
        return None


def normalize_site(site: str) -> str:
    site = site.strip().rstrip("/")
    if not site:
        return site
    if "://" not in site:
        site = f"https://{site}" if "." in site else f"https://{site}.atlassian.net"
    return site


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", help="Jira site URL or subdomain (default: JIRA_SITE)")
    ap.add_argument("--email", help="Atlassian account email (default: JIRA_EMAIL)")
    ap.add_argument("--out", help="export directory (default: outputs/jira-export/<site-host>)")
    ap.add_argument("--workers", type=int, default=4, help="parallel issue workers (default 4)")
    ap.add_argument("--max-rps", type=float, default=8.0,
                    help="request ceiling across all workers, per second (default 8; 0 = none)")
    ap.add_argument("--refresh", action="store_true",
                    help="rescan every project; unchanged issues are still not re-fetched")
    ap.add_argument("--check", action="store_true", help="verify login and print a size estimate, export nothing")
    args = ap.parse_args(argv)

    site = normalize_site(args.site or env("JIRA_SITE", "JIRA_BASE_URL", "JIRA_URL"))
    email = args.email or env("JIRA_EMAIL", "JIRA_USER")
    token = env("JIRA_API_TOKEN", "JIRA_TOKEN")
    if not (site and email and token):
        print("Missing credentials: set JIRA_SITE, JIRA_EMAIL and JIRA_API_TOKEN in DataLabs/.env",
              file=sys.stderr)
        return 2

    host = urllib.parse.urlparse(site).hostname or "jira"
    out = Path(args.out).expanduser().resolve() if args.out else outputs_for(COMPONENT, host)
    out.mkdir(parents=True, exist_ok=True)
    log_fh = (out / "export.log").open("a", encoding="utf-8")
    log_lock = threading.Lock()

    def log(msg: str):
        line = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
        with log_lock:
            print(line, flush=True)
            log_fh.write(line + "\n")
            log_fh.flush()

    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)

    client = Client(site, email, token, args.max_rps, out, log)
    ex = Exporter(client, out, args, log)
    started = time.monotonic()
    log(f"Jira export of {site} -> {out}")

    try:
        try:
            me = client.get(f"{API}/myself")
        except Fatal:
            # a scoped API token is refused by the site URL and only works through
            # Atlassian's gateway, https://api.atlassian.com/ex/jira/<cloudId>
            cloud_id = site_cloud_id(site)
            if not cloud_id:
                raise
            client.base = f"https://api.atlassian.com/ex/jira/{cloud_id}"
            me = client.get(f"{API}/myself")
            log(f"  scoped token: using the API gateway {client.base}")
        log(f"  signed in as {me.get('displayName')} ({me.get('accountType')})")
        projects = ex.list_projects()
        log(f"  {len(projects)} projects")

        if args.check:
            total = 0
            for p in projects:
                n = ex.approx_count(ex.base_jql(p["key"]))
                total += n or 0
                log(f"    {p['key']:<12} {n if n is not None else '?':>8}  {p.get('name')}")
            pages = -(-total // 100)
            extras = total * 2
            log(f"  total ~{total} issues -> ~{pages} search pages, ~{-(-total // 1000)} changelog "
                f"batches, up to {extras} per-issue extra requests, plus one request per attachment")
            log(f"  at --max-rps {args.max_rps:g}: ~{(pages + extras) / max(args.max_rps, 0.1) / 3600:.1f} h "
                "before attachments, assuming no 429 pauses")
            return 0

        if not args.refresh and ex.state.get("projects") and ex.state.get("format") != STATE_FORMAT:
            log("  state.json predates the no-filter exporter: rescanning everything "
                "(unchanged, complete issues are not fetched again)")
            args.refresh = True
        ex.state["format"] = STATE_FORMAT
        if args.refresh:
            ex.state["projects"] = {}
            ex.state.pop("config_done", None)
            ex.save_state()
        ex.state.setdefault("started_at", now_iso())
        ex.state["site"] = site

        if not ex.state.get("config_done"):
            log("site configuration ...")
            ex.export_config()
            ex.state["config_done"] = now_iso()
            ex.save_state()
        pool = ThreadPoolExecutor(max_workers=max(1, args.workers))
        try:
            for p in projects:
                if not ex.state["projects"].get(p["key"], {}).get("done"):
                    ex.try_fetch(f"projects/{p['key']}/meta", lambda p=p: ex.export_project_meta(p))
                ex.export_project_issues(p, pool)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    except Fatal as exc:
        log(f"FATAL: {exc}")
        return 1
    except KeyboardInterrupt:
        log("interrupted - progress saved; run the same command to resume")
        return 130
    finally:
        if not args.check:
            n = ex.write_index() if (out / "issues").exists() else 0
            summary = {
                "site": site, "finished_at": now_iso(),
                "elapsed_seconds": round(time.monotonic() - started, 1),
                "issues_on_disk": n, **ex.counts, "errors": ex.errors,
                "projects": ex.state.get("projects"), "http": client.stats,
            }
            write_json(out / "summary.json", summary)
            log(f"done: {n} issues on disk, {ex.counts['issues_written']} written this run, "
                f"{ex.counts['issues_incomplete']} incomplete, {ex.errors} errors logged, "
                f"{client.stats['requests']} requests, {client.stats['http_429']} rate-limited")
        log_fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
