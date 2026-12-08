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
DISCOVER_MIN_VIDEO_VIEWS = 1_000_000   # a Short must have 1M+ views in <48h to put its channel on radar
SHORTS_SHARE_MIN = 0.6                 # 60%+ of uploads must be Shorts to count as a Shorts channel
DETAIL_REFRESH_HOURS = 12              # full refresh of a channel's recent Shorts (costs ~2 units)
DROP_AFTER_DAYS = 7                    # stop tracking channels that haven't been hot for a week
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

    video_ids = list(dict.fromkeys(video_ids))
    new_channels = set()
    for batch in chunks(video_ids):
        res = api("videos", part="statistics,snippet", id=",".join(batch), maxResults=50)
        for v in (res or {}).get("items", []):
            views = int(v.get("statistics", {}).get("viewCount", 0))
            cid = v["snippet"]["channelId"]
            if views >= DISCOVER_MIN_VIDEO_VIEWS and cid not in state["channels"] \
                    and cid not in state["not_shorts"]:
                new_channels.add(cid)
    print(f"[discover] {searches_used} searches, {len(video_ids)} videos, {len(new_channels)} new channels")
    return list(new_channels)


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
EN_WORDS = {"the", "you", "your", "this", "that", "my", "i", "me", "when", "how", "what", "why", "of", "to",
            "and", "is", "it", "for", "in", "with", "on", "he", "she", "they", "we", "can", "be", "was",
            "his", "her", "a", "an", "are", "do", "don't", "not", "just", "who", "will", "never", "best"}


def detect_lang(ch):
    """'en', 'other' or 'unknown'. Uses YouTube's audio-language tags first, then reads the titles."""
    vids = ch.get("top", [])
    tags = [v.get("lang", "") for v in vids if v.get("lang")]
    if tags:
        en = sum(1 for t in tags if t.startswith("en"))
        return "en" if en / len(tags) >= 0.5 else "other"
    text = " ".join(v.get("title", "") for v in vids) + " " + (ch.get("title") or "")
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 8:
        return "unknown"
    latin = sum(1 for c in letters if c.isascii())
    if latin / len(letters) < 0.85:
        return "other"
    words = [w.strip("#!?.,:;\"'()").lower() for w in text.split()]
    hits = sum(1 for w in words if w in EN_WORDS)
    if hits >= 2 or (words and hits / len(words) >= 0.08):
        return "en"
    if ch.get("country") in EN_REGIONS:
        return "en"
    return "other" if len(words) >= 6 else "unknown"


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
    try:
        new_ids = discover(state)
        snapshot_channels(state, new_ids + list(state["channels"].keys()))

        # new channels: details now, then drop the ones that aren't Shorts-first
        for cid in new_ids:
            if cid in state["channels"]:
                refresh_details(state, cid)
                if not is_shorts_channel(state["channels"][cid]):
                    state["not_shorts"][cid] = iso(now())
                    del state["channels"][cid]

        # existing channels: refresh the stale ones, hottest first
        def staleness(item):
            cid, ch = item
            return ch.get("detail_at", "")
        for cid, ch in sorted(state["channels"].items(), key=staleness):
            last = ch.get("detail_at")
            if not last or now() - parse(last) >= timedelta(hours=DETAIL_REFRESH_HOURS):
                refresh_details(state, cid)
    except QuotaHit as e:
        print(f"[info] stopped early: {e}")

    # compute realtime + prune cold channels
    t = iso(now())
    for cid in list(state["channels"].keys()):
        ch = state["channels"][cid]
        rt, kind = realtime_48h(ch)
        ch["rt48"], ch["rt_kind"] = rt, kind
        if rt >= HOT_48H:
            ch["hot_at"] = t
        last_hot = parse(ch.get("hot_at") or ch.get("first_seen", t))
        if now() - last_hot > timedelta(days=DROP_AFTER_DAYS):
            del state["channels"][cid]
    # keep the not-shorts blocklist from growing forever
    state["not_shorts"] = {k: v for k, v in state["not_shorts"].items()
                           if now() - parse(v) < timedelta(days=30)}

    save_state(state)

    out = []
    for cid, ch in state["channels"].items():
        if "shorts" not in ch:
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
    os.makedirs("docs", exist_ok=True)
    with open(OUT_FILE, "w") as f:
        json.dump({"updated": t, "channels": out}, f, separators=(",", ":"))
    print(f"[done] tracking {len(state['channels'])} channels | units used {units_used} | searches {searches_used}")


if __name__ == "__main__":
    main()
