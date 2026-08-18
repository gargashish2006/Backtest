"""
Updates price_data.parquet to 2026-05-12.

Three modes per stock:
  safe-append  — no corporate action; fetch only 2026-03-06 → 2026-05-08 and append.
  ratio-adjust — clean corporate action (split/bonus); multiply all stored history by
                 ratio (dhan_close / stored_close on 2026-03-05), then append incremental.
  full-refetch — odd ratio or pricing anomaly; drop stored data and re-fetch full history.
  no-data      — not in Dhan; leave untouched.

Classification uses outputs/dhan_price_comparison.csv produced by the compare_prices_*.py
scripts. A ratio is "clean" if it lies within 2% of a standard corporate-action fraction
(1/10, 1/5, 1/4, 1/3, 1/2, 2/3, 3/4, 2, 3, 4, 5, 10).
"""
import argparse
import sys
import pandas as pd
import numpy as np
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

from dhan_config import (HEADERS, REPO_ROOT, SCRIP_MASTER_URL, URL,
                         make_session, post_json, preflight, require_credentials,
                         set_rate_limit)

FULL_FROM = "2017-01-01"

PRICE_PATH = REPO_ROOT / "database/price_data.parquet"
COMP_PATH  = REPO_ROOT / "outputs/dhan_price_comparison.csv"

# Standard corporate-action ratios (new_price / old_price)
CLEAN_FRACTIONS = [
    1/10, 1/8, 1/5, 1/4, 1/3, 2/5, 1/2, 2/3, 3/4, 4/5,
    5/4, 4/3, 3/2, 2.0, 5/2, 3.0, 4.0, 5.0, 8.0, 10.0,
]
CLEAN_TOL = 0.02   # 2% tolerance for matching a standard fraction


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--from-date", required=True,
                   help="YYYY-MM-DD — first new date to append (day after stored max)")
    p.add_argument("--to-date", required=True, help="YYYY-MM-DD — last date to fetch")
    p.add_argument("--dry-run", action="store_true",
                   help="Fetch and report, but do not overwrite price_data.parquet")
    p.add_argument("--workers", type=int, default=4, help="Concurrent requests (default: 4)")
    p.add_argument("--rps", type=float, default=3.0,
                   help="Requests per second, globally rate-limited (default: 3)")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_clean_ratio(ratio):
    """Return True if ratio is within CLEAN_TOL of any standard fraction."""
    for frac in CLEAN_FRACTIONS:
        if abs(ratio - frac) / frac <= CLEAN_TOL:
            return True
    return False


def fetch_ohlcv(session, security_id, exchange_segment, from_date, to_date):
    """Return list of OHLCV dicts or []."""
    try:
        resp = post_json(session, {
            "securityId":      security_id,
            "exchangeSegment": exchange_segment,
            "instrument":      "EQUITY",
            "expiryCode":      0,
            "fromDate":        from_date,
            "toDate":          to_date,
        }, timeout=30)
        if resp.status_code != 200:
            return []
        j = resp.json()
        timestamps = j.get('timestamp', [])
        closes     = j.get('close',     [])
        opens      = j.get('open',      [])
        highs      = j.get('high',      [])
        lows       = j.get('low',       [])
        volumes    = j.get('volume',    [])
        if not timestamps or not closes:
            return []
        records = []
        for i, ts in enumerate(timestamps):
            dt = pd.to_datetime(ts, unit='s', utc=True).tz_convert('Asia/Kolkata')
            records.append({
                'date':   dt.strftime('%Y-%m-%d'),
                'open':   opens[i]   if i < len(opens)   else None,
                'high':   highs[i]   if i < len(highs)   else None,
                'low':    lows[i]    if i < len(lows)     else None,
                'close':  closes[i],
                'volume': volumes[i] if i < len(volumes)  else None,
            })
        return records
    except Exception:
        return []


def fetch_for_isin(session, isin, security_id, exchange_segment, exchange_label,
                   from_date, to_date):
    rows = fetch_ohlcv(session, security_id, exchange_segment, from_date, to_date)
    for r in rows:
        r['isin']     = isin
        r['exchange'] = exchange_label
    return rows


# ---------------------------------------------------------------------------
# Security ID map
# ---------------------------------------------------------------------------

