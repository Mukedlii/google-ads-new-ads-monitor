"""Core logic for the Google Ads Transparency Monitor Actor.

Talks to the Ads Transparency Center's anonymous RPC endpoints
(SearchService/SearchSuggestions and SearchService/SearchCreatives —
protobuf-style JSON, no login, no cookies). Google enforces a per-IP
call budget, so requests go through Apify datacenter proxy sessions
that rotate every few calls, with backoff + rotation on a block
(302 -> google.com/sorry, 403, 429, 503). No residential proxies.

Ad text recovery:
- creatives served as a content.js bundle (displayads-formats) are
  un-escaped and the embedded HTML is reduced to plain text;
- image creatives (simgad previews) go through Tesseract OCR with a
  confidence gate: text is only delivered (and charged) when the mean
  word confidence is at least 80 — below that the ad ships without text
  instead of shipping garbage.

Delta state (creative IDs already delivered per target + region) lives
in a named key-value store, so scheduled runs deliver only new ads.
"""
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from io import BytesIO

import requests

RPC = "https://adstransparency.google.com/anji/_/rpc/"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36"}

# ISO 3166-1 numeric codes; the RPC wants 2000 + numeric.
ISO_NUMERIC = {
    "US": 840, "GB": 826, "DE": 276, "FR": 250, "HU": 348, "AT": 40,
    "CH": 756, "NL": 528, "BE": 56, "ES": 724, "IT": 380, "PT": 620,
    "PL": 616, "CZ": 203, "SK": 703, "RO": 642, "BG": 100, "HR": 191,
    "SI": 705, "SE": 752, "NO": 578, "DK": 208, "FI": 246, "IE": 372,
    "GR": 300, "TR": 792, "UA": 804, "RU": 643, "CA": 124, "MX": 484,
    "BR": 76, "AR": 32, "CL": 152, "CO": 170, "PE": 604, "AU": 36,
    "NZ": 554, "JP": 392, "KR": 410, "IN": 356, "ID": 360, "SG": 702,
    "MY": 458, "TH": 764, "VN": 704, "PH": 608, "AE": 784, "SA": 682,
    "IL": 376, "EG": 818, "ZA": 710, "NG": 566, "KE": 404,
}

ROTATE_EVERY = 8
OCR_MIN_CONFIDENCE = 80.0
SEEN_CAP = 5000


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def region_code(alpha2):
    n = ISO_NUMERIC.get((alpha2 or "US").upper())
    return 2000 + n if n else None


def state_key(target, region):
    raw = f"{target}|{region}"
    return "ads_" + hashlib.sha256(raw.encode()).hexdigest()[:24]


class RpcClient:
    """RPC client with datacenter-proxy session rotation."""

    def __init__(self, proxy_url_for_session=None, log=print):
        self.proxy_url_for_session = proxy_url_for_session
        self.log = log
        self.session_no = 0
        self.calls = 0
        self.blocks = 0
        self.rotations = 0
        self.calls_since_rotate = 0

    def _proxies(self):
        if not self.proxy_url_for_session:
            return None
        url = self.proxy_url_for_session(self.session_no)
        return {"http": url, "https": url} if url else None

    def _rotate(self):
        self.session_no += 1
        self.rotations += 1
        self.calls_since_rotate = 0

    def rpc(self, method, payload):
        delay = 2
        for _attempt in range(4):
            if self.proxy_url_for_session and \
                    self.calls_since_rotate >= ROTATE_EVERY:
                self._rotate()
            self.calls += 1
            self.calls_since_rotate += 1
            try:
                r = requests.post(
                    RPC + method + "?authuser=",
                    data={"f.req": json.dumps(payload, separators=(",", ":"))},
                    headers=UA, proxies=self._proxies(), timeout=30,
                    allow_redirects=False)
            except requests.RequestException as exc:
                self.log(f"RPC {method} network error: {exc}")
                if self.proxy_url_for_session:
                    self._rotate()
                time.sleep(delay)
                delay *= 2
                continue
            blocked = (r.status_code in (301, 302)
                       and "sorry" in r.headers.get("location", "")) \
                or r.status_code in (403, 429, 503)
            if blocked:
                self.blocks += 1
                if self.proxy_url_for_session:
                    self._rotate()
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code != 200:
                self.log(f"RPC {method} unexpected HTTP {r.status_code}")
                return None
            try:
                return r.json()
            except ValueError:
                self.log(f"RPC {method} returned non-JSON")
                return None
        self.log(f"RPC {method} gave up after retries (blocked)")
        return None

    def get(self, url):
        """Plain GET (preview bundles / images) through the same proxy."""
        try:
            r = requests.get(url, headers=UA, proxies=self._proxies(),
                             timeout=25)
            return r if r.status_code == 200 else None
        except requests.RequestException:
            return None


