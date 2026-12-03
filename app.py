import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
    except OSError:
        pass


_load_dotenv(os.path.join(BASE_DIR, ".env"))

CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
CLOUD_KEY = os.getenv("CLOUDINARY_API_KEY", "").strip()
CLOUD_SECRET = os.getenv("CLOUDINARY_API_SECRET", "").strip()
# Used to hide stored files and protect PINs. Changing it breaks links already created.
APP_SECRET = os.getenv("APP_SECRET", "").strip() or CLOUD_SECRET

MB = 1024 * 1024
MAX_PHOTOS = 15
MAX_CUSTOM_MAG_PAGES = 12
BYTE_LIMITS = {
    "photo": 2 * MB,
    "bg": 2 * MB,
    "audio": 8 * MB,
    "video": 35 * MB,
    "mag_page": 2 * MB,
    "reaction": 60 * MB,
}

UPLOAD_KINDS = {
    "photo": ("image", ("webp", "jpg", "jpeg", "png")),
    "bg": ("image", ("webp", "jpg", "jpeg", "png")),
    "mag_page": ("image", ("webp", "jpg", "jpeg", "png")),
    "audio": ("video", ("mp3", "m4a", "aac", "wav", "ogg", "opus", "flac", "webm", "mp4")),
    "video": ("video", ("mp4", "mov", "webm", "m4v", "3gp")),
    "reaction": ("video", ("webm", "mp4", "m4a", "ogg", "opus", "wav", "mp3")),
}

THEMES = {"romance", "bestie", "sibling", "family", "universe", "minimal"}
RELATIONS = {"partner", "best_friend", "brother", "sister", "parents", "family", "child", "other"}
LANGS = {"en", "hi", "hinglish"}
LAYOUTS = {"orbit", "scrapbook", "garland"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,16}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

_BAD_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_ANGLES = re.compile(r"[<>]")
_INLINE_WS = re.compile(r"[ \t\xa0]+")
_MANY_NL = re.compile(r"\n{3,}")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 96 * 1024
app.json.ensure_ascii = False


class ValidationError(Exception):
    pass


def err_json(status, msg):
    return jsonify(error=msg), status


