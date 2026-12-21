#!/usr/bin/env python3
"""Blancrop price robot.

Runs on GitHub Actions once a day. It reads the producer-price bulletins that the
Ministry of Agriculture (MAIA) publishes as PDF files, the official euro and dollar
rates of the National Bank of Moldova, and the hand-kept values in robot/manual.json,
and writes everything to preturi.json at the root of the repository. Blancrop
downloads that file, so every client gets new prices without a new app version.

Nothing here touches farm data or the app's code. If a source cannot be reached,
the previous values are kept and the error is written into the file.
"""
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "preturi.json")
MANUAL = os.path.join(ROOT, "robot", "manual.json")

MAIA = "https://maia.gov.md"
INDEX = MAIA + "/ro/content/analiza-pre%C8%9Burilor"
YEAR_PAGE = MAIA + "/ro/content/pre%C8%9Burile-medii-la-culturile-agricole-%C3%AEn-republica-moldova-pentru-anul-{y}"
BNM = "https://www.bnm.md/en/official_exchange_rates?get_xml=1&date={d}"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36 Blancrop-preturi"

# product name in the bulletin -> key used in Blancrop
PRODUCTS = [
    ("apple", r"mere"),
    ("plum", r"prune"),
    ("grape", r"struguri\s+de\s+mas[aă]"),
]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url, tries=3, timeout=40):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ro,en;q=0.8"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # network trouble: wait and try again
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def norm(s):
    s = unicodedata.normalize("NFC", s)
    for a, b in (("ǎ", "ă"), ("Ǎ", "Ă"), ("ş", "ș"), ("Ş", "Ș"), ("ţ", "ț"), ("Ţ", "Ț"), ("\u00a0", " ")):
        s = s.replace(a, b)
    return s


def safe_url(u):
    """Quote spaces and diacritics in a link, leave existing %xx alone."""
    p = urllib.parse.urlsplit(u)
    path = urllib.parse.quote(urllib.parse.unquote(p.path), safe="/%()._-~")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, path, p.query, p.fragment))


DATE_RE = re.compile(r"(\d{1,2})[._\s-](\d{1,2})[._\s-](20\d\d)")


def find_date(*texts):
    for t in texts:
        m = DATE_RE.search(t or "")
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                return dt.date(y, mo, d).isoformat()
            except ValueError:
                pass
    return None


def year_pages(index_html):
    """Links to the yearly bulletin pages, newest year first."""
    found = {}
    for href in re.findall(r'href="([^"]+)"', index_html):
        h = urllib.parse.unquote(href)
        m = re.search(r"pentru-anul-(20\d\d)", h)
        if m:
            found[int(m.group(1))] = urllib.parse.urljoin(MAIA, href)
    return [found[y] for y in sorted(found, reverse=True)]


