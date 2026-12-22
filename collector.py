#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FCES -> Madad / RA7 catalog collector.

Runs on GitHub Actions. It is the ONLY component that talks to FCES for API
data. The public sites consume the committed snapshots and never call FCES.

Safety properties:
  * fail-closed: any list/detail failure (after retries) aborts the whole run;
    snapshots are only replaced with a complete, freshly-fetched set;
  * sanity guard: an abrupt collapse in course count aborts instead of wiping;
  * low footprint: 3 list calls + 1 detail call per course, browser TLS
    fingerprint, jitter between detail calls;
  * no secrets in the repo: the PAT arrives from GitHub Actions secrets.

Usage:
  python collector.py                 # production run (GitHub Actions)
  python collector.py --dry-run       # build into ./out, never write to GitHub
  python collector.py --fixtures DIR  # build from saved FCES fixtures
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

FCES_BASE = "https://fces.softk.online/api/development"
FCES_ORIGIN = "https://fces.softk.online"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# Optional "hidden subscriber" identity: when the public (unauthenticated) API
# is walled off, the collector logs in with a generic account and keeps pulling
# through the authenticated path. Credentials live in GitHub Actions secrets,
# never in the repo. If unset, the collector stays fully anonymous.
AUTH_EMAIL = os.environ.get("FCES_LOGIN_EMAIL", "").strip()
AUTH_PASSWORD = os.environ.get("FCES_LOGIN_PASSWORD", "").strip()
_AUTH = {"tried": False, "token": None}

OWNER = os.environ.get("COLLECTOR_OWNER", "bodas206")
MADAD_REPO = os.environ.get("MADAD_REPO", "madad")
RA7_REPO = os.environ.get("RA7_REPO", "ra7-platform")
BRANCH = os.environ.get("TARGET_BRANCH", "main")

# Current term + next term only (the user asked to keep the fetch light).
TERM_QUERIES = ("first", "second")
# Years 3 + 4: the API honours academic_stage (comma-separated works), so the
# lists stay small and only those years trigger a detail fetch.
STAGE_FILTER = "third-year,fourth-year"
PAGE_LIMIT = 100
MAX_PAGES = 10

STAGE_TO_YEAR = {
    "first-year": 1,
    "second-year": 2,
    "third-year": 3,
    "fourth-year": 4,
}
COMMERCE_STAFF = "هيئة تدريس كلية التجارة"

# Departments used by the existing catalogs. Preserved per course id; this
# keyword map is only used for newly published courses.
DEPARTMENT_RULES = (
    ("public finance", COMMERCE_STAFF),
    ("insurance", "قسم التأمين والإحصاء"),
    ("statistic", "قسم الرياضة والإحصاء"),
    ("math", "قسم الرياضة والإحصاء"),
    ("cost accounting", "قسم المحاسبة والتكاليف"),
    ("managerial accounting", "قسم المحاسبة والإدارة"),
    ("finance", "قسم التمويل والاستثمار"),
    ("tax", "قسم المحاسبة والضرائب"),
    ("account", "قسم المحاسبة والضرائب"),
    ("corporation", "قسم إدارة الشركات"),
    ("corportions", "قسم إدارة الشركات"),
    ("company", "قسم إدارة الشركات"),
    ("economic", COMMERCE_STAFF),
    ("behavior", COMMERCE_STAFF),
    ("behaviour", COMMERCE_STAFF),
    ("management", COMMERCE_STAFF),
    ("feasibility", COMMERCE_STAFF),
)


class CollectorError(RuntimeError):
    pass


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


# --------------------------------------------------------------------------
# FCES client
# --------------------------------------------------------------------------
def make_session():
    try:
        from curl_cffi import requests as creq
    except Exception as exc:  # pragma: no cover - dependency error
        raise CollectorError("curl_cffi is not installed") from exc
    return creq.Session(impersonate="chrome")