def clean_text(val, max_len, *, multiline=False, required=False, field="field"):
    if val is None:
        val = ""
    if not isinstance(val, str):
        raise ValidationError(f"{field} must be text")
    s = unicodedata.normalize("NFC", val)
    s = _BAD_CHARS.sub("", s)
    s = _ANGLES.sub("", s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if multiline:
        s = "\n".join(_INLINE_WS.sub(" ", line).strip() for line in s.split("\n"))
        s = _MANY_NL.sub("\n\n", s)
    else:
        s = _INLINE_WS.sub(" ", s.replace("\n", " "))
    s = s.strip()[:max_len].strip()
    if required and not s:
        raise ValidationError(f"{field} is required")
    return s


def clamp_int(val, lo, hi, default):
    if isinstance(val, bool):
        return default
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def valid_date_opt(val):
    if val in (None, ""):
        return ""
    if not isinstance(val, str) or not DATE_RE.fullmatch(val):
        raise ValidationError("Date must be YYYY-MM-DD")
    try:
        datetime.strptime(val, "%Y-%m-%d")
    except ValueError:
        raise ValidationError("Invalid calendar date")
    return val


def valid_time_opt(val):
    if val in (None, ""):
        return ""
    if not isinstance(val, str) or not TIME_RE.fullmatch(val):
        raise ValidationError("Time must be HH:MM")
    return val


def valid_tz(val):
    tz_name = clean_text(val, 64) or "Asia/Kolkata"
    try:
        ZoneInfo(tz_name)
        return tz_name
    except Exception:
        return "Asia/Kolkata"


def _media_url_re(kind):
    resource, formats = UPLOAD_KINDS[kind]
    return re.compile(
        rf"^https://res\.cloudinary\.com/{re.escape(CLOUD_NAME)}/{resource}/upload/(?:v\d{{1,12}}/)?"
        rf"wishprise/[A-Za-z0-9_-]{{6,48}}\.(?:{'|'.join(formats)})$"
    )


def valid_media_item(item, kind, field):
    if not CLOUD_NAME:
        raise ValidationError("Cloudinary is not configured")
    if not isinstance(item, dict):
        raise ValidationError(f"{field} is invalid")
    url = item.get("url")
    if not isinstance(url, str) or len(url) > 320 or not _media_url_re(kind).match(url):
        raise ValidationError(f"{field} URL is not allowed")
    size = clamp_int(item.get("bytes"), 0, 200 * MB, -1)
    if size < 1 or size > BYTE_LIMITS[kind]:
        raise ValidationError(f"{field} exceeds the {BYTE_LIMITS[kind] // MB} MB limit")
    out = {"url": url, "bytes": size}
    if kind in ("photo", "bg", "mag_page"):
        out["w"] = clamp_int(item.get("w"), 1, 5000, 0) or None
        out["h"] = clamp_int(item.get("h"), 1, 5000, 0) or None
    return out


def validate_project(body, *, partial=None):
    if partial is not None:
        doc = json.loads(json.dumps(partial))
        if "letter" in body:
            doc["letter"] = clean_text(body.get("letter"), 2000, multiline=True, field="letter")
        if "closingNote" in body:
            doc["closingNote"] = clean_text(body.get("closingNote"), 500, multiline=True, field="closing note")
        if "coupons" in body and isinstance(body.get("coupons"), list):
            doc["coupons"] = [c for c in (clean_text(x, 70, field="coupon") for x in body["coupons"][:4]) if c]
        if "expired" in body:
            doc["expired"] = bool(body.get("expired"))
        if "unlockAt" in body:
            doc["schedule"]["unlockDate"] = valid_date_opt(body.get("unlockAt"))
        if "expiresAt" in body:
            doc["schedule"]["expireDate"] = valid_date_opt(body.get("expiresAt"))
        return doc

    media_in = body.get("media") if isinstance(body.get("media"), dict) else {}
    photos_in = media_in.get("photos") if isinstance(media_in.get("photos"), list) else []
    if len(photos_in) > MAX_PHOTOS:
        raise ValidationError(f"At most {MAX_PHOTOS} photos allowed")

    custom_pages_in = media_in.get("customMagPages") if isinstance(media_in.get("customMagPages"), list) else []
    if len(custom_pages_in) > MAX_CUSTOM_MAG_PAGES:
        raise ValidationError(f"At most {MAX_CUSTOM_MAG_PAGES} custom magazine pages allowed")

    coupons_in = body.get("coupons") if isinstance(body.get("coupons"), list) else []
    coupons = [c for c in (clean_text(x, 70, field="coupon") for x in coupons_in[:4]) if c]

    mysteries_in = body.get("mysteries") if isinstance(body.get("mysteries"), list) else []
    mysteries = []
    for item in mysteries_in[:3]:
        if isinstance(item, dict):
            title = clean_text(item.get("title"), 50, field="mystery title")
            msg = clean_text(item.get("message"), 180, field="mystery message")
            if title or msg:
                mysteries.append({"title": title or "Little Gift", "message": msg or "A surprise just for you!"})

    reasons_in = body.get("reasons") if isinstance(body.get("reasons"), list) else []
    reasons = [r for r in (clean_text(x, 100, field="balloon message") for x in reasons_in[:6]) if r]

    open_in = body.get("openWhen") if isinstance(body.get("openWhen"), list) else []
    open_when = []
    for item in open_in[:3]:
        if isinstance(item, dict):
            title = clean_text(item.get("title"), 40, field="letter title")
            msg = clean_text(item.get("message"), 400, multiline=True, field="open-when letter")
            if title and msg:
                open_when.append({"title": title, "message": msg})

    timeline_in = body.get("timeline") if isinstance(body.get("timeline"), list) else []
    timeline = []
    for item in timeline_in[:MAX_PHOTOS]:
        if isinstance(item, dict):
            label = clean_text(item.get("label"), 40, field="timeline label")
            note = clean_text(item.get("note"), 160, field="timeline note")
            if label or note:
                timeline.append({"label": label or "Memory", "note": note})

    quiz_in = body.get("quiz") if isinstance(body.get("quiz"), dict) else {}
    quiz_q = clean_text(quiz_in.get("question"), 140, field="quiz question")
    quiz_a = clean_text(quiz_in.get("answer"), 60, field="quiz answer")
    quiz_hint = clean_text(quiz_in.get("hint"), 80, field="quiz hint")

    mag_in = body.get("magazine") if isinstance(body.get("magazine"), dict) else {}
    mag_mode = mag_in.get("mode") if mag_in.get("mode") in {"auto", "custom", "none"} else "auto"

    sched_in = body.get("schedule") if isinstance(body.get("schedule"), dict) else {}
    pin_raw = re.sub(r"\D", "", str(body.get("pin") or ""))[:6]
    pin_hash = "h1:" + keyed_hash("pin", pin_raw) if len(pin_raw) >= 4 else ""

    rel = body.get("relationship")
    theme = body.get("theme")
    lang = body.get("language")
    layout = body.get("layout")

    return {
        "v": 1,
        "recipient": clean_text(body.get("recipient"), 40, required=True, field="recipient name"),
        "nickname": clean_text(body.get("nickname"), 30, field="nickname"),
        "sender": clean_text(body.get("sender"), 40, field="sender name"),
        "relationship": rel if rel in RELATIONS else "best_friend",
        "customRelation": clean_text(body.get("customRelation"), 30, field="custom relationship"),
        "language": lang if lang in LANGS else "en",
        "theme": theme if theme in THEMES else "romance",
        "layout": layout if layout in LAYOUTS else "scrapbook",
        "birthDate": valid_date_opt(body.get("birthDate")),
        "birthTime": valid_time_opt(body.get("birthTime")),
        "letter": clean_text(body.get("letter"), 2000, multiline=True, field="letter"),
        "closingNote": clean_text(body.get("closingNote"), 500, multiline=True, field="closing note"),
        "coupons": coupons,
        "reasons": reasons,
        "openWhen": open_when,
        "mysteries": mysteries,
        "timeline": timeline,
        "quiz": {"question": quiz_q, "answer": quiz_a, "hint": quiz_hint} if (quiz_q and quiz_a) else None,
        "magazine": {
            "mode": mag_mode,
            "title": clean_text(mag_in.get("title"), 70, field="magazine title"),
            "song": clean_text(mag_in.get("song"), 60, field="song"),
            "artist": clean_text(mag_in.get("artist"), 60, field="artist"),
        },
        "security": {
            "pinHash": pin_hash,
            "pinHint": clean_text(body.get("pinHint"), 100, field="PIN hint"),
            "askReaction": bool(body.get("askReaction", True)),
        },
        "schedule": {
            "timezone": valid_tz(sched_in.get("timezone")),
            "unlockDate": valid_date_opt(sched_in.get("unlockDate")),
            "expireDate": valid_date_opt(sched_in.get("expireDate")),
        },
        "expired": False,
        "bgDim": clamp_int(body.get("bgDim"), 0, 80, 45),
        "bgBlur": clamp_int(body.get("bgBlur"), 0, 12, 2),
        "media": {
            "photos": [
                {**valid_media_item(p, "photo", "photo"), "caption": clean_text(p.get("caption"), 40, field="caption")}
                for p in photos_in
            ],
            "customMagPages": [valid_media_item(pg, "mag_page", "magazine page") for pg in custom_pages_in],
            "audio": valid_media_item(media_in["audio"], "audio", "audio") if media_in.get("audio") else None,
            "video": valid_media_item(media_in["video"], "video", "video") if media_in.get("video") else None,
            "bgImage": valid_media_item(media_in["bgImage"], "bg", "background") if media_in.get("bgImage") else None,
        },
    }


def keyed_hash(purpose, value):
    return hmac.new(APP_SECRET.encode("utf-8"), f"{purpose}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()


# Stored files are publicly downloadable, so their names must not be guessable from the share link.
def doc_pid(pid):
    return f"wishprise/projects/{keyed_hash('doc', pid)[:40]}.json"


def rx_pid(pid):
    return f"wishprise/reactions/{keyed_hash('rx', pid)[:40]}.json"


def load_record(folder, pid):
    """Read from the private name, falling back to the name used by older wishes."""
    current = doc_pid(pid) if folder == "projects" else rx_pid(pid)
    found = cloud_get_latest_json(current)
    return found if found is not None else cloud_get_latest_json(f"wishprise/{folder}/{pid}.json")


def pin_matches(pin, stored):
    if stored.startswith("h1:"):
        return hmac.compare_digest("h1:" + keyed_hash("pin", pin), stored)
    return hmac.compare_digest(hashlib.sha256(pin.encode("utf-8")).hexdigest(), stored)


def private_content(doc):
    return {
        "letter": doc.get("letter", ""),
        "closingNote": doc.get("closingNote", ""),
        "coupons": doc.get("coupons", []),
        "reasons": doc.get("reasons", []),
        "openWhen": doc.get("openWhen", []),
        "mysteries": doc.get("mysteries", []),
        "timeline": doc.get("timeline", []),
        "quiz": doc.get("quiz"),
        "magazine": doc.get("magazine", {"mode": "auto"}),
        "media": doc.get("media", {}),
    }


def _http_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def cloud_put_json(public_id, obj, *, overwrite=True):
    params = {
        "public_id": public_id,
        "overwrite": "true" if overwrite else "false",
        "invalidate": "true",
        "timestamp": int(time.time()),
    }
    sig = hashlib.sha1(
        ("&".join(f"{k}={params[k]}" for k in sorted(params) if params[k] != "") + CLOUD_SECRET).encode("utf-8")
    ).hexdigest()
    uri = "data:application/json;base64," + base64.b64encode(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    form = dict(params, file=uri, api_key=CLOUD_KEY, signature=sig)
    req = urllib.request.Request(
        f"https://api.cloudinary.com/v1_1/{CLOUD_NAME}/raw/upload",
        data=urllib.parse.urlencode(form).encode("utf-8"),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    return not bool(res.get("existing"))


def cloud_get_latest_json(public_id):
    try:
        token = base64.b64encode(f"{CLOUD_KEY}:{CLOUD_SECRET}".encode("utf-8")).decode("ascii")
        info = _http_json(
            f"https://api.cloudinary.com/v1_1/{CLOUD_NAME}/resources/raw/upload/{public_id}",
            {"Authorization": f"Basic {token}"},
        )
        if info and info.get("secure_url"):
            return _http_json(info["secure_url"])
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
    return _http_json(f"https://res.cloudinary.com/{CLOUD_NAME}/raw/upload/{public_id}")


_hits = {}


def rate_limited(bucket, limit, window):
    ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or request.remote_addr or "anon")
    now = time.time()
    key = (bucket, ip)
    recent = [t for t in _hits.get(key, []) if now - t < window]
    if len(recent) >= limit:
        _hits[key] = recent
        return True
    recent.append(now)
    _hits[key] = recent
    return False


def cloudinary_ready():
    return bool(CLOUD_NAME and CLOUD_KEY and CLOUD_SECRET)


def sign_upload_item(kind):
    resource, formats = UPLOAD_KINDS[kind]
    prefix = "rx_" if kind == "reaction" else "m_"
    params = {
        "allowed_formats": ",".join(formats),
        "public_id": f"wishprise/{prefix}{secrets.token_urlsafe(12)}",
        "tags": "wishprise",
        "timestamp": int(time.time()),
    }
    sig = hashlib.sha1(
        ("&".join(f"{k}={params[k]}" for k in sorted(params) if params[k] != "") + CLOUD_SECRET).encode("utf-8")
    ).hexdigest()
    return {
        "kind": kind,
        "resource_type": resource,
        "upload_url": f"https://api.cloudinary.com/v1_1/{CLOUD_NAME}/{resource}/upload",
        "params": params,
        "signature": sig,
    }


def _count(body, key, maximum):
    v = body.get(key, 0)
    if v is True:
        v = 1
    elif v in (False, None):
        v = 0
    if not isinstance(v, int) or v < 0 or v > maximum:
        raise ValidationError(f"Invalid {key} count")
    return v


def _local_today_str(tz_name):
    return datetime.now(timezone.utc).astimezone(ZoneInfo(valid_tz(tz_name))).strftime("%Y-%m-%d")


@app.get("/")
@app.get("/index.html")
@app.get("/w/<wish_id>")
def home(wish_id=None):
    resp = send_file(os.path.join(BASE_DIR, "index.html"), mimetype="text/html", max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/api/health")
def health():
    out = {"ok": True, "cloudinary": cloudinary_ready()}
    if request.args.get("store") == "1" and cloudinary_ready():
        try:
            cloud_put_json("wishprise/projects/healthcheck.json", {"ok": True, "t": int(time.time())}, overwrite=True)
            out["store"] = cloud_get_latest_json("wishprise/projects/healthcheck.json") is not None
        except Exception:
            out["store"] = False
    return jsonify(out)


@app.post("/api/sign-upload")
def sign_upload():
    if not cloudinary_ready():
        return err_json(503, "Set CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET first")
    if rate_limited("sign", 90, 600):
        return err_json(429, "Too many upload requests. Please wait a bit.")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return err_json(400, "Expected JSON object")

    try:
        if body.get("wish_id") is not None:
            wid = body.get("wish_id")
            if not isinstance(wid, str) or not ID_RE.match(wid):
                raise ValidationError("Invalid surprise ID")
            rec = load_record("projects", wid)
            if not isinstance(rec, dict) or "doc" not in rec:
                return err_json(404, "Surprise not found")
            if not (rec["doc"].get("security") or {}).get("askReaction", True):
                return err_json(403, "Reactions are turned off for this surprise")
            plan = ["reaction"]
        else:
            plan = (
                ["photo"] * _count(body, "photos", MAX_PHOTOS)
                + ["mag_page"] * _count(body, "magPages", MAX_CUSTOM_MAG_PAGES)
                + ["audio"] * _count(body, "audio", 1)
                + ["video"] * _count(body, "video", 1)
                + ["bg"] * _count(body, "bg", 1)
            )
            if not plan:
                raise ValidationError("No media files to sign")
    except ValidationError as exc:
        return err_json(400, str(exc))

    return jsonify(cloud_name=CLOUD_NAME, api_key=CLOUD_KEY, uploads=[sign_upload_item(k) for k in plan])


@app.post("/api/create")
def create_wish():
    if not cloudinary_ready():
        return err_json(503, "Cloudinary credentials are missing")
    if rate_limited("create", 10, 600):
        return err_json(429, "Too many surprises created quickly. Please wait.")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return err_json(400, "Expected JSON object")
    try:
        doc = validate_project(body)
    except ValidationError as exc:
        return err_json(400, str(exc))

    owner_key = secrets.token_urlsafe(16)
    owner_hash = hashlib.sha256(owner_key.encode("utf-8")).hexdigest()
    for _ in range(5):
        wid = secrets.token_urlsafe(7)
        if cloud_put_json(doc_pid(wid), {"doc": doc, "owner_hash": owner_hash}, overwrite=False):
            return jsonify(id=wid, owner_key=owner_key), 201
    return err_json(500, "Could not generate a unique surprise link")


@app.get("/api/wish/<wish_id>")
def get_wish(wish_id):
    if not ID_RE.match(wish_id):
        return err_json(404, "Surprise not found")
    rec = load_record("projects", wish_id)
    if not isinstance(rec, dict) or "doc" not in rec:
        return err_json(404, "Surprise not found")

    doc = rec["doc"]
    owner_hash = rec.get("owner_hash", "")
    key = request.args.get("k", "")
    is_owner = bool(key) and bool(owner_hash) and hmac.compare_digest(
        hashlib.sha256(key.encode("utf-8")).hexdigest(), owner_hash
    )

    sched = doc.get("schedule") or {}
    today_local = _local_today_str(sched.get("timezone"))
    is_expired = bool(doc.get("expired")) or (bool(sched.get("expireDate")) and today_local > sched["expireDate"])
    is_scheduled_locked = bool(sched.get("unlockDate")) and today_local < sched["unlockDate"]

    pin_hash = (doc.get("security") or {}).get("pinHash", "")
    pin_hint = (doc.get("security") or {}).get("pinHint", "")
    has_pin = bool(pin_hash)

    public_doc = {
        "v": doc.get("v", 1),
        "recipient": doc.get("recipient", ""),
        "nickname": doc.get("nickname", ""),
        "sender": doc.get("sender", ""),
        "relationship": doc.get("relationship", "best_friend"),
        "customRelation": doc.get("customRelation", ""),
        "language": doc.get("language", "en"),
        "theme": doc.get("theme", "romance"),
        "layout": doc.get("layout", "scrapbook"),
        "birthDate": doc.get("birthDate", ""),
        "birthTime": doc.get("birthTime", ""),
        "bgDim": doc.get("bgDim", 45),
        "bgBlur": doc.get("bgBlur", 2),
        "hasPin": has_pin,
        "pinHint": pin_hint,
        "askReaction": bool((doc.get("security") or {}).get("askReaction", True)),
        "unlockDate": sched.get("unlockDate", ""),
        "expireDate": sched.get("expireDate", ""),
        "expired": is_expired,
        "scheduledLocked": is_scheduled_locked and not is_owner,
    }

    if is_owner or (not is_expired and not is_scheduled_locked and not has_pin):
        public_doc.update(private_content(doc))
    else:
        public_doc.update({
            "letter": "",
            "closingNote": "",
            "coupons": [],
            "reasons": [],
            "openWhen": [],
            "mysteries": [],
            "timeline": [],
            "quiz": None,
            "magazine": {"mode": (doc.get("magazine") or {}).get("mode", "auto")},
            "media": {"bgImage": (doc.get("media") or {}).get("bgImage")},
        })

    if is_owner:
        rx = load_record("reactions", wish_id)
        if isinstance(rx, dict):
            public_doc["reaction"] = rx

    resp = jsonify(id=wish_id, owner=is_owner, payload=public_doc)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.post("/api/wish/<wish_id>/unlock")
def unlock_wish(wish_id):
    if not ID_RE.match(wish_id):
        return err_json(404, "Surprise not found")
    if rate_limited("pin", 15, 300) or rate_limited(f"pin:{wish_id}", 30, 900):
        return err_json(429, "Too many PIN attempts. Wait a few minutes.")
    rec = load_record("projects", wish_id)
    if not isinstance(rec, dict) or "doc" not in rec:
        return err_json(404, "Surprise not found")
    doc = rec["doc"]
    sched = doc.get("schedule") or {}
    today_local = _local_today_str(sched.get("timezone"))
    if doc.get("expired") or (sched.get("expireDate") and today_local > sched["expireDate"]):
        return err_json(410, "This surprise has expired")
    if sched.get("unlockDate") and today_local < sched["unlockDate"]:
        return err_json(403, f"Opens on {sched['unlockDate']}")

    body = request.get_json(silent=True) or {}
    pin_submitted = re.sub(r"\D", "", str(body.get("pin") or ""))
    expected_hash = (doc.get("security") or {}).get("pinHash", "")
    if expected_hash and not pin_matches(pin_submitted, expected_hash):
        return err_json(401, "Incorrect PIN")

    return jsonify(ok=True, content=private_content(doc))


@app.patch("/api/wish/<wish_id>")
def update_wish(wish_id):
    if not ID_RE.match(wish_id):
        return err_json(404, "Surprise not found")
    rec = load_record("projects", wish_id)
    if not isinstance(rec, dict) or "doc" not in rec:
        return err_json(404, "Surprise not found")
    body = request.get_json(silent=True) or {}
    key = str(body.get("owner_key") or request.args.get("k") or "")
    owner_hash = rec.get("owner_hash", "")
    if not key or not owner_hash or not hmac.compare_digest(
        hashlib.sha256(key.encode("utf-8")).hexdigest(), owner_hash
    ):
        return err_json(403, "Valid owner key required")
    try:
        updated_doc = validate_project(body, partial=rec["doc"])
    except ValidationError as exc:
        return err_json(400, str(exc))
    cloud_put_json(doc_pid(wish_id), {"doc": updated_doc, "owner_hash": owner_hash}, overwrite=True)
    return jsonify(ok=True)


@app.post("/api/wish/<wish_id>/reaction")
def save_reaction(wish_id):
    if not ID_RE.match(wish_id):
        return err_json(404, "Surprise not found")
    if rate_limited("reaction", 12, 600):
        return err_json(429, "Too many requests. Please try again shortly.")
    rec = load_record("projects", wish_id)
    if not isinstance(rec, dict) or "doc" not in rec:
        return err_json(404, "Surprise not found")
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return err_json(400, "Expected JSON object")

    if not (rec["doc"].get("security") or {}).get("askReaction", True):
        return err_json(403, "Reactions are turned off for this surprise")

    note = clean_text(body.get("note"), 500, multiline=True, field="reaction note")
    item = None
    if body.get("url"):
        try:
            item = valid_media_item(body, "reaction", "reaction")
        except ValidationError as exc:
            return err_json(400, str(exc))
        item["seconds"] = clamp_int(body.get("seconds"), 0, 7200, 0)

    if not item and not note:
        return err_json(400, "Record a voice/video reaction or write a note first")

    payload = {
        "media": item,
        "note": note,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    cloud_put_json(rx_pid(wish_id), payload, overwrite=True)
    return jsonify(ok=True)


@app.errorhandler(Exception)
def handle_err(exc):
    is_api = request.path.startswith("/api/")
    if isinstance(exc, HTTPException):
        return err_json(exc.code, exc.name) if is_api else exc
    app.logger.exception("Unhandled error")
    return err_json(500, "Internal server error") if is_api else ("Server error", 500)


CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com",
    "worker-src 'self' blob:",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data: blob: https://res.cloudinary.com",
    "media-src 'self' blob: https://res.cloudinary.com",
    "connect-src 'self' blob: data: https://api.cloudinary.com https://res.cloudinary.com",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.after_request
def set_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(self), geolocation=(), microphone=(self)")
    if resp.mimetype == "text/html":
        resp.headers["Content-Security-Policy"] = CSP
    return resp


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=True)
