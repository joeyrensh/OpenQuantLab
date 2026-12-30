import os, sys, resource, time, csv
sys.path.insert(0, "/root/openquantlab")
import pandas as pd
from finance.utility.tickerinfo import TickerInfo

def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024

BASE = rss()
tickers = TickerInfo("20261230", "cn")
all_files = tickers.files
with open(all_files[-1]) as fh:
    sample = [r["symbol"] for r in csv.DictReader(fh) if r.get("symbol")][:500]
print(f"BASELINE peakRSS={BASE}MB files={len(all_files)}")

for label, kwargs in (
    ("1y", dict(target_symbols=sample, start_date="2025-12-30")),
    ("5y", dict(target_symbols=sample, start_date="2020-01-01")),
    ("full", dict(target_symbols=sample)),
):
    if label != sys.argv[1]:
        continue
    t0 = time.time()
    df = tickers.get_history_data(**kwargs)
    n = len(df)
    del df
    print(f"{sys.argv[1]:5s} rows={n:>7d} peakRSS={rss()}MB elapsed={time.time()-t0:.1f}s")
