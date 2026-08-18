# Analysis Log

---

## 2026-05-13 — Shareholder Decrease % vs Forward Returns (Calendar Quarter Windows)

**Script:** `research_sh_decrease_vs_returns.py`
**Output:** `outputs/sh_decrease_vs_returns.png`, `outputs/sh_decrease_vs_returns.csv`

Tested whether industry-level shareholder decrease % (fraction of stocks with declining `total_shareholders`) predicts forward returns. Used straight calendar quarter end dates as window boundaries (e.g. Sep-2024 signal → Q0: Sep30→Dec31, Q1: Dec31→Mar31, etc.). Tested lookbacks of 4Q / 6Q / 8Q / 12Q.

**Key findings:**

| Lookback | Signal strength | Best window |
|----------|----------------|-------------|
| 4Q | Weak / inverted short-term | Q4 (r=+0.11) |
| 6Q | Weak | Q4 (r=+0.09) |
| 8Q | Moderate | Q3-Q4 (r=+0.11-0.11) |
| **12Q** | **Strong** | **Q3 (r=+0.23)** |

**12Q lookback, mean return by decrease quartile:**
- Low-decrease (0–33%): 7→8→7→6→5% declining from Q0 to Q4
- Hi-decrease (67–100%): 12→15→17→**19**→16% — monotonically rising through Q3

**Median also strong (not outlier-driven):**
- Hi-decrease: 8.3% → 12.3% → 14.9% → 14.9% → 12.3% across Q0–Q4

**Interpretation:**
- 4Q lookback: High-decrease = mid-deterioration → underperforms immediately (Q0 median -0.3%)
- 12Q lookback: 3 years of sustained outflow → contrarian signal, outperforms from Q0 onward with widening spread over 9–12 months
- Signal is structural, not noise — holds in median across both mean and median

---

## 2026-05-13 — CS15 May 2026 Rebalance

Ran CS15 with both `top_1000` and `nifty_500` benchmarks through 2026-05-15.
- Both select 13–14 stocks at ~6.6% each with 7–15% cash
- May rebalance fires correctly (end_date extended to 2026-05-15)
- Fixed portfolio weight display (denominator now includes cash)
- Exported `outputs/may2026_rebalance_universe.xlsx` with 1,000 stocks and 14 columns

---

## 2026-05-13 — Data Update (Safe-Append Fix)

Fixed `scripts/fix_safe_append.py` groupby NaN bug:
- Replaced `groupby('isin').apply()` with vectorized `new_df['isin'].map(existing_last)`
- Removed `drop_duplicates` that was silently removing all new rows
- Result: 4,405/4,463 ISINs updated through 2026-05-12; 58 remaining are likely delisted

---

## 2026-08-18 — Data Update to 2026-08-17 (Dhan) + rate-limit / comparison fixes

Updated `price_data.parquet` 2026-05-13 → 2026-08-17 and `indices_data.parquet`
(all 9 NIFTY indices). Backup written to `database/price_data_backup_2026-08-18.parquet`.

**Result:** 7,302,459 → 7,545,238 rows (+242,779). 4,463 ISINs before and after.
0 null closes, 0 duplicate (isin, date, exchange).

| bucket | count |
|---|---|
| safe-append | 3,754 |
| ratio-adjust (clean split/bonus) | 26 |
| full-refetch (odd ratio) | 14 |
| no Dhan data (skipped) | 35 |

**Three bugs found and fixed — the first run's classification was wrong:**

1. `compare_prices_dhan.py` picked the Dhan price with `dhan_nse.combine_first(dhan_bse)`
   regardless of which exchange the stored row came from. When an NSE fetch failed it
   compared stored-NSE against BSE, turning normal 0.1–2% spread into a fake corporate
   action — **114 of 148 flags were spurious**. Now matched exchange-to-exchange, with a
   3% tolerance when a cross-exchange fallback is unavoidable.

2. **Dhan throttles by refusing connections, not by returning HTTP 429.** Calibration at
   `retries=0` measured raw success of 98% @ 4 rps, 75% @ 6, 47% @ 10 — with *zero* 429s;
   failures surface as urllib3 `RetryError`. The old `status_forcelist=[429, ...]` was
   waiting for a status that never arrives, so ~25% of requests silently evaporated while
   the progress counter looked healthy. Added a global token-bucket limiter
   (`dhan_config.set_rate_limit`); runs now use `--rps 3 --workers 4` → 0.2% failures.

