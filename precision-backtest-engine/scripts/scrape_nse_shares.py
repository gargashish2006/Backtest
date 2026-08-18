"""Fallback source for exact outstanding-share counts: NSE shareholding XBRL.

Used for stocks BSE cannot supply — either it has no SHP record for the scripcode
(Karur Vysya, Godrej Consumer return empty payloads for every quarter) or its feed is
flaky. Writes the same CSV schema as `scrape_bse_shares.py`, so `apply_shares` from that
module merges either source.

Two steps per stock:
  1. api/corporate-share-holdings-master?index=equities&symbol=<SYM>  -> filing list + xbrl url
  2. download that XBRL and parse it with NSEShpXbrlParser

Cookie priming matters: nseindia.com/ returns 403, but the corporate-filings page returns
200 and sets the cookies the API checks. api/quote-equity stays blocked regardless — do
not bother with it.

Validated against BSE on Reliance Jun-2026: both give 13,532,538,722 shares /
4,651,863 shareholders.

Usage
    python scripts/scrape_nse_shares.py --quarter "Jun 2026"
    python scripts/scrape_nse_shares.py --quarter "Jun 2026" --apply
"""
import argparse
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import requests

REPO_ROOT = Path(__file__).parent.parent
sys.path.append(str(REPO_ROOT.parent / 'my-backtesting-engine'))
sys.path.append(str(REPO_ROOT / 'scripts'))

from src.data.parsers.nse_shp_xbrl_parser import NSEShpXbrlParser  # noqa: E402
from scrape_bse_shares import apply_shares, qtr_key  # noqa: E402

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
QUARTER_END = {'Mar': '31-MAR', 'Jun': '30-JUN', 'Sep': '30-SEP', 'Dec': '31-DEC'}


def quarter_to_nse_date(quarter_label):
    """'Jun 2026' -> '30-JUN-2026', the form NSE puts in the filing's `date`."""
    mon, yr = quarter_label.replace('-', ' ').split()
    return f'{QUARTER_END[mon]}-{yr}'


