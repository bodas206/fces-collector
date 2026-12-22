#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
One-way backup of FCES videos into Google Drive from a GitHub runner.

Flow per course:
  1. ask the RA7 API for a fresh course detail (fresh signed R2 links)
  2. download each video to the runner's temp disk (zero home bandwidth)
  3. upload it to Drive (resumable upload, app-created files only)
  4. record the FCES-file-id -> Drive-file-id map in ra7-platform/drive_backup.json

Secrets (GitHub Actions):
  DRIVE_CLIENT_ID, DRIVE_CLIENT_SECRET, DRIVE_REFRESH_TOKEN
  COLLECTOR_PAT (as GITHUB_TOKEN)  -> push the map
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone

import requests

API_BASE = "https://ra7-bsu.vercel.app/api/db"
GH_API = "https://api.github.com"
OWNER = "bodas206"
REPO = "ra7-platform"
BRANCH = "main"
MAP_PATH = "drive_backup.json"
ROOT_FOLDER_NAME = "RA7 FCES backup"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TARGET_ENV_NAMES = ("DRIVE_CLIENT_ID", "DRIVE_CLIENT_SECRET", "DRIVE_REFRESH_TOKEN")


def log(msg: str) -> None:
    print(msg, flush=True)


def env(name: str) -> str:
    v = (os.environ.get(name) or "").strip()
    if not v:
        raise RuntimeError(f"missing secret {name}")
    return v


