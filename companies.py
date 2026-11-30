"""
GOLDMINEBOT: every US-listed company, with its industry.

Runs on GitHub Actions once a week. It reads the SEC's official list of all
tickers, then each company's SEC profile (industry code, home state/country),
and saves data/companies.csv for the "Companies" tab in your Google Sheet.

The first run takes a while (about 10,000 companies, the SEC allows ~10 a second).
After that, only new companies are looked up, so weekly runs are quick.
Only Python's standard library is used.
"""
import csv
import json
import os
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_CSV = os.path.join(HERE, "data", "companies.csv")
CACHE = os.path.join(HERE, "data", "companies_cache.json")
CONTACT = os.environ.get("SEC_CONTACT", "").strip() or "goldminebot-research@example.com"
HEADERS = {"User-Agent": "GOLDMINEBOT personal research " + CONTACT, "Accept-Encoding": "identity"}
MAX_LOOKUPS = int(os.environ.get("MAX_LOOKUPS", "12000"))   # safety cap per run
TIME_LIMIT = int(os.environ.get("TIME_LIMIT_MIN", "80")) * 60  # stop early and save, finish next run


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1) if e.code in (403, 429) else 2)
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(2)


def sector(sic):
    """Plain-English sector from the SEC industry code (SIC)."""
    try:
        s = int(sic)
    except (TypeError, ValueError):
        return "Other"
    if s == 6770:
        return "Blank check (SPAC)"
    if 2833 <= s <= 2836 or 3841 <= s <= 3851 or 8000 <= s <= 8099 or s == 5122 or s == 8731:
        return "Health care"
    if 3570 <= s <= 3579 or 3661 <= s <= 3679 or 7370 <= s <= 7379 or s in (3812, 3825, 3826, 3827, 3829):
        return "Technology" if s != 3812 else "Aerospace & defense"
    if 3720 <= s <= 3729 or 3760 <= s <= 3769 or s == 3480 or s == 3482:
        return "Aerospace & defense"
    if 3710 <= s <= 3716 or s == 3714 or 5010 <= s <= 5015 or 5500 <= s <= 5599:
        return "Autos"
    if 1300 <= s <= 1399 or 2900 <= s <= 2999 or 4610 <= s <= 4619 or 4922 <= s <= 4925 or s == 5171 or s == 5172:
        return "Energy"
    if 4900 <= s <= 4999:
        return "Utilities"
    if 4800 <= s <= 4899 or 2700 <= s <= 2799 or 7800 <= s <= 7841:
        return "Media & telecom"
    if 6500 <= s <= 6553 or s == 6798:
        return "Real estate"
    if 6000 <= s <= 6799:
        return "Finance & insurance"
    if 5200 <= s <= 5999:
        return "Retail & restaurants"
    if 4000 <= s <= 4799:
        return "Transportation"
    if 1000 <= s <= 1499:
        return "Mining & materials"
    if 1500 <= s <= 1799:
        return "Construction"
    if 100 <= s <= 999:
        return "Agriculture"
    if 2000 <= s <= 2399 or 2840 <= s <= 2844 or 3140 <= s <= 3149 or 3630 <= s <= 3639 or 3940 <= s <= 3949:
        return "Consumer goods"
    if 2800 <= s <= 2899 or 3300 <= s <= 3399 or 2600 <= s <= 2699 or 3200 <= s <= 3299:
        return "Mining & materials"
    if 2000 <= s <= 3999:
        return "Industrial & manufacturing"
    if 5000 <= s <= 5199:
        return "Wholesale"
    if 7000 <= s <= 8999:
        return "Services"
    return "Other"


def main():
    started = time.time()
    raw = json.loads(get("https://www.sec.gov/files/company_tickers_exchange.json"))
    fields = raw["fields"]
    rows = [dict(zip(fields, r)) for r in raw["data"]]
    print(f"SEC list: {len(rows)} tickers")

    cache = {}
    if os.path.exists(CACHE):
        with open(CACHE) as f:
            cache = json.load(f)

    ciks = []
    for r in rows:
        c = str(r["cik"])
        if c not in cache and c not in ciks:
            ciks.append(c)
    print(f"New companies to look up: {len(ciks)}")

    done = 0
    for c in ciks[:MAX_LOOKUPS]:
        if time.time() - started > TIME_LIMIT:
            print("Time limit reached; the rest will be looked up next run.")
            break
        try:
            d = get(f"https://data.sec.gov/submissions/CIK{c.zfill(10)}.json")
        except Exception as e:  # noqa: BLE001
            print(f"CIK {c}: {e}")
            time.sleep(1)
            continue
        info = {"sic": "", "industry": "", "where": ""}
        if d:
            j = json.loads(d)
            biz = (j.get("addresses") or {}).get("business") or {}
            info = {
                "sic": j.get("sic") or "",
                "industry": (j.get("sicDescription") or "").strip(),
                "where": (biz.get("stateOrCountryDescription") or biz.get("stateOrCountry") or "").strip(),
            }
        cache[c] = info
        done += 1
        if done % 500 == 0:
            print(f"  looked up {done}")
            with open(CACHE, "w") as f:
                json.dump(cache, f)
        time.sleep(0.12)  # stay under the SEC's 10 requests a second

    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    with open(CACHE, "w") as f:
        json.dump(cache, f)

    out = []
    for r in rows:
        info = cache.get(str(r["cik"]), {})
        ticker = str(r["ticker"]).upper().replace("-", ".")
        industry = (info.get("industry") or "").title()
        where = (info.get("where") or "").strip()
        where = where.upper() if len(where) <= 3 else where.title()  # "CA" stays "CA", "CAYMAN ISLANDS" → "Cayman Islands"
        out.append([ticker, r["name"], r.get("exchange") or "", sector(info.get("sic")), industry, where, r["cik"]])
    out.sort(key=lambda x: (x[3], x[4], x[0]))
    with open(OUT_CSV, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Ticker", "Company", "Exchange", "Sector", "Industry", "Based in", "CIK"])
        w.writerows(out)
    print(f"Saved {len(out)} companies ({done} looked up this run)")


if __name__ == "__main__":
    main()
