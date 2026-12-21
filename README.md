# FCES collector

Private scheduled worker that publishes FCES course snapshots to two target repos:

| Target | Files written |
| --- | --- |
| `bodas206/madad` | `catalog.js`, `catalog.live.json` |
| `bodas206/ra7-platform` | `catalog.json`, `catalog.js` |

This repository is the **only** place that calls FCES for API data. The public
sites only read their own committed snapshots and never contact FCES.

## Schedule

`.github/workflows/sync.yml` runs every 8 hours (three cycles/day) with a
manual `workflow_dispatch` trigger. Each cycle:

1. Queries the course list for the default, `first` and `second` terms
   (deduplicated by course id), so both terms and all four years are covered
   as soon as FCES publishes them.
2. Fetches the detail of every listed course. This is what renews the 12-hour
   signed R2 URLs and picks up newly uploaded files instantly.
3. Rebuilds both snapshots while preserving RA7 smart/legal data and the
   existing department labels.
4. Commits only the files whose content actually changed.

Total upstream footprint: ~3 list requests + one detail request per course
per cycle (currently 27 requests/cycle, ~81/day).

## Safety

- **Fail-closed:** any list or detail failure after retries aborts the run; no
  snapshot is written and the previous good snapshot stays live.
- **Collapse guard:** an empty list or a >50% drop in course count aborts
  instead of wiping the catalog.
- **No direct fallback:** an auth wall, Cloudflare challenge or HTML response
  stops the run.
- **PII trimming:** teacher email/mobile/address and support phone plus the
  FCES course-page link are removed from snapshots. Media links and everything
  the players need are kept.
- **Git Data API:** supports files above 1 MB and compares blob SHAs to avoid
  empty commits.

## Required secret

`COLLECTOR_PAT` — a fine-grained PAT with **Contents: Read and write** on
`bodas206/madad` and `bodas206/ra7-platform` only.

## Local test

```bash
python collector.py --fixtures <folder-with-fces_list_now.json-and-all_details_now.json> \
  --reuse-local <folder-with-madad_catalog.js-and-ra7-platform_catalog.json> \
  --dry-run --no-push --out out
```

## Honest limits

- GitHub Actions egress is a datacenter IP, so FCES sees automated reads from
  that IP. Nothing ties those reads to a visitor's identity, device or account.
- Public visitors still reach R2 directly for videos (R2 signed URLs), and
  Vercel's proxy reaches FCES for non-R2 files; neither path exposes a visitor
  IP to FCES.
