"""The end-to-end flow: new VOD -> chat spikes -> windows -> transcript -> judge -> Short."""

from __future__ import annotations

import logging
import os
import time
import traceback
from pathlib import Path

from . import chat, fetch, judge, render, transcribe
from .captions import write_ass
from .config import Config, Streamer
from .db import DB
from .twitch import Twitch

log = logging.getLogger("clipmill")
_RUN_START = time.monotonic()


def twitch_client(cfg: Config) -> Twitch:
    t = cfg.section("twitch")
    return Twitch(t.get("client_id", ""), t.get("client_secret", ""))


def scan(cfg: Config, db: DB, tw: Twitch, limit: int | None = None) -> list[tuple[Streamer, dict]]:
    """Registers recent finished VODs. A VOD of a stream that is still live is skipped.
    One streamer failing (a typo in a login, a Twitch hiccup) never stops the others."""
    limit = limit or cfg.section("detect").get("vods_per_streamer", 2)
    found = []
    for s in cfg.streamers:
        if not s.enabled:
            continue
        try:
            live = tw.is_live(s.login)
            vods = tw.vods(s.login, limit=limit)
        except Exception as e:
            log.error("could not check %s on Twitch: %s", s.login, e)
            continue
        for i, v in enumerate(vods):
            if live and i == 0:
                if not cfg.section("detect").get("live_vods", True):
                    log.info("%s is live, skipping the in-progress VOD %s", s.login, v["id"])
                    continue
                v["live"] = True  # long streams and marathons: clip the finished part as we go
            if db.upsert_vod(v, s.login):
                log.info("new VOD %s from %s: %s", v["id"], s.login, v["title"])
            found.append((s, v))
    return found


def pending_vods(cfg: Config, db: DB, tw: Twitch, max_vods: int | None = None) -> list[tuple[Streamer, dict]]:
    done = {r["id"] for r in db.vods("done")}
    d = cfg.section("detect")
    todo = []
    for s, v in scan(cfg, db, tw):
        if v["id"] in done:
            continue
        until = float(db.get(f"until:{v['id']}", "0") or 0)
        if v.get("live"):
            ready = (v.get("duration_s") or 0) - d.get("live_buffer_seconds", 1200)
            if ready - until < d.get("live_min_new_seconds", 3600):
                continue  # not enough new stream since the last pass
        todo.append((s, v))
    todo.sort(key=lambda sv: sv[1].get("created_at") or "", reverse=True)  # newest first
    return todo[:max_vods] if max_vods else todo


def focus_hits(words: list[transcribe.Word], focus: list[str]) -> list[str]:
    text = " ".join(w.text.lower().strip(".,!?") for w in words)
    return [f for f in focus if f.lower() in text]