def bulletin_links(page_html):
    """(date, url) for every price bulletin PDF on a yearly page."""
    out = {}
    for href, text in re.findall(r'<a[^>]+href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page_html, re.S | re.I):
        txt = norm(html.unescape(re.sub(r"<[^>]+>", " ", text)))
        url = urllib.parse.urljoin(MAIA, html.unescape(href))
        name = norm(urllib.parse.unquote(url.rsplit("/", 1)[-1]))
        low = (txt + " " + name).lower()
        if not any(k in low for k in ("estimativ", "operativ", "prețuri", "preturi")):
            continue
        d = find_date(txt, name)
        if d:
            out[d] = safe_url(url)
    return sorted(out.items())


NUM = re.compile(r"^\d+(?:[.,]\d+)?$")


def to_num(tok):
    tok = tok.strip()
    if tok in ("-", "–", "—", ""):
        return None
    if NUM.match(tok):
        v = float(tok.replace(",", "."))
        return v if 0.3 <= v <= 1000 else None
    return "bad"


def parse_bulletin(text):
    """Fruit prices from the text of one bulletin: {key: {min, max, avg}}."""
    items = {}
    for line in norm(text).splitlines():
        s = line.strip().lower()
        for key, pat in PRODUCTS:
            if key in items:
                continue
            m = re.match(pat + r"\b(.*)$", s)
            if not m:
                continue
            toks = m.group(1).split()
            vals = [to_num(t) for t in toks]
            if "bad" in vals or not (1 <= len(vals) <= 3):
                continue
            vals = (vals + [None, None, None])[:3]
            lo, hi, avg = vals
            if avg is None and lo is not None and hi is not None:
                avg = round((lo + hi) / 2, 2)
            if avg is None:
                continue  # the line is there but this product had no price that day
            if lo is not None and hi is not None and not (lo <= avg <= hi):
                continue
            items[key] = {"min": lo, "max": hi, "avg": avg}
    return items


def pdf_text(data):
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        f.write(data)
        p = f.name
    try:
        r = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", p, "-"], capture_output=True, timeout=60)
        return r.stdout.decode("utf-8", "replace")
    finally:
        os.unlink(p)


def parse_bnm(xml):
    rates = {}
    for block in re.findall(r"<Valute\b.*?</Valute>", xml, re.S):
        c = re.search(r"<CharCode>\s*([A-Z]{3})\s*</CharCode>", block)
        v = re.search(r"<Value>\s*([\d.,]+)\s*</Value>", block)
        n = re.search(r"<Nominal>\s*(\d+)\s*</Nominal>", block)
        if c and v:
            rates[c.group(1)] = round(float(v.group(1).replace(",", ".")) / (int(n.group(1)) if n else 1), 4)
    return rates


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def update_maia(out, today):
    hist = out.setdefault("history", {})
    seen = set(out.setdefault("bulletins", []))
    idx = fetch(INDEX).decode("utf-8", "replace")
    pages = year_pages(idx)[:2] or [YEAR_PAGE.format(y=today.year), YEAR_PAGE.format(y=today.year - 1)]
    links = []
    for p in pages:
        try:
            links += bulletin_links(fetch(p).decode("utf-8", "replace"))
        except Exception as e:
            log("year page failed", p, e)
    if not links:
        raise RuntimeError("no bulletins found on the MAIA pages")
    links = sorted(dict(links).items())
    newest = None
    for d, url in links:
        if d in seen:
            newest = (d, url)
            continue
        try:
            items = parse_bulletin(pdf_text(fetch(url)))
        except Exception as e:
            log("bulletin failed", d, url, e)
            continue
        log("bulletin", d, items)
        seen.add(d)
        for k, v in items.items():
            rows = [r for r in hist.setdefault(k, []) if r[0] != d]
            rows.append([d, v["min"], v["max"], v["avg"]])
            hist[k] = sorted(rows)
        newest = (d, url)
    out["bulletins"] = sorted(seen)
    if newest:
        d, url = newest
        items = {k: {"min": r[1], "max": r[2], "avg": r[3], "date": r[0]} for k, rows in hist.items() for r in [rows[-1]]}
        out["maia"] = {"date": d, "url": url, "items": items}
    out.pop("maia_err", None)


def update_fx(out, today):
    for back in range(0, 6):
        d = today - dt.timedelta(days=back)
        try:
            rates = parse_bnm(fetch(BNM.format(d=d.strftime("%d.%m.%Y"))).decode("utf-8", "replace"))
        except Exception as e:
            log("bnm failed", d, e)
            continue
        if "EUR" in rates:
            out["fx"] = {"EUR": rates["EUR"], "USD": rates.get("USD"), "date": d.isoformat(), "src": "BNM"}
            out.pop("fx_err", None)
            return
    raise RuntimeError("no exchange rate from BNM")


def main():
    today = dt.date.today()
    out = load(OUT, {})
    out["v"] = 1
    try:
        update_maia(out, today)
    except Exception as e:
        out["maia_err"] = str(e)[:300]
        log("MAIA:", e)
    try:
        update_fx(out, today)
    except Exception as e:
        out["fx_err"] = str(e)[:300]
        log("BNM:", e)
    try:
        with open(MANUAL, encoding="utf-8") as f:
            man = json.load(f)
        out["manual"] = man.get("prices", {})
        out["irig"] = man.get("irrigation", {})
        out.pop("manual_err", None)
    except Exception as e:  # a typo in manual.json: keep the old values and say so
        out["manual_err"] = str(e)[:300]
        log("manual.json:", e)
    out["checked"] = today.isoformat()
    out["src"] = {"maia": INDEX, "bnm": "https://www.bnm.md"}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    log("written", OUT, "maia:", (out.get("maia") or {}).get("date"), "fx:", (out.get("fx") or {}).get("EUR"))
    # fail the run only when nothing at all could be read, so GitHub e-mails the owner
    if ("maia_err" in out and "fx_err" in out) or "manual_err" in out:
        sys.exit(1)


if __name__ == "__main__":
    main()
