#!/usr/bin/env python3
"""
Build site/data/drafts.json from Hootsuite *draft* captures.

Hootsuite's public REST API has no drafts endpoint, so the twice-daily GitHub
Action can never see drafts. The Hootsuite MCP connector can: its
`list_drafts` tool returns every saved-but-unscheduled-to-send post. This
script turns one or more raw `list_drafts` responses into the same post shape
calendar.json uses, so the front end can lay drafts over the schedule in their
own colour.

drafts.json is deliberately a separate file. build_calendar.py rewrites
calendar.json on every run and must never wipe out drafts it cannot see, and
the front end merges the two at load time.

Usage:
  python scripts/build_drafts.py page1.json [page2.json ...]

Each input file is a raw list_drafts response: {"drafts": [...], "next": ...}.
Pass every page; the cursor is not followed here.

Media arrives as pre-signed URLs that expire within the hour, so this must run
promptly after the capture. Images are downsized and committed exactly as
build_calendar.py does, keyed on the URL path so a re-capture does not
re-download a picture it already has.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "site" / "data"
MEDIA_DIR = DATA_DIR / "media"
OUT = DATA_DIR / "drafts.json"

PREVIEW_MAX_EDGE = 1000
PREVIEW_QUALITY = 78


def cache_url(url: str) -> dict | None:
    stem = hashlib.sha1(url.split("?")[0].encode()).hexdigest()[:16]
    for path in MEDIA_DIR.glob(f"{stem}.*"):
        try:
            with Image.open(path) as img:
                return {"src": f"media/{path.name}", "w": img.width, "h": img.height}
        except Exception:
            path.unlink(missing_ok=True)
    try:
        resp = requests.get(url, timeout=90)
        resp.raise_for_status()
        if resp.headers.get("Content-Type", "").startswith("video/"):
            return None
        with Image.open(io.BytesIO(resp.content)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.thumbnail((PREVIEW_MAX_EDGE, PREVIEW_MAX_EDGE), Image.LANCZOS)
            MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            out = MEDIA_DIR / f"{stem}.jpg"
            img.save(out, "JPEG", quality=PREVIEW_QUALITY, optimize=True)
            return {"src": f"media/{out.name}", "w": img.width, "h": img.height}
    except Exception as exc:
        print(f"  skip media ({type(exc).__name__}: {str(exc)[:90]})")
        return None


def media_for(attachments: list[dict]) -> list[dict]:
    media: list[dict] = []
    seen: set[str] = set()
    for att in attachments or []:
        is_video = (att.get("mimeType") or "").startswith("video/") or \
            att.get("className") == "VideoAttachment"
        # Draft thumbnails are often not generated yet (403), so stills use the
        # original and get downsized here. Video can only use its poster frame.
        candidates = [att.get("thumbnailUrl")] if is_video else \
            [att.get("url"), att.get("thumbnailUrl")]
        entry = None
        for url in filter(None, candidates):
            entry = cache_url(url)
            if entry:
                break
        if not entry or entry["src"] in seen:
            continue
        seen.add(entry["src"])
        entry["kind"] = "video" if is_video else "image"
        if att.get("durationInSec"):
            entry["durationSec"] = att["durationInSec"]
        if att.get("altText"):
            entry["altText"] = att["altText"]
        media.append(entry)
    return media


def main(paths: list[str]) -> int:
    if not paths:
        print(__doc__, file=sys.stderr)
        return 2

    rows: list[dict] = []
    for p in paths:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
        rows.extend(data.get("drafts") or [])
    print(f"{len(rows)} draft(s) in {len(paths)} capture file(s)")

    posts: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        d = row.get("draft") or {}
        msg = d.get("draftMessage") or d.get("message") or {}
        when = d.get("scheduledDate")
        if not when:
            continue  # unscheduled drafts have no place on a calendar
        tags = [t.get("name") if isinstance(t, dict) else str(t)
                for t in (msg.get("tags") or [])]
        if row.get("campaignName"):
            tags.append(row["campaignName"])
        tags = [t for t in tags if t]

        # One draft can target several profiles with copy tuned per network.
        # The per-network message is the truth; fall back to the shared text.
        per_net = msg.get("messages") or [
            {"snId": str(s), "message": msg.get("text")} for s in row.get("socialProfileIds") or []
        ]
        for m in per_net:
            pid = str(m.get("snId") or "")
            if not pid:
                continue
            # "draft-<uuid>" keeps every channel of one draft in one month-grid
            # row (the front end groups on the part before the colon).
            key = f"draft-{d.get('id')}:{pid}"
            if key in seen:
                continue
            seen.add(key)
            posts.append({
                "id": key,
                "profileId": pid,
                "scheduledAt": when,
                "state": "DRAFT",
                "text": m.get("message") if m.get("message") is not None else (msg.get("text") or ""),
                "media": media_for(m.get("attachments") or msg.get("attachments") or []),
                "tags": tags,
                "postUrl": None,
                "sequence": None,
                "draftUpdatedAt": d.get("lastModifiedDate"),
            })

    posts.sort(key=lambda p: (p["scheduledAt"], p["id"]))
    payload = {
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "hootsuite-mcp-drafts",
        "posts": posts,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(OUT)
    print(f"wrote {OUT.relative_to(ROOT)}: {len(posts)} draft post(s), "
          f"{OUT.stat().st_size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