3. `update_price_data.py` still had the `groupby().apply()` row-dropping bug that
   `fix_safe_append.py` was written to work around in May (see 2026-05-13 entry). Ported
   the vectorized fix so the workaround script is no longer needed.

**Why this mattered:** flagged stocks have their stored history dropped from `base`
*before* replacement rows arrive, so the 114 false flags would have deleted ~9 years of
history for those stocks — surfacing only later as subtly wrong CS15 backtests.

**Also changed:**
- Credentials moved from hardcoded literals into a gitignored `.env` (`.env.example` committed).
  `require_credentials()` refuses to run on an expired token; `preflight()` makes one canary
  request so an entitlement failure (DH-902) is an immediate error rather than "0 rows fetched"
  across 4,463 stocks.
- Ratio-adjust now scales historic **volume by 1/r** alongside OHLC×r. Without it
  `traded_val = close × volume` was understated by exactly `r` for the 26 adjusted stocks,
  distorting the 0.005% liquidity floor in `data_handler`.
- `update_price_data.py` gained `--dry-run`, an automatic pre-write backup, a guard that keeps
  stored history when a refetch returns empty, and a regression check that refuses to write if
  any ISIN vanishes or loses rows.
- All three scripts take `--from-date`/`--to-date` instead of hardcoded constants; UTF-8 forced
  on stdout (the cp1252 Windows console crashed on the `→`/`—` in existing print statements).

**Still stale:** `benchmarks/Benchmark_1000_equalWeight.parquet` ends 2026-05-11. It is CS15's
default RSNP benchmark and is rebuilt by `run_benchmark_top1000_frictionless.py`, which has
`end_date` and its dated output filename hardcoded to 2026-05-13. Not regenerated — see note below.

---

## 2026-08-18 — Shareholding Data: Jun-2026 Scrape + Mar-2026 Top-Up (Screener)

Database ended at Mar-2026; pulled the missing **Jun-2026** quarter from screener.in and
re-checked the Mar-2026 gaps at the same time.

**Result:** `shareholding_patterns.parquet` 148,135 → 152,186 rows.
- Jun-2026: **4,009 new rows** (`data_source = Screener`), all with a shareholder count.
- Mar-2026: **+42 new rows, 102 rows repaired** → 4,413 → 4,455.
- Backup of the pre-merge file: `database/shareholding_patterns_backup_2026-08-18.parquet`.

**`scripts/scrape_screener_shp.py` generalized.** It had `target_quarters` hardcoded to
`['Dec 2025','Mar 2026']` and wrote every quarter into one shared `screener_shp_fixes.csv`,
so re-running re-applied old quarters. Now takes `--quarter`, `--build-input` (work list
generated from `master_identifiers` minus stocks already holding that quarter), a per-quarter
`--out`, and `--apply` / `--no-apply`. Workers reuse one session per thread.

```
python scripts/scrape_screener_shp.py --quarter "Jun 2026" --build-input --no-apply
python scripts/scrape_screener_shp.py --quarter "Jun 2026" --apply
```

**365 stocks have no Jun-2026 data yet** → `outputs/jun2026_shp_missing.csv`. 327 of them are
current through Mar-2026 and simply have not filed; a re-run in a few weeks picks them up
(the resume logic only retries what is absent from the results CSV). Coverage of 4,009 is
in line with Jun-2025's 4,080 — June quarters run lighter than Mar/Sep.

**38 stocks will never fill in** → `outputs/mar2026_shp_still_missing.csv`. Delisted or in
insolvency (HDIL, Future Enterprises, Reliance Home Finance, Sanghi Industries, Morarjee).

**The all-zero holdings rows are real data, not a parse bug.** 86 rows in Mar-2026 and 76 in
Jun-2026 carry promoter/FII/DII = 0. Verified against screener directly for B.C. Power,
Panth Infinity, Laddu Gopal and Parle Industries: all show `Promoters 0.00%` / `Public ~100%`.
These are shells whose promoters have fully exited. Do not "fix" them.

