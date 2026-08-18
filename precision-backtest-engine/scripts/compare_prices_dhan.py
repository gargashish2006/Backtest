"""
Compares last stored close (2026-03-05) in price_data.parquet against
Dhan API close for the same date.

Stocks with |pct_diff| > 0.1% are flagged as likely corporate action affected
and will need a full re-fetch rather than an incremental append.
"""
import argparse
import sys
import numpy as np
import pandas as pd
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

from dhan_config import (HEADERS, REPO_ROOT, SCRIP_MASTER_URL, URL,
                         make_session, post_json, preflight, require_credentials,
                         set_rate_limit)

THRESHOLD      = 0.001   # 0.1%  — same-exchange comparison
CROSS_EXCH_TOL = 0.03    # 3%    — when forced to compare NSE against BSE
OUT_CSV        = REPO_ROOT / "outputs/dhan_price_comparison.csv"


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--check-date", required=True,
                   help="YYYY-MM-DD — the last date already stored; compared against Dhan")
    p.add_argument("--workers", type=int, default=4,
                   help="Concurrent requests (default: 4)")
    p.add_argument("--rps", type=float, default=3.0,
                   help="Requests per second, globally rate-limited. Measured raw "
                        "success: 98%% at 4 rps, 75%% at 6, 47%% at 10. The older "
                        "engine used 4 rps serialized. (default: 3)")
    return p.parse_args()


def build_security_map(stats_df):
    """Download Dhan scrip master and return ISIN -> list of (security_id, exchange_segment)."""
    print("Downloading Dhan scrip master...")
    df_map = pd.read_csv(SCRIP_MASTER_URL, low_memory=False)
    print(f"  {len(df_map)} records downloaded.")

    df_nse = df_map[(df_map['SEM_EXM_EXCH_ID'] == 'NSE') & (df_map['SEM_SEGMENT'] == 'E')]
    df_bse = df_map[(df_map['SEM_EXM_EXCH_ID'] == 'BSE') & (df_map['SEM_SEGMENT'] == 'E')]

    nse_lookup = df_nse.set_index('SEM_TRADING_SYMBOL')['SEM_SMST_SECURITY_ID'].to_dict()
    bse_valid  = set(df_bse['SEM_SMST_SECURITY_ID'].astype(int).astype(str))

    jobs = []
    for _, row in stats_df.iterrows():
        isin     = row['isin']
        nse_sym  = row.get('nse_symbol')
        bse_code = row.get('bse_code')

        if pd.notna(nse_sym) and str(nse_sym) in nse_lookup:
            jobs.append((isin, str(nse_lookup[str(nse_sym)]), 'NSE_EQ', 'NSE'))

        if pd.notna(bse_code):
            bse_str = str(int(bse_code))
            if bse_str in bse_valid:
                jobs.append((isin, bse_str, 'BSE_EQ', 'BSE'))

    return jobs


def fetch_one(session, isin, security_id, exchange_segment, exchange_label,
              check_date, fetch_from, fetch_to):
    payload = {
        "securityId": security_id,
        "exchangeSegment": exchange_segment,
        "instrument": "EQUITY",
        "expiryCode": 0,
        "fromDate": fetch_from,
        "toDate": fetch_to,
    }
    base = {'isin': isin, 'exchange': exchange_label, 'dhan_close': None}
    try:
        resp = post_json(session, payload, timeout=30)
        if resp.status_code != 200:
            # A transport failure is NOT evidence that the stock is absent.
            # Reporting it as such is what produced fake corporate actions.
            return {**base, 'status': f'http_{resp.status_code}'}
        j = resp.json()
        closes     = j.get('close', [])
        timestamps = j.get('timestamp', [])
        if not closes or not timestamps:
            return {**base, 'status': 'empty'}
        for ts, c in zip(timestamps, closes):
            dt = pd.to_datetime(ts, unit='s', utc=True).tz_convert('Asia/Kolkata')
            if dt.strftime('%Y-%m-%d') == check_date:
                return {'isin': isin, 'exchange': exchange_label,
                        'dhan_close': float(c), 'status': 'ok'}
        return {**base, 'status': 'no_bar_on_date'}
    except Exception as e:
        return {**base, 'status': f'exc_{type(e).__name__}'}


