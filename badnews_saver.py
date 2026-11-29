"""bad.news liked-video saver.

Every run (GitHub Actions, every 15 minutes):
  1. `scan`    - read https://bad.news/user/liked/<user>, find videos not handled yet.
  2. `process` - for each new video: download (HLS -> mp4), upload to Dropbox
                 (folder = title, + cover.jpg), send to Telegram "Saved Messages"
                 with caption = title.

State (which videos are done) is kept as _badnewsDL_state.json in your Dropbox
app folder - nothing private is written to the (public) GitHub repo or its logs.
Secrets come from environment variables (GitHub repository secrets).
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import random
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent
QUEUE_FILE = ROOT / ".queue.json"  # scan -> process hand-off (not committed)

BADNEWS_USER = os.environ.get("BADNEWS_USER") or "username-meohocgioi"
LIKED_URL = f"https://bad.news/user/liked/{BADNEWS_USER}"
MAX_PAGES = int(os.environ.get("MAX_PAGES", "5"))
MAX_TRIES = 3
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f]")


class Blocked(Exception):
    """bad.news answered with the Cloudflare bot check."""


# --------------------------------------------------------------------------- state
_DBX = None


def dbx_client():
    global _DBX
    if _DBX is None:
        _DBX = dropbox_client()
    return _DBX


def state_path() -> str:
    return f"{dropbox_base()}/_badnewsDL_state.json"


def load_state() -> dict:
    import dropbox

    try:
        _, res = dbx_client().files_download(state_path())
        return json.loads(res.content.decode("utf-8"))
    except dropbox.exceptions.ApiError as e:
        if "not_found" in str(e):
            return {"items": {}, "blocked": False}
        raise


STATUS_TEXT = {"done": "saved", "failed": "failed", "duplicate": "duplicate (already saved)",
               "skipped": "no video"}


def build_log_csv(state: dict) -> bytes:
    """Readable history of every clip the tool has seen (open with Excel)."""
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Saved at (VN time)", "Posted on bad.news", "English title", "Original title",
                "Status", "bad.news link", "Dropbox folder"])
    rows = sorted(state["items"].items(), key=lambda kv: (kv[1].get("saved_at", ""), kv[0]), reverse=True)
    for tid, it in rows:
        w.writerow([it.get("saved_at", ""), it.get("posted", ""), it.get("title_en", ""), it.get("title", ""),
                    STATUS_TEXT.get(it.get("status"), it.get("status", "")), f"https://bad.news/t/{tid}",
                    it.get("folder", "")])
    return buf.getvalue().encode("utf-8-sig")


def save_state(state: dict) -> None:
    from dropbox.files import WriteMode

    csv_bytes = build_log_csv(state)
    csv_hash = hashlib.sha1(csv_bytes).hexdigest()
    csv_changed = csv_hash != state.get("csv_hash")
    state["csv_hash"] = csv_hash
    data = json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8")
    dbx_client().files_upload(data, state_path(), mode=WriteMode.overwrite, mute=True)
    if csv_changed:
        dbx_client().files_upload(csv_bytes, f"{dropbox_base()}/log.csv", mode=WriteMode.overwrite, mute=True)


def log(msg: str) -> None:
    # the repo is public: never print titles, ids or links in the Actions log
    msg = re.sub(r"https?://\S+", "<url>", str(msg))
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def tag(entry: dict) -> str:
    """Short anonymous label for a clip in the public log."""
    return "clip-" + hashlib.sha1(entry["id"].encode()).hexdigest()[:6]


# --------------------------------------------------------------------------- scan
def parse_liked_page(page_html: str) -> list[dict]:
    """Return the entries of one liked page, newest like first."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for entry in soup.select("div.entry"):
        video = entry.select_one("video[data-source]")
        title_a = entry.select_one("h3.title a.title")
        link = entry.select_one('a[href^="/t/"]')
        tid = None
        if video and video.get("data-id"):
            tid = video["data-id"].strip()
        elif link:
            tid = link["href"].rsplit("/", 1)[-1]
        if not tid:
            continue
        title = " ".join(html.unescape(title_a.get_text(" ", strip=True)).split()) if title_a else ""
        t = entry.select_one("time[datetime]")
        posted = (t.get("datetime") or "").strip()[:10] if t else ""
        source = video.get("data-source") if video else None
        out.append({
            "id": tid,
            "title": title or f"bad.news {tid}",
            "source": source,
            "video_key": video_key(source),
            "posted": posted if re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted) else "",
            "type": video.get("data-type") if video else None,
            "poster": (video.get("data-poster") or video.get("poster")) if video else None,
            "page": f"https://bad.news/t/{tid}",
        })
    return out


