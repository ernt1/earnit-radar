"""
Earnit Radar collector.
Finds YouTube Shorts channels pulling big views in the last 48h and tracks them.
Runs on GitHub Actions every 3 hours. Needs env YT_API_KEY. Python 3.9+, no extra packages.
"""
import json, os, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

API = "https://www.googleapis.com/youtube/v3/"
KEY = os.environ.get("YT_API_KEY", "").strip()
STATE_FILE = "data/state.json"
OUT_FILE = "docs/data.json"

# ---- Tuning knobs (safe defaults for the free 10,000 units/day + 100 searches/day) ----
SEARCHES_PER_RUN = int(os.environ.get("SEARCHES_PER_RUN", "12"))   # 8 runs/day x 12 = 96 searches
DISCOVER_MIN_VIDEO_VIEWS = 100_000     # wide net: a Short with 100K+ views from the last 7 days puts its channel in the pool
DISCOVER_MAX_AGE_DAYS = 7
SHOW_MIN_48H = 1_000_000               # the site only ever shows channels doing 1M+ in the last 48h
HOT_REFRESH_HOURS = 12                 # channels at 1M+ get their Shorts/avg views refreshed every 12h
SHORTS_SHARE_MIN = 0.6                 # 60%+ of uploads must be Shorts to count as a Shorts channel
DETAIL_REFRESH_HOURS = 24              # full refresh of a channel's recent Shorts (costs ~2 units)
DROP_AFTER_DAYS = 10                   # drop pool channels that haven't hit 1M+/48h in 10 days
HOT_48H = 1_000_000                    # "hot" = 1M+ in 48h
UNIT_BUDGET_PER_RUN = 1100             # hard stop so 8 runs never blow the daily quota

REGIONS = ["US", "GB", "IN", "BR", "MX", "ID", "PH", "DE", "FR", "ES", "IT", "TR",
           "JP", "KR", "VN", "TH", "PK", "NG", "EG", "SA", "CA", "AU", "AR", "CO", "RU", "PL"]
KEYWORDS = ["", "#shorts", "funny", "satisfying", "food", "prank", "challenge", "animation",
            "story", "facts", "football", "asmr", "diy", "cooking", "life hacks", "pets",
            "magic", "gaming", "dance", "experiment", "mukbang", "skit", "transformation", "comedy"]

units_used = 0
searches_used = 0


class QuotaHit(Exception):
    pass


def api(endpoint, cost=1, **params):
    global units_used
    if endpoint != "search" and units_used + cost > UNIT_BUDGET_PER_RUN:
        raise QuotaHit("run budget reached")
    params["key"] = KEY
    url = API + endpoint + "?" + urllib.parse.urlencode(params)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                if endpoint != "search":
                    units_used += cost
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore")
            if endpoint != "search":
                units_used += cost
            if e.code == 403 and ("quota" in body.lower() or "rateLimit" in body):
                raise QuotaHit(body[:200])
            if e.code == 404:
                return None
            if e.code >= 500 and attempt < 2:
                time.sleep(2 + attempt * 3)
                continue
            print(f"[warn] {endpoint} HTTP {e.code}: {body[:200]}", file=sys.stderr)
            return None
        except Exception as e:  # network blip
            if attempt < 2:
                time.sleep(3)
                continue
            print(f"[warn] {endpoint}: {e}", file=sys.stderr)
            return None


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def chunks(lst, n=50):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"channels": {}, "cursor": 0, "not_shorts": {}}


def save_state(state):
    os.makedirs("data", exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, separators=(",", ":"))


# ------------------------------------------------------------------ discovery
def discover(state):
    """Search Shorts published in last 48h, sorted by views. Rotate region/keyword combos."""
    global searches_used
    after = iso(now() - timedelta(hours=48))
    combos = [(r, k) for k in KEYWORDS for r in REGIONS]
    cursor = state.get("cursor", 0)
    video_ids = []
    for i in range(SEARCHES_PER_RUN):
        region, kw = combos[(cursor + i) % len(combos)]
        params = dict(part="snippet", type="video", videoDuration="short", order="viewCount",
                      publishedAfter=after, maxResults=50, regionCode=region)
        if kw:
            params["q"] = kw
        if region in EN_REGIONS:
            params["relevanceLanguage"] = "en"
        try:
            res = api("search", **params)
        except QuotaHit:
            print("[info] search quota hit, stopping discovery")
            break
        searches_used += 1
        for it in (res or {}).get("items", []):
            vid = it.get("id", {}).get("videoId")
            if vid:
                video_ids.append(vid)
    state["cursor"] = (cursor + SEARCHES_PER_RUN) % len(combos)
    print(f"[discover] {searches_used} YouTube searches -> {len(video_ids)} videos")
    return video_ids