**Known gaps in this path (unchanged from Mar-2026):**
- `total_outstanding_shares` lands as 0 for screener-sourced rows. Harmless — `data_handler`
  reads market cap from `outstanding_shares.csv`, not this column.
- `public_holding_pct` is derived as `100 − promoter`, not scraped.

**Resolved: 6 pre-existing duplicate `isin+quarter` keys** (all `TickertapeAPI`-sourced, not
introduced by this run). 152,186 → **152,180 rows, 0 duplicates**. Pre-dedupe backup:
`database/shareholding_patterns_backup_2026-08-18_predupe.parquet`.

Two pairs were byte-identical (RDB Real Estate Mar-2026, Fabtech Dec-2025) — dropped one each.
The other four disagreed on promoter %, and in three the bad row was a stale copy of an
adjacent quarter carrying the tell `dii_holding_pct == public_holding_pct` — a parse artifact,
not a real holding. Kept the value BSE independently confirms in later quarters:

| Stock | Quarter | Dropped | Kept | Basis |
|---|---|---|---|---|
| Finelistings Tec | Jun-2024 | 71.652242 | 49.976762 | matches BSE Sep-24 / Mar-25 / Sep-25 |
| Abram Food | Mar-2025 | 93.140097 | 67.334109 | matches BSE Sep-2025 |
| Manoj Jewellers | Jun-2025 | 94.988011 | 63.274698 | consistent with BSE Sep-2025 (65.28) |
| Jet Solar | Dec-2024 | 16.487282 | 14.702746 | confirmed by AG |

Jet Solar had no `dii == public` tell and the two candidates split the evidence — 16.487282
fits the Sep-2024→Mar-2025 decline, 14.702746 equals the Mar-2025 BSE value. AG confirmed
14.702746 is correct.

**If the Tickertape path is ever re-run, de-dupe on `isin+quarter` before writing** — it
emitted double rows and carried stale quarters forward.

---

## 2026-08-18 — Outstanding Shares Refreshed from BSE (exact counts)

Market cap was running on a **Dec-2025** share snapshot (~8 months stale). `outstanding_shares.csv`
is derived from `shareholding_patterns.parquet`, and the screener path used for Mar/Jun-2026
writes `total_outstanding_shares = 0`, so it could not advance.

**Result:** `outstanding_shares.csv` — 4,494 stocks, **833 values changed**, provenance now
**3,887 Jun-2026 + 441 Mar-2026** (was 100% Dec-2025). Parquet share coverage:
Mar-2026 35 → **4,315**, Jun-2026 0 → **3,887**.
Backup: `database/shareholding_patterns_backup_2026-08-18_preshares.parquet`.

**Source: BSE's shareholding JSON, not XBRL and not screener.** New script
[scripts/scrape_bse_shares.py](scripts/scrape_bse_shares.py):

```
api.bseindia.com/BseIndiaAPI/api/CorporatesSHPSecuritybeta/w?scripcode=<code>&qtrid=<id>
```

`Table1` → "Grand Total" row → `Fld_TotalNoOfShares`, exact to the unit
(Reliance Jun-2026 = 13,532,538,722). Also returns `Fld_NoOfShareHolders`.

```
python scripts/scrape_bse_shares.py --quarter "Jun 2026"
python scripts/scrape_bse_shares.py --quarter "Jun 2026" --apply
```

**Routes that do NOT work — do not retry these:**
- **Screener** — market cap is rounded, so `shares = mcap/price` is only good to ~0.02%
  and degrades badly on low-priced stocks. Structurally cannot give exact counts.
- **NSE** `api/quote-equity` (`securityInfo.issuedSize`) — Akamai 403 "Access Denied" even
  with full cookie priming via the quote page. The page loads; the API does not.
- **BSE** `api/ShareholdingPattern/w?flag=7` (used by the old `bse_shareholding_extractor.py`)
  — endpoint name is dead, returns a 1,808-byte HTML error page. BSE itself is *not* blocked.
  Current endpoint names were recovered by grepping BSE's Angular bundle
  (`/assets/includenew/js/main-*.js`) for `Shareholding|qtrid`.

