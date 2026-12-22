#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
One-way backup of FCES year-3 online courses into Google Drive from a GitHub runner.

Flow per course:
  1. ask the RA7 API for a fresh course detail (fresh signed R2 video links)
  2. walk the course the way the platform shows it: one Drive sub-folder per
     chapter ("01 - <chapter>"), files kept in their original platform order
  3. videos: downloaded from R2; boards/PDFs/images: downloaded from FCES
     (public store links) -- all on the runner, zero home bandwidth
  4. upload to Drive (resumable upload, app-created files only)
  5. record the FCES-file-id -> Drive-file-id map in ra7-platform/drive_backup.json

Videos already backed up in the course root (from the earlier run) are moved
into their chapter sub-folder, never re-downloaded.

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

MIME_VIDEO = "video/mp4"
MIME_PDF = "application/pdf"
MIME_IMG_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".webp": "image/webp", ".gif": "image/gif"}
MIME_OTHER_EXT = {
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".zip": "application/zip", ".rar": "application/vnd.rar", ".txt": "text/plain",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".ogg": "audio/ogg",
}
KNOWN_EXT = set(MIME_IMG_EXT) | set(MIME_OTHER_EXT) | {".mp4", ".pdf"}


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


def move_file(access: str, file_id: str, new_parent: str, old_parent: str) -> bool:
    """Move a Drive file from old_parent to new_parent (server-side, no bytes)."""
    r = requests.patch(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        params={"addParents": new_parent, "removeParents": old_parent,
                "supportsAllDrives": "true", "fields": "id,parents"},
        headers={**drive_h(access), "Content-Type": "application/json"},
        json={}, timeout=60)
    return r.status_code in (200, 201)


def upload_resumable(access: str, folder_id: str, name: str, path: str,
                     size: int, mime: str, props: dict) -> str:
    r = requests.post("https://www.googleapis.com/upload/drive/v3/files",
                      params={"uploadType": "resumable", "supportsAllDrives": "true",
                              "fields": "id,name,size"},
                      headers={**drive_h(access), "Content-Type": "application/json; charset=UTF-8"},
                      json={"name": name, "parents": [folder_id], "mimeType": mime,
                            "appProperties": props},
                      timeout=60)
    r.raise_for_status()
    loc = r.headers.get("Location")
    if not loc:
        raise RuntimeError("no resumable Location header")
    with open(path, "rb") as fh:
        rr = requests.put(loc, headers={"Content-Type": mime}, data=fh, timeout=3600)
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
    body = {"message": "chore(drive-backup): update file map",
            "content": base64.b64encode(raw).decode(), "branch": BRANCH}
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
                               "Referer": "https://ra7-bsu.vercel.app/"}, timeout=120)
    if r.status_code == 200:
        d = r.json()
        if isinstance(d, dict) and d.get("id"):
            return d
    raise RuntimeError(f"course detail {cid} unavailable (HTTP {r.status_code}): {r.text[:200]}")


def is_r2(u: str) -> bool:
    return bool(u) and "r2.cloudflarestorage.com" in u


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(s or "")).strip() or "file"
    return s[:120]


def classify(f: dict, url: str) -> tuple[str, str, str]:
    """(kind, mime, ext-with-dot) for a course file."""
    low = url.split("?")[0].lower()
    ft = str(f.get("file_type") or "").lower()
    ext = os.path.splitext(low)[1]
    if ext not in KNOWN_EXT:
        ext = ""
    if is_r2(url) or ft == "video" or f.get("is_video") is True or ext == ".mp4":
        return ("video", MIME_VIDEO, ".mp4")
    if ft == "pdf" or ext == ".pdf":
        return ("pdf", MIME_PDF, ".pdf")
    if ft == "image" or ext in MIME_IMG_EXT:
        return ("image", MIME_IMG_EXT.get(ext, "image/jpeg"), ext or ".jpg")
    if ft == "sound" or ext in (".mp3", ".m4a", ".wav", ".ogg"):
        return ("audio", MIME_OTHER_EXT.get(ext, "audio/mpeg"), ext or ".mp3")
    return ("file", MIME_OTHER_EXT.get(ext, "application/octet-stream"), ext or ".bin")


