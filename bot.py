#!/usr/bin/env python3
import hashlib, json, os, re, secrets, sqlite3, subprocess, sys, tempfile, threading, time
from datetime import datetime, timedelta, timezone
import urllib.request, urllib.parse, mimetypes, uuid
TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{TOKEN}/"
def call(method, payload=None, files=None, timeout=120):
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in (payload or {}).items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        for k, v in files.items():
            if isinstance(v, tuple):
                fname, data, ctype = v
            else:
                fname, data = os.path.basename(v), open(v, "rb").read()
                ctype = mimetypes.guess_type(v)[0] or "application/octet-stream"
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\nContent-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(API+method, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(API+method, data=json.dumps(payload or {}).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

import fcntl
_lock = open(os.path.join(os.path.dirname(__file__), "bot.lock"), "w")
try:
    fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("another instance running, exiting", flush=True); sys.exit(0)
DB = os.path.join(os.path.dirname(__file__), "bot.db")
db = sqlite3.connect(DB, check_same_thread=False)
DB_LOCK = threading.Lock()
db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS sent(chat_id INTEGER, message_id INTEGER, ts INTEGER)")
db.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT, user_id INTEGER, name TEXT, username TEXT, msgs INTEGER DEFAULT 0, dls INTEGER DEFAULT 0, PRIMARY KEY(day,user_id))")
db.execute("CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, url TEXT, ts INTEGER, done INTEGER DEFAULT 0)")
db.commit()

def get(k):
    with DB_LOCK:
        r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r[0] if r else None

def put(k, v):
    with DB_LOCK:
        db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, v)); db.commit()

def bump(k):
    put(k, str(int(get(k) or 0) + 1))

STARTED = time.time()

# claim code: generated once, printed to stdout for Joud to give Nawaf
put("owner", os.environ.get("OWNER_ID") or "767432473"); put("owner_chat", os.environ.get("OWNER_ID") or "767432473")

def send(chat, text):
    try:
        r = call("sendMessage", {"chat_id": chat, "text": text})
        mid = ((r or {}).get("result") or {}).get("message_id")
        if mid and str(chat) != get("owner_chat"):
            db.execute("INSERT INTO sent VALUES(?,?,?)", (chat, mid, int(time.time())))
            db.commit()
        return mid
    except Exception as e: print("send err", e, flush=True)

def mark_sent(chat, mid, original_text):
    """Append ✅ to the forwarded message once its clip was actually sent."""
    if not mid:
        return
    try:
        call("editMessageText", {"chat_id": chat, "message_id": mid,
                                 "text": original_text + "\n\n✅ تم إرسال المقطع"})
    except Exception as e:
        print("mark err", e, flush=True)

class Progress:
    """One message showing download %; edited in place, deleted when done."""
    def __init__(self, chat):
        self.chat = chat
        self.mid = send(chat, "جارٍ التحميل… 0%")
        self.pct = 0
        self.last = 0.0
    def update(self, pct, force=False):
        pct = max(self.pct, min(99, int(pct)))
        now = time.time()
        if not self.mid or (pct == self.pct and not force):
            return
        if not force and now - self.last < 2 and pct - self.pct < 5:
            return
        self.pct = pct; self.last = now
        try:
            call("editMessageText", {"chat_id": self.chat, "message_id": self.mid,
                                     "text": f"جارٍ التحميل… {pct}%"})
        except Exception:
            pass
    def hook(self, d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            if total:
                self.update(done * 100 / total)
    def sending(self):
        if self.mid:
            try:
                call("editMessageText", {"chat_id": self.chat, "message_id": self.mid,
                                         "text": "اكتمل التحميل 100%، جارٍ الإرسال…"})
            except Exception:
                pass
    def delete(self):
        if self.mid:
            try:
                call("deleteMessage", {"chat_id": self.chat, "message_id": self.mid})
            except Exception:
                pass
            self.mid = None

URL_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/\S+")

def probe_video(path):
    """Real width/height/duration so Telegram shows the clip at Twitter's exact size."""
    import subprocess
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:stream_side_data=rotation:format=duration",
             "-of", "json", path], timeout=60)
        d = json.loads(out)
        st = (d.get("streams") or [{}])[0]
        w, h = st.get("width"), st.get("height")
        rot = 0
        for sd in st.get("side_data_list") or []:
            rot = sd.get("rotation") or rot
        if abs(rot) in (90, 270):
            w, h = h, w
        dur = int(float((d.get("format") or {}).get("duration") or 0)) or None
        return w, h, dur
    except Exception as e:
        print("probe err", e, flush=True)
        return None, None, None