def build_security_map(stats_df):
    """isin -> (security_id, exchange_segment, exchange_label). Prefers NSE."""
    print("Downloading Dhan scrip master...")
    df_map = pd.read_csv(SCRIP_MASTER_URL, low_memory=False)
    df_nse = df_map[(df_map['SEM_EXM_EXCH_ID'] == 'NSE') & (df_map['SEM_SEGMENT'] == 'E')]
    df_bse = df_map[(df_map['SEM_EXM_EXCH_ID'] == 'BSE') & (df_map['SEM_SEGMENT'] == 'E')]
    nse_sym_to_sid = df_nse.set_index('SEM_TRADING_SYMBOL')['SEM_SMST_SECURITY_ID'].to_dict()
    bse_valid      = set(df_bse['SEM_SMST_SECURITY_ID'].astype(int).astype(str))
    print(f"  {len(nse_sym_to_sid)} NSE + {len(bse_valid)} BSE securities loaded.")

    stats_idx = stats_df.drop_duplicates('isin').set_index('isin')
    isin_map = {}
    for isin, row in stats_idx.iterrows():
        nse_sym  = str(row.get('nse_symbol', '')).strip()
        bse_code = row.get('bse_code')
        if nse_sym and nse_sym != 'nan' and nse_sym in nse_sym_to_sid:
            isin_map[isin] = (str(nse_sym_to_sid[nse_sym]), 'NSE_EQ', 'NSE')
        elif pd.notna(bse_code):
            isin_map[isin] = (str(int(bse_code)), 'BSE_EQ', 'BSE')
    return isin_map


# ---------------------------------------------------------------------------
# Parallel fetch helper
# ---------------------------------------------------------------------------

