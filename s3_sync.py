#!/usr/bin/env python3
"""Push an export directory to S3. Re-runnable: files already in S3 unchanged are skipped.

    python3 s3_sync.py <export-dir> s3://bucket/prefix [--region ap-south-1]

Credentials: the standard AWS chain (instance role on EC2, AWS_PROFILE, AWS_ACCESS_KEY_ID /
AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN). The UI passes keys in memory instead.

"Unchanged" means: for files below the multipart threshold, the local MD5 equals the S3
ETag; above it (large attachments, which never change once written), the sizes match.
Buckets using SSE-KMS do not return MD5 ETags, so small files are re-uploaded on every
sync there - correct, just slower.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

MULTIPART_THRESHOLD = 64 * 1024 * 1024
SKIP_SUFFIXES = (".tmp", ".part")


def parse_s3_url(url: str):
    if not url.startswith("s3://"):
        raise ValueError(f"not an s3:// URL: {url}")
    bucket, _, prefix = url[5:].partition("/")
    return bucket, prefix.strip("/")


def make_client(region: str | None = None, access_key: str | None = None,
                secret_key: str | None = None, session_token: str | None = None,
                endpoint_url: str | None = None):
    kwargs = {}
    if access_key and secret_key:
        kwargs.update(aws_access_key_id=access_key, aws_secret_access_key=secret_key)
        if session_token:
            kwargs["aws_session_token"] = session_token
    return boto3.client(
        "s3", region_name=region or None,
        endpoint_url=endpoint_url or os.environ.get("S3_ENDPOINT_URL") or None,
        config=Config(retries={"max_attempts": 10, "mode": "adaptive"},
                      max_pool_connections=32),
        **kwargs)


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sync(local_dir, bucket: str, prefix: str, client, progress: dict | None = None,
         stop: threading.Event | None = None, workers: int = 8, log=print) -> dict:
    local_dir = Path(local_dir)
    prefix = prefix.strip("/")
    progress = progress if progress is not None else {}
    files = sorted(p for p in local_dir.rglob("*")
                   if p.is_file() and not p.name.endswith(SKIP_SUFFIXES))
    total_bytes = sum(p.stat().st_size for p in files)
    progress.update(files_total=len(files), bytes_total=total_bytes, files_done=0,
                    uploaded=0, skipped=0, failed=0, bytes_uploaded=0, phase="listing")

    existing = {}
    list_prefix = f"{prefix}/" if prefix else ""
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=list_prefix):
        for obj in page.get("Contents") or []:
            existing[obj["Key"]] = (obj["Size"], obj["ETag"].strip('"'))
    progress["phase"] = "uploading"
    log(f"s3: {len(files)} local files, {len(existing)} objects already under s3://{bucket}/{list_prefix}")

    tcfg = TransferConfig(multipart_threshold=MULTIPART_THRESHOLD,
                          multipart_chunksize=MULTIPART_THRESHOLD, max_concurrency=4)
    lock = threading.Lock()
    failures = []

    def one(path: Path):
        if stop is not None and stop.is_set():
            return
        rel = path.relative_to(local_dir).as_posix()
        key = f"{prefix}/{rel}" if prefix else rel
        size = path.stat().st_size
        have = existing.get(key)
        same = False
        if have and have[0] == size:
            same = True if size >= MULTIPART_THRESHOLD else (have[1] == md5_of(path))
        try:
            if not same:
                client.upload_file(str(path), bucket, key, Config=tcfg)
            with lock:
                progress["files_done"] += 1
                if same:
                    progress["skipped"] += 1
                else:
                    progress["uploaded"] += 1
                    progress["bytes_uploaded"] += size
        except Exception as exc:  # noqa: BLE001 - recorded and reported, sync carries on
            with lock:
                progress["files_done"] += 1
                progress["failed"] += 1
                failures.append(f"{rel}: {exc}")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for fut in as_completed([pool.submit(one, p) for p in files]):
            fut.result()
    progress["phase"] = "stopped" if (stop is not None and stop.is_set()) else "done"
    progress["failures"] = failures[:50]
    log(f"s3: uploaded {progress['uploaded']}, unchanged {progress['skipped']}, "
        f"failed {progress['failed']} -> s3://{bucket}/{list_prefix}")
    for line in failures[:20]:
        log(f"s3:   failed {line}")
    return progress


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("local_dir")
    ap.add_argument("s3_url", help="s3://bucket/prefix")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"))
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)
    if not Path(args.local_dir).is_dir():
        print(f"no such directory: {args.local_dir}", file=sys.stderr)
        return 2
    bucket, prefix = parse_s3_url(args.s3_url)
    result = sync(args.local_dir, bucket, prefix, make_client(args.region), workers=args.workers)
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