def video_key(source: str | None) -> str | None:
    """Id of the original video (e.g. the Twitter video id) - same video posted twice = same key."""
    if not source:
        return None
    m = re.search(r"/(?:amplify_video|ext_tw_video|tweet_video)/(\d+)", source)
    if m:
        return "tw:" + m.group(1)
    return "url:" + source.split("?")[0]


def fetch_html(url: str) -> str:
    from curl_cffi import requests as creq

    last = None
    for attempt in range(3):
        try:
            r = creq.get(url, impersonate="chrome", timeout=40,
                         headers={"Accept-Language": "en-US,en;q=0.9,vi;q=0.8"})
            body = r.text
            if r.status_code in (403, 503) or "Just a moment" in body[:3000] or "cf-mitigated" in r.headers:
                raise Blocked(f"HTTP {r.status_code}")
            r.raise_for_status()
            return body
        except Blocked:
            raise
        except Exception as e:  # network hiccup -> retry
            last = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"cannot load {url}: {last}")


def scan(state: dict) -> list[dict]:
    known = state["items"]
    found: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        url = LIKED_URL if page == 1 else f"{LIKED_URL}/page-{page}"
        entries = parse_liked_page(fetch_html(url))
        if not entries:
            break
        new_here = [e for e in entries if e["id"] not in known]
        found.extend(new_here)
        if len(new_here) < len(entries):  # reached videos we already know
            break
    # retry earlier failures that still have tries left
    for tid, it in known.items():
        if it.get("status") == "failed" and it.get("tries", 0) < MAX_TRIES and it.get("entry"):
            found.append(it["entry"])
    # oldest like first, so Telegram/Dropbox order follows the order you liked them
    seen, ordered = set(), []
    for e in reversed(found):
        if e["id"] not in seen:
            seen.add(e["id"])
            ordered.append(e)
    return ordered


# --------------------------------------------------------------------------- titles
def translate_en(text: str) -> str:
    """Translate a title to English (Google Translate, no key). Raises if it can't."""
    from curl_cffi import requests as creq

    if not CJK.search(text):
        return text
    last = None
    for attempt in range(4):
        try:
            r = creq.get("https://translate.googleapis.com/translate_a/single",
                         params={"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": text},
                         impersonate="chrome", timeout=20)
            r.raise_for_status()
            out = "".join(seg[0] for seg in r.json()[0] if seg and seg[0])
            out = unicodedata.normalize("NFKC", out).replace("【", "[").replace("】", "]")
            out = CJK.sub("", out)  # anything Google left untranslated
            out = " ".join(out.split())
            if out:
                return out
            last = "empty translation"
        except Exception as e:
            last = e
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"translation failed: {last}")


def display_title(entry: dict, item: dict) -> str:
    """English title + ' - YYYY-MM-DD' (date the clip was posted on bad.news). Cached in state."""
    if not item.get("display"):
        en = translate_en(entry["title"])
        item["title_en"] = en
        item["display"] = f"{en} - {entry['posted']}" if entry.get("posted") else en
    return item["display"]


# --------------------------------------------------------------------------- media
def safe_name(title: str, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title)
    name = " ".join(name.split()).strip(" .")
    if len(name) > 120:
        name = name[:120].rstrip(" .")
    return name or fallback