def fetch_to_disk(url: str, dest: str) -> int:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if "fces.softk.online" in url:
        headers["Referer"] = "https://fces.softk.online/"
    with requests.get(url, headers=headers, stream=True, timeout=300) as r:
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as out:
            for chunk in r.iter_content(1024 * 1024):
                if chunk:
                    out.write(chunk)
                    size += len(chunk)
    return size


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
    c = mapping["courses"].setdefault(cid, {})
    c.setdefault("title", title)
    c.setdefault("folder_id", None)
    c.setdefault("chapters", {})
    c.setdefault("files", {})
    c["title"] = title
    if not c.get("folder_id"):
        c["folder_id"] = ensure_folder(access, f"{cid} - {safe_name(title)}", root)
        save_map(token, mapping)
    course_folder = c["folder_id"]
    chapters = detail.get("files_chapters") or []

    # 1) make sure every chapter has its Drive sub-folder
    for ci, ch in enumerate(chapters):
        ch_title = str(ch.get("title") or ch.get("name") or f"chapter {ci + 1}").strip()
        ch_key = f"ch{ci:02d}"
        cur = c["chapters"].get(ch_key)
        if not cur or not cur.get("folder_id"):
            folder_name = f"{ci + 1:02d} - {safe_name(ch_title)}"[:150]
            cur = {"title": ch_title, "folder_id": ensure_folder(access, folder_name, course_folder),
                   "order": ci}
            c["chapters"][ch_key] = cur
            save_map(token, mapping)
        else:
            cur["title"] = ch_title
            cur["order"] = ci
    loose = detail.get("files_without_chapter") or []
    if loose:
        cur = c["chapters"].get("loose")
        if not cur or not cur.get("folder_id"):
            cur = {"title": "ملفات بدون قسم",
                   "folder_id": ensure_folder(access, "99 - ملفات بدون قسم", course_folder),
                   "order": len(chapters)}
            c["chapters"]["loose"] = cur
            save_map(token, mapping)

    # 2) ordered flat list: chapter order as the platform shows it (video -> board -> notes)
    entries: list[dict] = []
    for ci, ch in enumerate(chapters):
        ch_key = f"ch{ci:02d}"
        for fi, f in enumerate(ch.get("files") or []):
            if isinstance(f, dict):
                entries.append({"folder_id": c["chapters"][ch_key]["folder_id"], "chapter": ch_key,
                                "chapter_index": ci, "file_index": fi, "order": len(entries), "file": f})
    for fi, f in enumerate(loose):
        if isinstance(f, dict):
            entries.append({"folder_id": c["chapters"]["loose"]["folder_id"], "chapter": "loose",
                            "chapter_index": len(chapters), "file_index": fi, "order": len(entries), "file": f})

    log(f"course {cid}: {len(entries)} file(s) across {len(chapters)} chapter(s)")
    done = 0
    for i, ent in enumerate(entries, 1):
        f = ent["file"]
        fid = str(f.get("id") or f.get("file") or i)
        rec = c["files"].get(fid)
        url = str(f.get("file") or "")
        kind, mime, ext = classify(f, url)
        if rec and rec.get("drive_id"):
            # already backed up: make sure it sits in the right chapter folder
            if rec.get("folder_id") != ent["folder_id"]:
                old = rec.get("folder_id") or course_folder
                if move_file(access, rec["drive_id"], ent["folder_id"], old):
                    log(f"  [{i}/{len(entries)}] {fid}: moved to {ent['chapter']} folder")
                rec["folder_id"] = ent["folder_id"]
                rec["kind"] = kind
                rec["chapter"] = ent["chapter"]
                rec["chapter_title"] = c["chapters"][ent["chapter"]]["title"]
                rec["order"] = ent["order"]
                save_map(token, mapping)
            else:
                log(f"  [{i}/{len(entries)}] {fid}: already backed up, skip")
            continue
        if not url:
            log(f"  [{i}/{len(entries)}] {fid}: no url, skip")
            continue
        base = safe_name(f.get("title") or f.get("name") or fid)
        if base.lower().endswith(ext):
            base = base[: -len(ext)].strip() or fid
        fname = f"{ent['file_index'] + 1:02d}-{fid}-{base}{ext}"[:170]
        tmp = os.path.join(tempfile.gettempdir(), f"ra7dl_{cid}_{fid}{ext}")
        log(f"  [{i}/{len(entries)}] {fid}: {kind} {base[:60]}{ext} -> downloading...")
        t0 = datetime.now()
        try:
            size = fetch_to_disk(url, tmp)
        except Exception as exc:
            log(f"    download failed: {type(exc).__name__}: {exc}")
            continue
        secs = max(1, int((datetime.now() - t0).total_seconds()))
        log(f"    downloaded {size / 1048576:.1f} MB in {secs}s")
        did = upload_resumable(access, ent["folder_id"], fname, tmp, size, mime,
                               {"fces_file_id": fid, "course_id": cid, "chapter": ent["chapter"]})
        try:
            os.remove(tmp)
        except OSError:
            pass
        c["files"][fid] = {
            "drive_id": did, "name": fname, "size": size,
            "title": str(f.get("title") or ""), "kind": kind,
            "chapter": ent["chapter"], "chapter_title": c["chapters"][ent["chapter"]]["title"],
            "order": ent["order"], "folder_id": ent["folder_id"],
        }
        save_map(token, mapping)
        done += 1
        log(f"  [{i}/{len(entries)}] {fid}: done ({done} uploaded this run)")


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
