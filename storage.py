# -*- coding: utf-8 -*-
"""
File storage for X-rays / attachments — one small interface, two backends.

    local  : files under clinic-mvp/media/  (default; survives platform updates
             because it lives inside workspace/)
    s3     : any S3-compatible object store (Cloudflare R2, AWS S3, Supabase
             Storage S3 endpoint, Backblaze B2) — enabled by setting env vars:

               STORAGE_BACKEND=s3
               S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com
               S3_BUCKET=clinic-media
               S3_ACCESS_KEY=...
               S3_SECRET_KEY=...
               S3_REGION=auto

Switching backends is a config change, not a code change: nothing outside this
module knows where the bytes live.
"""
import os
import uuid

import tenants

BASE = os.path.dirname(os.path.abspath(__file__))
# Single-clinic fallback, used when the install runs without tenancy (a local
# copy on a clinic's own computer). In the hosted setup each request carries
# its clinic and the files land under data/<clinic>/media/ instead — resolved
# per call, never cached, because one process serves every clinic.
MEDIA_DIR = os.path.join(BASE, "media")


def media_dir():
    return tenants.current_media() or MEDIA_DIR

BACKEND = os.environ.get("STORAGE_BACKEND", "local").lower()
_s3 = None


def _s3_client():
    """Lazily build a boto3 client for the configured S3-compatible store."""
    global _s3
    if _s3 is None:
        import boto3  # pip install --user boto3

        _s3 = boto3.client(
            "s3",
            endpoint_url=os.environ.get("S3_ENDPOINT") or None,
            aws_access_key_id=os.environ["S3_ACCESS_KEY"],
            aws_secret_access_key=os.environ["S3_SECRET_KEY"],
            region_name=os.environ.get("S3_REGION", "auto"),
        )
    return _s3


def bucket():
    return os.environ.get("S3_BUCKET", "clinic-media")


def backend_name():
    return BACKEND


def make_key(patient_id, original_name):
    ext = os.path.splitext(original_name or "")[1].lower()
    if len(ext) > 8 or not ext.replace(".", "").isalnum():
        ext = ""
    # the clinic's own prefix keeps two clinics' patient #1 apart when they
    # share one bucket — patient ids restart at 1 in every database
    return f"{tenants.key_prefix()}patients/{patient_id}/{uuid.uuid4().hex}{ext}"


def save(key, data, content_type="application/octet-stream"):
    if BACKEND == "s3":
        _s3_client().put_object(
            Bucket=bucket(), Key=key, Body=data, ContentType=content_type
        )
        return key
    path = os.path.join(media_dir(), key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return key


def load(key):
    if BACKEND == "s3":
        obj = _s3_client().get_object(Bucket=bucket(), Key=key)
        return obj["Body"].read()
    path = os.path.join(media_dir(), key)
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as fh:
        return fh.read()


def delete(key):
    if not key:
        return
    if BACKEND == "s3":
        try:
            _s3_client().delete_object(Bucket=bucket(), Key=key)
        except Exception:
            pass
        return
    path = os.path.join(media_dir(), key)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def stat(key):
    """(size_bytes, mtime) or (0, 0) when missing."""
    if BACKEND == "s3":
        try:
            head = _s3_client().head_object(Bucket=bucket(), Key=key)
            return head.get("ContentLength", 0), 0
        except Exception:
            return 0, 0
    path = os.path.join(media_dir(), key)
    if not os.path.isfile(path):
        return 0, 0
    st = os.stat(path)
    return st.st_size, st.st_mtime