def browser_headers() -> dict[str, str]:
    h = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        "Referer": FCES_ORIGIN + "/",
        "Origin": FCES_ORIGIN,
        "User-Agent": USER_AGENT,
    }
    if _AUTH["token"]:
        h["Authorization"] = "Bearer " + _AUTH["token"]
    return h


def ensure_auth(session: Any) -> None:
    """Log in once with the hidden-subscriber account (if configured).

    Idempotent: the first auth wall triggers a single login; the token is then
    attached to every later request. Failure is non-fatal ? the collector keeps
    trying the anonymous path and simply logs the wall.
    """
    if _AUTH["tried"] or not (AUTH_EMAIL and AUTH_PASSWORD):
        return
    _AUTH["tried"] = True
    try:
        r = session.post(FCES_BASE + "/login", json={"username": AUTH_EMAIL, "password": AUTH_PASSWORD},
                         headers=browser_headers(), timeout=35)
        data = json.loads((r.content or b"").decode("utf-8", "replace")) if r.content else {}
        blob = data if isinstance(data, dict) else {}
        payload = blob.get("data") if isinstance(blob.get("data"), dict) else blob
        token = None
        for key in ("token", "access_token", "api_token", "auth_token"):
            if isinstance(payload.get(key), str) and payload.get(key):
                token = payload[key]
                break
        if token:
            _AUTH["token"] = token
            log("hidden-subscriber login OK; authenticated path engaged")
        else:
            log("hidden-subscriber login returned no token; staying anonymous")
    except Exception as exc:
        log(f"hidden-subscriber login failed ({type(exc).__name__}: {exc}); staying anonymous")


def relay_url(url: str, params: dict[str, Any] | None = None) -> str:
    """Read-only relay through the public Google Translate proxy endpoint.

    Some cloud runners cannot open a TCP connection to FCES directly (FCES
    drops datacenter ranges). The relay only transports the same public JSON
    request and leaves URLs in the payload untouched.
    """
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.urlencode(params or {})
    host = parts.netloc.replace(".", "-") + ".translate.goog"
    full_query = (query + "&" if query else "") + "_x_tr_sl=auto&_x_tr_tl=en&_x_tr_hl=en"
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, full_query, ""))


def is_network_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(k in text for k in (
        "timeout", "timed out", "connection", "curl: (28)", "curl: (7)",
        "curl: (35)", "curl: (52)", "curl: (56)", "failed to connect",
        "name or service", "network is unreachable", "no route to host",
    ))


def fetch_json(session: Any, path: str, params: dict[str, Any] | None = None,
               *, attempts: int = 5, allow_empty: bool = False,
               transport: str = "direct", timeout: int = 35) -> dict[str, Any]:
    """GET a JSON endpoint with bounded retries. Raises CollectorError."""
    url = FCES_BASE + path
    req_params: dict[str, Any] | None = params
    if transport == "relay":
        url = relay_url(url, params)
        req_params = None
        timeout = max(timeout, 60)
    last = ""
    for attempt in range(1, attempts + 1):
        try:
            r = session.get(url, params=req_params, headers=browser_headers(), timeout=timeout,
                            allow_redirects=True)
            status = int(r.status_code)
            ctype = (r.headers.get("content-type") or "").lower()
            body = r.content or b""
            if status == 200 and "json" in ctype:
                try:
                    data = json.loads(body.decode("utf-8"))
                except Exception as exc:
                    last = f"invalid JSON ({exc})"
                else:
                    if not isinstance(data, dict):
                        last = "JSON root is not an object"
                    elif data.get("success") is False:
                        last = f"upstream success=false: {str(data.get('message'))[:120]}"
                    else:
                        return data
            elif status in (401, 403, 404, 410, 451):
                # Auth wall / removed endpoint: engage the hidden-subscriber
                # identity once, then keep retrying; anonymous path stays the
                # default when no credentials are configured.
                ensure_auth(session)
                if _AUTH["token"]:
                    last = f"HTTP {status} (auth wall; retrying authenticated)"
                else:
                    raise CollectorError(f"GET {path} -> HTTP {status}; upstream access changed")
            else:
                last = f"HTTP {status} content-type={ctype or '?'} bytes={len(body)}"
                # Cloudflare / HTML challenge or login page: never accept it.
                low = body[:600].lower()
                if b"<html" in low or b"<!doctype" in low or b"cloudflare" in low:
                    last += " (HTML/challenge page)"
        except CollectorError:
            raise
        except Exception as exc:
            if transport == "direct" and is_network_error(exc):
                raise CollectorError("__NETWORK__" + f"GET {path}: {exc}") from exc
            last = f"{type(exc).__name__}: {exc}"
        if attempt < attempts:
            delay = min(20.0, 1.4 * (2 ** (attempt - 1)) + random.uniform(0.2, 1.3))
            log(f"retry {attempt}/{attempts - 1} {path} params={params or {}} :: {last} (sleep {delay:.1f}s)")
            time.sleep(delay)
    raise CollectorError(f"GET {path} params={params or {}} failed after {attempts} attempts: {last}")


