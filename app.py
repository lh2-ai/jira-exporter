#!/usr/bin/env python3
"""Web UI for the Jira exporter: enter Jira + AWS credentials, check, export, push to S3.

    python3 app.py                       # http://127.0.0.1:8805
    python3 app.py --host 0.0.0.0        # inside Docker; publish the port on 127.0.0.1 only

One job at a time. The export runs as a child process (jira_export.py), so Stop is a
SIGTERM that saves progress; Start again with the same site resumes where it stopped.

Credentials are held in memory only: the Jira token goes to the child through its
environment, the AWS keys stay in this process. Nothing secret is written to disk or logs.
The server rejects requests whose Host header is not localhost/127.0.0.1 (DNS-rebinding
guard) and cross-origin POSTs. Set UI_PASSWORD to also require HTTP basic auth, and
UI_ALLOWED_HOSTS (comma-separated host[:port]) to accept another Host header.
"""
from __future__ import annotations

import argparse
import base64
import collections
import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import jira_export as je  # noqa: E402

EXPORTER = HERE / "jira_export.py"
UI_FILE = HERE / "ui.html"
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")


def export_dir(site: str) -> Path:
    host = urllib.parse.urlparse(site).hostname or "jira"
    return je.outputs_for(je.COMPONENT, host)


def jira_env(creds: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("JIRA_", "AWS_"))}
    env.update(JIRA_SITE=creds["site"], JIRA_EMAIL=creds["email"],
               JIRA_API_TOKEN=creds["token"], PYTHONUNBUFFERED="1")
    # inside the DataLabs workspace, keep the child from falling back to .env's Jira keys
    env["DATALABS_ENV_FILE"] = os.devnull
    return env


def s3_client(s3: dict):
    import s3_sync  # boto3 is only needed once S3 is used
    return s3_sync.make_client(s3.get("region"), s3.get("access_key"),
                               s3.get("secret_key"), s3.get("session_token"))


def s3_target(s3: dict, site: str):
    host = urllib.parse.urlparse(site).hostname or "jira"
    prefix = "/".join(p for p in [(s3.get("prefix") or "").strip("/"), host] if p)
    return s3["bucket"].strip(), prefix


class Job:
    def __init__(self, kind: str, site: str):
        self.kind = kind                      # "export" or "sync"
        self.site = site
        self.out = export_dir(site)
        self.phase = "starting"
        self.log = collections.deque(maxlen=800)
        self.s3 = {}
        self.s3_url = None
        self.proc: subprocess.Popen | None = None
        self.stop = threading.Event()
        self.started = time.time()
        self.finished = None
        self.error = None

    def add(self, line: str):
        self.log.append(line.rstrip("\n"))

    def view(self) -> dict:
        state = je.read_json(self.out / "state.json", {}) or {}
        summary = je.read_json(self.out / "summary.json", {}) or {}
        return {
            "kind": self.kind, "site": self.site, "out": str(self.out), "phase": self.phase,
            "running": self.finished is None, "started": self.started, "finished": self.finished,
            "error": self.error, "projects": state.get("projects") or {},
            "config_done": state.get("config_done"), "summary": summary,
            "s3": self.s3, "s3_url": self.s3_url, "log": list(self.log)[-300:],
        }