# ------------------------------------------------------------------ drive ----
def drive_access_token() -> str:
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": env("DRIVE_CLIENT_ID"),
        "client_secret": env("DRIVE_CLIENT_SECRET"),
        "refresh_token": env("DRIVE_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"token refresh failed HTTP {r.status_code}: {r.text[:300]}")
    return r.json()["access_token"]


def drive_h(access: str) -> dict:
    return {"Authorization": "Bearer " + access}


def ensure_folder(access: str, name: str, parent: str | None = None) -> str:
    q = (f"name = '{name.replace(chr(39), chr(92) + chr(39))}' "
         "and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    if parent:
        q += f" and '{parent}' in parents"
    r = requests.get("https://www.googleapis.com/drive/v3/files",
                     params={"q": q, "fields": "files(id,name)", "supportsAllDrives": "true",
                             "includeItemsFromAllDrives": "true"},
                     headers=drive_h(access), timeout=60)
    if r.status_code == 200:
        files = r.json().get("files") or []
        if files:
            return files[0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent:
        meta["parents"] = [parent]
    r = requests.post("https://www.googleapis.com/drive/v3/files",
                      params={"supportsAllDrives": "true", "fields": "id"},
                      headers={**drive_h(access), "Content-Type": "application/json"},
                      json=meta, timeout=60)
    r.raise_for_status()
    return r.json()["id"]


def upload_resumable(access: str, folder_id: str, name: str, path: str,
                     size: int, props: dict) -> str:
    r = requests.post("https://www.googleapis.com/upload/drive/v3/files",
                      params={"uploadType": "resumable", "supportsAllDrives": "true",
                              "fields": "id,name,size"},
                      headers={**drive_h(access), "Content-Type": "application/json; charset=UTF-8"},
                      json={"name": name, "parents": [folder_id], "appProperties": props},
                      timeout=60)
    r.raise_for_status()
    loc = r.headers.get("Location")
    if not loc:
        raise RuntimeError("no resumable Location header")
    with open(path, "rb") as fh:
        rr = requests.put(loc, headers={"Content-Type": "video/mp4"},
                          data=fh, timeout=3600)
    if rr.status_code not in (200, 201):
        raise RuntimeError(f"upload failed HTTP {rr.status_code}: {rr.text[:300]}")
    out = rr.json()
    log(f"    uploaded -> drive id {out.get('id')} ({int(out.get('size') or 0) // 1048576} MB)")
    return out["id"]


# --------------------------------------------------------------- storage -----
def gh_h(token: str) -> dict:
    return {"Authorization": "Bearer " + token, "User-Agent": "ra7-drive-backup",
            "Accept": "application/vnd.github+json", "Content-Type": "application/json"}


def load_map(token: str) -> dict:
    r = requests.get(f"{GH_API}/repos/{OWNER}/{REPO}/contents/{MAP_PATH}",
                     params={"ref": BRANCH}, headers=gh_h(token), timeout=60)
    if r.status_code == 404:
        return {"updated": None, "root_folder_id": None, "courses": {}}
    r.raise_for_status()
    return json.loads(base64.b64decode(r.json()["content"]).decode("utf-8"))


def save_map(token: str, mapping: dict) -> None:
    mapping["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = (json.dumps(mapping, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    url = f"{GH_API}/repos/{OWNER}/{REPO}/contents/{MAP_PATH}"
    r = requests.get(url, params={"ref": BRANCH}, headers=gh_h(token), timeout=60)
    body = {"message": "chore(drive-backup): update file map", "content": base64.b64encode(raw).decode(),
            "branch": BRANCH}
    if r.status_code == 200:
        body["sha"] = r.json()["sha"]
    p = requests.put(url, headers=gh_h(token), json=body, timeout=60)
    if p.status_code not in (200, 201):
        raise RuntimeError(f"map save failed HTTP {p.status_code}: {p.text[:300]}")


# ----------------------------------------------------------------- FCES ------
def course_detail(cid: str) -> dict:
    r = requests.post(API_BASE, json={"action": "fces_course", "course_id": cid, "refresh": True},
                      headers={"Content-Type": "application/json", "User-Agent": UA,
                               "Origin": "https://ra7-bsu.vercel.app",
                               "Referer": "https://ra7-bsu.vercel.app/"}, timeout=90)
    if r.status_code == 200:
        d = r.json()
        if isinstance(d, dict) and d.get("id"):
            return d
    raise RuntimeError(f"course detail {cid} unavailable (HTTP {r.status_code}): {r.text[:200]}")


def course_files(detail: dict) -> list[dict]:
    out = []
    for ch in detail.get("files_chapters") or []:
        for f in ch.get("files") or []:
            if isinstance(f, dict):
                out.append(f)
    for f in detail.get("files_without_chapter") or []:
        if isinstance(f, dict):
            out.append(f)
    return out


def is_r2(u: str) -> bool:
    return bool(u) and "r2.cloudflarestorage.com" in u


def safe_name(s: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", str(s or "")).strip() or "file"
    return s[:120]


# ----------------------------------------------------------------- main ------
def backup_course(cid: str, access: str, token: str, mapping: dict) -> None:
    log(f"course {cid}: fetching fresh detail via RA7 API...")
    detail = course_detail(cid)
    title = str(detail.get("title") or cid)
    root = mapping.get("root_folder_id")
    if not root:
        root = ensure_folder(access, ROOT_FOLDER_NAME)
        mapping["root_folder_id"] = root
        save_map(token, mapping)
    c = mapping["courses"].setdefault(cid, {"title": title, "folder_id": None, "files": {}})
    if not c.get("folder_id"):
        c["folder_id"] = ensure_folder(access, f"{cid} - {safe_name(title)}", root)
        save_map(token, mapping)

    files = [f for f in course_files(detail) if is_r2(str(f.get("file") or ""))]
    log(f"course {cid}: {len(files)} r2 file(s)")
    for i, f in enumerate(files, 1):
        fid = str(f.get("id") or f.get("file") or i)
        rec = c["files"].get(fid)
        if rec and rec.get("drive_id"):
            log(f"  [{i}/{len(files)}] {fid}: already backed up, skip")
            continue
        url = str(f["file"])
        fname = f"{fid}-{safe_name(f.get('title') or f.get('name') or 'video')}" + ("" if ".mp4" in str(f.get("title") or "").lower() else ".mp4")
        tmp = os.path.join(tempfile.gettempdir(), f"ra7dl_{fid}.mp4")
        log(f"  [{i}/{len(files)}] {fid}: downloading from R2...")
        t0 = datetime.now()
        with requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=120) as r:
            r.raise_for_status()
            size = 0
            with open(tmp, "wb") as out:
                for chunk in r.iter_content(1024 * 1024):
                    if chunk:
                        out.write(chunk)
                        size += len(chunk)
        secs = max(1, int((datetime.now() - t0).total_seconds()))
        log(f"    downloaded {size / 1048576:.0f} MB in {secs}s ({size / 1048576 / secs:.1f} MB/s)")
        did = upload_resumable(access, c["folder_id"], fname, tmp, size,
                               {"fces_file_id": fid, "course_id": cid})
        try:
            os.remove(tmp)
        except OSError:
            pass
        c["files"][fid] = {"drive_id": did, "name": fname, "size": size,
                           "title": str(f.get("title") or "")}
        save_map(token, mapping)
        log(f"  [{i}/{len(files)}] {fid}: done")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--courses", nargs="*", default=["2296", "2297", "2298", "2307", "2309"])
    args = ap.parse_args()
    token = env("GITHUB_TOKEN")
    access = drive_access_token()
    log("drive token OK")
    mapping = load_map(token)
    for cid in [str(c) for c in args.courses]:
        backup_course(cid, access, token, mapping)
    total_files = sum(len(c.get("files") or {}) for c in mapping["courses"].values())
    total_bytes = sum(int(f.get("size") or 0) for c in mapping["courses"].values()
                      for f in (c.get("files") or {}).values())
    log(f"ALL DONE: {total_files} file(s), {total_bytes / 1073741824:.2f} GiB backed up")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