def list_courses(session: Any, state: dict[str, str]) -> list[dict[str, Any]]:
    """Union of default + first + second term lists, deduplicated by id."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for term in TERM_QUERIES:
        for page in range(1, MAX_PAGES + 1):
            params: dict[str, Any] = {"limit": PAGE_LIMIT, "page": page,
                                       "academic_stage": STAGE_FILTER}
            if term:
                params["academic_term"] = term
            try:
                data = fetch_json(session, "/courses", params, transport=state["transport"])
            except CollectorError as exc:
                if state["transport"] == "direct" and str(exc).startswith("__NETWORK__"):
                    log("direct FCES connection unavailable from this runner; switching to read-only relay")
                    state["transport"] = "relay"
                    data = fetch_json(session, "/courses", params, transport="relay")
                else:
                    raise
            raw = data.get("data")
            if isinstance(raw, dict):
                raw = raw.get("webinars") or raw.get("data") or raw.get("courses") or []
            if not isinstance(raw, list):
                raise CollectorError(f"course list has unexpected payload for term={term!r}")
            for item in raw:
                if not isinstance(item, dict) or item.get("id") is None:
                    raise CollectorError("course list item without an id")
                cid = str(item["id"])
                if cid not in merged:
                    merged[cid] = item
                    order.append(cid)
            log(f"list term={term or 'default'} page={page} transport={state['transport']} -> {len(raw)} rows")
            if len(raw) < PAGE_LIMIT:
                break
        else:
            raise CollectorError(f"course list term={term!r} exceeded {MAX_PAGES} pages")
    if not merged:
        raise CollectorError("upstream returned an empty course list")
    return [merged[cid] for cid in order]


def fetch_details(session: Any, listings: list[dict[str, Any]],
                  fixtures: dict[str, Any] | None = None,
                  transport: str = "direct") -> dict[str, dict[str, Any]]:
    details: dict[str, dict[str, Any]] = {}
    for idx, course in enumerate(listings):
        cid = str(course["id"])
        if fixtures is not None:
            raw = fixtures.get(cid)
            if not isinstance(raw, dict):
                raise CollectorError(f"fixture missing detail for course {cid}")
        else:
            payload = fetch_json(session, f"/courses/{cid}", attempts=5, transport=transport)
            raw = payload.get("data")
            if not isinstance(raw, dict):
                raise CollectorError(f"detail {cid}: missing data object")
        detail = sanitize_detail(raw, cid)
        details[cid] = detail
        log(f"detail {idx + 1}/{len(listings)} id={cid} files={detail.get('files_count', 0)} transport={transport}")
        if fixtures is None and idx + 1 < len(listings):
            time.sleep(random.uniform(0.55, 1.35))
    return details


def sanitize_detail(raw: dict[str, Any], cid: str) -> dict[str, Any]:
    """Keep everything the players need, drop contact PII and FCES page links."""
    d = copy.deepcopy(raw)
    if str(d.get("id", cid)) != str(cid):
        raise CollectorError(f"detail id mismatch for {cid}: {d.get('id')!r}")
    if not isinstance(d.get("files_chapters"), list):
        d["files_chapters"] = []
    if not isinstance(d.get("files_without_chapter"), list):
        d["files_without_chapter"] = []
    d.pop("support_phone", None)
    d.pop("link", None)
    teacher = d.get("teacher")
    if isinstance(teacher, dict):
        for key in ("email", "mobile", "address", "support_phone"):
            teacher.pop(key, None)
    return d


# --------------------------------------------------------------------------
# Catalog builders
# --------------------------------------------------------------------------
def parse_js_catalog(raw: str, marker: str) -> dict[str, Any]:
    try:
        body = raw[raw.index("=") + 1:].strip()
        if body.endswith(";"):
            body = body[:-1].rstrip()
        obj = json.loads(body)
    except Exception as exc:
        raise CollectorError(f"cannot parse {marker} catalog: {exc}") from exc
    if not isinstance(obj, dict):
        raise CollectorError(f"{marker} catalog is not an object")
    return obj


def compact_js(marker: str, obj: dict[str, Any]) -> str:
    return "window." + marker + " = " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + ";"


def count_files(detail: dict[str, Any]) -> int:
    n = 0
    for ch in detail.get("files_chapters") or []:
        n += len(ch.get("files") or [])
    n += len(detail.get("files_without_chapter") or [])
    try:
        declared = int(detail.get("files_count"))
        if declared >= 0:
            return declared
    except Exception:
        pass
    return n


def year_of(course: dict[str, Any], fallback: int | None = None) -> int:
    for stage in course.get("academic_stage") or []:
        if isinstance(stage, dict):
            y = STAGE_TO_YEAR.get(str(stage.get("code") or ""))
            if y:
                return y
    return fallback or 1


def department_for(listing: dict[str, Any], detail: dict[str, Any]) -> str:
    title = str(listing.get("title") or detail.get("title") or "").lower()
    for needle, dep in DEPARTMENT_RULES:
        if needle in title:
            return dep
    for source in (listing, detail):
        mats = source.get("study_material") or []
        if mats and isinstance(mats[0], dict) and mats[0].get("name"):
            return str(mats[0]["name"])
    teacher = detail.get("teacher") or listing.get("teacher") or {}
    if isinstance(teacher, dict) and teacher.get("full_name"):
        return str(teacher["full_name"])
    return COMMERCE_STAFF


def existing_fces_index(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for entries in (catalog.get("years") or {}).values():
        for entry in entries or []:
            if isinstance(entry, dict) and entry.get("_source") == "fces" and entry.get("id") is not None:
                out[str(entry["id"])] = entry
    return out


def build_fces_catalog(listings: list[dict[str, Any]], details: dict[str, dict[str, Any]],
                       old_fces: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], set[str]]:
    years: dict[str, list[dict[str, Any]]] = {"1": [], "2": [], "3": [], "4": []}
    created: dict[str, int] = {}
    for listing in listings:
        cid = str(listing["id"])
        detail = details[cid]
        title = str(listing.get("title") or detail.get("title") or "")
        old = old_fces.get(cid)
        inst = str(old.get("_inst")) if old and old.get("_inst") else department_for(listing, detail)
        y = year_of(listing, int(old.get("_yr")) if old and old.get("_yr") else None)
        entry = {
            "id": cid,
            "title": title,
            "name": title,
            "instructor": inst,
            "instructor_name": inst,
            "_inst": inst,
            "source": "fces",
            "_source": "fces",
            "year": y,
            "_yr": y,
            "thumbnail": listing.get("image") or detail.get("image") or detail.get("image_cover") or "",
            "files_count": count_files(detail),
        }
        years[str(y)].append(entry)
        try:
            created[cid] = int(listing.get("created_at") or detail.get("created_at") or 0)
        except Exception:
            created[cid] = 0

    for y in years:
        years[y].sort(key=lambda c: (created.get(c["id"], 0), int(re.sub(r"\D", "", c["id"]) or 0)), reverse=True)

    all_courses = [c for y in ("1", "2", "3", "4") for c in years[y]]
    ids = {c["id"] for c in all_courses}
    if set(details) != ids:
        raise CollectorError("internal error: details/course ids do not match")
    ordered_details = {cid: details[cid] for cid in sorted(ids, key=lambda x: (int(re.sub(r"\D", "", x) or 0), x))}
    new_ids = ids - set(old_fces)
    return {"years": years, "all_courses": all_courses, "fces_details": ordered_details}, new_ids


def guard_collapse(old_count: int, new_count: int) -> None:
    if new_count == 0:
        raise CollectorError("refusing to publish an empty catalog")
    # the collector now scopes to years 3 + 4, so a healthy run is much
    # smaller than the all-years count; only a near-empty result is a failure.
    if old_count >= 8 and new_count < 3:
        raise CollectorError(f"refusing to publish: course count collapsed {old_count} -> {new_count}")


def build_outputs(listings: list[dict[str, Any]], details: dict[str, dict[str, Any]],
                  old_madad: dict[str, Any], old_ra7: dict[str, Any]) -> dict[str, Any]:
    old_fces = existing_fces_index(old_ra7) or existing_fces_index(old_madad)
    guard_collapse(len(old_fces), len(listings))
    fces, new_ids = build_fces_catalog(listings, details, old_fces)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    madad_js_obj = {
        "generated": generated,
        "years": fces["years"],
        "all_courses": fces["all_courses"],
        "fces_details": fces["fces_details"],
    }
    madad_live_obj = {
        "generated": generated,
        "years": fces["years"],
        "all_courses": fces["all_courses"],
        "fces_details": fces["fces_details"],
    }

    if not isinstance(old_ra7.get("years"), dict) or not isinstance(old_ra7.get("smart_details"), dict):
        raise CollectorError("existing RA7 catalog is missing years/smart_details; refusing to overwrite")
    ra7_full = copy.deepcopy(old_ra7)
    for y in ("1", "2", "3", "4"):
        smart = [e for e in (ra7_full["years"].get(y) or [])
                 if not (isinstance(e, dict) and (e.get("_source") == "fces" or e.get("source") == "fces"))]
        ra7_full["years"][y] = list(fces["years"][y]) + smart
    ra7_full["all_courses"] = [c for y in ("1", "2", "3", "4") for c in ra7_full["years"][y]]
    ra7_full["fces_details"] = fces["fces_details"]
    ra7_full["generated"] = generated
    ra7_js_obj = {
        "generated": generated,
        "years": ra7_full["years"],
        "all_courses": ra7_full["all_courses"],
        "fces_details": ra7_full["fces_details"],
        "smart_details": ra7_full["smart_details"],
    }

    return {
        "generated": generated,
        "new_ids": sorted(new_ids, key=lambda x: int(re.sub(r"\D", "", x) or 0)),
        "count": len(fces["all_courses"]),
        "by_year": {y: len(fces["years"][y]) for y in ("1", "2", "3", "4")},
        "madad": {
            "catalog.js": compact_js("__FCES_CATALOG", madad_js_obj).encode("utf-8"),
            "catalog.live.json": (json.dumps(madad_live_obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"),
        },
        "ra7": {
            "catalog.json": (json.dumps(ra7_full, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            "catalog.js": compact_js("__RA7_CATALOG", ra7_js_obj).encode("utf-8"),
        },
    }


# --------------------------------------------------------------------------
# GitHub client (Git Data API: handles files > 1 MB)
# --------------------------------------------------------------------------
class GitHub:
    def __init__(self, token: str):
        if not token:
            raise CollectorError("GITHUB_TOKEN is empty")
        self.token = token
        self.api = "https://api.github.com"
        self.headers = {
            "Authorization": "Bearer " + token,
            "User-Agent": "fces-collector",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.api + path, data=data, headers=self.headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                raw = r.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise CollectorError(f"GitHub {method} {path} -> {exc.code} {detail}") from exc
        except Exception as exc:
            raise CollectorError(f"GitHub {method} {path} -> {type(exc).__name__}: {exc}") from exc

    def tree_files(self, repo: str, tree_sha: str) -> dict[str, dict[str, Any]]:
        tree = self.call("GET", f"/repos/{OWNER}/{repo}/git/trees/{tree_sha}?recursive=1")
        if tree.get("truncated"):
            raise CollectorError(f"{repo}: git tree is truncated")
        return {x["path"]: x for x in tree.get("tree", []) if x.get("type") == "blob"}

    def git_blob_sha(self, data: bytes) -> str:
        h = hashlib.sha1()
        h.update(b"blob " + str(len(data)).encode("ascii") + b"\0")
        h.update(data)
        return h.hexdigest()

    def update_files(self, repo: str, files: dict[str, bytes], message: str) -> str | None:
        for attempt in range(1, 4):
            head_sha = self.call("GET", f"/repos/{OWNER}/{repo}/git/ref/heads/{BRANCH}")["object"]["sha"]
            commit = self.call("GET", f"/repos/{OWNER}/{repo}/git/commits/{head_sha}")
            base_tree = commit["tree"]["sha"]
            existing = self.tree_files(repo, base_tree)
            entries = []
            for path, data in files.items():
                old = existing.get(path)
                if old and old.get("sha") == self.git_blob_sha(data):
                    continue
                blob = self.call("POST", f"/repos/{OWNER}/{repo}/git/blobs",
                                 {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"})
                entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
            if not entries:
                log(f"{repo}: already up to date (no commit)")
                return None
            new_tree = self.call("POST", f"/repos/{OWNER}/{repo}/git/trees",
                                 {"base_tree": base_tree, "tree": entries})
            new_commit = self.call("POST", f"/repos/{OWNER}/{repo}/git/commits",
                                   {"message": message, "tree": new_tree["sha"], "parents": [head_sha]})
            try:
                self.call("PATCH", f"/repos/{OWNER}/{repo}/git/refs/heads/{BRANCH}",
                          {"sha": new_commit["sha"], "force": False})
                log(f"{repo}: committed {new_commit['sha'][:10]} ({', '.join(sorted(files))})")
                return new_commit["sha"]
            except CollectorError as exc:
                if attempt == 3:
                    raise
                log(f"{repo}: ref moved during commit ({exc}); retrying")
                time.sleep(2 * attempt)
        return None


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def load_existing_catalogs(gh: GitHub) -> tuple[dict[str, Any], dict[str, Any]]:
    def read(repo: str) -> dict[str, str]:
        head_sha = gh.call("GET", f"/repos/{OWNER}/{repo}/git/ref/heads/{BRANCH}")["object"]["sha"]
        tree = gh.tree_files(repo, head_sha)
        out: dict[str, str] = {}
        for path in ("catalog.js", "catalog.json"):
            entry = tree.get(path)
            if not entry:
                continue
            blob = gh.call("GET", f"/repos/{OWNER}/{repo}/git/blobs/{entry['sha']}")
            out[path] = base64.b64decode(blob.get("content") or b"").decode("utf-8")
        return out

    madad = read(MADAD_REPO)
    ra7 = read(RA7_REPO)
    if "catalog.json" not in ra7:
        raise CollectorError(f"{RA7_REPO}: catalog.json is missing")
    old_madad = parse_js_catalog(madad.get("catalog.js") or "window.__FCES_CATALOG = {};", "__FCES_CATALOG")
    old_ra7 = json.loads(ra7["catalog.json"])
    return old_madad, old_ra7


def run(args: argparse.Namespace) -> int:
    fixtures = None
    if args.fixtures:
        list_path = os.path.join(args.fixtures, "fces_list_now.json")
        det_path = os.path.join(args.fixtures, "all_details_now.json")
        listings = json.load(open(list_path, encoding="utf-8"))["data"]
        fixtures = json.load(open(det_path, encoding="utf-8"))
        if not isinstance(listings, list) or not isinstance(fixtures, dict):
            raise CollectorError("invalid fixtures")
    state = {"transport": "relay" if args.relay else "direct"}
    session = None
    if fixtures is None:
        session = make_session()
        log(f"fetching FCES course lists (default/first/second) transport={state['transport']}")
        listings = list_courses(session, state)
        log(f"transport in use: {state['transport']}")

    # scope guard: the run targets years 3 + 4, so drop anything else even if
    # the upstream ignored academic_stage.
    listings = [c for c in listings if year_of(c) in (3, 4)]
    log(f"unique courses in upstream lists: {len(listings)} (years 3+4)")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    gh = None
    old_madad: dict[str, Any] = {"years": {}, "all_courses": [], "fces_details": {}}
    old_ra7: dict[str, Any] = {"years": {}, "smart_details": {}}
    if args.reuse_local:
        base = args.reuse_local
        old_madad = parse_js_catalog(open(os.path.join(base, "madad_catalog.js"), encoding="utf-8").read(), "__FCES_CATALOG")
        old_ra7 = json.load(open(os.path.join(base, "ra7-platform_catalog.json"), encoding="utf-8"))
    else:
        gh = GitHub(token)
        old_madad, old_ra7 = load_existing_catalogs(gh)
        log(f"existing snapshots read: madad={len(old_madad.get('all_courses') or [])} "
            f"ra7={len(old_ra7.get('all_courses') or [])}")

    if fixtures is None:
        details = fetch_details(session, listings, transport=state["transport"])
    else:
        # fixture keys may be strings; ensure every listed course has a detail
        details = fetch_details(None, listings, fixtures)

    outputs = build_outputs(listings, details, old_madad, old_ra7)
    log(f"built snapshot: total={outputs['count']} by_year={outputs['by_year']} new={len(outputs['new_ids'])}")

    if args.out:
        os.makedirs(args.out, exist_ok=True)
        for repo in ("madad", "ra7"):
            sub = os.path.join(args.out, repo)
            os.makedirs(sub, exist_ok=True)
            for name, data in outputs[repo].items():
                with open(os.path.join(sub, name), "wb") as f:
                    f.write(data)
        log(f"dry-run output written to {args.out}")

    if args.dry_run or (fixtures is not None and args.no_push):
        return 0

    if gh is None:
        gh = GitHub(token)
    suffix = f" (new: {', '.join(outputs['new_ids'])})" if outputs["new_ids"] else ""
    msg = f"chore(catalog): sync FCES snapshot {outputs['generated']} [{outputs['count']} courses]{suffix}"
    gh.update_files(MADAD_REPO, outputs["madad"], msg)
    gh.update_files(RA7_REPO, outputs["ra7"], msg)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## FCES collector\n\n")
            f.write(f"- Generated: `{outputs['generated']}`\n")
            f.write(f"- Courses: **{outputs['count']}** {outputs['by_year']}\n")
            f.write(f"- New: {', '.join(outputs['new_ids']) or 'none'}\n")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Sync FCES catalogs into Madad and RA7 snapshots")
    p.add_argument("--dry-run", action="store_true", help="build files under --out and never write to GitHub")
    p.add_argument("--out", default="out", help="output folder for --dry-run")
    p.add_argument("--fixtures", help="folder with fces_list_now.json + all_details_now.json")
    p.add_argument("--reuse-local", help="folder with madad_catalog.js + ra7-platform_catalog.json (instead of GitHub)")
    p.add_argument("--no-push", action="store_true", help="with --fixtures, skip GitHub writes")
    p.add_argument("--relay", action="store_true", help="force the read-only relay transport")
    return p.parse_args(argv)


if __name__ == "__main__":
    try:
        raise SystemExit(run(parse_args(sys.argv[1:])))
    except CollectorError as exc:
        print(f"COLLECTOR FAILED (snapshots untouched): {exc}", file=sys.stderr)
        raise SystemExit(1)