def parallel_fetch(session, jobs, desc, workers=4):
    """
    jobs: list of (isin, sec_id, seg, exch, from_date, to_date)
    Returns list of all row dicts fetched.
    """
    results = []
    lock    = threading.Lock()
    count   = 0

    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(fetch_for_isin, session, isin, sid, seg, exch, frm, to): isin
            for isin, sid, seg, exch, frm, to in jobs
        }
        for future in as_completed(future_map):
            count += 1
            rows = future.result()
            if rows:
                with lock:
                    results.extend(rows)
            if count % 500 == 0 or count == len(jobs):
                print(f"  [{desc}] {count}/{len(jobs)} done — {len(results)} rows so far")

    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    args = parse_args()
    INCREMENTAL_FROM = args.from_date
    INCREMENTAL_TO   = args.to_date
    FULL_TO          = args.to_date
    require_credentials()
    preflight()

    # ── Load comparison ──────────────────────────────────────────────────────
    # The CSV may have multiple rows per ISIN (NSE + BSE).  Keep the worst-
    # case row (highest pct_diff) so that an ISIN flagged on *any* exchange
    # is treated as flagged.
    comp_raw = pd.read_csv(COMP_PATH)
    comp_raw['pct_diff'] = comp_raw['pct_diff'].fillna(-1)          # no-data rows get -1
    comp = (comp_raw
            .sort_values('pct_diff', ascending=False)
            .drop_duplicates('isin', keep='first')
            .copy())
    comp['ratio'] = comp['dhan_close'] / comp['stored_close']

    safe_isins    = set(comp[comp['flagged'] == False]['isin'].dropna())
    no_data_isins = set(comp[comp['dhan_close'].isna()]['isin'].dropna())
    flagged_df    = comp[comp['flagged'] == True].dropna(subset=['dhan_close']).copy()
    flagged_df['clean'] = flagged_df['ratio'].apply(is_clean_ratio)

    ratio_isins   = set(flagged_df[flagged_df['clean']]['isin'])
    refetch_isins = set(flagged_df[~flagged_df['clean']]['isin'])

    print(f"Classification:")
    print(f"  Safe-append    : {len(safe_isins)}")
    print(f"  Ratio-adjust   : {len(ratio_isins)}")
    print(f"  Full-refetch   : {len(refetch_isins)}")
    print(f"  No-data (skip) : {len(no_data_isins)}")

    if refetch_isins:
        print(f"\n  Full-refetch ISINs (odd ratio):")
        odd = flagged_df[~flagged_df['clean']][['isin','stored_close','dhan_close','ratio','pct_diff']]
        print(odd.to_string(index=False))

    # ── Security ID map ───────────────────────────────────────────────────────
    stats    = pd.read_parquet(REPO_ROOT / "database/stock_statistics.parquet")
    isin_map = build_security_map(stats)

    def make_jobs(isins, from_date, to_date):
        jobs, skipped = [], 0
        for isin in isins:
            if isin in isin_map:
                sid, seg, exch = isin_map[isin]
                jobs.append((isin, sid, seg, exch, from_date, to_date))
            else:
                skipped += 1
        if skipped:
            print(f"  Skipped {skipped} ISINs with no security ID.")
        return jobs

    # ── Load existing price data ──────────────────────────────────────────────
    print(f"\nLoading price_data.parquet...")
    existing = pd.read_parquet(PRICE_PATH)
    existing['date'] = pd.to_datetime(existing['date'])
    print(f"  {len(existing):,} rows, up to {existing['date'].max().date()}")

    set_rate_limit(args.rps)
    session = make_session(pool=args.workers, retries=8, backoff_factor=1.0)

    # ════════════════════════════════════════════════════════════════════════
    # PHASE 1: Safe-append — incremental only
    # ════════════════════════════════════════════════════════════════════════
    print(f"\n{'='*60}")
    print(f"PHASE 1: Incremental append — {len(safe_isins)} safe stocks")
    print(f"  Range: {INCREMENTAL_FROM} to {INCREMENTAL_TO}")

    safe_jobs = make_jobs(safe_isins, INCREMENTAL_FROM, INCREMENTAL_TO)
    safe_rows = parallel_fetch(session, safe_jobs, "safe", workers=args.workers)
    print(f"  Fetched {len(safe_rows)} rows.")

    if safe_rows:
        safe_df = pd.DataFrame(safe_rows)
        safe_df['date'] = pd.to_datetime(safe_df['date'])
        for col in ['open','high','low','close','volume']:
            safe_df[col] = pd.to_numeric(safe_df[col], errors='coerce')

        # Only keep rows strictly after existing last date for each ISIN.
        # Vectorized on purpose — the earlier groupby().apply() version silently
        # dropped every new row (see fix_safe_append.py / ANALYSIS_LOG 2026-05-13).
        existing_last = existing.groupby('isin')['date'].max()
        cutoff_map = safe_df['isin'].map(existing_last).fillna(pd.Timestamp('1900-01-01'))
        safe_df = safe_df[safe_df['date'] > cutoff_map].copy()
        print(f"  After cutoff filter: {len(safe_df)} truly new rows.")
    else:
        safe_df = pd.DataFrame()

    # ════════════════════════════════════════════════════════════════════════
    # PHASE 2: Ratio-adjust — apply multiplier then fetch incremental
    # ════════════════════════════════════════════════════════════════════════
    print(f"\n{'='*60}")
    print(f"PHASE 2: Ratio-adjust — {len(ratio_isins)} corporate-action stocks")

    ratio_lookup = flagged_df[flagged_df['clean']].set_index('isin')['ratio'].to_dict()

    # Adjust stored history for these ISINs
    ratio_existing = existing[existing['isin'].isin(ratio_isins)].copy()
    for isin, grp_idx in ratio_existing.groupby('isin').groups.items():
        r = ratio_lookup.get(isin, 1.0)
        ratio_existing.loc[grp_idx, 'open']  = ratio_existing.loc[grp_idx, 'open']  * r
        ratio_existing.loc[grp_idx, 'high']  = ratio_existing.loc[grp_idx, 'high']  * r
        ratio_existing.loc[grp_idx, 'low']   = ratio_existing.loc[grp_idx, 'low']   * r
        ratio_existing.loc[grp_idx, 'close'] = ratio_existing.loc[grp_idx, 'close'] * r
        # A split multiplies the share count as it divides the price, so historic
        # volume must scale by 1/r to stay comparable with post-split volume.
        # Without this, traded_val (close * volume) — which drives the liquidity
        # floor in data_handler — is understated by exactly r for these stocks.
        if r:
            ratio_existing.loc[grp_idx, 'volume'] = ratio_existing.loc[grp_idx, 'volume'] / r
    print(f"  Applied ratio to {len(ratio_existing):,} stored rows (OHLC x r, volume / r).")

    # Fetch incremental for these ISINs
    ratio_jobs = make_jobs(ratio_isins, INCREMENTAL_FROM, INCREMENTAL_TO)
    ratio_new_rows = parallel_fetch(session, ratio_jobs, "ratio-incr", workers=args.workers)
    print(f"  Fetched {len(ratio_new_rows)} incremental rows.")

    if ratio_new_rows:
        ratio_new_df = pd.DataFrame(ratio_new_rows)
        ratio_new_df['date'] = pd.to_datetime(ratio_new_df['date'])
        for col in ['open','high','low','close','volume']:
            ratio_new_df[col] = pd.to_numeric(ratio_new_df[col], errors='coerce')
    else:
        ratio_new_df = pd.DataFrame()

    # ════════════════════════════════════════════════════════════════════════
    # PHASE 3: Full refetch — odd-ratio stocks
    # ════════════════════════════════════════════════════════════════════════
    if refetch_isins:
        print(f"\n{'='*60}")
        print(f"PHASE 3: Full re-fetch — {len(refetch_isins)} odd-ratio stocks")
        print(f"  Range: {FULL_FROM} to {FULL_TO}")

        refetch_jobs = make_jobs(refetch_isins, FULL_FROM, FULL_TO)
        refetch_rows = parallel_fetch(session, refetch_jobs, "refetch", workers=args.workers)
        print(f"  Fetched {len(refetch_rows)} rows.")

        if refetch_rows:
            refetch_df = pd.DataFrame(refetch_rows)
            refetch_df['date'] = pd.to_datetime(refetch_df['date'])
            for col in ['open','high','low','close','volume']:
                refetch_df[col] = pd.to_numeric(refetch_df[col], errors='coerce')
        else:
            refetch_df = pd.DataFrame()
    else:
        print(f"\nPHASE 3: No odd-ratio stocks — skipping.")
        refetch_df = pd.DataFrame()

    # ════════════════════════════════════════════════════════════════════════
    # MERGE & SAVE
    # ════════════════════════════════════════════════════════════════════════
    print(f"\n{'='*60}")
    print("Assembling final parquet...")

    # A refetch ISIN has its stored history dropped from `base`, so if the
    # refetch came back empty that stock would disappear from the parquet
    # entirely. Only surrender the stored history once we actually have
    # replacement rows in hand.
    refetched_ok = set(refetch_df['isin'].unique()) if not refetch_df.empty else set()
    lost = refetch_isins - refetched_ok
    if lost:
        print(f"  WARNING: {len(lost)} refetch stocks returned no data — "
              f"keeping their existing history instead of dropping it:")
        for isin in sorted(lost):
            print(f"    {isin}")

    dropped_isins = (ratio_isins | refetched_ok)

    # Base: existing rows NOT in any flagged category (safe stocks untouched)
    base = existing[~existing['isin'].isin(dropped_isins)].copy()
    print(f"  Base (safe + no-data existing rows): {len(base):,}")

    parts = [base]

    # Ratio-adjusted stored history
    if not ratio_existing.empty:
        parts.append(ratio_existing)
        print(f"  Ratio-adjusted history:             {len(ratio_existing):,}")

    # New incremental rows (safe stocks)
    if not safe_df.empty:
        parts.append(safe_df)
        print(f"  New safe-append rows:               {len(safe_df):,}")

    # New incremental rows (ratio-adjusted stocks)
    if not ratio_new_df.empty:
        parts.append(ratio_new_df)
        print(f"  New ratio-stock rows:               {len(ratio_new_df):,}")

    # Full refetch rows (odd-ratio stocks)
    if not refetch_df.empty:
        parts.append(refetch_df)
        print(f"  Full-refetch rows:                  {len(refetch_df):,}")

    combined = pd.concat(parts, ignore_index=True)
    combined = combined.drop_duplicates(subset=['isin', 'date'], keep='last')
    combined = combined.sort_values(['isin', 'date']).reset_index(drop=True)

    print(f"\n  Final rows   : {len(combined):,}")
    print(f"  Unique stocks: {combined['isin'].nunique()}")
    print(f"  Date range   : {combined['date'].min().date()} to {combined['date'].max().date()}")

    # Last-date distribution
    last_by_exch = combined.groupby('exchange')['date'].max()
    print(f"\n  Last date by exchange:")
    for exch, dt in last_by_exch.items():
        print(f"    {exch}: {dt.date()}")

    # Sanity: sample a few ratio stocks
    if ratio_isins:
        sample = list(ratio_isins)[:3]
        sample_summary = (combined[combined['isin'].isin(sample)]
                          .groupby('isin')
                          .agg(start=('date','min'), end=('date','max'), rows=('date','count')))
        print(f"\n  Sample ratio-adjusted stocks:")
        print(sample_summary.to_string())

    # ── Regression guard ──────────────────────────────────────────────────────
    # Nothing in this update should reduce coverage. Refuse to write if it does.
    before = existing.groupby('isin').size()
    after  = combined.groupby('isin').size()
    missing_isins = set(before.index) - set(after.index)
    shrunk = [(i, int(before[i]), int(after[i]))
              for i in before.index.intersection(after.index)
              if after[i] < before[i] and i not in refetch_isins]

    print(f"\n  Coverage check: {len(before)} ISINs before, {len(after)} after.")
    if missing_isins:
        print(f"  ERROR: {len(missing_isins)} ISINs vanished: {sorted(missing_isins)[:10]}")
    if shrunk:
        print(f"  ERROR: {len(shrunk)} ISINs lost rows (first 10): {shrunk[:10]}")
    if missing_isins or shrunk:
        sys.exit("Refusing to write — this update would lose data. Nothing changed on disk.")

    if args.dry_run:
        print("\n[dry-run] price_data.parquet NOT written.")
        return

    # Back up before overwriting — a bad append is otherwise unrecoverable.
    backup = PRICE_PATH.with_name(f"price_data_backup_{INCREMENTAL_TO}.parquet")
    if not backup.exists():
        existing.to_parquet(backup, index=False)
        print(f"\n  Backup of previous data -> {backup.name}")

    combined.to_parquet(PRICE_PATH, index=False)
    print(f"\nSaved -> {PRICE_PATH}")


if __name__ == "__main__":
    main()