**`qtrid` is a global BSE quarter id, not per-stock.** 130.00 = Jun-2026, decrementing by 1
per quarter (129 = Mar-2026, 128 = Dec-2025). The script derives it from an anchor and
verifies every response against the `Fld_qtrname` BSE echoes back — 8,748 requests, 0 mismatches.

**Validation:**
- Shareholder counts cross-check the screener merge: **3,859 of 3,887 exact (99.3%)**.
  The 28 differences are ~1% and BSE now wins. Independent confirmation the screener run was sound.
- Share counts vs Dec-2025 (3,844 valid): 3,141 unchanged, 472 moved <10%, 134 moved 10-90%,
  **97 moved ≥90%** — genuine corporate actions with clean ratios (exactly 15.00x, 10.00x;
  Sanmit Infra 158,007,500 → 15,800,750 is a precise 10:1 reverse split).

**Fixed a long-standing corruption:** 12 stocks carried absurd share counts (0.01–9.5 shares,
e.g. B.L.Kashyap 0.17, Tata Capital 3.31), present in every quarter back to Sep-2024. They
produced ~zero market cap, silently excluding those stocks from the top-1000 universe.
**Now 0 junk values.**

**Caveat:** Jun-2026 rows keep `data_source = 'Screener'` (the holdings percentages came from
screener) even though their share and shareholder counts now come from BSE. The column
describes the row's origin, not every field.

**Not done:** 482 stocks had no Jun-2026 BSE filing; they fall back to Mar-2026 or Dec-2025 in
`outstanding_shares.csv`. Re-run alongside the pending Jun-2026 shareholding top-up.

---

## 2026-08-18 — NSE Fallback for Outstanding Shares (stocks BSE cannot reach)

Follow-on to the BSE refresh above. BSE left 482 stocks without a Jun-2026 share count;
NSE recovered **192** of the NSE-listed ones.

**Result:** `outstanding_shares.csv` current-quarter provenance **96.3% → 99.0%**
(Jun-2026 3,887 → **4,079**, Mar-2026 fallback 441 → 371). Parquet Jun-2026:
4,009 → **4,121 rows**, 3,887 → **4,079** with share counts. 0 duplicate keys.
Backup: `database/shareholding_patterns_backup_2026-08-18_prense.parquet`.

**Source:** [scripts/scrape_nse_shares.py](scripts/scrape_nse_shares.py). Two hops —
`api/corporate-share-holdings-master?index=equities&symbol=<SYM>` gives the filing list
with an `xbrl` URL per quarter; download that and parse with the existing
`NSEShpXbrlParser`. There is no separate "Summary" endpoint: expanding Summary on the NSE
page fires **no** XHR because the page already parses the XBRL client-side.

**Cookie priming is the whole trick.** `nseindia.com/` returns 403, but
`companies-listing/corporate-filings-shareholding-pattern?symbol=<SYM>&tabIndex=equity`
returns 200 and sets the cookies the API checks. Request `Accept-Encoding: gzip, deflate`
(not `br`) or the body is undecodable. `api/quote-equity` stays 403 no matter what — the
`issuedSize` route is a dead end, do not retry it.

**Validation — three independent sources agree to the unit.** Reliance Jun-2026 =
13,532,538,722 shares / 4,651,863 holders from both BSE and NSE, holders also matching
screener. Six random stocks covered by both BSE and NSE matched exactly (TTK Healthcare,
Shyam Metalics, Capri Global, Premier Energies, Uniparts, Amanta).

**Bug caught before merging:** 112 of the 192 are NSE-only listings with **no Jun-2026 row
at all** (screener never covered them). `apply_shares` in `scrape_bse_shares.py` only
*updates* existing rows, so it would have reported success while discarding 58% of the
data. `apply_nse()` creates the row instead (`data_source = 'NSE'`) and refuses to write if
that would introduce a duplicate `isin+quarter`. Creating rows meant persisting FII/DII from
the XBRL — 111 of 192 have non-zero FII and 109 non-zero DII, so defaulting them to 0 would
have manufactured false "no institutional holding" data.

**Still open:**
- **52 NSE-listed stocks** have no Jun-2026 filing on either exchange — mostly SME-platform
  and recent listings. They fall back to Mar-2026/Dec-2025.