def download_video(entry: dict, workdir: Path) -> Path:
    import yt_dlp

    opts = {
        "outtmpl": str(workdir / "video.%(ext)s"),
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 8,
        # no bad.news Referer: video.twimg.com answers 403 to it
        "http_headers": {"User-Agent": UA},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([entry["source"]])
    except Exception as e:  # fallback: let ffmpeg read the playlist directly
        log(f"[{tag(entry)}] yt-dlp failed ({str(e)[:120]}), trying ffmpeg")
        for f in workdir.glob("video*"):
            f.unlink()
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-user_agent", UA,
                        "-i", entry["source"], "-c", "copy", "-bsf:a", "aac_adtstoasc",
                        "-movflags", "+faststart", str(workdir / "video.mp4")], check=True)
    files = sorted(workdir.glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
    files = [f for f in files if f.suffix in (".mp4", ".mkv", ".webm", ".mov")]
    if not files:
        raise RuntimeError("download produced no video file")
    vid = files[0]
    if vid.suffix != ".mp4":  # make sure Telegram can stream it
        mp4 = workdir / "video_conv.mp4"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(vid), "-c", "copy",
                        "-movflags", "+faststart", str(mp4)], check=True)
        vid = mp4
    return vid


def download_cover(entry: dict, workdir: Path) -> Path | None:
    from curl_cffi import requests as creq

    url = entry.get("poster")
    if not url:
        return None
    candidates = [url]
    if "pbs.twimg.com" in url and "?" not in url:
        candidates.insert(0, url + "?name=orig")
    for u in candidates:
        try:
            r = creq.get(u, impersonate="chrome", timeout=30)
            if r.status_code == 200 and len(r.content) > 1000:
                p = workdir / "cover.jpg"
                p.write_bytes(r.content)
                return p
        except Exception:
            pass
    return None


def probe(video: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "json", str(video)],
        capture_output=True, text=True)
    try:
        d = json.loads(out.stdout)
        s = (d.get("streams") or [{}])[0]
        return {"w": int(s.get("width") or 0), "h": int(s.get("height") or 0),
                "duration": int(float(d.get("format", {}).get("duration") or 0))}
    except Exception:
        return {"w": 0, "h": 0, "duration": 0}


def make_tg_thumb(video: Path, cover: Path | None, workdir: Path) -> Path | None:
    """Telegram wants a small JPEG (<=320px) as the video thumbnail."""
    src = ["-i", str(cover)] if cover else ["-ss", "1", "-i", str(video), "-frames:v", "1"]
    thumb = workdir / "tg_thumb.jpg"
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *src,
                        "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
                        "-q:v", "4", str(thumb)], capture_output=True)
    return thumb if r.returncode == 0 and thumb.exists() else None


# --------------------------------------------------------------------------- Dropbox
def dropbox_client():
    import dropbox

    return dropbox.Dropbox(
        app_key=os.environ["DROPBOX_APP_KEY"],
        app_secret=os.environ["DROPBOX_APP_SECRET"],
        oauth2_refresh_token=os.environ["DROPBOX_REFRESH_TOKEN"],
        timeout=300,
    )


def dropbox_base() -> str:
    base = (os.environ.get("DROPBOX_FOLDER") or "").strip().rstrip("/")
    if base and not base.startswith("/"):
        base = "/" + base
    return base


def dropbox_exists(dbx, path: str) -> bool:
    import dropbox

    try:
        dbx.files_get_metadata(path)
        return True
    except dropbox.exceptions.ApiError:
        return False


def dropbox_upload(dbx, local: Path, remote: str) -> None:
    from dropbox.files import CommitInfo, UploadSessionCursor, WriteMode

    chunk = 100 * 1024 * 1024
    size = local.stat().st_size
    with local.open("rb") as f:
        if size <= chunk:
            dbx.files_upload(f.read(), remote, mode=WriteMode.overwrite)
            return
        start = dbx.files_upload_session_start(f.read(chunk))
        cursor = UploadSessionCursor(session_id=start.session_id, offset=f.tell())
        commit = CommitInfo(path=remote, mode=WriteMode.overwrite)
        while f.tell() < size:
            data = f.read(chunk)
            if f.tell() >= size:
                dbx.files_upload_session_finish(data, cursor, commit)
            else:
                dbx.files_upload_session_append_v2(data, cursor)
                cursor.offset = f.tell()


