"""
GOLDMINEBOT: "Copy a pro" data fetcher.

Runs on GitHub Actions (the SEC blocks Google Apps Script, but allows normal
scripts that identify themselves). It reads each pilot's two latest Form 13F
filings from SEC EDGAR, turns CUSIP codes into tickers (OpenFIGI, then the
SEC company list), and saves everything to data/copy.json in this repo.
Apps Script then reads that public file.

Only Python's standard library is used.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

PILOTS = {
    "buffett": {"name": "Warren Buffett", "fund": "Berkshire Hathaway", "cik": "1067983"},
    "lilu": {"name": "Li Lu", "fund": "Himalaya Capital", "cik": "1709323"},
    # Since Pershing Square Inc. went public (2026), its 13F is filed under a new SEC number; keep the old one too
    "ackman": {"name": "Bill Ackman", "fund": "Pershing Square", "cik": "2026053", "more_ciks": ["1336528"]},
}
FILINGS_PER_PILOT = 2
TOP_ROWS = 30          # biggest holdings to look up tickers for
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "copy.json")

CONTACT = os.environ.get("SEC_CONTACT", "").strip() or "goldminebot-research@example.com"
SEC_HEADERS = {"User-Agent": "GOLDMINEBOT personal research " + CONTACT, "Accept-Encoding": "identity"}


def get(url, headers=None, data=None, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers or {}, data=data)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except Exception as e:  # noqa: BLE001
            if i == tries - 1:
                raise
            print(f"retry {url}: {e}")
            time.sleep(2 + i * 3)


def sec(url):
    time.sleep(0.25)  # SEC asks for at most 10 requests a second
    return get(url, SEC_HEADERS)


def filings(ciks, n):
    """Newest n 13F-HR filings across one or more SEC numbers (newest first)."""
    out = []
    for cik in ciks:
        d = json.loads(sec(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json"))
        rec = d.get("filings", {}).get("recent", {})
        found = 0
        for i, form in enumerate(rec.get("form", [])):
            if form == "13F-HR":
                out.append({"acc": rec["accessionNumber"][i], "filed": rec["filingDate"][i], "period": rec["reportDate"][i], "cik": cik})
                found += 1
                if found >= n:
                    break
    out.sort(key=lambda f: f["filed"], reverse=True)
    return out[:n]


def local(tag):
    return tag.split("}")[-1]


def child(el, name):
    for c in el:
        if local(c.tag) == name:
            return c
    return None


def holdings_table(cik, acc):
    folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
    items = json.loads(sec(folder + "index.json")).get("directory", {}).get("item", [])
    names = [it["name"] for it in items]
    xmls = [n for n in names if n.lower().endswith(".xml") and "primary_doc" not in n.lower()]
    if not xmls:
        raise RuntimeError(f"No holdings table in filing {acc}")
    infos = [n for n in xmls if "info" in n.lower()]
    # Some file names have spaces (e.g. "HCI 13F Q2 2025 13fhciq225.xml"), so encode them for the web address
    root = ET.fromstring(sec(folder + urllib.parse.quote(infos[0] if infos else xmls[0])).encode("utf-8"))

    by = {}
    for t in root:
        if local(t.tag) != "infoTable":
            continue
        pc = child(t, "putCall")
        if pc is not None and (pc.text or "").strip():
            continue  # skip options
        cusip = (child(t, "cusip").text or "").strip().upper()
        value = float((child(t, "value").text or "0").replace(",", "") or 0)
        name = (child(t, "nameOfIssuer").text or "").strip()
        row = by.setdefault(cusip, {"cusip": cusip, "name": name, "value": 0.0})
        row["value"] += value
    return sorted(by.values(), key=lambda r: -r["value"])


DROP = set("INC CORP CORPORATION CO COMPANY LTD PLC DEL NEW THE HLDGS HOLDINGS HOLDING GROUP CL CLASS A B C COM SA NV AG LLC LP DE MD NY".split())


def norm(s):
    words = re.sub(r"[^A-Z0-9 ]", " ", (s or "").upper()).split()
    return " ".join(w for w in words if w not in DROP)


def tickers(rows, known):
    need = [r for r in rows if r["cusip"] not in known]
    for i in range(0, len(need), 10):
        batch = need[i:i + 10]
        body = json.dumps([{"idType": "ID_CUSIP", "idValue": b["cusip"], "exchCode": "US"} for b in batch]).encode()
        try:
            res = json.loads(get("https://api.openfigi.com/v3/mapping", {"Content-Type": "application/json"}, body))
            for b, r in zip(batch, res):
                hits = [x for x in r.get("data", []) if x.get("marketSector") == "Equity" and x.get("ticker")]
                if hits:
                    known[b["cusip"]] = hits[0]["ticker"].replace("/", ".").upper()
        except Exception as e:  # noqa: BLE001
            print("OpenFIGI failed:", e)
        if i + 10 < len(need):
            time.sleep(2.6)  # 25 requests a minute without a key

    still = [r for r in rows if r["cusip"] not in known]
    if still:
        try:
            lst = json.loads(sec("https://www.sec.gov/files/company_tickers.json"))
            by_name = {}
            for v in lst.values():
                by_name.setdefault(norm(v["title"]), v["ticker"].replace("-", ".").upper())
            for r in still:
                t = by_name.get(norm(r["name"]))
                if t:
                    known[r["cusip"]] = t
        except Exception as e:  # noqa: BLE001
            print("SEC ticker list failed:", e)
    return known


def main():
    old = {}
    if os.path.exists(OUT):
        with open(OUT) as f:
            old = json.load(f)
    known = old.get("cusips", {})
    result = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "pilots": {}, "cusips": known}

    for pid, p in PILOTS.items():
        try:
            fl = filings([p["cik"]] + p.get("more_ciks", []), FILINGS_PER_PILOT)
            for f in fl:
                rows = holdings_table(f["cik"], f["acc"])
                total = sum(r["value"] for r in rows) or 1
                top = rows[:TOP_ROWS]
                tickers(top, known)
                f["holdings"] = [
                    {"sym": known[r["cusip"]], "name": r["name"], "w": round(r["value"] / total, 6)}
                    for r in top if r["cusip"] in known
                ]
                print(f"{pid} {f['filed']}: {len(rows)} stocks, {len(f['holdings'])} with tickers")
            result["pilots"][pid] = {"name": p["name"], "fund": p["fund"], "cik": p["cik"], "filings": fl}
        except Exception as e:  # noqa: BLE001
            print(f"{pid} failed: {e}")
            if pid in old.get("pilots", {}):
                result["pilots"][pid] = old["pilots"][pid]  # keep yesterday's data

    if not result["pilots"]:
        sys.exit("Nothing fetched")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    # Only rewrite the file when the filings changed, so the repo doesn't get a commit every day
    if {k: v for k, v in old.items() if k != "updated"} == {k: v for k, v in result.items() if k != "updated"}:
        print("No change")
        return
    with open(OUT, "w") as f:
        json.dump(result, f, indent=1)
    print("Saved", OUT)


if __name__ == "__main__":
    main()