def make_thumbnail(path, td):
    import subprocess
    thumb = os.path.join(td, "thumb.jpg")
    for ss in ("1", "0"):
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", ss, "-i", path,
                 "-frames:v", "1", "-vf", "scale='min(320,iw)':-2", "-q:v", "5", thumb],
                check=True, timeout=60)
            if os.path.exists(thumb) and 0 < os.path.getsize(thumb) < 200 * 1024:
                return thumb
        except Exception:
            continue
    return None

def cookie_file():
    at, ct = os.environ.get("X_AUTH_TOKEN"), os.environ.get("X_CT0")
    if not (at and ct):
        return os.environ.get("X_COOKIES_FILE") or None
    path = "/tmp/x_cookies.txt"
    with open(path, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for name, val in (("auth_token", at), ("ct0", ct)):
            f.write(f".x.com\tTRUE\t/\tTRUE\t2000000000\t{name}\t{val}\n")
    return path


def fetch_qualities(url):
    """Return [(quality_int, direct_link, size_bytes)] sorted high to low."""
    try:
        r = subprocess.run(
            ["curl", "-s", "-m", "25", "-X", "POST",
             "https://savetwitter.net/api/ajaxSearch",
             "-H", "X-Requested-With: XMLHttpRequest",
             "-H", "Origin: https://savetwitter.net",
             "-H", "Referer: https://savetwitter.net/",
             "--data-urlencode", f"q={url}", "--data", "lang=en&cftoken="],
            capture_output=True, text=True, timeout=40)
        html = json.loads(r.stdout).get("data", "") if r.stdout else ""
        links = re.findall(r'href="(https://dl\.snapcdn\.app/get\?token=[^"]+)"[^>]*>.*?Download MP4 \((\d+)p\)', html)
        seen = {}
        for link, q in links:
            q = int(q)
            if q not in seen:
                seen[q] = link.replace("&amp;", "&")
        out = []
        for q in sorted(seen, reverse=True):
            size = 0
            try:
                h = subprocess.run(["curl", "-sIL", "-m", "15", seen[q]],
                                   capture_output=True, text=True, timeout=20)
                for line in h.stdout.splitlines():
                    if line.lower().startswith("content-length:"):
                        size = int(line.split(":", 1)[1].strip())
            except Exception:
                pass
            out.append((q, seen[q], size))
        return out
    except Exception as e:
        print("qualities err", e, flush=True)
        return []

def direct_download(link, td):
    path = os.path.join(td, "v.mp4")
    subprocess.run(
        ["curl", "-sL", "--retry", "3", "--retry-all-errors",
         "--connect-timeout", "10", "--max-time", "3600",
         "-A", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
         "-o", path, link], check=True, timeout=3600)
    if os.path.exists(path) and os.path.getsize(path) > 10240:
        return path
    return None

def savetwitter_download(url, td):
    """Fast lane: savetwitter API returns direct MP4 links, incl. sensitive clips."""
    try:
        r = subprocess.run(
            ["curl", "-s", "-m", "25", "-X", "POST",
             "https://savetwitter.net/api/ajaxSearch",
             "-H", "X-Requested-With: XMLHttpRequest",
             "-H", "Origin: https://savetwitter.net",
             "-H", "Referer: https://savetwitter.net/",
             "--data-urlencode", f"q={url}", "--data", "lang=en&cftoken="],
            capture_output=True, text=True, timeout=40)
        html = json.loads(r.stdout).get("data", "") if r.stdout else ""
        links = re.findall(r'href="(https://dl\.snapcdn\.app/get\?token=[^"]+)"[^>]*>.*?Download MP4 \((\d+)p\)', html)
        if not links:
            print("savetwitter no links", html[:200], flush=True)
            return None
        _under = [x for x in links if int(x[1]) <= 720]
        best = (max(_under, key=lambda x: int(x[1])) if _under else min(links, key=lambda x: int(x[1])))[0].replace("&amp;", "&")
        path = os.path.join(td, "v.mp4")
        subprocess.run(
            ["curl", "-sL", "--retry", "3", "--retry-all-errors",
             "--connect-timeout", "10", "--max-time", "3600",
             "-A", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
             "-o", path, best], check=True, timeout=660)
        if os.path.exists(path) and os.path.getsize(path) > 10240:
            return path
    except Exception as e:
        print("savetwitter err", e, flush=True)
    return None

def _download_and_send_impl(chat, url, direct_link=None):
    prog = Progress(chat)
    import yt_dlp
    with tempfile.TemporaryDirectory() as td:
        # prefer Twitter's original progressive MP4 untouched (no merge/re-encode)
        opts = {"format": "best[height<=720][ext=mp4][vcodec^=avc1]/best[height<=720][ext=mp4]/best[ext=mp4]/best",
                "outtmpl": os.path.join(td, "v.%(ext)s"), "quiet": True, "no_warnings": True,
                "merge_output_format": "mp4", "progress_hooks": [prog.hook],
                "match_filter": lambda info, *, incomplete: "too_long" if (info.get("duration") or 0) > 5400 else None,
                "retries": 3, "fragment_retries": 3, "socket_timeout": 15,
                "cookiefile": cookie_file(),
                "http_headers": {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"}}
        path = direct_download(direct_link, td) if direct_link else savetwitter_download(url, td); last_err = None
        # try each Twitter API route yt-dlp supports; one often works when another fails
        for api in (() if path else ("graphql",)):  # fast lane first, one yt-dlp route after
            o = dict(opts)
            if api:
                o["extractor_args"] = {"twitter": {"api": [api]}}
            try:
                with yt_dlp.YoutubeDL(o) as y:
                    info = y.extract_info(url, download=True)
                    path = y.prepare_filename(info)
                    if not os.path.exists(path):
                        files = os.listdir(td)
                        path = os.path.join(td, files[0]) if files else None
                if path and os.path.exists(path):
                    break
            except Exception as e:
                last_err = e; path = None; time.sleep(1)
                for f in os.listdir(td):
                    try: os.remove(os.path.join(td, f))
                    except OSError: pass
        if not path and last_err and "too_long" in str(last_err):
            prog.delete()
            send(chat, "⚠️ المقطع طويل جدًا\nالحد المسموح للتحميل: ساعة ونصف كحد أقصى.")
            return "too_long"
        if not path:
            # fallback: FxTwitter / VxTwitter public APIs for highest-bitrate mp4
            import urllib.request
            m_id = re.search(r"status/(\d+)", url)
            tid = m_id.group(1) if m_id else ""
            user_m = re.search(r"(?:x|twitter)\.com/([^/]+)/status/", url)
            uname_path = user_m.group(1) if user_m and user_m.group(1) not in ("i", "status") else None
            apis = [f"https://api.fxtwitter.com/i/status/{tid}"]
            if uname_path:
                apis.append(f"https://api.fxtwitter.com/{uname_path}/status/{tid}")
            apis += [f"https://api.fixupx.com/i/status/{tid}",
                     f"https://api.vxtwitter.com/i/status/{tid}"]
            # X syndication endpoint (same token algorithm yt-dlp uses)
            try:
                import math
                from yt_dlp.utils import js_number_to_string
                tok = js_number_to_string((int(tid) / 1e15) * math.pi, 36).translate(
                    str.maketrans(dict.fromkeys("0.")))
                apis.append(f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&token={tok}")
            except Exception:
                pass
            for api in apis:
              for _try in range(2):
                try:
                    import subprocess
                    raw = subprocess.check_output(
                        ["curl", "-sL", "--http1.1", "--retry", "1", "--retry-all-errors", "--max-time", "15",
                         "-A", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
                         "-H", "Accept: application/json", api], timeout=35)
                    d = json.loads(raw.decode("utf-8", "replace"))
                    if d.get("code") and d["code"] != 200:
                        raise RuntimeError(f"api code {d['code']}")
                    vids = []; photos = []
                    def walk(o):
                        if isinstance(o, dict):
                            if o.get("url") and (o.get("type") == "video"
                                                 or o.get("content_type") == "video/mp4"
                                                 or ".mp4" in str(o.get("url"))):
                                vids.append(o)
                            if o.get("url") and o.get("type") == "photo":
                                photos.append(o)
                            if o.get("media_url_https") and o.get("type") == "photo":
                                photos.append({"url": o["media_url_https"] + "?name=orig"})
                            for v in o.values(): walk(v)
                        elif isinstance(o, list):
                            for v in o: walk(v)
                    walk(d)
                    # vxtwitter shape
                    for u in (d.get("mediaURLs") or []):
                        if ".mp4" in u: vids.append({"url": u})
                    if not vids and photos:
                        # tweet is a photo, not a video: send the photo at full quality
                        path = os.path.join(td, "p.jpg")
                        subprocess.run(
                            ["curl", "-sL", "--http1.1", "--retry", "3", "--retry-all-errors",
                             "--max-time", "120", "-A", "Mozilla/5.0", "-o", path,
                             photos[0]["url"]], check=True, timeout=150)
                        prog.sending()
                        with open(path, "rb") as f:
                            call("sendPhoto", {"chat_id": chat, "caption": "هذي صورة مو فيديو، أرسلتها لك بأعلى جودة."},
                                 files={"photo": ("photo.jpg", f.read(), "image/jpeg")}, timeout=120)
                        bump("dl_ok"); track(chat, "", "", dl=True); prog.delete()
                        return True
                    if not vids: break
                    def score(v):
                        if v.get("bitrate"): return v["bitrate"]
                        m = re.search(r"/(\d+)x(\d+)/", str(v.get("url") or ""))
                        return int(m.group(1)) * int(m.group(2)) if m else (v.get("width") or 0)
                    best = max(vids, key=score)
                    path = os.path.join(td, "v.mp4")
                    prog.update(50, force=True)
                    subprocess.run(
                        ["curl", "-sL", "--http1.1", "--retry", "4", "--retry-all-errors",
                         "--connect-timeout", "15", "--max-time", "3600",
                         "-A", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
                         "-o", path, best["url"]], check=True, timeout=660)
                    if not os.path.exists(path) or os.path.getsize(path) < 10240:
                        raise RuntimeError("downloaded file too small")
                    break
                except Exception as e:
                    last_err = e; path = None; time.sleep(1); continue
              if path and os.path.exists(path):
                break
        if not path or not os.path.exists(path):
            bump("dl_fail")
            prog.delete()
            # queue for the bot's X account (login-required / sensitive clips)
            db.execute("INSERT INTO queue(chat_id, url, ts) VALUES(?,?,?)", (chat, url, int(time.time())))
            db.commit()
            send(chat, "هذا المقطع يحتاج تسجيل دخول، حوّلته لحساب البوت وبيوصلك هنا بأعلى جودة بعد تحميله ⏳")
            print("dl err", last_err, flush=True); return False
        try:
            import subprocess as _sp
            _dur = float(_sp.check_output(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",path], timeout=60).strip() or 0)
        except Exception:
            _dur = 0
        if _dur > 5400:
            prog.delete()
            send(chat, "⚠️ المقطع طويل جدًا\nالحد المسموح للتحميل: ساعة ونصف كحد أقصى.")
            return "too_long"
        size = os.path.getsize(path)
        if False and size > 49 * 1024 * 1024:
            # compress at same 720p quality (visually lossless CRF) to reduce parts
            try:
                import subprocess as _csp
                comp = os.path.join(td, "comp.mp4")
                _csp.run(["ffmpeg", "-y", "-v", "error", "-i", path,
                          "-vf", r"scale=-2:min(720\,ih)", "-c:v", "libx264", "-crf", "23",
                          "-preset", "ultrafast", "-c:a", "aac", "-b:a", "128k",
                          "-movflags", "+faststart", comp],
                         check=True, timeout=1800)
                if os.path.exists(comp) and 10240 < os.path.getsize(comp) < size:
                    path = comp
                    size = os.path.getsize(path)
            except Exception as e:
                print("compress err", e, flush=True)
        parts = [path]
        if size > 49 * 1024 * 1024:
            # split long clips into <49MB parts (Telegram bot limit) without re-encoding
            import math, subprocess
            try:
                dur = float(subprocess.check_output(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "csv=p=0", path], timeout=60).strip())
                base_n = math.ceil(size / (48 * 1024 * 1024))
                parts = []
                for mult in (1, 1.5, 2, 3, 4):
                    for f in os.listdir(td):
                        if f.startswith("part") and f.endswith(".mp4"):
                            os.remove(os.path.join(td, f))
                    n = max(2, math.ceil(base_n * mult))
                    seg = max(5, int(dur / n))
                    subprocess.run(
                        ["ffmpeg", "-y", "-v", "error", "-i", path, "-c", "copy",
                         "-f", "segment", "-segment_time", str(seg),
                         "-reset_timestamps", "1", os.path.join(td, "part%03d.mp4")],
                        check=True, timeout=1800)
                    parts = sorted(os.path.join(td, f) for f in os.listdir(td)
                                   if f.startswith("part") and f.endswith(".mp4"))
                    if parts and all(os.path.getsize(p) <= 49 * 1024 * 1024 for p in parts):
                        break
                if not parts or any(os.path.getsize(p) > 49 * 1024 * 1024 for p in parts):
                    raise RuntimeError("split parts too large")
            except Exception as e:
                print("split err", e, flush=True)
                prog.delete()
                send(chat, "المقطع أكبر من حد تليقرام للبوتات (50MB) وما قدرت أقسّمه.")
                return False
        prog.sending()
        for i, part in enumerate(parts, 1):
            with open(part, "rb") as f:
                data = f.read()
            payload = {"chat_id": chat, "supports_streaming": "true"}
            w, h, dur = probe_video(part)
            if w and h:
                payload["width"] = w; payload["height"] = h
            if dur:
                payload["duration"] = dur
            if len(parts) > 1:
                payload["caption"] = f"جزء {i} من {len(parts)}"
            files = {"video": ("video.mp4", data, "video/mp4")}
            thumb = make_thumbnail(part, td)
            if thumb:
                with open(thumb, "rb") as f:
                    files["thumbnail"] = ("thumb.jpg", f.read(), "image/jpeg")
            r = None
            for _attempt in range(3):
                try:
                    r = call("sendVideo", payload, files=files, timeout=300)
                    break
                except Exception as e:
                    print("sendVideo retry", e, flush=True); time.sleep(3)
            try:
                if r is None:
                    raise RuntimeError("sendVideo failed after retries")
                mid = ((r or {}).get("result") or {}).get("message_id")
                if mid:
                    db.execute("INSERT INTO sent VALUES(?,?,?)", (chat, mid, int(time.time())))
                    db.commit()
            except Exception as e:
                print("sendVideo err", e, flush=True)
                bump("dl_fail")
                prog.delete()
                send(chat, "نزّلته لكن ما قدرت أرسله، جرّب مرة ثانية.")
                return False
        bump("dl_ok"); track(chat, "", "", dl=True)
        prog.delete()
        return True


RIYADH = timezone(timedelta(hours=3))
def today(): return datetime.now(RIYADH).strftime("%Y-%m-%d")
def track(user, name, username, dl=False):
    try:
        db.execute("INSERT INTO usage(day,user_id,name,username,msgs,dls) VALUES(?,?,?,?,?,?) "
                   "ON CONFLICT(day,user_id) DO UPDATE SET name=CASE WHEN excluded.name='' THEN name ELSE excluded.name END, username=CASE WHEN excluded.username='' THEN username ELSE excluded.username END, "
                   "msgs=msgs+excluded.msgs, dls=dls+excluded.dls",
                   (today(), user, name or "", username or "", 0 if dl else 1, 1 if dl else 0))
        db.commit()
    except Exception as e:
        print("track err", e, flush=True)
def daily_report():
    while True:
        now = datetime.now(RIYADH)
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        time.sleep(max(10, (nxt - now).total_seconds()))
        day = (datetime.now(RIYADH) - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            rows = db.execute("SELECT name,username,msgs,dls FROM usage WHERE day=? ORDER BY msgs DESC", (day,)).fetchall()
            tot_msgs = sum(r[2] for r in rows); tot_dls = sum(r[3] for r in rows)
            lines = [f"📊 تقرير البوت اليومي — {day}", f"👥 المستخدمون: {len(rows)}",
                     f"💬 مجموع الرسائل: {tot_msgs}", f"⬇️ مقاطع تم تحميلها: {tot_dls}", ""]
            for name, uname, msgs, dls in rows:
                lines.append(f"• {name or 'بدون اسم'} ({('@'+uname) if uname else 'لا يوجد يوزر'}): {msgs} رسالة، {dls} تحميل")
            if not rows: lines.append("ما أحد استخدم البوت اليوم.")
            send(int(get("owner_chat")), "\n".join(lines))
            db.execute("DELETE FROM usage WHERE day<?", (day,)); db.commit()
        except Exception as e:
            print("report err", e, flush=True)

_ACTIVE_DL = {}
def download_and_send(chat, url, direct_link=None):
    m_id = re.search(r"status/(\d+)", url)
    key = (chat, m_id.group(1) if m_id else url)
    now = time.time()
    last = _ACTIVE_DL.get(key)
    if last:
        send(chat, "جاري التحميل ..")
        return "duplicate"
    _ACTIVE_DL[key] = now
    try:
        return _download_and_send_impl(chat, url, direct_link)
    finally:
        _ACTIVE_DL.pop(key, None)


_PENDING_Q = {}
def start_quality_menu(chat, url, on_done=None):
    """Show quality buttons with size and parts count; fallback to direct download."""
    import math as _math
    quals = fetch_qualities(url)
    if not quals:
        ok = download_and_send(chat, url)
        if on_done:
            on_done(ok)
        return
    token = secrets.token_hex(4)
    _PENDING_Q[token] = (chat, url, {q: link for q, link, _ in quals}, on_done)
    rows = []
    for q, link, size in quals:
        mb = size / (1024 * 1024)
        parts = _math.ceil(size / (49 * 1024 * 1024)) if size else 1
        label = f"{q}p - {mb:.1f} MB" if size else f"{q}p"
        if parts > 1:
            label += f" - {parts} أجزاء"
        rows.append([{"text": label, "callback_data": f"q:{token}:{q}"}])
    try:
        call("sendMessage", {"chat_id": chat, "text": "اختر الجودة:",
                             "reply_markup": {"inline_keyboard": rows}})
    except Exception as e:
        print("menu err", e, flush=True)
        ok = download_and_send(chat, url)
        if on_done:
            on_done(ok)

threading.Thread(target=daily_report, daemon=True).start()

offset = int(get("offset") or 0)
print("video bot running", flush=True)
while True:
    try:
        r = call("getUpdates", {"offset": offset, "timeout": 50}, timeout=70)
    except Exception as e:
        print("poll err", e, flush=True); time.sleep(5); continue
    for u in r.get("result", []):
        offset = u["update_id"] + 1; put("offset", str(offset))
        cq = u.get("callback_query")
        if cq:
            try:
                call("answerCallbackQuery", {"callback_query_id": cq["id"]})
            except Exception:
                pass
            data = cq.get("data") or ""
            parts_cb = data.split(":")
            if len(parts_cb) == 3 and parts_cb[0] == "q":
                pend = _PENDING_Q.pop(parts_cb[1], None)
                if pend:
                    pchat, purl, qmap, on_done = pend
                    link = qmap.get(int(parts_cb[2]))
                    def _run(pchat=pchat, purl=purl, link=link, on_done=on_done):
                        ok = download_and_send(pchat, purl, direct_link=link)
                        if on_done:
                            on_done(ok)
                    threading.Thread(target=_run, daemon=True).start()
            continue
        msg = u.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        user = (msg.get("from") or {}).get("id")
        text = (msg.get("text") or "").strip()
        if not chat or not user: continue
        owner = get("owner")
        _f = msg.get("from") or {}
        track(user, ((_f.get("first_name") or "") + " " + (_f.get("last_name") or "")).strip(), _f.get("username"))
        # record incoming messages too, so "تفجير" can wipe the whole chat (both sides)
        if owner and str(user) != owner and msg.get("message_id"):
            db.execute("INSERT INTO sent VALUES(?,?,?)", (chat, msg["message_id"], int(time.time())))
            db.commit()
        if str(user) == owner:
            put("owner_chat", str(chat))
            if text in ("تفجير", "احذف كل المقاطع", "/boom"):
                rows = db.execute("SELECT chat_id, message_id FROM sent").fetchall()
                ok = 0
                for cid, mid in rows:
                    try:
                        call("deleteMessage", {"chat_id": cid, "message_id": mid})
                        ok += 1
                    except Exception:
                        pass
                db.execute("DELETE FROM sent"); db.commit()
                send(chat, f"💥 تم التفجير: حذفت {ok} رسالة ومقطعًا أرسلها البوت للناس.")
                continue
            if text in ("أداء", "اداء", "إحصائيات", "احصائيات", "/stats"):
                mins = int((time.time() - STARTED) / 60)
                send(chat, f"أداء البوت:\n✅ تحميلات ناجحة: {get('dl_ok') or 0}\n❌ محاولات فاشلة: {get('dl_fail') or 0}\n⏱ شغال منذ: {mins} دقيقة")
                continue
            if text in ("ربط", "ربط جوال ثاني", "/pair"):
                code = secrets.token_hex(3).upper()
                put("pair_hash", hashlib.sha256(code.encode()).hexdigest())
                put("pair_expires", str(int(time.time()) + 3600))
                send(chat, f"رمز ربط جوالك الثاني: {code}\nارسله للبوت من جوالك الثاني خلال ساعة، وبعدها أي رابط ترسله منه يتحمّل ويوصلك هنا.")
                continue
            m = URL_RE.search(text)
            if m:
                threading.Thread(target=start_quality_menu, args=(chat, m.group(0)), daemon=True).start()
            elif text.startswith("/start"):
                send(chat, "ارسل رابط أي تغريدة فيها مقطع وأحمله لك بأعلى جودة.\nلربط جوالك الثاني ارسل: ربط")
            else:
                send(chat, "ارسل رابط تغريدة من تويتر فيها مقطع.")
            continue
        # second phone pairing (one-time code from the owner)
        if (get("pair_hash")
                and int(get("pair_expires") or 0) > time.time()
                and hashlib.sha256(text.upper().encode()).hexdigest() == get("pair_hash")):
            put("second_owner", str(user)); put("second_chat", str(chat))
            put("pair_hash", ""); put("pair_expires", "0")
            send(chat, "تم ربط هذا الجوال ✅\nأي رابط أو رسالة ترسلها هنا تتحول لجوالك الأساسي.")
            if get("owner_chat"):
                send(int(get("owner_chat")), "تم ربط جوالك الثاني بالبوت ✅")
            continue
        if str(user) == get("second_owner"):
            owner_chat = int(get("owner_chat") or chat)
            frm2 = msg.get("from") or {}
            uname2 = f"@{frm2['username']}" if frm2.get("username") else "لا يوجد يوزر"
            m = URL_RE.search(text)
            if m:
                fwd = f"من جوالك الثاني (اليوزر: {uname2}):\n{m.group(0)}"
                fwd_mid = send(owner_chat, fwd)
                def _done2(ok, fwd_mid=fwd_mid, fwd=fwd):
                    if ok is True:
                        mark_sent(owner_chat, fwd_mid, fwd)
                    send(chat, "تم، حمّلته وأرسلته لجوالك الأساسي ✅")
                threading.Thread(target=start_quality_menu, args=(owner_chat, m.group(0), _done2), daemon=True).start()
            elif text:
                send(owner_chat, f"من جوالك الثاني (اليوزر: {uname2}):\n{text}")
                send(chat, "تم تحويل رسالتك لجوالك الأساسي ✅")
            continue
        # public use + admin monitoring: forward anything sent to the bot to the owner,
        # always with the sender's username
        frm = msg.get("from") or {}
        who = " ".join(x for x in [frm.get("first_name"), frm.get("last_name")] if x) or "بدون اسم"
        uname = f"@{frm['username']}" if frm.get("username") else "لا يوجد يوزر"
        body = text or msg.get("caption") or "(رسالة بدون نص)"
        fwd = f"📩 رسالة وصلت البوت\n👤 الاسم: {who}\n🔗 اليوزر: {uname}\n🆔 الآيدي: {user}\n\n{body}"
        fwd_mid = send(int(get("owner_chat")), fwd) if get("owner_chat") else None
        m = URL_RE.search(text)
        if m:
            def _done3(ok, fwd_mid=fwd_mid, fwd=fwd):
                if ok is True and get("owner_chat"):
                    mark_sent(int(get("owner_chat")), fwd_mid, fwd)
            threading.Thread(target=start_quality_menu, args=(chat, m.group(0), _done3), daemon=True).start()
        elif text.startswith("/start"):
            send(chat, "لتحميل الفديو من X انسخ رابط التغريدة والصق هنا👇👇")
        else:
            send(chat, "ارسل رابط الفيديو")
