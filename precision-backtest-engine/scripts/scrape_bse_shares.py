"""Scrape exact outstanding-share counts (and shareholder counts) from BSE.

Source: the JSON feed behind bseindia.com's shareholding-pattern page,
    api.bseindia.com/BseIndiaAPI/api/CorporatesSHPSecuritybeta/w?scripcode=<code>&qtrid=<id>

The "Grand Total" row of Table1 carries `Fld_TotalNoOfShares` exact to the unit, which
is what `outstanding_shares.csv` needs for market cap. Screener cannot supply this — its
market cap is rounded, so shares derived as mcap/price are only good to ~0.02%.

`qtrid` is a global BSE quarter id, not per-stock: 130.00 = Jun-2026, and it decrements
by 1 per quarter going back. Every response is checked against `Fld_qtrname` so a wrong
id is caught rather than silently mis-filed.

Usage
    python scripts/scrape_bse_shares.py --quarter "Jun 2026"            # scrape
    python scripts/scrape_bse_shares.py --quarter "Jun 2026" --apply    # write to db
"""
import argparse
import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pandas as pd
import requests

REPO_ROOT = Path(__file__).parent.parent

# Anchor for the global BSE quarter id. Verified against Fld_qtrname on every response.
ANCHOR_QTRID = 130.00
ANCHOR_QUARTER = pd.Period('2026Q2', freq='Q')

BASE = 'https://api.bseindia.com/BseIndiaAPI/api/CorporatesSHPSecuritybeta/w'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

MONTHS = {3: 'Mar', 6: 'Jun', 9: 'Sep', 12: 'Dec'}


def quarter_to_qtrid(quarter_label):
    """'Jun 2026' -> 130.00 (BSE's global quarter id)."""
    mon, yr = quarter_label.replace('-', ' ').split()
    p = pd.Period(f'{yr}-{mon}', freq='Q')
    return round(ANCHOR_QTRID + (p - ANCHOR_QUARTER).n, 2)


def expected_qtrname(quarter_label):
    """'Jun 2026' -> 'Jun-26' (the form BSE echoes back)."""
    mon, yr = quarter_label.replace('-', ' ').split()
    return f'{mon}-{yr[-2:]}'


def qtr_key(quarter_label):
    """'Jun 2026' -> 'Jun-2026' (the database's quarter format)."""
    return quarter_label.replace(' ', '-')


class BSESharesScraper:
    def __init__(self, quarter_label):
        self.quarter = quarter_label
        self.qtrid = quarter_to_qtrid(quarter_label)
        self.want_qtrname = expected_qtrname(quarter_label)
        self._local = threading.local()

    @property
    def session(self):
        s = getattr(self._local, 'session', None)
        if s is None:
            s = requests.Session()
            s.headers.update({
                'User-Agent': UA,
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'en-US,en;q=0.9',
                'Referer': 'https://www.bseindia.com/',
                'Origin': 'https://www.bseindia.com',
                'Sec-Fetch-Site': 'same-site',
            })
            try:
                s.get('https://www.bseindia.com/', timeout=15)
            except Exception:
                pass
            self._local.session = s
        return s

    def fetch(self, code, retries=4):
        """Return the Grand Total row for this scrip/quarter, or None.

        BSE's feed is intermittent: the same scrip can serve a full payload one hour and a
        bare `{}` the next. Only a response that actually carries the category table counts
        as evidence of "did not file" — an empty body is treated as transient and retried,
        otherwise flaky responses masquerade as missing filings.
        """
        for attempt in range(retries):
            try:
                r = self.session.get(BASE, params={'scripcode': code, 'qtrid': f'{self.qtrid:.2f}'},
                                     timeout=20)
                if r.status_code == 429:
                    time.sleep((2 ** attempt) * 5)
                    continue
                if r.status_code != 200 or r.text.strip()[:1] not in '[{':
                    time.sleep(1.5 * (attempt + 1))
                    continue
                d = r.json()
            except Exception:
                time.sleep(1.5)
                continue

            table, table1 = d.get('Table') or [], d.get('Table1') or []
            if not table1:
                # empty skeleton - no evidence either way, so retry rather than conclude
                time.sleep(2.0 * (attempt + 1))
                continue

            # Table1 present: this IS the answer. qtrname absent => stock has not filed.
            qtrname = table[0].get('Fld_qtrname') if table else None
            if not qtrname:
                return None
            if str(qtrname).strip() != self.want_qtrname:
                return {'_mismatch': str(qtrname).strip()}

            for row in table1:
                if 'Grand Total' in str(row.get('Fld_ShortName', '')):
                    shares = row.get('Fld_TotalNoOfShares') or 0
                    if not shares:
                        return None
                    return {
                        'total_shares': int(shares),
                        'total_shareholders': int(row.get('Fld_NoOfShareHolders') or 0),
                        'fully_paid_shares': int(row.get('Fld_NoOfFullyPaidShares') or 0),
                        'dr_shares': int(row.get('Fld_NoOfDRShares') or 0),
                    }
            return None
        return None

    def run(self, stocks, out_file, workers=3, delay=0.8):
        out_file = Path(out_file)
        done = set()
        rows = []
        if out_file.exists():
            prev = pd.read_csv(out_file)
            rows = prev.to_dict('records')
            done = set(prev['isin'])
        todo = [s for s in stocks if s['isin'] not in done]
        print(f'{self.quarter} (qtrid {self.qtrid:.2f}): {len(done)} already done, {len(todo)} to fetch')

        mismatches, misses, lock = [], 0, threading.Lock()

        def one(stock):
            res = self.fetch(stock['bse_code'])
            if not res:
                return None
            if '_mismatch' in res:
                return ('mismatch', stock, res['_mismatch'])
            return ('ok', stock, res)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(one, s): s for s in todo}
            for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
                try:
                    out = fut.result()
                except Exception:
                    out = None
                if out is None:
                    misses += 1
                elif out[0] == 'mismatch':
                    mismatches.append((out[1]['bse_code'], out[2]))
                else:
                    _, stock, res = out
                    rows.append({'isin': stock['isin'], 'bse_code': stock['bse_code'],
                                 'quarter': qtr_key(self.quarter), **res})
                if i % 100 == 0:
                    with lock:
                        pd.DataFrame(rows).to_csv(out_file, index=False)
                    print(f'  [{i}/{len(todo)}] got={len(rows)} no-filing={misses} '
                          f'mismatch={len(mismatches)}')
                time.sleep(delay)

        pd.DataFrame(rows).to_csv(out_file, index=False)
        print(f'\nDone. {len(rows)} rows -> {out_file}')
        print(f'  no filing for this quarter: {misses}')
        if mismatches:
            print(f'  !! qtrname mismatches ({len(mismatches)}): {mismatches[:5]}')
        return out_file