def main():
    args = parse_args()
    CHECK_DATE = args.check_date
    require_credentials()
    preflight()

    # Dhan needs a range wider than a single day; pad either side of the check date.
    check_ts   = pd.Timestamp(CHECK_DATE)
    FETCH_FROM = (check_ts - timedelta(days=3)).strftime('%Y-%m-%d')
    FETCH_TO   = (check_ts + timedelta(days=3)).strftime('%Y-%m-%d')

    # Load stored prices for CHECK_DATE
    print(f"Loading price_data.parquet...")
    price_df = pd.read_parquet(REPO_ROOT / "database/price_data.parquet")
    price_df['date'] = pd.to_datetime(price_df['date'])
    stored = price_df[price_df['date'] == pd.Timestamp(CHECK_DATE)][['isin', 'close', 'exchange']]\
        .rename(columns={'close': 'stored_close'})
    print(f"  {len(stored)} rows on {CHECK_DATE} across {stored['isin'].nunique()} stocks.")

    # Load stock_statistics for NSE symbol / BSE code
    stats_df = pd.read_parquet(REPO_ROOT / "database/stock_statistics.parquet")

    # Build fetch jobs
    jobs = build_security_map(stats_df)
    # Only fetch ISINs we actually have stored prices for
    stored_isins = set(stored['isin'].unique())
    jobs = [(isin, sid, seg, exch) for isin, sid, seg, exch in jobs if isin in stored_isins]
    print(f"  {len(jobs)} fetch jobs for {len(stored_isins)} ISINs.")

    # Fetch from Dhan (parallel, globally rate limited)
    workers = args.workers
    set_rate_limit(args.rps)
    session = make_session(pool=workers, retries=8, backoff_factor=1.0)
    eta = len(jobs) / args.rps / 60
    print(f"  Rate limit {args.rps} req/s -> ETA ~{eta:.0f} min")

    results = []
    lock = threading.Lock()
    count = 0

    print(f"Fetching prices from Dhan API ({workers} workers @ {args.rps} req/s)...")
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(fetch_one, session, *job, CHECK_DATE, FETCH_FROM, FETCH_TO): job
            for job in jobs
        }
        for future in as_completed(future_map):
            count += 1
            row = future.result()
            if row:
                with lock:
                    results.append(row)
            if count % 500 == 0:
                print(f"  {count}/{len(jobs)} done, {len(results)} fetched...")

    all_df = pd.DataFrame(results)
    status_counts = all_df['status'].value_counts()
    print(f"\n  Fetch outcomes across {len(all_df)} jobs:")
    for st, n in status_counts.items():
        print(f"    {st:<20} {n}")

    # Transport failures make the comparison unsafe: a stock that failed on its
    # own exchange gets compared cross-exchange (or not at all), and a false
    # corporate-action flag costs that stock its entire stored history.
    failures = int(all_df['status'].str.startswith(('http_', 'exc_')).sum())
    if failures:
        fail_pct = failures / len(all_df) * 100
        print(f"\n  WARNING: {failures} jobs ({fail_pct:.1f}%) failed in transport.")
        if fail_pct > 1.0:
            sys.exit(
                "Too many failed fetches to classify corporate actions safely.\n"
                f"Re-run with fewer workers (currently {workers}), e.g. --workers 6."
            )

    results = [r for r in results if r.get('dhan_close') is not None]
    print(f"  Usable prices: {len(results)}")

    if not results:
        print("No data fetched from Dhan. Check token / network.")
        return

    dhan_df = pd.DataFrame(results)

    # Merge stored vs Dhan — prefer NSE, fall back to BSE
    dhan_nse = dhan_df[dhan_df['exchange'] == 'NSE'].rename(columns={'dhan_close': 'dhan_nse'})
    dhan_bse = dhan_df[dhan_df['exchange'] == 'BSE'].rename(columns={'dhan_close': 'dhan_bse'})

    comp = stored.merge(dhan_nse[['isin', 'dhan_nse']], on='isin', how='left')
    comp = comp.merge(dhan_bse[['isin', 'dhan_bse']], on='isin', how='left')

    # Compare like with like: a stored NSE close must be checked against Dhan's
    # NSE close.  The previous NSE-preferred combine_first compared stored-NSE
    # against BSE whenever the NSE fetch failed (e.g. a rate-limited 429, which
    # fetch_one swallows), turning a normal 0.1-2% NSE/BSE spread into a fake
    # corporate action — and a false flag makes the updater drop that stock's
    # entire stored history.
    same_exch = comp['dhan_nse'].where(comp['exchange'] == 'NSE', comp['dhan_bse'])
    cross_exch = comp['dhan_nse'].combine_first(comp['dhan_bse'])

    comp['dhan_close']     = same_exch.combine_first(cross_exch)
    comp['cross_exchange'] = same_exch.isna() & cross_exch.notna()
    comp['pct_diff']       = ((comp['dhan_close'] - comp['stored_close']) / comp['stored_close']).abs() * 100

    # Same-exchange comparisons use the tight threshold. Where we had to fall
    # back across exchanges, only a move far larger than any plausible NSE/BSE
    # spread counts — real corporate actions here are >=13%, noise is <3%.
    comp['flagged'] = np.where(
        comp['cross_exchange'],
        comp['pct_diff'] > (CROSS_EXCH_TOL * 100),
        comp['pct_diff'] > (THRESHOLD * 100),
    )

    # Save full comparison
    OUT_CSV.parent.mkdir(exist_ok=True)
    comp.to_csv(OUT_CSV, index=False)
    print(f"\nSaved comparison to {OUT_CSV}")

    # Summary
    matched    = comp[comp['flagged'] == False].dropna(subset=['dhan_close'])
    flagged    = comp[comp['flagged'] == True].dropna(subset=['dhan_close'])
    no_dhan    = comp[comp['dhan_close'].isna()]

    print(f"\n{'='*55}")
    print(f"PRICE COMPARISON SUMMARY  (threshold = {THRESHOLD*100}%)")
    print(f"{'='*55}")
    print(f"  Total stocks checked   : {comp['isin'].nunique()}")
    print(f"  Matched (safe append)  : {matched['isin'].nunique()}")
    print(f"  Flagged (corp action?) : {flagged['isin'].nunique()}")
    print(f"  No Dhan data found     : {no_dhan['isin'].nunique()}")

    if not flagged.empty:
        print(f"\nFlagged stocks (top 30 by pct_diff):")
        print(f"  {'ISIN':<15} {'Stored':>10} {'Dhan':>10} {'Diff%':>8}")
        print(f"  {'-'*47}")
        for _, r in flagged.sort_values('pct_diff', ascending=False).head(30).iterrows():
            print(f"  {r['isin']:<15} {r['stored_close']:>10.2f} {r['dhan_close']:>10.2f} {r['pct_diff']:>7.2f}%")


if __name__ == "__main__":
    main()
