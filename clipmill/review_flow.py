"""Phone review loop: send new clips to Telegram, act on Post / Skip taps, publish approved clips.

Runs the same way locally and in GitHub Actions. In the cloud, the clip files live in the
workflow artifact of the run that made them, so they are downloaded again when you tap Post.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import logging
import os
import shutil
import subprocess
from pathlib import Path

from . import publish
from .config import Config
from .db import DB
from .pipeline import clip_file
from .telegram import MAX_UPLOAD_BYTES, Telegram, caption_for, decisions

log = logging.getLogger("clipmill")


def telegram_from_env(cfg: Config) -> Telegram | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.section("telegram").get("bot_token")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or cfg.section("telegram").get("chat_id")
    return Telegram(token, chat) if token and chat else None


def ensure_local(cfg: Config, clip) -> Path:
    """Returns a path to the clip file, downloading the workflow artifact if needed."""
    path = clip_file(cfg, clip)
    if path.exists():
        return path
    if not clip["artifact_run_id"] or not shutil.which("gh"):
        raise FileNotFoundError(f"clip file {path} is gone and there is no artifact to fetch")
    dest = cfg.path("work_dir") / "artifacts" / clip["artifact_run_id"]
    if not dest.exists():
        cmd = ["gh", "run", "download", clip["artifact_run_id"], "-n", clip["artifact_name"], "-D", str(dest)]
        if os.environ.get("GITHUB_REPOSITORY"):
            cmd += ["-R", os.environ["GITHUB_REPOSITORY"]]
        subprocess.run(cmd, check=True)
    local = dest / clip["path"]
    if not local.exists():
        raise FileNotFoundError(f"{clip['path']} not found in artifact {clip['artifact_name']} "
                                "(artifacts are kept for 90 days)")
    return local


def preview_for_telegram(src: Path, work: Path) -> Path:
    """Telegram bots can send up to 50 MB; shrink only when a clip is bigger than that."""
    if src.stat().st_size <= MAX_UPLOAD_BYTES:
        return src
    out = work / f"preview_{src.name}"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vf", "scale=720:-2",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "96k",
                    str(out)], check=True)
    return out


def notify_new(cfg: Config, db: DB, tg: Telegram, max_per_run: int = 10) -> int:
    sent = 0
    for clip in db.unnotified()[:max_per_run]:
        try:
            path = preview_for_telegram(ensure_local(cfg, clip), cfg.path("work_dir"))
            mid = tg.send_clip(path, caption_for(clip, cfg.streamer(clip["streamer"])), clip["id"])
            db.update_clip(clip["id"], notified_message_id=mid)
            sent += 1
        except Exception as e:
            log.error("could not send clip %s to Telegram: %s", clip["id"], e)
    return sent


def apply_decisions(cfg: Config, db: DB, tg: Telegram) -> dict:
    """Reads button taps since last time. Post -> approved, Skip -> rejected."""
    offset = db.get("telegram_offset")
    found, next_offset = decisions(tg.updates(int(offset) if offset else None), tg.chat_id)
    counts = {"approved": 0, "rejected": 0}
    for clip_id, action, callback_id, message_id in found:
        clip = db.clip(clip_id)
        if not clip or clip["status"] not in ("pending",):
            tg.answer(callback_id, "Already handled")
            continue
        status = "approved" if action == "post" else "rejected"
        db.update_clip(clip_id, status=status)
        counts[status] += 1
        tg.answer(callback_id, "Queued to post" if status == "approved" else "Skipped")
        tg.clear_buttons(message_id)
    if next_offset is not None:
        db.put("telegram_offset", next_offset)
    return counts


def auto_approve(db: DB, min_score: float) -> tuple[int, int]:
    """Hands-off mode: approve pending clips at or above min_score, drop the rest."""
    approved = dropped = 0
    for clip in db.clips("pending"):
        if (clip["score"] or 0) >= min_score:
            db.update_clip(clip["id"], status="approved")
            approved += 1
        else:
            db.update_clip(clip["id"], status="rejected")
            dropped += 1
    return approved, dropped


def in_prime_hours(windows, now=None) -> bool:
    """Prime posting windows in US Eastern time, e.g. [[12, 24]] = noon to midnight."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    h = (now or datetime.now(ZoneInfo("America/New_York"))).hour
    return any(a <= h < b for a, b in windows)


def _fillers(cfg) -> list[str]:
    return [s.login for s in cfg.streamers if getattr(s, "priority", "paid") == "filler"]


