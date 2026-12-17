"""Google Ads Transparency Monitor (Apify Actor).

Watches named advertisers in Google's Ads Transparency Center through
its anonymous RPC endpoints and delivers only ads first seen since the
previous run. Ad text is recovered from the creative bundle where
possible, and from image creatives by confidence-gated OCR. Requests
rotate Apify datacenter proxy sessions every few calls (Google enforces
a per-IP budget); no residential proxies, no login.

Pricing (pay-per-event): "ad" $0.0015 per delivered ad, "ocr-text"
$0.003 per ad whose text was recovered by OCR, "advertiser-check"
$0.005 per advertiser x region feed successfully read. Already-seen
ads and unreadable feeds are never charged.
"""
import os
import sys
from urllib.parse import urlparse, parse_qs, unquote

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from apify import Actor  # noqa: E402

from ads_core import process_targets, state_key  # noqa: E402

STORE_NAME = "google-ads-monitor-state"


def _session_url_factory(proxy_info, prefix):
    """Build a synchronous session->URL factory from one ProxyInfo.

    Apify proxy usernames carry the session as 'session-<id>'; swapping
    the id yields a fresh exit IP (datacenter group unchanged). The
    prefix is randomised per run: session IDs are sticky, so reusing
    the same ones across runs would restart on IPs that a previous
    heavy run may have burned.
    """
    if proxy_info is None:
        return None
    parsed = urlparse(proxy_info.url)
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    host = parsed.hostname
    port = parsed.port or 8000
    if "session-" not in username:
        return lambda _n: proxy_info.url

    def factory(n):
        user = username.split("session-")[0] + f"session-{prefix}{n}"
        return f"http://{user}:{password}@{host}:{port}"

    return factory


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}

        opts = {
            "advertisers": actor_input.get("advertisers") or [],
            "regions": actor_input.get("regions") or ["US"],
            "onlyNewAds": actor_input.get("onlyNewAds", True),
            "ocrImageAds": actor_input.get("ocrImageAds", True),
            "maxAdsPerTarget": actor_input.get("maxAdsPerTarget", 200),
            "useProxy": actor_input.get("useProxy", True),
        }

        if not opts["advertisers"]:
            await Actor.fail(
                status_message="Nothing to fetch: provide at least one "
                               "advertiser domain (e.g. 'nike.com') or "
                               "advertiser ID ('AR...') in 'advertisers'.")
            return

        proxy_factory = None
        if opts["useProxy"]:
            try:
                import random
                import string
                prefix = "ads" + "".join(
                    random.choices(string.ascii_lowercase + string.digits,
                                   k=8))
                pc = await Actor.create_proxy_configuration()
                info = await pc.new_proxy_info(prefix + "0")
                proxy_factory = _session_url_factory(info, prefix)
                Actor.log.info("Apify datacenter proxy sessions enabled "
                               "(rotation every 8 RPC calls).")
            except Exception as exc:  # noqa: BLE001
                Actor.log.warning(
                    f"Proxy setup failed ({exc}); continuing direct.")

        # A NAMED store is essential: Apify gives every run a fresh
        # default KV store, so delta state would never carry over.
        store = await Actor.open_key_value_store(name=STORE_NAME)
        state_cache = {}
        pending_sets = {}

        for target in opts["advertisers"]:
            for region in opts["regions"]:
                key = state_key(target.strip(), region.upper())
                if key not in state_cache:
                    state_cache[key] = await store.get_value(key) or {}

        def state_get(key):
            return pending_sets.get(key, state_cache.get(key, {}))

        def state_set(key, value):
            pending_sets[key] = value

        run_id = os.environ.get("APIFY_ACTOR_RUN_ID", "local")
        rows, stats = process_targets(
            opts["advertisers"], opts, state_get, state_set, run_id,
            log=lambda m: Actor.log.info(m),
            proxy_url_for_session=proxy_factory)

        for key, value in pending_sets.items():
            await store.set_value(key, value)

        for row in rows:
            await Actor.push_data(row)

        Actor.log.info(
            f"Done: RPC calls={stats['rpcCalls']}, "
            f"blocks={stats['blocks']}, rotations={stats['rotations']}, "
            f"feeds checked={stats['feedsChecked']}, "
            f"failed={stats['feedsFailed']}, "
            f"ads seen={stats['adsSeen']}, "
            f"delivered={stats['adsDelivered']}, "
            f"OCR delivered={stats['ocrDelivered']}/"
            f"{stats['ocrAttempted']}.")

        # Pay-per-event charging (best-effort).
        if stats["adsDelivered"]:
            try:
                await Actor.charge(event_name="ad",
                                   count=stats["adsDelivered"])
                Actor.log.info(
                    f"Charged {stats['adsDelivered']} x 'ad' event.")
            except Exception as exc:  # noqa: BLE001
                Actor.log.warning(f"'ad' charge skipped: {exc}")
        if stats["ocrDelivered"]:
            try:
                await Actor.charge(event_name="ocr-text",
                                   count=stats["ocrDelivered"])
                Actor.log.info(
                    f"Charged {stats['ocrDelivered']} x 'ocr-text' event.")
            except Exception as exc:  # noqa: BLE001
                Actor.log.warning(f"'ocr-text' charge skipped: {exc}")
        if stats["feedsChecked"]:
            try:
                await Actor.charge(event_name="advertiser-check",
                                   count=stats["feedsChecked"])
                Actor.log.info(
                    f"Charged {stats['feedsChecked']} x "
                    f"'advertiser-check' event.")
            except Exception as exc:  # noqa: BLE001
                Actor.log.warning(f"'advertiser-check' charge skipped: {exc}")