class NSESharesScraper:
    def __init__(self, quarter_label):
        self.quarter = quarter_label
        self.want_date = quarter_to_nse_date(quarter_label)
        self._local = threading.local()

    def session_for(self, symbol):
        s = getattr(self._local, 'session', None)
        if s is None:
            s = requests.Session()
            s.headers.update({
                'User-Agent': UA,
                'Accept-Language': 'en-GB,en-US;q=0.9,en;q=0.8',
                # brotli would need an extra dependency to decode
                'Accept-Encoding': 'gzip, deflate',
            })
            self._local.session = s
            self._prime(s, symbol)
        return s

    @staticmethod
    def _prime(s, symbol):
        """nseindia.com/ 403s; the corporate-filings page sets the needed cookies."""
        page = ('https://www.nseindia.com/companies-listing/'
                f'corporate-filings-shareholding-pattern?symbol={symbol}&tabIndex=equity')
        for url in ['https://www.nseindia.com/', page]:
            try:
                s.get(url, timeout=20)
            except Exception:
                pass
            time.sleep(0.8)

    def fetch(self, symbol, retries=3):
        page = ('https://www.nseindia.com/companies-listing/'
                f'corporate-filings-shareholding-pattern?symbol={symbol}&tabIndex=equity')
        headers = {'Accept': '*/*', 'Referer': page,
                   'X-Requested-With': 'XMLHttpRequest', 'Sec-Fetch-Site': 'same-origin'}
        s = self.session_for(symbol)

        for attempt in range(retries):
            try:
                r = s.get('https://www.nseindia.com/api/corporate-share-holdings-master',
                          params={'index': 'equities', 'symbol': symbol},
                          headers=headers, timeout=25)
                if r.status_code in (401, 403):          # cookies went stale
                    self._prime(s, symbol)
                    continue
                if r.status_code != 200 or r.text.strip()[:1] not in '[{':
                    time.sleep(1.5)
                    continue
                filings = r.json()
            except Exception:
                time.sleep(2)
                continue

            match = next((f for f in filings
                          if str(f.get('date', '')).upper() == self.want_date), None)
            if match is None:
                return None                              # genuinely has not filed
            url = match.get('xbrl')
            if not url or 'null' in str(url).lower():
                return None

            try:
                x = s.get(url, headers={'Referer': page}, timeout=90)
                if x.status_code != 200:
                    time.sleep(2)
                    continue
                parsed = NSEShpXbrlParser(x.content).parse()
            except Exception:
                time.sleep(2)
                continue

            if not parsed or not parsed.get('total_shares'):
                return None
            return {
                'total_shares': int(parsed['total_shares']),
                'total_shareholders': int(parsed.get('total_shareholders') or 0),
                'promoter_pct': parsed.get('promoter_pct'),
                'public_pct': parsed.get('public_pct'),
                'fii_pct': parsed.get('fii_pct'),
                'dii_pct': parsed.get('dii_pct'),
            }
        return None

    def fetch_many(self, symbol, quarter_labels, retries=3):
        """One master call per symbol, then pull the XBRL for each quarter asked for.

        Used by the shareholder-count repair pass, where a single stock often has holes in
        several quarters - refetching the filing list per quarter would triple the traffic.
        """
        page = ('https://www.nseindia.com/companies-listing/'
                f'corporate-filings-shareholding-pattern?symbol={symbol}&tabIndex=equity')
        headers = {'Accept': '*/*', 'Referer': page,
                   'X-Requested-With': 'XMLHttpRequest', 'Sec-Fetch-Site': 'same-origin'}
        s = self.session_for(symbol)

        filings = None
        for attempt in range(retries):
            try:
                r = s.get('https://www.nseindia.com/api/corporate-share-holdings-master',
                          params={'index': 'equities', 'symbol': symbol},
                          headers=headers, timeout=25)
                if r.status_code in (401, 403):
                    self._prime(s, symbol)
                    continue
                if r.status_code != 200 or r.text.strip()[:1] not in '[{':
                    time.sleep(1.5)
                    continue
                filings = r.json()
                break
            except Exception:
                time.sleep(2)
        if not filings:
            return {}

        by_date = {str(f.get('date', '')).upper(): f for f in filings}
        out = {}
        for q in quarter_labels:
            f = by_date.get(quarter_to_nse_date(q))
            if not f:
                continue
            url = f.get('xbrl')
            if not url or 'null' in str(url).lower():
                continue
            try:
                x = s.get(url, headers={'Referer': page}, timeout=90)
                if x.status_code != 200:
                    continue
                parsed = NSEShpXbrlParser(x.content).parse()
            except Exception:
                continue
            if parsed and parsed.get('total_shareholders'):
                out[q] = parsed
            time.sleep(0.6)
        return out

    def run(self, stocks, out_file, delay=1.5):
        out_file = Path(out_file)
        rows, done = [], set()
        if out_file.exists():
            prev = pd.read_csv(out_file)
            rows, done = prev.to_dict('records'), set(prev['isin'])
        todo = [s for s in stocks if s['isin'] not in done]
        print(f'{self.quarter} via NSE: {len(done)} already done, {len(todo)} to fetch')

        misses = 0
        # deliberately serial: NSE is far stricter than BSE about concurrency
        for i, st in enumerate(todo, 1):
            res = self.fetch(st['nse_symbol'])
            if res:
                rows.append({'isin': st['isin'], 'nse_symbol': st['nse_symbol'],
                             'quarter': qtr_key(self.quarter), **res})
            else:
                misses += 1
            if i % 25 == 0:
                pd.DataFrame(rows).to_csv(out_file, index=False)
                print(f'  [{i}/{len(todo)}] got={len(rows)} missing={misses}')
            time.sleep(delay)

        pd.DataFrame(rows).to_csv(out_file, index=False)
        print(f'\nDone. {len(rows)} rows -> {out_file}   (no filing: {misses})')
        return out_file


# NSE's filing list reaches back ~22 quarters; anything older is unreachable there.
NSE_HISTORY_START = pd.Period('2021Q4', freq='Q')


