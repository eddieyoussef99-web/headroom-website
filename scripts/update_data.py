#!/usr/bin/env python3
"""Keeps headroom-data.json up to date from official sources.

- Cash rate: RBA statistical table A2 (CSV)
- Inflation (CPI) and groups: ABS Data API, dataflow CPI (monthly)
- Wages (WPI): ABS Data API, dataflow WPI (quarterly)

Rules: only official figures; every number is range-checked; if a source fails or looks
wrong, the previous figures are kept and the run is marked as failed so GitHub emails you.
"""
import csv, io, json, sys, datetime as dt, urllib.request

DATA_FILE = 'headroom-data.json'
UA = {'User-Agent': 'Headroom data updater (hello@getheadroom.com.au)'}
TODAY = dt.date.today()
MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
# Known ABS release dates (add more when the ABS publishes its calendar). Otherwise an estimate is shown.
KNOWN_CPI_RELEASES = ['2027-01-06', '2027-01-27']
KNOWN_WPI_RELEASES = []
problems = []


def get(url, accept=None):
    headers = dict(UA)
    if accept:
        headers['Accept'] = accept
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode('utf-8-sig', errors='replace')


def in_range(v, lo, hi):
    return isinstance(v, (int, float)) and lo <= v <= hi


def parse_date(s):
    s = s.strip()
    for f in ('%d-%b-%Y', '%d/%m/%Y', '%Y-%m-%d', '%d-%b-%y'):
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def fmt_day(d):
    return f"{d.day} {MON[d.month - 1]}"


# ---------- RBA cash rate (table A2) ----------
def rba_changes(text):
    """Returns [(effective_date, new_cash_rate_target)] oldest first."""
    rows = list(csv.reader(io.StringIO(text)))
    ids = next((r for r in rows if r and r[0].strip().lower() == 'series id'), None)
    if not ids:
        raise ValueError('A2: no Series ID row')
    try:
        col = [c.strip() for c in ids].index('ARBAMPCNCRT')
    except ValueError:
        raise ValueError('A2: New Cash Rate Target column not found')
    out = []
    for r in rows[rows.index(ids) + 1:]:
        if len(r) <= col:
            continue
        d = parse_date(r[0])
        try:
            v = float(r[col])
        except ValueError:
            continue
        if d:
            out.append((d, v))
    out.sort()
    if not out:
        raise ValueError('A2: no data rows')
    return out


def rate_on(changes, day):
    rate = None
    for d, v in changes:
        if d <= day:
            rate = v
    return rate


def update_cash(data):
    changes = rba_changes(get('https://www.rba.gov.au/statistics/tables/csv/a2-data.csv'))
    cash = rate_on(changes, TODAY + dt.timedelta(days=1))
    year_ago = rate_on(changes, TODAY - dt.timedelta(days=365))
    if not (in_range(cash, 0, 20) and in_range(year_ago, 0, 20)):
        raise ValueError(f'cash rate out of range: {cash}, {year_ago}')
    # Most recent RBA decision day that has passed (decisions are announced 2:30pm Sydney time)
    now = dt.datetime.now(dt.timezone.utc)
    past = [d for d in data.get('rbaDecisions', []) if dt.datetime.fromisoformat(d['iso'].replace('Z', '+00:00')) <= now]
    note = data.get('cashNote', '')
    if past:
        last_iso = max(past, key=lambda d: d['iso'])['iso']
        decision_day = dt.datetime.fromisoformat(last_iso.replace('Z', '+00:00')).astimezone(dt.timezone(dt.timedelta(hours=10))).date()
        before = rate_on(changes, decision_day)
        after = rate_on(changes, decision_day + dt.timedelta(days=1))
        if before is not None and after is not None:
            diff = round(after - before, 2)
            if diff > 0:
                note = f'Raised {diff:.2f}% on {fmt_day(decision_day)}'
            elif diff < 0:
                note = f'Cut {abs(diff):.2f}% on {fmt_day(decision_day)}'
            else:
                note = f'Held on {fmt_day(decision_day)}'
    # History: a year ago, then each change since
    start = TODAY - dt.timedelta(days=365)
    hist = [{'label': 'Year ago', 'rate': year_ago}]
    prev = year_ago
    for d, v in changes:
        if start < d <= TODAY + dt.timedelta(days=1) and round(v - prev, 4) != 0:
            hist.append({'label': MON[d.month - 1], 'rate': v})
            prev = v
    data.update(cash=cash, cashYearAgo=year_ago, cashNote=note, history=hist)


# ---------- ABS Data API helpers ----------
def abs_rows(dataflow, months_back):
    start = (TODAY - dt.timedelta(days=31 * months_back)).strftime('%Y-%m')
    url = f'https://data.api.abs.gov.au/rest/data/ABS,{dataflow}/all?startPeriod={start}&format=csvfilewithlabels'
    return list(csv.DictReader(io.StringIO(get(url))))


