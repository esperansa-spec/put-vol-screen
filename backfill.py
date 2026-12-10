"""
One-off IV backfill for a newly added US name. Run by .github/workflows/backfill.yml.

Approximates the screen's 90-day constant-maturity ATM implied vol for past dates from
Yahoo's daily price history of option contracts that are still listed today:
  per past date D: spot = stock close on D; in the two listed expiries either side of 90 days
  from D, take the strikes bracketing spot, solve Black-Scholes IV from each contract's close
  on D (call and put averaged), interpolate to spot and then to 90 days in total variance.
Uses the same maths as screen.py. Closes are last trades, not bid/ask mids, so the points are
approximate. Dates that already hold a stored IV are never overwritten.

Usage: python backfill.py SPCX [calendar_days_back=200]
"""
from __future__ import annotations

import datetime as dt
import json
import statistics
import sys
import time

import yfinance as yf

from screen import RATE, TENOR, atm_from_strikes, cm_vol, implied

MIN_DTE, MIN_POINTS, SPIKE = 7, 10, 0.30


def day(ts):
    return ts.date() if hasattr(ts, "date") else ts


def hist(sym, start):
    """-> {date: (close, volume)} for a stock or an option contract."""
    df = yf.Ticker(sym).history(start=start.isoformat(), auto_adjust=False)
    out = {}
    for ts, r in df.iterrows():
        c = r.get("Close"); v = r.get("Volume")
        if c is not None and c == c and c > 0:
            out[day(ts)] = (float(c), float(v) if v is not None and v == v else 0.0)
    return out


def main():
    tk = sys.argv[1].upper() if len(sys.argv) > 1 else "SPCX"
    back = int(sys.argv[2]) if len(sys.argv) > 2 else 200
    today = dt.date.today(); start = today - dt.timedelta(days=back)
    key = f"US|{tk}"

    spot = {d: c for d, (c, _) in hist(tk, start).items() if d < today}
    t = yf.Ticker(tk)
    exps = sorted(dt.date.fromisoformat(e) for e in (t.options or []))
    print(f"{tk}: {len(spot)} price days from {min(spot) if spot else None}; {len(exps)} listed expiries", flush=True)
    if not spot or not exps:
        sys.exit("no prices or no listed options")

    chains, series = {}, {}

    def chain(e):
        if e not in chains:
            ch = t.option_chain(e.isoformat()); m = {}
            for df, call in ((ch.calls, True), (ch.puts, False)):
                for _, r in df.iterrows():
                    m[(float(r["strike"]), call)] = r["contractSymbol"]
            chains[e] = m; time.sleep(0.3)
        return chains[e]

    def contract(e, k, call):
        sym = chain(e).get((k, call))
        if sym is None:
            return {}, False
        if sym not in series:
            try:
                h = hist(sym, start)
            except Exception as ex:
                print(f"  {sym}: {ex}", flush=True); h = {}
            series[sym] = (h, any(v > 0 for _, v in h.values()))     # some feeds carry no volume at all
            time.sleep(0.25)
        return series[sym]

    def strikes(e, s):
        ks = sorted({k for k, c in chain(e) if c} & {k for k, c in chain(e) if not c})
        five = [k for k in ks if abs(k / 5 - round(k / 5)) < 1e-9]       # round strikes trade most
        for pool in (five, ks):
            lo = max((k for k in pool if k <= s), default=None); hi = min((k for k in pool if k >= s), default=None)
            if lo is not None and hi is not None and hi - lo <= 0.12 * s:
                return {lo, hi}
        return set()

    def exp_vol(e, d, s):
        T = (e - d).days / 365.0; pts = []
        for k in strikes(e, s):
            both = []
            for call in (True, False):
                h, has_vol = contract(e, k, call)
                if d not in h:
                    continue
                px, vol = h[d]
                if has_vol and vol <= 0:
                    continue                                          # no trade that day: stale close
                v = implied(px, s, k, T, RATE["US"], call)
                if v:
                    both.append(v)
            if len(both) == 2:                                        # call + put: cancels most spot-timing error
                pts.append((k, sum(both) / 2))
        return atm_from_strikes(pts, s) if pts else None

    raw = {}
    for d in sorted(spot):
        s = spot[d]
        dte = [((e - d).days, e) for e in exps if (e - d).days >= MIN_DTE]
        lo = [x for x in dte if x[0] <= TENOR]; hi = [x for x in dte if x[0] >= TENOR]
        pts = []
        for side in (lo[::-1][:4], hi[:4]):                             # nearest expiry first; step out when a
            for n, e in side:                                             # contract was not yet listed on d
                if any(p[0] == n for p in pts):
                    break
                v = exp_vol(e, d, s)
                if v:
                    pts.append((n, v)); break
        if not (any(p[0] <= TENOR for p in pts) and any(p[0] >= TENOR for p in pts)):
            continue                                                      # 90d not bracketed on this date
        v, how = cm_vol(pts, TENOR)
        if v and how == "interp" and 0.05 < v < 3:
            raw[d] = v

    ds = sorted(raw); keep = {}
    for i, d in enumerate(ds):
        nb = [raw[x] for x in ds[max(0, i - 2): i + 3] if x != d]
        if nb and abs(raw[d] / statistics.median(nb) - 1) > SPIKE:
            print(f"  drop spike {d} {raw[d]:.3f}", flush=True); continue
        keep[d] = raw[d]

    for d in sorted(keep):
        print(f"{d}  spot {spot[d]:8.2f}  iv90 {keep[d]:.4f}", flush=True)
    print(f"{tk}: {len(keep)} backfilled days ({len(series)} contracts read)", flush=True)
    if len(keep) < MIN_POINTS:
        sys.exit(f"only {len(keep)} usable days: nothing written")

    store = json.load(open("data/store.json"))
    h = store["iv"].setdefault(key, {}); added = 0
    for d, v in keep.items():
        if d.isoformat() not in h:
            h[d.isoformat()] = round(v, 4); added += 1
    store["iv"][key] = dict(sorted(h.items()))
    store.setdefault("backfill", {})[key] = {"from": min(keep).isoformat(), "to": max(keep).isoformat(), "n": added,
                                            "method": "BS IV from Yahoo daily closes of listed contracts (approx.)"}
    json.dump(store, open("data/store.json", "w"), separators=(",", ":"))
    print(f"wrote {added} days to data/store.json", flush=True)


if __name__ == "__main__":
    main()