def live_artifact_names() -> set[str] | None:
    """Names of this repo's workflow artifacts that have not expired, or None if unknown."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not shutil.which("gh"):
        return None
    names: set[str] = set()
    try:
        for page in range(1, 11):
            out = subprocess.run(
                ["gh", "api", f"repos/{repo}/actions/artifacts?per_page=100&page={page}",
                 "--jq", ".artifacts[] | select(.expired == false) | .name"],
                check=True, capture_output=True, text=True, timeout=60).stdout.split()
            names.update(out)
            if not out:
                break
    except Exception as e:
        log.warning("could not list workflow artifacts: %s", e)
        return None
    return names


def artifact_expiries() -> dict[str, datetime] | None:
    """Expiry time of each live workflow artifact by name, or None if unknown."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not shutil.which("gh"):
        return None
    out: dict[str, datetime] = {}
    try:
        for page in range(1, 11):
            rows = subprocess.run(
                ["gh", "api", f"repos/{repo}/actions/artifacts?per_page=100&page={page}",
                 "--jq", '.artifacts[] | select(.expired == false) | "\\(.name) \\(.expires_at)"'],
                check=True, capture_output=True, text=True, timeout=60).stdout.splitlines()
            for row in rows:
                name, _, when = row.partition(" ")
                try:
                    out[name] = datetime.fromisoformat(when.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if not rows:
                break
    except Exception as e:
        log.warning("could not list workflow artifacts: %s", e)
        return None
    return out


def carry_forward(cfg: Config, db: DB, expiries: dict[str, datetime] | None = None,
                  days: float = 7) -> int:
    """While posting is paused, copy queued clips whose artifact expires within `days` into
    this run's output folder, so this run's artifact keeps them for another retention period."""
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not run_id:
        return 0
    if expiries is None:
        expiries = artifact_expiries()
    if expiries is None:
        return 0
    soon = datetime.now(timezone.utc) + timedelta(days=days)
    moved = 0
    for clip in db.clips("approved"):
        name = clip["artifact_name"]
        if not name or name == f"clips-{run_id}" or name not in expiries or expiries[name] > soon:
            continue
        try:
            src = ensure_local(cfg, clip)
            dest = clip_file(cfg, clip)
            if src != dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
        except Exception as e:
            log.warning("could not carry clip %s forward: %s", clip["id"], e)
            continue
        db.update_clip(clip["id"], artifact_run_id=run_id, artifact_name=f"clips-{run_id}")
        moved += 1
    return moved


def prune_expired(cfg: Config, db: DB, live: set[str] | None = None) -> int:
    """While posting is paused, take approved clips whose video is gone out of the queue."""
    if live is None:
        live = live_artifact_names()
    if live is None:
        return 0
    dropped = 0
    for clip in db.clips("approved"):
        if clip["youtube_id"] or clip["instagram_id"] or clip_file(cfg, clip).exists():
            continue
        if clip["artifact_name"] and clip["artifact_name"] in live:
            continue
        db.update_clip(clip["id"], status="rejected", upload_error="clip file expired before posting")
        dropped += 1
    return dropped


def publish_approved(cfg: Config, db: DB, tg: Telegram | None) -> list[str]:
    """Posts approved clips, respecting the per-run and per-day caps. Extra approvals wait."""
    auto = cfg.section("auto")
    daily_cap = auto.get("max_uploads_per_day", 6)
    lines = []
    if not publish.enabled_platforms(cfg):
        if db.clips("approved"):
            lines.append("Approved clips are waiting, but no YouTube or Instagram login is set up yet.")
        return lines
    if daily_cap <= 0:
        # posting is paused on purpose (max_uploads_per_day = 0): no new posts and no retries,
        # so a known outage does not fail every run
        expired = prune_expired(cfg, db)
        if expired:
            lines.append(f"Dropped {expired} queued clip(s) whose video file expired during the pause.")
        kept = carry_forward(cfg, db)
        if kept:
            lines.append(f"Saved {kept} queued clip(s) into this run's artifact before their video expired.")
        waiting = len(db.clips("approved"))
        resume_cap = auto.get("resume_when_instagram_ok", 0)
        if "instagram" in publish.enabled_platforms(cfg) and resume_cap > 0:
            # paused only because of an Instagram block: resume by itself once the API answers
            ok, line = publish.instagram_check(cfg, db)
            if not ok:
                lines.append(f"Posting is paused (max_uploads_per_day = 0). {waiting} approved clip(s) are queued.")
                lines.append(line)
                return lines
            lines.append(f"{line} Posting resumed automatically at {resume_cap} a day "
                         f"({waiting} approved clip(s) queued). Set max_uploads_per_day = {resume_cap} "
                         "in clipmill.toml to make it permanent.")
            daily_cap = resume_cap
        else:
            lines.append(f"Posting is paused (max_uploads_per_day = 0). {waiting} approved clip(s) are queued.")
            if "instagram" in publish.enabled_platforms(cfg):
                lines.append(publish.instagram_status(cfg, db))
            return lines
    budget = min(auto.get("max_uploads_per_run", 2), daily_cap - db.uploads_today())
    plats = publish.enabled_platforms(cfg)
    # a clip that missed a platform (it was connected later, or it had an outage) gets another go
    for c in db.clips("uploaded"):
        if not c["artifact_run_id"]:
            continue
        missing_ig = "instagram" in plats and not c["instagram_id"]
        missing_tt = "tiktok" in plats and not c["tiktok_publish_id"] and (c["uploaded_at"] or "") >= \
            (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        if missing_ig or missing_tt:
            db.update_clip(c["id"], status="approved")
    prime = in_prime_hours(auto.get("prime_hours_et", [[12, 24]]))
    filler_left = auto.get("max_filler_per_day", 4) - db.conn.execute(
        "SELECT COUNT(*) FROM clips c WHERE uploaded_at >= date('now') AND streamer IN (%s)" %
        ",".join("?" * len(_fillers(cfg)) or "''"), _fillers(cfg)).fetchone()[0] if _fillers(cfg) else 0
    queue = sorted(db.clips("approved"), key=lambda c: (c["streamer"] in _fillers(cfg), -(c["score"] or 0)))
    for clip in queue:
        is_filler = clip["streamer"] in _fillers(cfg)
        retry = bool(clip["youtube_id"] or clip["instagram_id"])  # only a missed platform left
        if not retry and not is_filler and not prime:
            lines.append(f"Clip #{clip['id']} waits for prime hours to post.")
            continue
        if is_filler and not retry:
            if filler_left <= 0:
                continue
            filler_left -= 1
        if budget <= 0 and not retry:
            lines.append(f"Clip #{clip['id']} is approved and queued for the next run (daily cap reached).")
            continue
        try:
            path = ensure_local(cfg, clip)
        except (FileNotFoundError, subprocess.CalledProcessError) as e:
            # the clip's artifact has expired (or never existed): it can never post, so take it
            # out of the queue instead of failing on it every run
            log.warning("clip %s file is gone: %s", clip["id"], e)
            if retry:
                db.update_clip(clip["id"], status="uploaded", artifact_run_id=None)
            else:
                db.update_clip(clip["id"], status="rejected", upload_error="clip file expired before posting")
            lines.append(f"Dropped clip #{clip['id']} from the queue: its video file has expired.")
            continue
        try:
            results = publish.publish(cfg, db, clip, path)
        except Exception as e:
            log.exception("publishing clip %s failed", clip["id"])
            db.update_clip(clip["id"], upload_error=str(e)[:500])
            results = {}
        fresh = db.clip(clip["id"])
        if retry:
            before = {k for k in ("youtube_id", "instagram_id", "tiktok_publish_id") if clip[k]}
            after = {k for k in ("youtube_id", "instagram_id", "tiktok_publish_id") if fresh[k]}
            if after == before and not fresh["upload_error"]:
                continue  # nothing to do yet (e.g. TikTok paused); not worth a report line
            if after != before:
                links = "\n".join(f"{k}: {v}" for k, v in results.items())
                msg = f"Retried clip #{clip['id']} on a missed platform:\n{links}"
            else:
                msg = f"Could not post clip #{clip['id']}: {fresh['upload_error']}"
        elif results:
            budget -= 1
            links = "\n".join(f"{k}: {v}" for k, v in results.items())
            msg = f"Posted clip #{clip['id']}:\n{links}"
        else:
            msg = f"Could not post clip #{clip['id']}: {fresh['upload_error']}"
        if fresh["upload_error"] and results and not msg.startswith("Could not"):
            msg += f"\nSome platforms failed: {fresh['upload_error']}"
        lines.append(msg)
        if tg:
            try:
                tg.send_message(msg, reply_to=clip["notified_message_id"])
            except Exception as e:
                log.warning("Telegram message failed: %s", e)
    return lines
