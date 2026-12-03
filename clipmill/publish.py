"""Posts one approved clip to every platform that has a login set up."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from . import youtube
from .config import Config, Streamer
from .db import DB

log = logging.getLogger("clipmill")


def _tags(*tags: str) -> str:
    seen, out = set(), []
    for t in tags:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return " ".join(out)


def description(s: Streamer, title: str) -> str:
    tag = "#GTA6" if "6" in s.game else "#GTARP"
    return "\n".join([
        title, "",
        "#ad Paid clip." if s.campaign_url else "Clip from the stream.",
        f"Streamer: {s.display} ({s.handle_text})",
        f"Watch the full stream at {s.handle_text}", "",
        _tags(tag, f"#{s.display.replace(' ', '')}", *s.hashtags, "#shorts"),
    ])


def instagram_caption(s: Streamer, title: str) -> str:
    tag = "#gta6 #gtavi" if "6" in s.game else "#gtarp"
    tags = _tags(*tag.split(), "#gaming", "#twitch", *s.hashtags, f"#{s.display.replace(' ', '').lower()}",
                 "#gtaclips", "#funnymoments")
    ad = "#ad " if s.campaign_url else ""
    return (f"{ad}{title}\n\nStreamer: {s.display} ({s.handle_text})\n"
            f"Follow for new GTA 6 moments every day\n\n{tags}")


def enabled_platforms(cfg: Config) -> list[str]:
    wanted = cfg.section("auto").get("platforms", ["youtube", "instagram"])
    yt = cfg.section("youtube")
    out = []
    if "youtube" in wanted and youtube.available(cfg.root / yt.get("token_file", "youtube_token.json")):
        out.append("youtube")
    if "instagram" in wanted and cfg.section("instagram").get("access_token"):
        out.append("instagram")
    tt = cfg.section("tiktok")
    if "tiktok" in wanted and tt.get("client_key") and tt.get("refresh_token"):
        out.append("tiktok")
    return out


def instagram_check(cfg: Config, db: DB) -> tuple[bool, str]:
    """(ok, report line): whether the Instagram API would accept a post right now."""
    try:
        from .instagram import Instagram, live_token

        ig_cfg = cfg.section("instagram")
        ig = Instagram(live_token(db, ig_cfg["access_token"]), ig_cfg.get("user_id", ""),
                       ig_cfg.get("api_host", "https://graph.instagram.com"),
                       ig_cfg.get("api_version", "v23.0"))
        quota = ig.publishing_limit()
        used = quota.get("quota_usage", "?")
        return True, f"Instagram check: the API answers again (posts used in the last 24 h: {used})."
    except Exception as e:
        return False, f"Instagram check: still blocked ({str(e)[:200]})"


def instagram_status(cfg: Config, db: DB) -> str:
    """One report line saying whether the Instagram API would accept a post right now."""
    ok, line = instagram_check(cfg, db)
    return line + (" Posting can resume: set max_uploads_per_day back above 0." if ok else "")


def publish(cfg: Config, db: DB, clip, path: Path) -> dict[str, str]:
    """Returns {platform: url}. Platforms already done for this clip are skipped, so a retry
    after one platform failed never double-posts on the other."""
    s = cfg.streamer(clip["streamer"])
    title = (clip["title"] or f"{s.display} GTA moment").strip()
    results, errors = {}, []

    if "youtube" in enabled_platforms(cfg) and not clip["youtube_id"]:
        try:
            yt_cfg = cfg.section("youtube")
            yt = youtube.client(cfg.root / yt_cfg.get("client_secrets", "client_secret.json"),
                                cfg.root / yt_cfg.get("token_file", "youtube_token.json"))
            vid = youtube.upload(yt, path, youtube.short_title(title), description(s, title),
                                 yt_cfg.get("default_tags", []) + [s.display],
                                 category_id=yt_cfg.get("category_id", "20"),
                                 privacy=yt_cfg.get("privacy", "public"))
            db.update_clip(clip["id"], youtube_id=vid)
            results["youtube"] = f"https://youtube.com/shorts/{vid}"
            note = submit_to_campaign(cfg, db, clip["id"], s, "youtube", results["youtube"])
            if note:
                results["content rewards (YouTube)"] = note
        except Exception as e:
            log.exception("YouTube upload failed for clip %s", clip["id"])
            errors.append(f"YouTube: {e}")
    elif clip["youtube_id"]:
        results["youtube"] = f"https://youtube.com/shorts/{clip['youtube_id']}"

    if "instagram" in enabled_platforms(cfg) and not clip["instagram_id"]:
        try:
            from .instagram import Instagram, live_token

            ig_cfg = cfg.section("instagram")
            ig = Instagram(live_token(db, ig_cfg["access_token"]), ig_cfg.get("user_id", ""),
                           ig_cfg.get("api_host", "https://graph.instagram.com"),
                           ig_cfg.get("api_version", "v23.0"))
            mid = ig.publish_reel(path, instagram_caption(s, title), ig_cfg.get("share_to_feed", True))
            link = ig.permalink(mid)
            db.update_clip(clip["id"], instagram_id=mid, instagram_url=link or None)
            results["instagram"] = link or f"instagram media {mid}"
            _share_to_story(ig, ig_cfg, db, path, clip["id"])
            if link:
                note = submit_to_campaign(cfg, db, clip["id"], s, "instagram", link)
                if note:
                    results["content rewards"] = note
        except Exception as e:
            log.exception("Instagram upload failed for clip %s", clip["id"])
            errors.append(f"Instagram: {e}")
    elif clip["instagram_id"]:
        results["instagram"] = f"instagram media {clip['instagram_id']}"

    if "tiktok" in enabled_platforms(cfg) and not clip["tiktok_publish_id"] \
            and db.get("tt_inbox_full_until", "") < datetime.now(timezone.utc).isoformat():
        try:
            from . import tiktok

            tt = cfg.section("tiktok")
            token = tiktok.access_token(db, tt["client_key"], tt["client_secret"], tt["refresh_token"])
            pid = tiktok.upload_draft(token, path)
            db.update_clip(clip["id"], tiktok_publish_id=pid, tiktok_caption=tiktok.caption(s, title))
            results["tiktok"] = "draft sent to the TikTok app"
        except Exception as e:
            if "spam_risk_too_many_pending_share" in str(e):
                # TikTok's inbox is full of unposted drafts; pause TikTok for a few hours
                until = datetime.now(timezone.utc).timestamp() + 3 * 3600
                db.put("tt_inbox_full_until", datetime.fromtimestamp(until, timezone.utc).isoformat())
                log.info("TikTok inbox is full of unposted drafts; pausing TikTok uploads for 3 hours")
                results.setdefault("tiktok", "skipped: post or delete the drafts waiting in your TikTok app")
            else:
                log.exception("TikTok draft upload failed for clip %s", clip["id"])
                errors.append(f"TikTok: {e}")

    if results:
        db.update_clip(clip["id"], status="uploaded",
                       uploaded_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                       upload_error="; ".join(errors) or None)
    else:
        db.update_clip(clip["id"], upload_error="; ".join(errors) or "no platform is set up")
    return results


def submit_to_campaign(cfg: Config, db: DB, clip_id: int, s: Streamer, platform: str, post_url: str) -> str:
    """Submits a just-published post to the streamer's Content Rewards campaign (must happen
    within 30 minutes of posting). Returns a short note for the report, or "" if not set up."""
    cr = cfg.section("contentrewards")
    if not cr.get("submit", False) or platform not in cr.get("platforms", ["instagram"]) or not s.campaign_url:
        return ""
    from . import contentrewards

    state = contentrewards.state_from_env_or_file(cfg.root / cr.get("state_file", "cr_state.json"))
    if not state:
        db.update_clip(clip_id, cr_error="no Content Rewards login saved (clipmill cr-login)")
        return "not submitted: Content Rewards login not set up (run clipmill cr-login)"
    try:
        contentrewards.submit(s.campaign_url, post_url, state, cfg.path("work_dir") / "screenshots")
        db.update_clip(clip_id, cr_submitted=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                       cr_error=None)
        return f"submitted to {s.display}'s campaign"
    except contentrewards.CampaignClosed as e:
        db.update_clip(clip_id, cr_error=str(e)[:500])
        log.warning("%s's campaign is closed (%s); set enabled = false for %s in clipmill.toml",
                    s.display, e, s.login)
        return f"not submitted: {s.display}'s campaign is closed ({e})"
    except Exception as e:
        log.exception("Content Rewards submission failed for clip %s", clip_id)
        db.update_clip(clip_id, cr_error=str(e)[:500])
        return f"NOT submitted ({str(e)[:150]}). Submit by hand within 30 min: {s.campaign_url}"


def _share_to_story(ig, ig_cfg: dict, db, path, clip_id) -> None:
    """Also post the clip to the page's Story, up to stories_per_day a day. Never blocks the Reel."""
    limit = int(ig_cfg.get("stories_per_day", 10))
    key = "ig_stories_" + datetime.now(timezone.utc).strftime("%Y-%m-%d")
    done = int(db.get(key, "0") or 0)
    if limit <= 0 or done >= limit:
        return
    try:
        ig.publish_story(path)
        db.put(key, str(done + 1))
        log.info("Shared clip %s to the Instagram Story", clip_id)
    except Exception as e:  # a Story is a bonus; the Reel already posted
        log.info("Could not share clip %s to the Story: %s", clip_id, e)