def process_vod(cfg: Config, db: DB, tw: Twitch, s: Streamer, vod: dict) -> list[int]:
    d, j, tr, r = (cfg.section(k) for k in ("detect", "judge", "transcribe", "render"))
    work = cfg.path("work_dir") / vod["id"]
    work.mkdir(parents=True, exist_ok=True)
    out_root = cfg.path("output_dir")
    out_dir = out_root / s.login
    out_dir.mkdir(parents=True, exist_ok=True)
    db.set_vod_status(vod["id"], "processing")
    in_ci = bool(os.environ.get("CI"))
    from .stats import judge_history
    history = judge_history(db)

    from_s = float(db.get(f"until:{vod['id']}", "0") or 0)
    to_s = (vod.get("duration_s") or 0) - (d.get("live_buffer_seconds", 1200) if vod.get("live") else 0)
    if vod.get("live"):
        (work / "chat.json").unlink(missing_ok=True)  # the stream has grown since last time
    chat_file = fetch.download_chat(vod["id"], work / "chat.json")
    messages = chat.load_chat(chat_file)
    spikes = chat.find_spikes(messages, vod.get("duration_s"), d.get("bucket_seconds", 5),
                              d.get("baseline_minutes", 10), d.get("min_zscore", 3.0),
                              d.get("min_gap_seconds", 90))
    vclips = []
    if tw is not None:
        try:
            vclips = tw.viewer_clips(s.login, vod)
        except Exception as e:  # viewer clips are a bonus signal, never a blocker
            log.info("could not load viewer clips: %s", e)
    spikes = chat.boost_with_viewer_clips(spikes, vclips, d.get("viewer_clip_boost", 2.0),
                                          d.get("lead_seconds", 50), messages,
                                          d.get("max_viewer_clip_candidates", 8))
    spikes = [sp for sp in spikes if from_s + 60 <= sp.t <= to_s]
    games = chat.load_games(chat_file)
    if games and "gta" in s.game.lower():
        # Skip moments from other games or Just Chatting (Kai's movie marathons, Boeshi's
        # Resident Evil): each one costs a slow window download and a judge call for nothing.
        gta = [(a, b) for a, b, g in games if chat.is_gta(g)]
        before = len(spikes)
        spikes = [sp for sp in spikes if any(a - 30 <= sp.t <= b + 30 for a, b in gta)]
        if before and len(spikes) < before:
            log.info("VOD %s (%s): skipped %d of %d moments outside GTA (categories: %s)",
                     vod["id"], s.login, before - len(spikes), before,
                     ", ".join(sorted({g for _, _, g in games})))
    spikes = spikes[: d.get("max_candidates_per_vod", 12)]
    log.info("VOD %s (%s): %d chat messages, %d candidate moments between %.1fh and %.1fh%s",
             vod["id"], s.login, len(messages), len(spikes), from_s / 3600, to_s / 3600,
             " (still live)" if vod.get("live") else "")

    lead, tail = d.get("lead_seconds", 50), d.get("tail_seconds", 15)
    made, failed = [], 0
    budget_s = d.get("max_run_minutes", 90) * 60  # the workflow is killed at 120 minutes
    for n, sp in enumerate(spikes):
        if time.monotonic() - _RUN_START > budget_s:
            # Out of time: save progress up to here so the next run picks up the rest
            # instead of being cancelled mid-VOD and starting over.
            log.info("VOD %s: run time budget used, %d moment(s) left for the next run",
                     vod["id"], len(spikes) - n)
            db.put(f"until:{vod['id']}", max(from_s, sp.t - 61))
            db.set_vod_status(vod["id"], "partial")
            return made
        w_start = max(0.0, sp.t - lead - 15)
        w_end = min(vod.get("duration_s") or sp.t + tail + 10, sp.t + tail + 10)
        window = work / f"win_{n:02d}.mp4"
        try:
            fetch.download_window(vod["url"], w_start, w_end, window)
            audio = fetch.extract_audio(window, work / f"win_{n:02d}.wav")
            words = transcribe.transcribe(audio, tr.get("model", "base"), tr.get("device", "auto"),
                                          tr.get("compute_type", "auto"))
            hits = focus_hits(words, s.focus)
            frames = []
            if j.get("frames", True):
                rel = sp.t - w_start
                times = [rel - 20, rel - 10, rel - 4, rel, rel + 4]
                frames = fetch.extract_frames(window, times, work)
            v = judge.judge(words=words, chat_sample=sp.sample, spike_rel=sp.t - w_start,
                            category=sp.category, zscore=sp.zscore, window_len=w_end - w_start,
                            streamer=s, cfg_judge=j, history=history,
                            frames=frames)
            score = v.score + (1 if hits else 0)
            if not v.keep or score < j.get("min_score", 6):
                log.info("  #%d at %.0fs dropped (score %s): %s", n, sp.t, v.score, v.reason)
                continue
            out = out_dir / f"{vod['id']}_{n:02d}.mp4"
            ass = write_ass(work / f"win_{n:02d}.ass", words, v.start_s, v.end_s,
                            width=r.get("width", 1080), height=r.get("height", 1920),
                            font=r.get("font", "Arial Black"), words_per_chunk=r.get("caption_words", 2),
                            caption_y=render.caption_y(s.facecam, r.get("width", 1080), r.get("height", 1920)),
                            handle_text=s.handle_text, hook=v.hook,
                            disclosure=r.get("disclosure", "") if s.campaign_url else "",
                            disclosure_seconds=r.get("disclosure_seconds", 3))
            render.render_short(window, out, v.start_s, v.end_s, ass, facecam=s.facecam,
                                gameplay=s.gameplay, width=r.get("width", 1080),
                                height=r.get("height", 1920), crf=r.get("crf", 20),
                                preset=r.get("preset", "veryfast"))
            run_id = os.environ.get("GITHUB_RUN_ID")
            cid = db.add_clip(vod_id=vod["id"], streamer=s.login, start_s=w_start + v.start_s,
                              end_s=w_start + v.end_s, score=score, category=v.category,
                              title=v.title, reason=v.reason, focus_hits=hits,
                              path=str(out.relative_to(out_root)),
                              artifact_run_id=run_id, artifact_name=f"clips-{run_id}" if run_id else None,
                              meta={"zscore": sp.zscore, "chat_category": sp.category, "hook": v.hook})
            made.append(cid)
            log.info("  #%d kept as clip %d (score %d): %s", n, cid, score, v.title)
        except Exception:
            failed += 1
            log.error("  #%d at %.0fs failed: %s", n, sp.t, traceback.format_exc(limit=3).strip().splitlines()[-1])
            log.debug(traceback.format_exc())
        finally:
            for f in (work / f"win_{n:02d}.wav", work / f"win_{n:02d}.ass"):
                f.unlink(missing_ok=True)
            if in_ci:
                window.unlink(missing_ok=True)  # runners have limited disk
    if spikes and failed == len(spikes):
        # every candidate crashed: keep the VOD for the next run instead of skipping its moments
        db.set_vod_status(vod["id"], "failed")
        return made
    db.put(f"until:{vod['id']}", to_s)
    db.set_vod_status(vod["id"], "partial" if vod.get("live") else "done")
    return made


def clip_file(cfg: Config, clip) -> Path:
    """Clips store paths relative to output_dir (older rows may hold absolute paths)."""
    p = Path(clip["path"])
    return p if p.is_absolute() else cfg.path("output_dir") / p
