"""Local smoke test for ads_core (no Apify runtime, direct connection).

Pass 1 on a real advertiser must deliver baseline ads; pass 2 with the
same state must deliver 0. NOTE: locally this runs without proxy
rotation, so it stays well inside one IP's call budget by design
(1 advertiser x 1 region x 1 page).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

from ads_core import process_targets  # noqa: E402


def main():
    state = {}

    def state_get(key):
        return state.get(key, {})

    def state_set(key, value):
        state[key] = value

    opts = {
        "advertisers": ["nike.com"],
        "regions": ["US"],
        "onlyNewAds": True,
        "ocrImageAds": True,
        "maxAdsPerTarget": 40,
    }

    rows1, stats1 = process_targets(opts["advertisers"], opts, state_get,
                                    state_set, "local-1", print)
    print("pass1 stats:", stats1)
    assert stats1["feedsChecked"] == 1, stats1
    assert stats1["adsDelivered"] > 0, stats1
    with_text = sum(1 for r in rows1 if r["adText"])
    print(f"pass1: {len(rows1)} ads, {with_text} with recovered text")
    print("sample row:", {k: rows1[0][k] for k in
                           ("advertiserName", "format", "firstShown",
                            "lastShown", "adTextSource")})

    rows2, stats2 = process_targets(opts["advertisers"], opts, state_get,
                                    state_set, "local-2", print)
    print("pass2 stats:", stats2)
    assert stats2["adsDelivered"] == 0, \
        f"delta pass must deliver 0, got {stats2['adsDelivered']}"
    print("OK: baseline + delta(0) verified.")


if __name__ == "__main__":
    main()