def vet_videos(state, video_ids):
    """Check candidate videos with the cheap videos endpoint; return channels worth tracking."""
    video_ids = list(dict.fromkeys(video_ids))
    new_channels = set()
    for batch in chunks(video_ids):
        res = api("videos", part="statistics,snippet", id=",".join(batch), maxResults=50)
        for v in (res or {}).get("items", []):
            views = int(v.get("statistics", {}).get("viewCount", 0))
            cid = v["snippet"]["channelId"]
            pub = v["snippet"].get("publishedAt")
            fresh = bool(pub) and now() - parse(pub) <= timedelta(days=DISCOVER_MAX_AGE_DAYS)
            if views >= DISCOVER_MIN_VIDEO_VIEWS and fresh and cid not in state["channels"] \
                    and cid not in state["not_shorts"]:
                new_channels.add(cid)
    print(f"[vet] {len(video_ids)} candidate videos -> {len(new_channels)} new channels")
    return list(new_channels)


# ------------------------------------------------------------------ Apify boost (optional)
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "").strip()
APIFY_ACTOR = os.environ.get("APIFY_ACTOR", "streamers~youtube-scraper")
APIFY_SHORTS_PER_RUN = int(os.environ.get("APIFY_SHORTS_PER_RUN", "800"))
APIFY_QUERIES_PER_RUN = 20
APIFY_EVERY_HOURS = int(os.environ.get("APIFY_EVERY_HOURS", "6"))   # spend control: boost every 6h
APIFY_KEYWORDS = [
    "funny", "prank", "satisfying", "asmr", "food", "cooking", "street food", "mukbang", "challenge",
    "experiment", "science", "facts", "history", "story time", "reddit stories", "motivation", "fitness",
    "gym", "football", "basketball", "soccer skills", "cars", "supercar", "trucks", "animals", "dog",
    "cat", "wildlife", "fishing", "diy", "life hacks", "cleaning", "restoration", "woodworking",
    "construction", "magic trick", "dance", "music", "singing", "gaming", "minecraft", "roblox",
    "fortnite", "gta", "animation", "cartoon", "kids", "family", "couple", "skit", "comedy", "movie clips",
    "tv show clips", "celebrity", "interview", "podcast clips", "money", "business", "luxury", "travel",
    "makeup", "fashion", "hair transformation", "art", "drawing", "slime", "lego", "toys", "unboxing",
    "tech", "iphone", "ai", "survival", "military", "police", "fails", "wholesome", "baby",
]