def choose_folder(dbx, entry: dict, item: dict) -> str:
    if item.get("folder"):
        return item["folder"]
    base = dropbox_base()
    name = safe_name(item["display"], f"badnews_{entry['id']}")
    folder = f"{base}/{name}"
    if dropbox_exists(dbx, folder):  # another clip with the same title
        folder = f"{base}/{name} [{entry['id']}]"
    return folder


def dropbox_link(dbx, path: str) -> str | None:
    try:
        return dbx.sharing_create_shared_link_with_settings(path).url
    except Exception:
        try:
            links = dbx.sharing_list_shared_links(path=path, direct_only=True).links
            return links[0].url if links else None
        except Exception:
            return None


# --------------------------------------------------------------------------- Telegram
class TelegramConfigError(Exception):
    """TG_* secrets are wrong or the login was revoked - not the clip's fault."""


class tg_client:
    """`async with tg_client() as client` - connects WITHOUT ever asking for a login."""

    async def __aenter__(self):
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        try:
            session = StringSession((os.environ.get("TG_SESSION") or "").strip())
            self.client = TelegramClient(session, int(os.environ["TG_API_ID"].strip()),
                                         os.environ["TG_API_HASH"].strip())
        except Exception as e:
            raise TelegramConfigError(f"TG_SESSION/TG_API_ID/TG_API_HASH không hợp lệ ({type(e).__name__})")
        await self.client.connect()
        if not await self.client.is_user_authorized():
            await self.client.disconnect()
            raise TelegramConfigError("phiên đăng nhập Telegram đã hết hiệu lực (bị đăng xuất?)")
        return self.client

    async def __aexit__(self, *exc):
        await self.client.disconnect()


async def tg_check() -> None:
    async with tg_client() as client:
        await client.get_me()