def load_universe():
    mi = pd.read_parquet(REPO_ROOT / 'database/master_identifiers.parquet').drop_duplicates('isin')
    mi = mi[mi['bse_code'].notna()]
    return [{'isin': r['isin'], 'bse_code': str(int(r['bse_code']))} for _, r in mi.iterrows()]


def apply_shares(csv_files, rebuild_outstanding=True):
    """Write scraped share counts into the parquet, then rebuild outstanding_shares.csv.

    Later files win, so pass oldest-first (e.g. Mar then Jun).
    """
    shp_path = REPO_ROOT / 'database/shareholding_patterns.parquet'
    sh = pd.read_parquet(shp_path)

    updated = added = 0
    for f in csv_files:
        d = pd.read_csv(f)
        if d.empty:
            continue
        for _, r in d.iterrows():
            mask = (sh['isin'] == r['isin']) & (sh['quarter'] == r['quarter'])
            if mask.any():
                sh.loc[mask, 'total_outstanding_shares'] = float(r['total_shares'])
                if r['total_shareholders'] > 0:
                    sh.loc[mask, 'total_shareholders'] = float(r['total_shareholders'])
                updated += 1
            else:
                added += 1
    sh.to_parquet(shp_path, index=False)
    print(f'parquet: {updated} rows given exact share counts ({added} had no matching row)')

    if rebuild_outstanding:
        sh['qd'] = pd.to_datetime(sh['quarter'], format='%b-%Y', errors='coerce')
        valid = sh[sh['total_outstanding_shares'] > 0].sort_values('qd')
        latest = valid.groupby('isin').tail(1)
        out = latest[['isin', 'total_outstanding_shares', 'quarter', 'data_source']].rename(
            columns={'quarter': 'data_quarter'})
        out_path = REPO_ROOT / 'database/outstanding_shares.csv'
        out.to_csv(out_path, index=False)
        print(f'outstanding_shares.csv rebuilt: {len(out)} stocks -> {out_path}')
        print(out['data_quarter'].value_counts().head(6).to_string())


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--quarter', action='append', required=True,
                    help="Quarter, e.g. 'Jun 2026'. Repeatable; applied oldest-first.")
    ap.add_argument('--out', default=None, help='Results CSV (default per quarter).')
    ap.add_argument('--workers', type=int, default=3)
    ap.add_argument('--delay', type=float, default=0.8)
    ap.add_argument('--limit', type=int, default=None, help='Only first N stocks (smoke test).')
    ap.add_argument('--apply', action='store_true',
                    help='Merge existing results CSVs into the database and exit.')
    args = ap.parse_args()

    def out_for(q):
        return Path(args.out) if args.out else \
            REPO_ROOT / f"database/bse_shares_{q.replace(' ', '_')}.csv"

    if args.apply:
        apply_shares([out_for(q) for q in args.quarter])
    else:
        universe = load_universe()
        if args.limit:
            universe = universe[:args.limit]
        for q in args.quarter:
            BSESharesScraper(q).run(universe, out_for(q), workers=args.workers, delay=args.delay)