def apify_request(method, path, body=None):
    url = "https://api.apify.com/v2/" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + APIFY_TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def apify_discover(state):
    """Scrape Shorts search results (most viewed, this week) for a rotating set of niche keywords."""
    if not APIFY_TOKEN:
        return []
    last = state.get("apify_at")
    if last and now() - parse(last) < timedelta(hours=APIFY_EVERY_HOURS) - timedelta(minutes=20) \
            and not os.environ.get("APIFY_FORCE"):
        print("[apify] skipped (ran recently)")
        return []
    cur = state.get("apify_cursor", 0)
    queries = [APIFY_KEYWORDS[(cur + i) % len(APIFY_KEYWORDS)] for i in range(APIFY_QUERIES_PER_RUN)]
    per_q = max(5, APIFY_SHORTS_PER_RUN // len(queries))
    body = {"searchQueries": queries, "maxResults": 0, "maxResultsShorts": per_q, "maxResultStreams": 0,
            "sortingOrder": "views", "dateFilter": "week"}
    try:
        run = apify_request("POST", f"acts/{APIFY_ACTOR}/runs?maxItems={APIFY_SHORTS_PER_RUN}", body)["data"]
        run_id, ds = run["id"], run["defaultDatasetId"]
        for _ in range(60):  # wait up to ~15 min
            status = apify_request("GET", f"actor-runs/{run_id}")["data"]["status"]
            if status not in ("READY", "RUNNING"):
                break
            time.sleep(15)
        else:
            apify_request("POST", f"actor-runs/{run_id}/abort")
        items = apify_request("GET", f"datasets/{ds}/items?clean=true&format=json&limit={APIFY_SHORTS_PER_RUN}")
    except Exception as e:
        print(f"[apify] failed: {e}", file=sys.stderr)
        return []
    state["apify_cursor"] = (cur + APIFY_QUERIES_PER_RUN) % len(APIFY_KEYWORDS)
    state["apify_at"] = iso(now())
    ids = []
    for it in items if isinstance(items, list) else []:
        vid = it.get("id") or ""
        url = it.get("url") or ""
        if not (len(vid) == 11) and url:
            for marker in ("/shorts/", "v=", "youtu.be/"):
                if marker in url:
                    vid = url.split(marker, 1)[1][:11]
                    break
        if len(vid) == 11:
            ids.append(vid)
    print(f"[apify] {len(items)} results ({status}) -> {len(ids)} video ids")
    return ids


# ------------------------------------------------------------------ tracking
def snapshot_channels(state, ids):
    """1 unit per 50 channels: grab total views/subs/video count and store a snapshot."""
    t = iso(now())
    for batch in chunks(ids):
        res = api("channels", part="snippet,statistics", id=",".join(batch), maxResults=50)
        for c in (res or {}).get("items", []):
            cid = c["id"]
            sn, st = c["snippet"], c.get("statistics", {})
            ch = state["channels"].setdefault(cid, {"snaps": [], "first_seen": t})
            ch.update({
                "title": sn.get("title", ""),
                "handle": sn.get("customUrl", ""),
                "thumb": (sn.get("thumbnails", {}).get("default") or {}).get("url", ""),
                "created": sn.get("publishedAt", ""),
                "country": sn.get("country", ""),
                "subs": int(st.get("subscriberCount", 0)) if not st.get("hiddenSubscriberCount") else None,
                "videos": int(st.get("videoCount", 0)),
                "views": int(st.get("viewCount", 0)),
            })
            ch["snaps"].append([t, int(st.get("viewCount", 0))])
            cutoff = now() - timedelta(days=4)
            ch["snaps"] = [s for s in ch["snaps"] if parse(s[0]) >= cutoff]


def refresh_details(state, cid):
    """Pull the channel's Shorts-only playlist (UUSH...) + stats of its latest 50 Shorts. ~2 units."""
    ch = state["channels"][cid]
    pl = "UUSH" + cid[2:]
    res = api("playlistItems", part="contentDetails", playlistId=pl, maxResults=50)
    if not res or not res.get("items"):
        ch["shorts"] = 0
        ch["detail_at"] = iso(now())
        return
    ch["shorts"] = int(res.get("pageInfo", {}).get("totalResults", len(res["items"])))
    ids = [it["contentDetails"]["videoId"] for it in res["items"]]
    vres = api("videos", part="statistics,snippet", id=",".join(ids), maxResults=50)
    vids = []
    for v in (vres or {}).get("items", []):
        vids.append({
            "id": v["id"],
            "title": v["snippet"].get("title", "")[:120],
            "views": int(v.get("statistics", {}).get("viewCount", 0)),
            "published": v["snippet"].get("publishedAt", ""),
            "lang": (v["snippet"].get("defaultAudioLanguage") or v["snippet"].get("defaultLanguage") or "").lower(),
        })
    vids.sort(key=lambda x: x["published"], reverse=True)
    cutoff = now() - timedelta(hours=48)
    ch["recent48"] = sum(v["views"] for v in vids if v["published"] and parse(v["published"]) >= cutoff)
    ch["avg"] = int(sum(v["views"] for v in vids) / len(vids)) if vids else 0
    ch["last_upload"] = vids[0]["published"] if vids else ""
    ch["top"] = sorted([v for v in vids if v["published"] and parse(v["published"]) >= now() - timedelta(days=7)]
                       or vids[:6], key=lambda x: x["views"], reverse=True)[:6]
    ch["detail_at"] = iso(now())


EN_REGIONS = {"US", "GB", "CA", "AU"}
EN_WORDS = {"the", "you", "your", "this", "that", "my", "i", "i'm", "it's", "when", "how", "what", "why", "of",
            "to", "and", "is", "it", "for", "with", "they", "we", "can", "be", "his", "she", "are", "don't", "not",
            "just", "who", "will", "never", "best", "from", "have", "has", "all", "out", "if", "at", "up", "did",
            "ever", "try", "should", "would", "every", "get", "got", "gets", "make", "made", "into", "only", "first",
            "after", "before", "these", "those", "their", "there", "where", "which", "been", "were", "because",
            "about", "them", "him", "our", "than", "then", "too", "really", "guy", "girl", "kids", "mom", "dad"}
OTHER_WORDS = {
    # Spanish
    "el", "la", "los", "las", "que", "por", "para", "con", "una", "del", "mi", "se", "lo", "cuando", "como",
    "si", "pero", "muy", "más", "mas", "y", "es", "en", "de", "le", "su", "al", "tu", "yo", "este", "esta",
    "eso", "fue", "hay", "porque", "todo", "nunca", "mejor", "así", "qué", "cómo", "mí", "también",
    # Portuguese
    "o", "os", "não", "nao", "com", "um", "uma", "do", "da", "dos", "das", "meu", "minha", "você", "voce",
    "é", "isso", "ele", "ela", "mais", "quem", "seu", "sua",
    # French
    "les", "des", "une", "un", "est", "et", "pour", "avec", "dans", "qui", "mon", "ma", "c'est", "je",
    "il", "elle", "quand", "pas", "sur", "ce", "mes",
    # German
    "der", "die", "das", "und", "ist", "nicht", "ich", "mit", "ein", "eine", "wenn", "auf", "für", "sie",
    "du", "was", "so", "zu", "den", "wie",
    # Italian
    "il", "che", "di", "per", "non", "sono", "questo", "gli", "della",
    # Indonesian / Malay
    "yang", "dan", "ini", "itu", "ke", "di", "dari", "aku", "kamu", "tidak", "ada", "saya", "sama", "bisa",
    # Turkish
    "bir", "ve", "bu", "için", "çok", "ne",
}
ACCENTS = set("áéíóúñ¿¡ãõçâêôàèìòùäöüßğışœÁÉÍÓÚÑÃÕÇÂÊÔÀÈÌÒÙÄÖÜ")


def detect_lang(ch):
    """'en', 'other' or 'unknown'. Reads the titles first (YouTube's language tags are often wrong)."""
    vids = ch.get("top", [])
    text = " ".join(v.get("title", "") for v in vids) + " " + (ch.get("title") or "")
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 8:
        latin = sum(1 for c in letters if c.isascii() or c in ACCENTS)
        if latin / len(letters) < 0.85:
            return "other"                      # Hindi, Arabic, Japanese, Cyrillic, etc.
    words = [w.strip("#!?.,:;\"'()[]{}…¿¡-").lower() for w in text.split()]
    words = [w for w in words if w]
    en = sum(1 for w in words if w in EN_WORDS)
    other = sum(1 for w in words if w in OTHER_WORDS) + min(6, sum(1 for c in text if c in ACCENTS))
    if en >= 2 and en >= 1.5 * other:
        return "en"
    if other >= 2 and other > en:
        return "other"
    # titles didn't settle it: fall back to YouTube's tags, then the channel's country
    tags = [v.get("lang", "") for v in vids if v.get("lang")]
    if tags:
        return "en" if sum(1 for t in tags if t.startswith("en")) / len(tags) >= 0.5 else "other"
    country = ch.get("country")
    if country in EN_REGIONS:
        return "en"
    if country:
        return "other"
    return "unknown"


def realtime_48h(ch):
    """Exact 48h gain from snapshots if we have >=44h of history, else estimate from fresh Shorts."""
    snaps = ch.get("snaps", [])
    if len(snaps) >= 2:
        target = now() - timedelta(hours=48)
        old = [s for s in snaps if parse(s[0]) <= target + timedelta(hours=4)]
        if old:
            base = min(old, key=lambda s: abs((parse(s[0]) - target).total_seconds()))
            hours = (parse(snaps[-1][0]) - parse(base[0])).total_seconds() / 3600
            if hours >= 44:
                gain = max(0, snaps[-1][1] - base[1])
                return int(gain * 48 / hours), "exact"
    return int(ch.get("recent48", 0)), "est"


def is_shorts_channel(ch):
    vids = ch.get("videos") or 0
    shorts = ch.get("shorts") or 0
    return vids > 0 and shorts / vids >= SHORTS_SHARE_MIN


def main():
    if not KEY:
        sys.exit("Missing YT_API_KEY environment variable.")
    state = load_state()
    t = iso(now())
    try:
        # 1. find candidates (YouTube search + optional Apify), keep channels with a fresh 100K+ Short
        candidates = discover(state) + apify_discover(state)
        new_ids = vet_videos(state, candidates)
        for cid in new_ids:
            state["channels"][cid] = {"snaps": [], "first_seen": t}

        # 2. snapshot EVERY pooled channel's total views (50 channels per unit) -> exact 48h gains
        snapshot_channels(state, list(state["channels"].keys()))
        for ch in state["channels"].values():
            ch["rt48"], ch["rt_kind"] = realtime_48h(ch)

        # 3. verify unchecked channels (Shorts-first?), hottest first, then oldest in the queue
        def is_due(ch):
            last = ch.get("detail_at")
            if not last:
                return True
            hot = ch.get("rt48", 0) >= SHOW_MIN_48H
            return hot and now() - parse(last) >= timedelta(hours=HOT_REFRESH_HOURS)
        queue = [(cid, ch) for cid, ch in state["channels"].items() if is_due(ch)]
        queue.sort(key=lambda kv: (bool(kv[1].get("detail_at")), -kv[1].get("rt48", 0), kv[1].get("first_seen", "")))
        for cid, ch in queue:
            refresh_details(state, cid)
            if not is_shorts_channel(state["channels"][cid]):
                state["not_shorts"][cid] = iso(now())
                del state["channels"][cid]
    except QuotaHit as e:
        print(f"[info] quota budget reached for this run, rest continues next run ({e})")

    # 4. final 48h numbers + prune channels that never get hot
    for cid in list(state["channels"].keys()):
        ch = state["channels"][cid]
        ch["rt48"], ch["rt_kind"] = realtime_48h(ch)
        if ch["rt48"] >= SHOW_MIN_48H:
            ch["hot_at"] = t
        last_hot = parse(ch.get("hot_at") or ch.get("first_seen", t))
        if now() - last_hot > timedelta(days=DROP_AFTER_DAYS):
            del state["channels"][cid]
    state["not_shorts"] = {k: v for k, v in state["not_shorts"].items()
                           if now() - parse(v) < timedelta(days=30)}
    save_state(state)

    out = []
    for cid, ch in state["channels"].items():
        if "shorts" not in ch or ch.get("rt48", 0) < SHOW_MIN_48H:
            continue
        out.append({
            "id": cid, "title": ch.get("title"), "handle": ch.get("handle"), "thumb": ch.get("thumb"),
            "subs": ch.get("subs"), "created": ch.get("created"), "country": ch.get("country"),
            "shorts": ch.get("shorts"), "videos": ch.get("videos"), "avg": ch.get("avg", 0),
            "rt48": ch.get("rt48", 0), "rt_kind": ch.get("rt_kind", "est"),
            "last_upload": ch.get("last_upload"), "first_seen": ch.get("first_seen"),
            "lang": detect_lang(ch),
            "top": ch.get("top", []),
        })
    out.sort(key=lambda c: c["rt48"], reverse=True)
    pending = sum(1 for ch in state["channels"].values() if "shorts" not in ch)
    os.makedirs("docs", exist_ok=True)
    with open(OUT_FILE, "w") as f:
        json.dump({"updated": t, "pool": len(state["channels"]), "channels": out}, f, separators=(",", ":"))
    print(f"[done] pool {len(state['channels'])} channels ({pending} awaiting check) | showing {len(out)} at 1M+/48h"
          f" | units {units_used} | searches {searches_used}")


if __name__ == "__main__":
    main()