async def fast_upload(client, path: Path, workers: int = 8):
    """Upload a file to Telegram with several 512 KB parts in flight at once.

    Telethon's own upload waits for every part before sending the next one, which
    gave ~1 MB/s from GitHub and once hung forever. Every part here has its own
    time limit and retries.
    """
    from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
    from telethon.tl.types import InputFile, InputFileBig

    part_size = 512 * 1024
    size = path.stat().st_size
    total = max(1, (size + part_size - 1) // part_size)
    big = size > 10 * 1024 * 1024
    file_id = random.getrandbits(63)
    sem = asyncio.Semaphore(workers)
    done = 0
    started = time.time()

    async def send(i: int, data: bytes):
        nonlocal done
        try:
            for attempt in range(6):
                req = (SaveBigFilePartRequest(file_id, i, total, data) if big
                       else SaveFilePartRequest(file_id, i, data))
                try:
                    if await asyncio.wait_for(client(req), timeout=90):
                        done += 1
                        if done % 200 == 0:
                            mb = done * part_size / 1024 ** 2
                            log(f"   upload {done}/{total} parts, {mb / (time.time() - started):.1f} MB/s")
                        return
                except Exception as e:
                    wait = getattr(e, "seconds", 0) or 3 * (attempt + 1)  # FloodWait gives .seconds
                    log(f"   part {i} retry {attempt + 1}: {type(e).__name__}")
                    await asyncio.sleep(min(wait, 120))
            raise RuntimeError(f"Telegram upload part {i} failed 6 times")
        finally:
            sem.release()

    tasks = []
    with path.open("rb") as f:
        for i in range(total):
            await sem.acquire()
            if any(t.done() and t.exception() for t in tasks):
                sem.release()
                break
            tasks.append(asyncio.create_task(send(i, f.read(part_size))))
    await asyncio.gather(*tasks)
    log(f"   uploaded {size / 1024 ** 2:.0f} MB in {time.time() - started:.0f}s")
    name = path.name if path.suffix else "video.mp4"
    return InputFileBig(file_id, total, name) if big else InputFile(file_id, total, name, "")


async def tg_send_video(video: Path, title: str, thumb: Path | None, meta: dict,
                        dropbox_url: str | None) -> int | None:
    from telethon.tl.types import DocumentAttributeVideo

    async with tg_client() as client:
        me = await client.get_me()
        limit = (4000 if getattr(me, "premium", False) else 2000) * 1024 * 1024
        if video.stat().st_size > limit:
            gb = video.stat().st_size / 1024 ** 3
            text = f"{title}\n\n(Clip {gb:.2f} GB vượt giới hạn upload Telegram — đã lưu trên Dropbox"
            text += f": {dropbox_url})" if dropbox_url else ")"
            msg = await client.send_message("me", text[:4096])
            return msg.id
        uploaded = await fast_upload(client, video)
        msg = await asyncio.wait_for(client.send_file(
            "me", uploaded,
            caption=title[:1024],
            mime_type="video/mp4",
            thumb=str(thumb) if thumb else None,
            supports_streaming=True,
            attributes=[DocumentAttributeVideo(duration=meta["duration"], w=meta["w"], h=meta["h"],
                                               supports_streaming=True)],
        ), timeout=600)
        return msg.id


async def tg_notify(text: str) -> None:
    try:
        async with tg_client() as client:
            await client.send_message("me", text[:4096])
    except Exception as e:
        log(f"telegram notify failed: {e}")


async def tg_recaption(items: dict, renames: dict) -> int:
    """Find the old Saved Messages videos by their old caption and replace it with the new title."""
    want = {old.strip()[:1024]: tid for tid, (old, _) in renames.items()}
    fixed = 0
    async with tg_client() as client:
        async for msg in client.iter_messages("me", limit=2000):
            tid = want.get((msg.message or "").strip()) if msg.media else None
            if tid and not items[tid].get("tg_msg_id"):
                await client.edit_message("me", msg.id, renames[tid][1][:1024])
                items[tid]["tg_msg_id"] = msg.id
                fixed += 1
    return fixed


def migrate_old_titles(state: dict) -> None:
    """One time: clips saved before English titles existed get renamed in Dropbox and Telegram."""
    import dropbox

    todo = {tid: it for tid, it in state["items"].items() if it.get("status") == "done" and not it.get("display")}
    info: dict = {}
    for page in range(1, MAX_PAGES + 1):
        entries = parse_liked_page(fetch_html(LIKED_URL if page == 1 else f"{LIKED_URL}/page-{page}"))
        info.update({e["id"]: e for e in entries})
        if not entries or all(t in info for t in todo):
            break
    dbx = dbx_client()
    renames = {}
    for tid, it in todo.items():
        e = info.get(tid)
        if not e:  # unliked since then: read its own page
            try:
                e = next((x for x in parse_liked_page(fetch_html(f"https://bad.news/t/{tid}")) if x["id"] == tid), None)
            except Exception:
                e = None
        e = e or {"id": tid, "title": it["title"], "posted": ""}
        try:
            new = display_title(e, it)
        except Exception as ex:
            log(f"[{tag(e)}] rename postponed: {ex}")
            continue
        it["posted"] = e.get("posted", "")
        if e.get("video_key"):
            state.setdefault("videos", {})[e["video_key"]] = tid
        old_folder = it.get("folder")
        if old_folder:
            base, old_name = old_folder.rsplit("/", 1)
            name = safe_name(new, f"badnews_{tid}")
            new_folder = f"{base}/{name}"
            if new_folder != old_folder:
                if dropbox_exists(dbx, new_folder):
                    new_folder = f"{base}/{name} [{tid}]"
                try:
                    dbx.files_move_v2(old_folder, new_folder)
                    it["folder"] = new_folder
                    new_name = new_folder.rsplit("/", 1)[1]
                    dbx.files_move_v2(f"{new_folder}/{old_name}.mp4", f"{new_folder}/{new_name}.mp4")
                except dropbox.exceptions.ApiError as ex:
                    log(f"[{tag(e)}] Dropbox rename problem: {type(ex).__name__}")
        renames[tid] = (it["title"], new)
        save_state(state)
    if renames:
        try:
            fixed = asyncio.run(tg_recaption(state["items"], renames))
            log(f"renamed {len(renames)} old clip(s); Telegram captions fixed: {fixed}")
        except Exception as ex:
            log(f"Telegram caption fix failed: {type(ex).__name__}")
        save_state(state)


# --------------------------------------------------------------------------- process
def process_one(entry: dict, item: dict, dbx) -> None:
    title = display_title(entry, item)  # translate first: no Chinese titles anywhere
    work = Path(tempfile.mkdtemp(prefix=f"bn{entry['id']}_"))
    try:
        log(f"[{tag(entry)}] downloading")
        video = download_video(entry, work)
        cover = download_cover(entry, work)
        meta = probe(video)
        log(f"[{tag(entry)}] {video.stat().st_size / 1024 ** 2:.1f} MB, {meta['duration']}s")

        if not item.get("dropbox_done"):
            folder = choose_folder(dbx, entry, item)
            item["folder"] = folder
            name = folder.rsplit("/", 1)[-1]
            dropbox_upload(dbx, video, f"{folder}/{name}.mp4")
            if cover:
                dropbox_upload(dbx, cover, f"{folder}/cover.jpg")
            item["dropbox_done"] = True
            log(f"[{tag(entry)}] Dropbox ok")

        if not item.get("telegram_done"):
            link = None
            if video.stat().st_size > 2000 * 1024 * 1024:
                link = dropbox_link(dbx, item["folder"])
            thumb = make_tg_thumb(video, cover, work)
            item["tg_msg_id"] = asyncio.run(tg_send_video(video, title, thumb, meta, link))
            item["telegram_done"] = True
            log(f"[{tag(entry)}] Telegram ok")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def cmd_scan() -> None:
    state = load_state()
    out = os.environ.get("GITHUB_OUTPUT")
    try:
        todo = scan(state)
        was_blocked = state.get("blocked")
        state["blocked"] = False
        state["last_ok_scan"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if was_blocked:
            asyncio.run(tg_notify("✅ bad.news saver: quét lại được trang likes rồi."))
    except Blocked as e:
        log(f"BLOCKED by bad.news bot check ({e})")
        if not state.get("blocked"):
            asyncio.run(tg_notify("⚠️ bad.news saver: bị bad.news (Cloudflare) chặn khi quét trang likes. "
                                  "Tool sẽ tự thử lại ở lượt quét sau."))
        state["blocked"] = True
        save_state(state)
        if out:
            with open(out, "a") as f:
                f.write("has_work=false\n")
        sys.exit(2)

    if any(it.get("status") == "done" and not it.get("display") for it in state["items"].values()):
        migrate_old_titles(state)
    videos = state.setdefault("videos", {})
    batch: dict = {}
    for e in list(todo):
        key = e.get("video_key") or ""
        other = videos.get(key) or batch.get(key)
        if key and not other:
            batch[key] = e["id"]
        if other and other != e["id"]:  # same original video, already saved from another post
            state["items"][e["id"]] = {"status": "duplicate", "title": e["title"], "same_as": other,
                                       "posted": e.get("posted", "")}
            todo.remove(e)
            log(f"[{tag(e)}] duplicate of an already saved video - skipped")
    no_video = [e for e in todo if not e.get("source")]
    for e in no_video:  # liked posts without a video: remember and skip
        state["items"][e["id"]] = {"status": "skipped", "title": e["title"]}
    todo = [e for e in todo if e.get("source")]
    save_state(state)
    QUEUE_FILE.write_text(json.dumps(todo, ensure_ascii=False), "utf-8")
    log(f"scan done: {len(todo)} video(s) to save")
    if out:
        with open(out, "a") as f:
            f.write(f"has_work={'true' if todo else 'false'}\n")


def cmd_process() -> None:
    state = load_state()
    todo = json.loads(QUEUE_FILE.read_text("utf-8")) if QUEUE_FILE.exists() else []
    if not todo:
        return
    dbx = dbx_client()
    try:
        asyncio.run(tg_check())
    except TelegramConfigError as e:
        # stop before touching any clip: a wrong secret must not use up the clips' retries
        for it in state["items"].values():
            if it.get("status") == "failed" and "unpack requires" in it.get("error", ""):
                it["tries"] = 0  # earlier failures caused by the bad TG_SESSION secret
        save_state(state)
        log(f"TELEGRAM CONFIG ERROR: {e}")
        sys.exit(3)
    for it in state["items"].values():
        if it.get("status") == "failed" and "unpack requires" in it.get("error", ""):
            it["tries"] = 0  # failures caused by the broken TG_SESSION secret, not by the clip
    for entry in todo:
        item = state["items"].setdefault(entry["id"], {})
        item.update({"title": entry["title"], "entry": entry})
        try:
            process_one(entry, item, dbx)
            item["status"] = "done"
            item["saved_at"] = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 7 * 3600))
            item["posted"] = entry.get("posted", "")
            if entry.get("video_key"):
                state.setdefault("videos", {})[entry["video_key"]] = entry["id"]
            item.pop("entry", None)
            item.pop("error", None)
        except Exception as e:
            item["status"] = "failed"
            item["tries"] = item.get("tries", 0) + 1
            item["error"] = str(e)[:300]
            log(f"[{tag(entry)}] FAILED ({item['tries']}/{MAX_TRIES}): {e}")
            if item["tries"] >= MAX_TRIES:
                asyncio.run(tg_notify(f"❌ bad.news saver: không lưu được clip sau {MAX_TRIES} lần thử\n"
                                      f"{item.get('display') or entry['title']}\n{entry['page']}\n"
                                      f"Lỗi: {item['error']}"))
        save_state(state)  # after every clip, so progress survives a crash