def suggestions(client, query, limit=10):
    data = client.rpc("SearchService/SearchSuggestions",
                      {"1": query, "2": limit, "3": limit, "5": {"1": 1}})
    out = []
    if not data:
        return out
    for item in data.get("1") or []:
        adv = item.get("1") if isinstance(item, dict) else None
        if isinstance(adv, dict):
            out.append({"name": adv.get("1"), "advertiserId": adv.get("2"),
                        "country": adv.get("3"),
                        "verified": adv.get("5")})
    return out


def creatives_payload(target, region, cursor=None, page_size=40):
    filt = {"8": [region]}
    if target.startswith("AR"):
        filt["13"] = {"1": [target]}
    else:
        filt["12"] = {"1": target, "2": True}
    payload = {"2": page_size, "3": filt,
               "7": {"1": 1, "2": 0, "3": region}}
    if cursor:
        payload["4"] = cursor
    return payload


_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")


def _find_urls(obj, out):
    """Collect every URL anywhere in the creative preview structure,
    including URLs embedded inside HTML snippet strings."""
    if isinstance(obj, str):
        out.extend(_URL_RE.findall(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            _find_urls(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _find_urls(v, out)


_HEX = re.compile(r"\\x([0-9a-fA-F]{2})")
_UNI = re.compile(r"\\u([0-9a-fA-F]{4})")
_TAG = re.compile(r"<[^>]+>")
_FONT_GARBAGE = re.compile(
    r"^(google sans|roboto|arial|helvetica|sans-serif|serif|monospace)"
    r"[\w\s,.-]*$", re.I)


def _unescape(js):
    out = _HEX.sub(lambda m: chr(int(m.group(1), 16)), js)
    out = _UNI.sub(lambda m: chr(int(m.group(1), 16)), out)
    return out.replace("\\/", "/")


def extract_text_from_bundle(bundle_text):
    """Return (text, landing_url, image_url) from a content.js bundle."""
    html = _unescape(bundle_text)
    landing = None
    for href in re.findall(r'href=["\'](https?://[^"\']+)', html):
        if "google" not in href and "gstatic" not in href:
            landing = href
            break
    image_url = None
    m = re.search(r'src=["\'](https?://[^"\']*simgad[^"\']*)', html)
    if m:
        image_url = m.group(1)
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html,
                  flags=re.S | re.I)
    text = _TAG.sub(" ", body)
    text = re.sub(r"&[a-z]+;", " ", text)
    text = " ".join(text.split())
    # Drop CSS font-name garbage and template placeholders.
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    kept = [p for p in parts
            if not _FONT_GARBAGE.match(p) and "[" not in p and "]" not in p]
    text = " ".join(kept).strip()
    return (text[:600] if len(text) >= 10 else None), landing, image_url


def ocr_image(client, url, log):
    """OCR an image creative. Returns (text, mean_confidence) or
    (None, 0.0) when the confidence gate is not met."""
    try:
        from PIL import Image, ImageOps
        import pytesseract
        from pytesseract import Output
    except ImportError:
        return None, 0.0
    r = client.get(url)
    if r is None:
        return None, 0.0
    try:
        img = Image.open(BytesIO(r.content)).convert("L")
    except Exception:  # noqa: BLE001
        return None, 0.0
    if img.width < 600:
        img = img.resize((img.width * 2, img.height * 2))
    img = ImageOps.autocontrast(img)
    try:
        data = pytesseract.image_to_data(img, lang="eng", config="--psm 6",
                                         output_type=Output.DICT)
    except Exception as exc:  # noqa: BLE001
        log(f"OCR failed: {exc}")
        return None, 0.0
    words = [(w, float(c)) for w, c in zip(data["text"], data["conf"])
             if w.strip() and float(c) >= 0]
    if not words:
        return None, 0.0
    mean_conf = sum(c for _, c in words) / len(words)
    text = " ".join(w for w, _ in words)
    if mean_conf >= OCR_MIN_CONFIDENCE and len(text) >= 10:
        return text[:600], round(mean_conf, 1)
    return None, round(mean_conf, 1)


def _epoch_to_iso(node):
    if isinstance(node, dict) and node.get("1"):
        try:
            return datetime.fromtimestamp(
                int(node["1"]), tz=timezone.utc).date().isoformat()
        except (ValueError, OSError):
            return None
    return None


def parse_creative(cr, region_alpha):
    urls = []
    _find_urls(cr.get("3") or {}, urls)
    bundle_url = next((u for u in urls if "content.js" in u), None)
    image_url = next((u for u in urls
                      if "simgad" in u or re.search(r"\.(png|jpe?g)(\?|$)", u)),
                     None)
    video_url = next((u for u in urls if "youtube" in u), None)
    fmt_code = cr.get("4")
    if image_url:
        fmt = "IMAGE"
    elif video_url:
        fmt = "VIDEO"
    elif bundle_url:
        fmt = "TEXT"
    else:
        fmt = "UNKNOWN"
    return {
        "advertiserId": cr.get("1"),
        "adId": cr.get("2"),
        "advertiserName": cr.get("12"),
        "format": fmt,
        "formatCode": fmt_code,
        "displayDomain": cr.get("14"),
        "firstShown": _epoch_to_iso(cr.get("6")),
        "lastShown": _epoch_to_iso(cr.get("7")),
        "bundleUrl": bundle_url,
        "imageUrl": image_url,
        "videoUrl": video_url,
        "region": region_alpha,
    }


def _collect_feed(client, target, code, max_ads):
    """Paginate one advertiser x region feed. Returns (creatives, ok)."""
    collected = []
    cursor = None
    feed_ok = False
    while len(collected) < max_ads:
        data = client.rpc(
            "SearchService/SearchCreatives",
            creatives_payload(target, code, cursor,
                              page_size=min(40, max_ads - len(collected))))
        if data is None:
            break
        feed_ok = True
        batch = data.get("1") or []
        collected.extend(batch)
        cursor = data.get("2")
        if not cursor or not batch:
            break
    return collected, feed_ok


def process_targets(targets, opts, state_get, state_set, run_id, log,
                    proxy_url_for_session=None):
    """Returns (rows, stats)."""
    client = RpcClient(proxy_url_for_session, log)
    regions = [r.upper() for r in (opts.get("regions") or ["US"])]
    only_new = opts.get("onlyNewAds", True)
    do_ocr = opts.get("ocrImageAds", True)
    max_ads = int(opts.get("maxAdsPerTarget", 200))
    fetched_at = now_iso()
    rows = []
    stats = {"rpcCalls": 0, "blocks": 0, "rotations": 0,
             "feedsChecked": 0, "feedsFailed": 0, "adsSeen": 0,
             "adsDelivered": 0, "ocrDelivered": 0, "ocrAttempted": 0}

    for target in targets:
        target = (target or "").strip()
        if not target:
            continue
        adv_name_hint = None
        if not target.startswith("AR"):
            sug = suggestions(client, target, limit=3)
            if sug:
                adv_name_hint = sug[0].get("name")

        for region_alpha in regions:
            code = region_code(region_alpha)
            if code is None:
                log(f"Unknown region code: {region_alpha}")
                continue
            key = state_key(target, region_alpha)
            state = state_get(key) or {}
            seen = set(state.get("seen") or [])

            collected, feed_ok = _collect_feed(client, target, code,
                                               max_ads)
            if not feed_ok and client.proxy_url_for_session:
                # The shared datacenter pool can be bounced wholesale
                # after heavy use; fall back to a direct connection for
                # the rest of the run instead of delivering nothing.
                log("Proxy path failed for this feed; falling back to "
                    "direct connection for the rest of the run.")
                client.proxy_url_for_session = None
                collected, feed_ok = _collect_feed(client, target, code,
                                                   max_ads)
            if not feed_ok:
                stats["feedsFailed"] += 1
                log(f"{target} {region_alpha}: feed could not be read")
                continue
            stats["feedsChecked"] += 1
            stats["adsSeen"] += len(collected)

            delivered_ids = []
            for cr in collected:
                parsed = parse_creative(cr, region_alpha)
                ad_id = parsed["adId"]
                if not ad_id:
                    continue
                if only_new and ad_id in seen:
                    continue
                delivered_ids.append(ad_id)

                ad_text, ad_text_source, landing = None, "none", None
                image_url = parsed["imageUrl"]
                if parsed["bundleUrl"]:
                    r = client.get(parsed["bundleUrl"])
                    if r is not None:
                        ad_text, landing, bundle_img = \
                            extract_text_from_bundle(r.text)
                        if ad_text:
                            ad_text_source = "bundle"
                        if bundle_img and not image_url:
                            image_url = bundle_img
                if image_url and parsed["format"] == "TEXT":
                    parsed["format"] = "IMAGE"
                if ad_text is None and do_ocr and image_url:
                    stats["ocrAttempted"] += 1
                    ocr_text, conf = ocr_image(client, image_url, log)
                    if ocr_text:
                        ad_text, ad_text_source = ocr_text, "ocr"
                        stats["ocrDelivered"] += 1
                parsed["imageUrl"] = image_url

                rows.append({
                    "advertiserId": parsed["advertiserId"],
                    "advertiserName": parsed["advertiserName"] or adv_name_hint,
                    "target": target,
                    "adId": ad_id,
                    "format": parsed["format"],
                    "formatCode": parsed["formatCode"],
                    "region": region_alpha,
                    "firstShown": parsed["firstShown"],
                    "lastShown": parsed["lastShown"],
                    "displayDomain": parsed["displayDomain"],
                    "landingPageUrl": landing,
                    "imageUrl": parsed["imageUrl"],
                    "videoUrl": parsed["videoUrl"],
                    "adText": ad_text,
                    "adTextSource": ad_text_source,
                    "detailUrl": (
                        f"https://adstransparency.google.com/advertiser/"
                        f"{parsed['advertiserId']}/creative/{ad_id}"
                        if parsed["advertiserId"] else None),
                    "isNew": True if only_new else (ad_id not in seen),
                    "fetchedAt": fetched_at,
                    "runId": run_id,
                })
                stats["adsDelivered"] += 1

            merged = list(dict.fromkeys(delivered_ids + list(seen)))[:SEEN_CAP]
            state_set(key, {"seen": merged, "updatedAt": fetched_at})
            log(f"{target} {region_alpha}: {len(collected)} ads read, "
                f"{len(delivered_ids)} delivered.")

    stats["rpcCalls"] = client.calls
    stats["blocks"] = client.blocks
    stats["rotations"] = client.rotations
    return rows, stats