class Manager:
    def __init__(self):
        self.lock = threading.Lock()
        self.job: Job | None = None

    def busy(self) -> bool:
        return self.job is not None and self.job.finished is None

    def start(self, kind: str, creds: dict, opts: dict, s3: dict | None) -> Job:
        with self.lock:
            if self.busy():
                raise ValueError("a job is already running")
            job = Job(kind, creds["site"])
            self.job = job
        threading.Thread(target=self._run, args=(job, creds, opts, s3), daemon=True).start()
        return job

    def _run(self, job: Job, creds: dict, opts: dict, s3: dict | None):
        try:
            if job.kind == "export":
                job.phase = "exporting"
                rc = self._export(job, creds, opts)
                if job.stop.is_set():
                    job.phase = "stopped"
                    return
                if rc != 0:
                    job.phase = "failed"
                    job.error = f"exporter exited with code {rc}; see the log"
                    return
            if s3 and s3.get("bucket"):
                if not job.out.is_dir():
                    raise ValueError(f"nothing exported yet for {job.site}")
                job.phase = "uploading to S3"
                import s3_sync
                bucket, prefix = s3_target(s3, job.site)
                job.s3_url = f"s3://{bucket}/{prefix}/"
                s3_sync.sync(job.out, bucket, prefix, s3_client(s3), progress=job.s3,
                             stop=job.stop, log=job.add)
                if job.stop.is_set():
                    job.phase = "stopped"
                    return
                if job.s3.get("failed"):
                    job.phase = "failed"
                    job.error = f"{job.s3['failed']} files failed to upload; run Push to S3 again"
                    return
            job.phase = "done"
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            job.phase = "failed"
            job.error = str(exc)
            job.add(f"ERROR: {exc}")
        finally:
            job.finished = time.time()

    def _export(self, job: Job, creds: dict, opts: dict) -> int:
        cmd = [sys.executable, "-u", str(EXPORTER), "--out", str(job.out),
               "--workers", str(int(opts.get("workers") or 4)),
               "--max-rps", str(float(opts.get("max_rps") or 8))]
        if opts.get("refresh"):
            cmd.append("--refresh")
        job.add("$ jira_export.py " + " ".join(cmd[3:]))
        job.proc = subprocess.Popen(cmd, env=jira_env(creds), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in job.proc.stdout:
            job.add(line)
        return job.proc.wait()

    def request_stop(self) -> bool:
        job = self.job
        if not job or job.finished is not None:
            return False
        job.stop.set()
        if job.proc and job.proc.poll() is None:
            job.proc.send_signal(signal.SIGTERM)
        job.add("stop requested - saving progress ...")
        return True


MANAGER = Manager()


def run_check(creds: dict) -> dict:
    proc = subprocess.run([sys.executable, str(EXPORTER), "--check"], env=jira_env(creds),
                          capture_output=True, text=True, timeout=900)
    return {"ok": proc.returncode == 0, "output": (proc.stdout + proc.stderr)[-20000:]}


def run_s3_test(s3: dict, site: str) -> dict:
    bucket, prefix = s3_target(s3, site or "https://jira")
    client = s3_client(s3)
    client.head_bucket(Bucket=bucket)
    client.list_objects_v2(Bucket=bucket, Prefix=prefix + "/", MaxKeys=1)
    return {"ok": True, "output": f"bucket reachable and listable: s3://{bucket}/{prefix}/"}


def list_exports() -> list:
    root = je.outputs_for(je.COMPONENT)
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.is_dir() and (d / "state.json").exists():
                st = je.read_json(d / "state.json", {}) or {}
                sm = je.read_json(d / "summary.json", {}) or {}
                projects = st.get("projects") or {}
                out.append({"dir": d.name, "site": st.get("site"),
                            "projects_done": sum(1 for p in projects.values() if p.get("done")),
                            "projects": len(projects), "issues_on_disk": sm.get("issues_on_disk"),
                            "finished_at": sm.get("finished_at")})
    return out


def need(d: dict, *keys):
    missing = [k for k in keys if not str(d.get(k) or "").strip()]
    if missing:
        raise ValueError("missing: " + ", ".join(missing))


def clean_creds(body: dict) -> dict:
    c = body.get("jira") or {}
    need(c, "site", "email", "token")
    return {"site": je.normalize_site(c["site"]), "email": c["email"].strip(), "token": c["token"].strip()}


class Handler(BaseHTTPRequestHandler):
    server_version = "jira-exporter"

    def log_message(self, fmt, *args):  # request bodies carry secrets; log only the line
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    def _allowed(self) -> bool:
        # the hostname alone defeats DNS rebinding; the port differs when Docker remaps it
        host = (self.headers.get("Host") or "").lower()
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        extra = {h.strip().lower() for h in os.environ.get("UI_ALLOWED_HOSTS", "").split(",") if h.strip()}
        if name not in {"localhost", "127.0.0.1", "[::1]"} and host not in extra and name not in extra:
            self._send(403, {"error": "forbidden host"})
            return False
        if UI_PASSWORD:
            auth = self.headers.get("Authorization") or ""
            given = ""
            if auth.startswith("Basic "):
                try:
                    given = base64.b64decode(auth[6:]).decode().partition(":")[2]
                except ValueError:
                    pass
            if not hmac.compare_digest(given, UI_PASSWORD):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="jira-exporter"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
        return True

    def _send(self, code: int, obj=None, raw: bytes | None = None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._allowed():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self._send(200, raw=UI_FILE.read_bytes(), ctype="text/html; charset=utf-8")
        if path == "/api/status":
            job = MANAGER.job
            return self._send(200, {"job": job.view() if job else None})
        if path == "/api/exports":
            return self._send(200, {"exports": list_exports()})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._allowed():
            return
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            return self._send(403, {"error": "cross-origin request refused"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._send(415, {"error": "JSON only"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(length, 1_000_000)) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad JSON"})
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/check":
                return self._send(200, run_check(clean_creds(body)))
            if path == "/api/s3test":
                s3 = body.get("s3") or {}
                need(s3, "bucket")
                return self._send(200, run_s3_test(s3, (body.get("jira") or {}).get("site") or ""))
            if path == "/api/start":
                creds = clean_creds(body)
                s3 = body.get("s3") or {}
                if s3.get("enabled"):
                    need(s3, "bucket")
                MANAGER.start("export", creds, body.get("options") or {}, s3 if s3.get("enabled") else None)
                return self._send(200, {"ok": True})
            if path == "/api/sync":
                site = je.normalize_site((body.get("jira") or {}).get("site") or "")
                s3 = body.get("s3") or {}
                need({"site": site}, "site")
                need(s3, "bucket")
                MANAGER.start("sync", {"site": site}, {}, s3)
                return self._send(200, {"ok": True})
            if path == "/api/stop":
                return self._send(200, {"ok": MANAGER.request_stop()})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except subprocess.TimeoutExpired:
            return self._send(504, {"error": "timed out"})
        except Exception as exc:  # noqa: BLE001 - e.g. botocore errors from the S3 test
            return self._send(502, {"error": f"{type(exc).__name__}: {exc}"})
        self._send(404, {"error": "not found"})


def main() -> int:
    ap = argparse.ArgumentParser(description="Jira exporter web UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8805)))
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Jira exporter UI on http://127.0.0.1:{args.port}  (exports -> {je.outputs_for(je.COMPONENT)})",
          flush=True)

    def shutdown(*_):
        MANAGER.request_stop()
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        MANAGER.request_stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