def cmd_debug() -> None:
    """Try fetching one clip playlist in several ways; print only status codes."""
    from curl_cffi import requests as creq

    entries = [e for e in parse_liked_page(fetch_html(LIKED_URL)) if e.get("source")]
    u = entries[0]["source"]
    variants = {
        "chrome_noref": dict(impersonate="chrome"),
        "chrome_ref_badnews": dict(impersonate="chrome", headers={"Referer": "https://bad.news/"}),
        "chrome_ref_x": dict(impersonate="chrome", headers={"Referer": "https://x.com/", "Origin": "https://x.com"}),
        "safari_noref": dict(impersonate="safari"),
        "no_tag_param": dict(impersonate="chrome", _url=u.split("?")[0]),
    }
    for name, kw in variants.items():
        url = kw.pop("_url", u)
        try:
            r = creq.get(url, timeout=20, **kw)
            log(f"{name}: HTTP {r.status_code} {r.headers.get('content-type')} {r.text[:7]!r}")
        except Exception as e:
            log(f"{name}: {type(e).__name__}")
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=20) as r:
            log(f"urllib: HTTP {r.status}")
    except Exception as e:
        log(f"urllib: {e}")


def cmd_parse_test(path: str) -> None:
    for e in parse_liked_page(Path(path).read_text("utf-8")):
        print(json.dumps(e, ensure_ascii=False))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    commands = {"scan": cmd_scan, "process": cmd_process, "debug": cmd_debug}
    if cmd == "parse-test":
        cmd_parse_test(sys.argv[2])
    elif cmd in commands:
        try:
            commands[cmd]()
        except SystemExit:
            raise
        except Exception as e:  # keep links/titles out of the public log
            log(f"ERROR {type(e).__name__}: {e}")
            sys.exit(1)
    else:
        sys.exit(f"unknown command {cmd}")
