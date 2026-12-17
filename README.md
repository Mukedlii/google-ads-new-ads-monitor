# Google Ads Transparency Monitor — Only New Ads, With Ad Text (OCR)

**▶ Run it on Apify: https://apify.com/mukedlii/google-ads-new-ads-monitor**


**Competitor ad tracking has two dirty secrets: most tools hand you the same ads again on every run, and most Search ads come back as metadata only — because Google stores them as screenshots.** This Actor fixes both. It watches your competitors in Google's Ads Transparency Center and, on scheduled runs, delivers **only the ads that are new** since the last run. And it recovers the actual ad text: from the creative bundle when the text is embedded, and by **confidence-gated OCR** when the ad exists only as an image. No login, no Google account, datacenter proxies only.

## What it does

| Input | Output |
| --- | --- |
| Advertiser domains (`nike.com`) or advertiser IDs (`AR...`) × regions | One row per new ad: advertiser, format, first/last shown, display domain, landing page, image/video preview, Transparency Center link |
| Text embedded in the creative | `adText` with `adTextSource: "bundle"` |
| Image-only creatives | OCR with Tesseract; text is delivered with `adTextSource: "ocr"` **only at 80%+ mean word confidence** — below the gate you get the ad without text, never charged-for garbage (a rival tool was caught charging users for CSS font names as "ad copy") |
| `onlyNewAds` on (default) + a schedule | A clean new-ads feed: run 1 is the baseline, later runs contain only genuinely new creatives |

## Pricing

Pay per event, platform usage included in the event prices:

- **Ad delivered: $0.0015** — $1.50 per 1,000 ads (the category leader charges $1.90/1,000 on its free-plan tier)
- **Ad text recovered by OCR: $0.003** — charged only when OCR passes the 80% confidence gate
- **Advertiser feed checked: $0.005** — once per advertiser × region successfully read, so a scheduled run with no new ads still costs just half a cent per feed
- Already-seen ads and feeds that cannot be read are **never charged**

**Worked example:** watching 5 competitors in 3 regions, daily: 15 feed checks ($0.075) + ~60 new ads/day ($0.09) + OCR text on ~half of them ($0.09) ≈ **$0.26 per day of competitor ad intelligence**.

## Input

```json
{
  "advertisers": ["nike.com", "shopify.com"],
  "regions": ["US", "GB", "DE"],
  "onlyNewAds": true,
  "ocrImageAds": true,
  "maxAdsPerTarget": 200,
  "useProxy": true
}
```

| Field | Description |
| --- | --- |
| `advertisers` | Advertiser domains or `AR...` advertiser IDs. Domains resolve automatically. |
| `regions` | ISO alpha-2 country codes. Each advertiser is checked in each region. |
| `onlyNewAds` | Delta mode (default on): only ads not delivered by a previous run of the same advertiser × region. The first run emits the full baseline. |
| `ocrImageAds` | OCR image creatives for their text (80%+ confidence gate). Adds ~1s per image ad. |
| `maxAdsPerTarget` | Cap on ads read per advertiser × region per run (default 200). |
| `useProxy` | Rotate Apify datacenter proxy sessions every 8 RPC calls — Google enforces a per-IP budget on these endpoints. Keep on for scheduled monitoring. |

## Output

One row per ad: `advertiserId`, `advertiserName`, `target`, `adId`, `format` (`TEXT` / `IMAGE` / `VIDEO`), `formatCode`, `region`, `firstShown`, `lastShown`, `displayDomain`, `landingPageUrl`, `imageUrl`, `videoUrl`, `adText`, `adTextSource` (`bundle` / `ocr` / `none`), `detailUrl`, `isNew`, `fetchedAt`, `runId`.

## Notes

- Data comes from the Ads Transparency Center's public, anonymous RPC endpoints — the same data the website itself loads. No cookies, no sign-in, no residential proxies: datacenter proxy sessions rotate every 8 calls with backoff, which is what keeps collection inside Google's per-IP budget. If the shared proxy pool is temporarily bounced, the run automatically falls back to a direct connection rather than delivering nothing.
- Per-ad region lists and creative variations normally sit behind a sign-in-only endpoint; this Actor instead checks each region separately, which yields the same coverage anonymously.
- Delta state is kept per advertiser × region in a named key-value store.