- **BSE's feed is flaky, not just sparse.** Lloyds Engineering returned a valid Jun-2026
  count at 15:45 and an empty 2-byte body an hour later. `BSESharesScraper.fetch()` treats a
  non-JSON/empty response as "did not file" and returns immediately — only 429 is retried.
  **The 482 figure overstates real non-filers.** Add retry-on-empty and re-run for the
  BSE-only remainder (358 stocks with no NSE symbol).
- Some stocks are genuinely absent from BSE for every quarter (Karur Vysya, Godrej Consumer
  return empty payloads for Mar and Jun alike) — NSE is the only route for those.

---

## 2026-08-18 — Repair pass: BSE retry-on-empty + NSE shareholder backfill

**BSE's "no filing" count was inflated by flaky responses.** `BSESharesScraper.fetch()`
returned `None` on any non-JSON or empty body and retried only on 429, so a transient `{}`
was recorded as "did not file". Now only a response that actually carries `Table1` counts as
evidence; an empty skeleton is retried (4 attempts, escalating backoff).

Re-running just the missing set recovered **94 false negatives** — Jun-2026 results
3,892 → **3,986 rows**, non-filers 482 → **388**. Verified on the three diagnostic cases:
Lloyds Engineering and Godrej Consumer now return counts, Karur Vysya still correctly
reports nothing (it is genuinely absent from BSE for every quarter).

**NSE shareholder backfill: 27 rows repaired**, database-wide gaps 502 → **475**.
New `--repair-shareholders` mode on `scrape_nse_shares.py`; one master call per symbol
covers all of that stock's missing quarters.

Of the 205 gaps on NSE-listed stocks, 61 predate NSE's 22-quarter history (< Dec-2021) and
were skipped without fetching. Of the 79 symbols attempted, **67 returned nothing — and that
is correct, not throttling.** They are recent listings whose NSE filing history starts after
the quarter in question (CANHLIFE's first filing is its Oct-2025 listing; STYL's is
Sep-2025), which is also why those rows were incomplete to begin with. Verified by
inspecting their filing lists directly at low request rate.

**Final state:** parquet 152,292 rows, **0 duplicate keys**.
Mar-2026 4,454 rows / 4,315 shares / 4,454 holders.
Jun-2026 4,121 rows / **4,119** shares / 4,121 holders.
`outstanding_shares.csv` **99.0% current-quarter** (4,119 Jun-2026 + 332 Mar-2026), 0 junk values.
Backup: `database/shareholding_patterns_backup_2026-08-18_prerepair.parquet`.

**Deliberately not done:** 5 stocks have BSE Jun-2026 share counts but no Jun-2026
shareholding row. Creating one would mean writing promoter/FII/DII as 0, which this database
treats as real data (see the all-zero note above), so they are left to fall back to Mar-2026.

**Remaining, and probably irreducible:**
- 373 stocks have no Jun-2026 row: 324 BSE-only (BSE has no filing) + 49 NSE-listed non-filers.
- 475 rows still lack a shareholder count: mostly BSE-only stocks, pre-2021 quarters outside
  NSE's history, and recent listings. Neither exchange can supply these.

**Mar-2026 NSE pass (same day).** The Mar-2026 quarter had 139 rows with a shareholder count
but no share count — because the NSE fallback had only been run for Jun-2026, so stocks absent
from BSE's feed were never picked up for March. Running
`scrape_nse_shares.py --quarter "Mar 2026"` recovered **136** (135 updates + 1 new row);
20 had no filing.

Mar-2026 now **4,455 rows / 4,451 shares / 4,455 holders** — holders-without-shares 139 → **4**
(the 4 BSE-only stocks, which neither exchange can supply). `outstanding_shares.csv`
**99.2% current-quarter**; only 36 stocks still fall back to a quarter older than Mar-2026.

**Rule of thumb for future quarters: run BOTH sources.** Screener gives the widest shareholder
coverage but no share counts; BSE covers most share counts but has genuine holes (and a flaky
feed); NSE fills the BSE holes for NSE-listed stocks. Any quarter given only one exchange will
show this holders-vs-shares asymmetry.