def rows_missing_shareholders():
    """(symbol -> [quarters]) for NSE-listed rows whose shareholder count is missing."""
    sh = pd.read_parquet(REPO_ROOT / 'database/shareholding_patterns.parquet')
    mi = pd.read_parquet(REPO_ROOT / 'database/master_identifiers.parquet').drop_duplicates('isin')
    sym = mi[mi['nse_symbol'].notna()].set_index('isin')['nse_symbol'].to_dict()

    bad = sh[sh['total_shareholders'].fillna(0) <= 0].copy()
    bad = bad[bad['isin'].isin(sym)]
    bad['per'] = pd.PeriodIndex(pd.to_datetime(bad['quarter'], format='%b-%Y',
                                               errors='coerce'), freq='Q')
    reachable = bad[bad['per'] >= NSE_HISTORY_START]
    dropped = len(bad) - len(reachable)

    work = {}
    for _, r in reachable.iterrows():
        s = sym[r['isin']]
        work.setdefault(s, {'isin': r['isin'], 'quarters': []})
        q = r['quarter'].replace('-', ' ')
        if q not in work[s]['quarters']:
            work[s]['quarters'].append(q)
    print(f'rows missing a shareholder count on NSE-listed stocks: {len(bad)}')
    print(f'  within NSE history (>= {NSE_HISTORY_START}): {len(reachable)} '
          f'across {len(work)} symbols   ({dropped} too old to fetch)')
    return work


def repair_shareholders(out_file, limit=None, delay=1.2):
    work = rows_missing_shareholders()
    items = list(work.items())
    if limit:
        items = items[:limit]
        print(f'  --limit {limit}: {len(items)} symbols')

    out_file = Path(out_file)
    rows, done = [], set()
    if out_file.exists():
        prev = pd.read_csv(out_file)
        rows, done = prev.to_dict('records'), set(prev['nse_symbol'])

    sc = NSESharesScraper('Jun 2026')          # quarter unused by fetch_many
    got = misses = 0
    for i, (symbol, info) in enumerate(items, 1):
        if symbol in done:
            continue
        res = sc.fetch_many(symbol, info['quarters'])
        for q, parsed in res.items():
            rows.append({
                'isin': info['isin'], 'nse_symbol': symbol, 'quarter': q.replace(' ', '-'),
                'total_shareholders': int(parsed['total_shareholders']),
                'total_shares': int(parsed.get('total_shares') or 0),
            })
            got += 1
        if not res:
            misses += 1
        if i % 25 == 0:
            pd.DataFrame(rows).to_csv(out_file, index=False)
            print(f'  [{i}/{len(items)}] repaired={got} symbols-with-nothing={misses}')
        time.sleep(delay)

    pd.DataFrame(rows).to_csv(out_file, index=False)
    print(f'\nDone. {len(rows)} repaired rows -> {out_file}')
    return out_file


def apply_repairs(csv_file):
    """Write repaired shareholder counts (and any share counts) into existing rows only."""
    d = pd.read_csv(csv_file)
    shp_path = REPO_ROOT / 'database/shareholding_patterns.parquet'
    sh = pd.read_parquet(shp_path)
    fixed_h = fixed_s = skipped = 0
    for _, r in d.iterrows():
        mask = (sh['isin'] == r['isin']) & (sh['quarter'] == r['quarter'])
        if not mask.any():
            skipped += 1
            continue
        if r['total_shareholders'] > 0:
            sh.loc[mask, 'total_shareholders'] = float(r['total_shareholders'])
            fixed_h += 1
        if r.get('total_shares', 0) > 0:
            cur = sh.loc[mask, 'total_outstanding_shares'].fillna(0)
            if (cur <= 0).all():                 # never overwrite an existing exact count
                sh.loc[mask, 'total_outstanding_shares'] = float(r['total_shares'])
                fixed_s += 1
    sh.to_parquet(shp_path, index=False)
    print(f'shareholder counts repaired: {fixed_h} | share counts also filled: {fixed_s} '
          f'| no matching row: {skipped}')