def col(row, name):
    """Code and label for a dimension, lower-cased, as 'code: label'.
    Handles both ABS layouts: 'MEASURE: Measure' headers with '3: Label' cells,
    or separate columns ('MEASURE' = '3' followed by 'Measure' = 'Label')."""
    keys = list(row.keys())
    for i, k in enumerate(keys):
        if k and k.split(':')[0].strip().upper() == name:
            v = (row.get(k) or '').strip()
            if ': ' not in v and i + 1 < len(keys):
                nxt = keys[i + 1] or ''
                if nxt and not nxt.isupper() and nxt.split(':')[0].strip().upper() != nxt.split(':')[0].strip():
                    lab = (row.get(nxt) or '').strip()
                    if lab:
                        v = f'{v}: {lab}'
            return v.lower()
    return ''


def label(row, name):
    """Just the label part of 'code: Label' (lower-case)."""
    v = col(row, name)
    return v.split(': ', 1)[1].strip() if ': ' in v else v.strip()


def ok(row, dim, want):
    if dim == 'INDEX':
        return label(row, dim) == want  # exact, so 'Housing' doesn't match other housing series
    if isinstance(want, tuple):  # any of these exact labels
        return label(row, dim) in want
    if isinstance(want, list):  # all of these words
        return all(w in col(row, dim) for w in want)
    return want in col(row, dim)


def latest(rows, match):
    best = None
    for r in rows:
        if all(ok(r, dim, want) for dim, want in match.items()):
            per = col(r, 'TIME_PERIOD')
            try:
                val = float(r.get('OBS_VALUE') or '')
            except ValueError:
                continue
            if best is None or per > best[0]:
                best = (per, val)
    return best


def period_label(per, quarterly=False):
    # per like '2026-10' (monthly) or '2026-q3' (quarterly)
    y = int(per[:4])
    if quarterly:
        q = int(per[-1])
        return y, q * 3
    return y, int(per[5:7])


def next_release(known, ref_year, ref_month, lag_months):
    for s in known:
        d = dt.date.fromisoformat(s)
        if d >= TODAY:
            return f'{DOW[d.weekday()]} {d.day} {MON[d.month - 1]}'
    m = ref_month + lag_months
    y = ref_year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    return f'{MON[m - 1]} {y}'


def describe(rows, dataflow):
    """Printed to the log when figures can't be matched, so the format can be checked."""
    if not rows:
        return f'{dataflow}: the ABS returned no rows'
    sample = {k: v for k, v in list(rows[0].items())[:16]}
    return f'{dataflow}: {len(rows)} rows; columns {list(rows[0].keys())}; first row {sample}'


def update_cpi(data):
    rows = abs_rows('CPI', 4)
    base = {'MEASURE': ['previous year'], 'TSEST': 'original',
            'REGION': ('australia', 'weighted average of eight capital cities'), 'FREQ': 'month'}
    found = {}
    for key, idx in [('cpi', 'all groups cpi'), ('food', 'food and non-alcoholic beverages'), ('housing', 'housing'), ('transport', 'transport')]:
        m = dict(base)
        m['INDEX'] = idx
        res = latest(rows, m)
        if not res or not in_range(res[1], -10, 30):
            print(describe(rows, 'CPI'))
            raise ValueError(f'CPI {key}: missing or out of range ({res})')
        found[key] = res
    per = found['cpi'][0]
    y, mth = period_label(per)
    data.update({k: round(v[1], 1) for k, v in found.items()})
    data['cpiNote'] = f'Year to {MON[mth - 1]}, ABS'
    data['nextCpi'] = next_release(KNOWN_CPI_RELEASES, y, mth, 2)


def update_wpi(data):
    rows = abs_rows('WPI', 9)
    m = {'MEASURE': ['previous year'], 'INDEX': 'total hourly rates of pay excluding bonuses', 'SECTOR': 'private and public',
         'INDUSTRY': 'all industries', 'TSEST': 'seasonally adjusted', 'REGION': 'australia'}
    res = latest(rows, m)
    if not res or not in_range(res[1], -5, 20):
        print(describe(rows, 'WPI'))
        raise ValueError(f'WPI: missing or out of range ({res})')
    y, mth = period_label(res[0], quarterly=True)
    data['wpi'] = round(res[1], 1)
    data['wpiNote'] = f'Year to {MON[mth - 1]} qtr, ABS'
    data['nextWpi'] = next_release(KNOWN_WPI_RELEASES, y, mth, 5)


def main():
    with open(DATA_FILE, encoding='utf-8') as f:
        data = json.load(f)
    before = json.dumps(data, sort_keys=True)
    for name, fn in [('RBA cash rate', update_cash), ('ABS CPI', update_cpi), ('ABS WPI', update_wpi)]:
        try:
            fn(data)
        except Exception as e:  # keep previous figures for this part
            problems.append(f'{name}: {e}')
    upcoming = [d for d in data.get('rbaDecisions', []) if d['iso'] > dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')]
    if len(upcoming) < 2:
        problems.append('Fewer than 2 upcoming RBA dates listed: add next year\'s dates to rbaDecisions')
    if json.dumps(data, sort_keys=True) != before:
        data['updated'] = f'{TODAY.day} {MON[TODAY.month - 1]} {TODAY.year}'
        with open(DATA_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write('\n')
        print('Updated headroom-data.json')
    else:
        print('No changes')
    if problems:
        print('PROBLEMS:\n- ' + '\n- '.join(problems))
        sys.exit(1)


if __name__ == '__main__':
    main()
