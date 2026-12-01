"""
GOLDMINEBOT: "Copy a pro" data fetcher.

Runs on GitHub Actions (the SEC blocks Google Apps Script, but allows normal
scripts that identify themselves). It reads each pilot's two latest Form 13F
filings from SEC EDGAR, turns CUSIP codes into tickers (OpenFIGI, then the
SEC company list), and saves everything to data/copy.json in this repo.
Apps Script then reads that public file.

It also:
- adds any investors you typed into the app ("Add an investor"), found by fund name or SEC number
- collects recent insider BUYS (Form 4, open-market purchases) for your Robinhood stocks,
  the pros' stocks and your Themes' stocks, saved to data/insiders.json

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
from datetime import datetime, timedelta, timezone

PILOTS = {
    "buffett": {"name": "Warren Buffett", "fund": "Berkshire Hathaway", "cik": "1067983"},
    "lilu": {"name": "Li Lu", "fund": "Himalaya Capital", "cik": "1709323"},
    # Since Pershing Square Inc. went public (2026), its 13F is filed under a new SEC number; keep the old one too
    # skip: Pershing Square's own shares (PS, PSUS) aren't an investment idea to copy
    "ackman": {"name": "Bill Ackman", "fund": "Pershing Square", "cik": "2026053", "more_ciks": ["1336528"], "skip": ["PS", "PSUS"]},
}
FILINGS_PER_PILOT = 2
TOP_ROWS = 30          # biggest holdings to look up tickers for
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "data", "copy.json")
INSIDERS = os.path.join(HERE, "data", "insiders.json")
INSIDER_DAYS = 30           # how far back to look for insider buys
INSIDER_MAX_TICKERS = 70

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
    uniq, seen = [], set()
    for f in out:
        if f["acc"] not in seen:
            seen.add(f["acc"])
            uniq.append(f)
    return uniq[:n]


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


def app_info():
    """Investors you added and stocks to watch, from your GOLDMINEBOT app (same secret the bot uses)."""
    url, token = os.environ.get("SHEET_WEBHOOK_URL", "").strip(), os.environ.get("SHEET_TOKEN", "").strip()
    if not url or not token:
        print("No SHEET_WEBHOOK_URL/SHEET_TOKEN: skipping your added investors and Robinhood stocks")
        return {}
    try:
        q = urllib.parse.urlencode({"token": token, "want": "research"})
        d = json.loads(get(url + ("&" if "?" in url else "?") + q))
        if d.get("error"):
            print("App said:", d["error"])
            return {}
        return d
    except Exception as e:  # noqa: BLE001
        print("Couldn't read the app:", e)
        return {}


def slug(text):
    return "x_" + re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:30]


def resolve(query):
    """Fund name (or SEC number) → the SEC filer that files 13F reports."""
    q = query.strip()
    if re.fullmatch(r"\d{1,10}", q):
        d = json.loads(sec(f"https://data.sec.gov/submissions/CIK{q.zfill(10)}.json"))
        if not any(f == "13F-HR" for f in d.get("filings", {}).get("recent", {}).get("form", [])):
            return {"error": f"SEC number {q} ({d.get('name', '?')}) doesn't file 13F reports"}
        return {"cik": str(int(q)), "name": d.get("name", q)}
    words = [w for w in norm(q).split() if len(w) > 1]
    if not words:
        return {"error": "Type a fund name"}
    text = get("https://www.sec.gov/Archives/edgar/cik-lookup-data.txt", SEC_HEADERS)
    cands = {}
    for line in text.splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) < 3:
            continue
        name, cik = parts[0], parts[1]
        n = norm(name).split()
        if all(w in n for w in words):
            cands.setdefault(cik.lstrip("0"), name)
        if len(cands) >= 25:
            break
    best = None
    for cik, name in list(cands.items())[:15]:
        try:
            d = json.loads(sec(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json"))
        except Exception:  # noqa: BLE001
            continue
        rec = d.get("filings", {}).get("recent", {})
        dates = [rec["filingDate"][i] for i, f in enumerate(rec.get("form", [])) if f == "13F-HR"]
        if dates and (best is None or max(dates) > best["last"]):
            best = {"cik": cik, "name": d.get("name", name), "last": max(dates)}
    if not best:
        return {"error": "No 13F filer found for \"" + q + "\". Try the fund's name (e.g. Duquesne Family Office) or its SEC number.",
                "candidates": list(cands.values())[:5]}
    return {"cik": best["cik"], "name": best["name"]}


def pilot_data(p, known):
    """Newest filings that actually list stocks (some 13F filings are just a cover page pointing elsewhere)."""
    good = []
    for f in filings([p["cik"]] + p.get("more_ciks", []), FILINGS_PER_PILOT + 4):
        try:
            rows = holdings_table(f["cik"], f["acc"])
        except Exception as e:  # noqa: BLE001
            print(f"  skipping {f['filed']} filing {f['acc']}: {e}")
            continue
        if not rows:
            print(f"  skipping {f['filed']} filing {f['acc']}: no stocks listed")
            continue
        top = rows[:TOP_ROWS]
        tickers(top, known)
        skip = set(p.get("skip", []))
        rows = [r for r in rows if known.get(r["cusip"]) not in skip]
        total = sum(r["value"] for r in rows) or 1
        f["holdings"] = [
            {"sym": known[r["cusip"]], "name": r["name"], "w": round(r["value"] / total, 6)}
            for r in rows[:TOP_ROWS] if r["cusip"] in known
        ]
        good.append(f)
        if len(good) >= FILINGS_PER_PILOT:
            break
    if not good:
        raise RuntimeError("no filings with a stock list")
    return good


# ---------- Insider buys (Form 4) ----------
INSIDER_VERSION = 2  # bump to re-read everything after a fix


def insider_buys(syms, old):
    if old.get("v") != INSIDER_VERSION:
        old = {}
    seen = old.get("seen", {})  # accession -> True (already read)
    buys = [b for b in old.get("buys", [])]
    since = (datetime.now(timezone.utc) - timedelta(days=INSIDER_DAYS)).strftime("%Y-%m-%d")
    try:
        lst = json.loads(sec("https://www.sec.gov/files/company_tickers.json"))
    except Exception as e:  # noqa: BLE001
        print("Ticker list failed:", e)
        return old
    cik_of = {}
    for v in lst.values():
        cik_of.setdefault(v["ticker"].upper().replace("-", "."), str(v["cik_str"]))
    for sym in syms[:INSIDER_MAX_TICKERS]:
        cik = cik_of.get(sym)
        if not cik:
            continue
        try:
            d = json.loads(sec(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json"))
        except Exception:  # noqa: BLE001
            continue
        rec = d.get("filings", {}).get("recent", {})
        for i, form in enumerate(rec.get("form", [])):
            if rec["filingDate"][i] < since:
                break
            acc = rec["accessionNumber"][i]
            if form != "4" or acc in seen:
                continue
            seen[acc] = True
            try:
                buys += form4_buys(cik, acc, sym, rec["filingDate"][i])
            except Exception as e:  # noqa: BLE001
                print(f"Form 4 {acc}: {e}")
    buys = [b for b in buys if b["filed"] >= since]
    buys.sort(key=lambda b: (b["filed"], b["value"]), reverse=True)
    seen = {a: True for a in list(seen)[-4000:]}
    return {"v": INSIDER_VERSION, "buys": buys, "seen": seen}


def form4_buys(cik, acc, sym, filed):
    folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
    items = json.loads(sec(folder + "index.json")).get("directory", {}).get("item", [])
    xmls = [it["name"] for it in items if it["name"].lower().endswith(".xml")]
    if not xmls:
        return []
    root = ET.fromstring(sec(folder + urllib.parse.quote(xmls[0])).encode("utf-8"))

    # A company's filing list also includes Form 4s where the COMPANY bought someone else's stock
    # (e.g. Berkshire buying more of a company it owns 10% of). Keep only insiders buying THIS company.
    issuer = child(root, "issuer")
    icik = (child(issuer, "issuerCik").text or "").strip().lstrip("0") if issuer is not None and child(issuer, "issuerCik") is not None else ""
    if icik and icik != str(cik).lstrip("0"):
        return []

    def find(el, path):
        cur = el
        for part in path.split("/"):
            cur = child(cur, part) if cur is not None else None
        return (cur.text or "").strip() if cur is not None and cur.text else ""

    owner = child(root, "reportingOwner")
    who = find(owner, "reportingOwnerId/rptOwnerName") if owner is not None else ""
    rel = child(owner, "reportingOwnerRelationship") if owner is not None else None
    role = ""
    if rel is not None:
        title = find(rel, "officerTitle")
        if title:
            role = title
        elif find(rel, "isDirector") in ("1", "true"):
            role = "Director"
        elif find(rel, "isTenPercentOwner") in ("1", "true"):
            role = "10% owner"
    out = []
    table = child(root, "nonDerivativeTable")
    for t in (table if table is not None else []):
        if local(t.tag) != "nonDerivativeTransaction":
            continue
        if find(t, "transactionCoding/transactionCode") != "P":
            continue  # P = bought on the open market with their own money
        shares = float(find(t, "transactionAmounts/transactionShares/value") or 0)
        price = float(find(t, "transactionAmounts/transactionPricePerShare/value") or 0)
        if shares <= 0:
            continue
        out.append({"sym": sym, "who": who.title(), "role": role, "shares": round(shares), "price": round(price, 4),
                    "value": round(shares * price), "date": find(t, "transactionDate/value"), "filed": filed, "acc": acc})
    return out


def main():
    old = {}
    if os.path.exists(OUT):
        with open(OUT) as f:
            old = json.load(f)
    known = old.get("cusips", {})
    result = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "pilots": {}, "cusips": known,
              "extras": {}}
    info = app_info()

    # Your added investors: find each one's SEC number once, then remember it
    pilots = dict(PILOTS)
    for q in info.get("investors", []):
        q = str(q).strip()
        if not q:
            continue
        r = old.get("extras", {}).get(q)
        if not r or r.get("error"):
            try:
                r = resolve(q)
            except Exception as e:  # noqa: BLE001
                r = {"error": f"Lookup failed: {e}"}
        result["extras"][q] = r
        print(f"Added investor {q!r}: {r.get('name') or r.get('error')}")
        if r.get("cik"):
            pilots[slug(q)] = {"name": q.title() if not q.isdigit() else r["name"].title(), "fund": r["name"].title(),
                               "cik": r["cik"], "added": True}

    for pid, p in pilots.items():
        try:
            fl = pilot_data(p, known)
            for f in fl:
                print(f"{pid} {f['filed']}: {len(f['holdings'])} stocks with tickers")
            result["pilots"][pid] = {"name": p["name"], "fund": p["fund"], "cik": p["cik"], "filings": fl,
                                     "added": bool(p.get("added"))}
        except Exception as e:  # noqa: BLE001
            print(f"{pid} failed: {e}")
            if pid in old.get("pilots", {}):
                result["pilots"][pid] = old["pilots"][pid]  # keep yesterday's data

    if not result["pilots"]:
        sys.exit("Nothing fetched")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    if {k: v for k, v in old.items() if k != "updated"} != {k: v for k, v in result.items() if k != "updated"}:
        with open(OUT, "w") as f:
            json.dump(result, f, indent=1)
        print("Saved", OUT)
    else:
        print("Filings: no change")

    # Insider buys for: your Robinhood stocks, your Themes' stocks, then the pros' biggest stocks
    syms = [str(s).upper() for s in info.get("tickers", [])]
    for p in result["pilots"].values():
        if p.get("filings"):
            syms += [h["sym"] for h in p["filings"][0].get("holdings", []) if h["w"] >= 0.02]
    syms = list(dict.fromkeys(s for s in syms if re.fullmatch(r"[A-Z.]{1,6}", s)))
    old_ins = {}
    if os.path.exists(INSIDERS):
        with open(INSIDERS) as f:
            old_ins = json.load(f)
    ins = insider_buys(syms, old_ins)
    ins["updated"] = result["updated"]
    ins["watching"] = syms[:INSIDER_MAX_TICKERS]
    with open(INSIDERS, "w") as f:
        json.dump(ins, f, indent=1)
    print(f"Insider buys: {len(ins.get('buys', []))} in the last {INSIDER_DAYS} days across {len(ins['watching'])} stocks")


if __name__ == "__main__":
    main()