def apply_nse(csv_file, rebuild_outstanding=True):
    """Merge NSE results, creating the shareholding row when one does not exist.

    `apply_shares` in scrape_bse_shares only updates existing rows. Most NSE-sourced
    stocks are NSE-only listings that screener never covered, so they have no row for
    the quarter at all and would otherwise be dropped silently.
    """
    csv_file = Path(csv_file)
    d = pd.read_csv(csv_file)
    if d.empty:
        print('nothing to apply')
        return

    shp_path = REPO_ROOT / 'database/shareholding_patterns.parquet'
    sh = pd.read_parquet(shp_path)
    mi = pd.read_parquet(REPO_ROOT / 'database/master_identifiers.parquet').drop_duplicates('isin')
    names = mi.set_index('isin')['company_name'].to_dict()

    updated, new_rows = 0, []
    for _, r in d.iterrows():
        mask = (sh['isin'] == r['isin']) & (sh['quarter'] == r['quarter'])
        if mask.any():
            sh.loc[mask, 'total_outstanding_shares'] = float(r['total_shares'])
            if r['total_shareholders'] > 0:
                sh.loc[mask, 'total_shareholders'] = float(r['total_shareholders'])
            updated += 1
        else:
            new_rows.append({
                'isin': r['isin'],
                'company_name': names.get(r['isin'], 'Unknown'),
                'quarter': r['quarter'],
                'data_source': 'NSE',
                'total_shareholders': float(r['total_shareholders']),
                'total_outstanding_shares': float(r['total_shares']),
                'promoter_holding_pct': float(r['promoter_pct'] or 0),
                'public_holding_pct': float(r['public_pct'] or 0),
                'fii_holding_pct': float(r['fii_pct'] or 0),
                'dii_holding_pct': float(r['dii_pct'] or 0),
            })

    if new_rows:
        sh = pd.concat([sh, pd.DataFrame(new_rows)], ignore_index=True)
    dupes = sh.duplicated(['isin', 'quarter']).sum()
    if dupes:
        raise SystemExit(f'refusing to write: {dupes} duplicate isin+quarter keys')
    sh.to_parquet(shp_path, index=False)
    print(f'parquet: {updated} rows updated, {len(new_rows)} rows created (data_source=NSE)')

    if rebuild_outstanding:
        from scrape_bse_shares import apply_shares as _bse_apply
        _bse_apply([], rebuild_outstanding=True)


def stocks_needing_shares(quarter_label):
    """NSE-listed stocks that still have no share count for this quarter."""
    sh = pd.read_parquet(REPO_ROOT / 'database/shareholding_patterns.parquet')
    mi = pd.read_parquet(REPO_ROOT / 'database/master_identifiers.parquet').drop_duplicates('isin')

    q = qtr_key(quarter_label)
    have = set(sh.loc[(sh['quarter'] == q) & (sh['total_outstanding_shares'] > 0), 'isin'])
    mi = mi[mi['nse_symbol'].notna() & ~mi['isin'].isin(have)]
    return [{'isin': r['isin'], 'nse_symbol': r['nse_symbol']} for _, r in mi.iterrows()]


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--quarter', default=None,
                    help="e.g. 'Jun 2026'. Not needed with --repair-shareholders.")
    ap.add_argument('--out', default=None)
    ap.add_argument('--delay', type=float, default=1.5)
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--repair-shareholders', action='store_true',
                    help='Backfill missing total_shareholders on existing rows (all quarters).')
    args = ap.parse_args()

    if args.repair_shareholders:
        rep = Path(args.out) if args.out else REPO_ROOT / 'database/nse_shareholder_repair.csv'
        if args.apply:
            apply_repairs(rep)
        else:
            repair_shareholders(rep, limit=args.limit, delay=args.delay)
        raise SystemExit(0)

    if not args.quarter:
        ap.error('--quarter is required unless --repair-shareholders is given')

    out = Path(args.out) if args.out else \
        REPO_ROOT / f"database/nse_shares_{args.quarter.replace(' ', '_')}.csv"

    if args.apply:
        apply_nse(out)
    else:
        todo = stocks_needing_shares(args.quarter)
        print(f'NSE-listed stocks missing {args.quarter} share counts: {len(todo)}')
        if args.limit:
            todo = todo[:args.limit]
            print(f'  --limit {args.limit}: fetching {len(todo)}')
        NSESharesScraper(args.quarter).run(todo, out, delay=args.delay)
