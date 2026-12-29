"""Add Twual's curated launch Reels. Safe to run more than once (skips videos already added).

Usage (uses DATABASE_URL and the app's async engine):

    python scripts/seed_reels.py            # add the curated reels
    python scripts/seed_reels.py --dry-run  # show what would be added

YouTube titles and thumbnails are refreshed from YouTube's public oEmbed at run time, with the
values below as the fallback. Instagram has no public metadata API, so Instagram reels are
added as *pending* with a placeholder title: an admin sets the real title and caption in
Admin → Reels and approves them, as with any other submission (Trustcore: nothing curated from
outside is published without a human looking at it).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.db import SessionLocal, engine
from app.models import Reel
from app.reels import clean_tags, enrich, parse_video_url, utcnow


@dataclass(frozen=True)
class CuratedReel:
    url: str
    title: str
    caption: str
    tags: list[str] = field(default_factory=list)
    publish: bool = True


CURATED: list[CuratedReel] = [
    CuratedReel(
        url="https://youtube.com/shorts/VvrEwd9jttg",
        title="7 opportunities you can apply for from Africa this January",
        caption="Malik Adelaja rounds up seven programmes Africans can apply to in January. "
        "Check each one's official page for eligibility and the closing date. Via @malik.adelaja on YouTube.",
        tags=["Opportunities", "Africa", "Deadlines"],
    ),
    CuratedReel(
        url="https://youtube.com/shorts/DfJg8SMEsYA",
        title="Remote jobs hiring in Africa",
        caption="Job Search Hacks shares remote roles open to people working from Africa. "
        "Never pay to apply for a job. Via @jobtools.byroman on YouTube.",
        tags=["Remote jobs", "Jobs", "Africa"],
    ),
    CuratedReel(
        url="https://www.instagram.com/reels/Da08-NjCACW/",
        title="Instagram reel: add a title before approving",
        caption="Curated from Instagram. Set the title and caption, then approve.",
        tags=["Opportunities"],
        publish=False,
    ),
    CuratedReel(
        url="https://www.instagram.com/reels/Dd_sfFQoe22/",
        title="Instagram reel: add a title before approving",
        caption="Curated from Instagram. Set the title and caption, then approve.",
        tags=["Opportunities"],
        publish=False,
    ),
]


async def seed(dry_run: bool) -> int:
    added = 0
    async with SessionLocal() as db:
        for item in CURATED:
            video = parse_video_url(item.url)
            exists = await db.scalar(select(Reel.id).where(
                Reel.provider == video.provider, Reel.provider_video_id == video.video_id, Reel.status != "rejected",
            ))
            if exists:
                print(f"skip   {video.provider:9} {video.video_id} (already added)")
                continue
            meta = await enrich(video, title=None if video.provider == "youtube" else item.title, orientation="portrait")
            # oEmbed titles carry hashtags ("... #wfh #workfromhome"); the curated title reads better.
            title = item.title if video.provider == "instagram" or "#" in (meta.title or "") else (meta.title or item.title)
            status = "published" if item.publish else "pending"
            print(f"{'would add' if dry_run else 'add'}    {video.provider:9} {video.video_id} [{status}] {title}")
            if dry_run:
                continue
            db.add(Reel(
                organisation_id=None, opportunity_id=None, provider=video.provider, provider_video_id=video.video_id,
                source_url=video.canonical_url, thumbnail_url=meta.thumbnail_url, orientation=meta.orientation,
                title=title[:240], caption=item.caption, tags=clean_tags(item.tags), status=status,
                published_at=utcnow() if item.publish else None, created_by=None,
            ))
            added += 1
        if not dry_run:
            await db.commit()
    await engine.dispose()
    return added


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    count = asyncio.run(seed(args.dry_run))
    print(f"{count} reel(s) added" if not args.dry_run else "dry run: nothing written")


if __name__ == "__main__":
    main()
