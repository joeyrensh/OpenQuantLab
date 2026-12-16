"""Read published industry metadata and constituent lists without changing market data."""

from collections import defaultdict
import csv
from functools import lru_cache
from html.parser import HTMLParser
import json
import re
import ssl
from time import monotonic
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from finance import FINANCE_ROOT
from finance.utility.fileinfo import FileInfo, US_SYMBOL

_SW_CATALOG_URL = "https://tushare.pro/document/2?doc_id=181"
_SW_HOST = "www.swsresearch.com"
_SW_COMPONENT_URL = f"https://{_SW_HOST}/institute-sw/api/index_publish/details/component_stocks/"
_SW_INTERMEDIATE = FINANCE_ROOT / "conf/certs/geotrust-g2-cn-2022-ca1.pem"
_COMPONENT_PAGE_URL = "https://legulegu.com/stockdata/index-composition"
_CN_EQUITY = re.compile(r"(?:SH|SZ|BJ)[0-9]{6}")
_EXCHANGE_SYMBOL = re.compile(r"([0-9]{6})\.(SH|SZ|BJ)")
_INDEX_CODE = re.compile(r"[0-9]{6}")
_CATALOG_COLUMNS = ("行业代码", "指数代码", "一级行业", "二级行业", "三级行业", "指数类别")
_MAX_RESPONSE_BYTES = 4_000_000
_HTTP_TIMEOUT = 8
_SOURCE_HOSTS = frozenset({"tushare.pro", "legulegu.com", "www.legulegu.com", _SW_HOST})


class IndustrySourceError(ValueError):
    """An upstream response could not be verified as a constituent list."""


class _SourceRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in _SOURCE_HOSTS:
            raise IndustrySourceError("Unexpected industry data source.")
        if urlsplit(req.full_url).hostname == _SW_HOST and target.hostname != _SW_HOST:
            raise IndustrySourceError("The official SW endpoint redirected to a different host.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@lru_cache(maxsize=1)
def _sw_tls_context():
    context = ssl.create_default_context()
    # SWS omits this DigiCert intermediate. Keep hostname, expiry, and full root
    # chain verification. In Python 3.13+, an added intermediate otherwise can
    # act as a trust anchor because partial-chain verification is enabled.
    # https://cacerts.digicert.com/GeoTrustG2TLSCNRSA4096SHA2562022CA1.crt
    context.load_verify_locations(cafile=_SW_INTERMEDIATE)
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    return context


def _download(url):
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/html, application/json"}
    handlers = [_SourceRedirect()]
    if urlsplit(url).hostname == _SW_HOST:
        headers = {"User-Agent": "OpenQuantLab/1.0", "Accept": "application/json"}
        handlers.append(HTTPSHandler(context=_sw_tls_context()))
    opener = build_opener(*handlers)
    with opener.open(Request(url, headers=headers), timeout=_HTTP_TIMEOUT) as response:
        body = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise IndustrySourceError("The industry data source returned an oversized response.")
        return body.decode("utf-8-sig")


class _IndustryPage(HTMLParser):
    def __init__(self, *, constituents=False):
        super().__init__()
        self.constituents = constituents
        self.rows = []
        self.total = None
        self.canonical = None
        self._row = None
        self._cell = None
        self._in_total = False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "tr":
            classes = (attrs.get("class") or "").split()
            if not self.constituents or "index-basic-composition-item" in classes:
                self._row = []
        elif tag in {"th", "td"} and self._row is not None:
            self._cell = []
        if not self.constituents:
            return
        if tag == "span" and attrs.get("id") == "filter-result-count":
            self._in_total = True
        elif tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href")

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._in_total and data.strip().isdigit():
            self.total = int(data.strip())

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
            self._cell = None
        if tag == "span":
            self._in_total = False


def _parse_catalog(html):
    page = _IndustryPage()
    page.feed(html)
    entries = {}
    found_table = False
    for row in page.rows:
        columns = tuple(row[:len(_CATALOG_COLUMNS)])
        if not found_table:
            found_table = columns == _CATALOG_COLUMNS
            continue
        if len(columns) != len(_CATALOG_COLUMNS):
            break
        _, code, *names, level_name = columns
        level = {"一级行业": 1, "二级行业": 2, "三级行业": 3}.get(level_name)
        if level is None:
            break
        if not _INDEX_CODE.fullmatch(code) or not names[level - 1]:
            continue
        entry = {"code": code, "name": names[level - 1],
                 "parent": names[level - 2] if level > 1 else None, "level": level}
        if code in entries and entries[code] != entry:
            raise IndustrySourceError("The SW industry catalog returned conflicting industry codes.")
        entries[code] = entry
    if {item["level"] for item in entries.values()} != {1, 2, 3}:
        raise IndustrySourceError("The SW industry catalog was unavailable or incomplete.")
    return tuple(entries.values())


@lru_cache(maxsize=2)
def _online_catalog(time_window):
    try:
        return _parse_catalog(_download(_SW_CATALOG_URL))
    except (URLError, TimeoutError, UnicodeError) as exc:
        raise IndustrySourceError("The online SW industry catalog is unavailable.") from exc


def _local_industries(market):
    pattern = _CN_EQUITY if market == "cn" else US_SYMBOL
    mapping = {}
    with FileInfo(market=market).get_file_path_industry.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            symbol = (row.get("symbol") or "").strip().upper()
            industry = (row.get("industry") or "").strip()
            if pattern.fullmatch(symbol) and industry:
                mapping[symbol] = (industry, (row.get("sector") or "").strip())
    industries = defaultdict(dict)
    for symbol, (industry, sector) in mapping.items():
        industries[industry][symbol] = sector
    return industries


def _local_entry(name, members, market):
    sectors = set(members.values()) - {""}
    return {"code": name, "name": name, "parent": next(iter(sectors)) if len(sectors) == 1 else None,
            "level": 2 if market == "cn" else None}


def _source_details(market, source):
    if market not in {"cn", "us"} or source not in {"local", "online"}:
        raise ValueError("Choose CN or US and a local or online industry directory.")
    if source == "online":
        if market != "cn":
            raise ValueError("Online industry constituents currently support A-shares only.")
        return {"classification": "申万2021", "source_url": _SW_CATALOG_URL}
    classification = "东财本地行业映射" if market == "cn" else "本地美股行业映射"
    return {"classification": classification, "source_url": None}


def industry_catalog(market, source):
    """List exact industry keys and hierarchy for the selected data source."""
    details = _source_details(market, source)
    if source == "online":
        industries = [dict(item) for item in _online_catalog(int(monotonic() // 600))]
    else:
        industries = [_local_entry(name, members, market)
                      for name, members in sorted(_local_industries(market).items())]
    return {"market": market, "source": source, **details, "as_of": None, "industries": industries}


def _published_table(code):
    url = f"{_COMPONENT_PAGE_URL}?{urlencode({'industryCode': code + '.SI'})}"
    page = _IndustryPage(constituents=True)
    page.feed(_download(url))
    params = parse_qs(urlsplit(page.canonical or "").query)
    if params.get("industryCode") != [code + ".SI"] or page.total is None or page.total < len(page.rows):
        raise IndustrySourceError("The industry page did not report a verifiable list and count.")
    rows = {}
    for row in page.rows:
        symbol = _EXCHANGE_SYMBOL.fullmatch(row[1]) if len(row) >= 3 else None
        if symbol and row[2]:
            number, exchange = symbol.groups()
            rows[exchange + number] = row[2]
    # The table's quote date does not establish a separate effective membership date.
    return rows, page.total, None, url


def _official_components(code):
    # Read the full result and compare with the declared count before allowing reuse.
    url = f"{_SW_COMPONENT_URL}?{urlencode({'swindexcode': code, 'page': 1, 'page_size': 1000})}"
    payload = json.loads(_download(url))
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or str(payload.get("code")) != "200":
        raise IndustrySourceError("The official SW component endpoint returned no verifiable data.")
    entries, total = data.get("results"), data.get("count")
    if not isinstance(entries, list) or type(total) is not int or total < len(entries):
        raise IndustrySourceError("The official SW component endpoint returned an invalid count.")
    instruments, _ = FileInfo.latest_instruments("cn")
    by_number = defaultdict(list)
    for symbol in instruments:
        if _CN_EQUITY.fullmatch(symbol):
            by_number[symbol[2:]].append(symbol)
    rows = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        symbols = by_number.get(str(item.get("stockcode")))
        name = item.get("stockname")
        if symbols and len(symbols) == 1 and isinstance(name, str) and name.strip():
            rows[symbols[0]] = name.strip()
    if data.get("next") and len(rows) == total:
        raise IndustrySourceError("The official SW component source reported inconsistent pagination.")
    # Admission dates are per constituent, not a constituent snapshot date.
    return rows, total, None, url


def _online_constituents(code):
    partial = None
    for read in (_official_components, _published_table):
        try:
            rows, total, as_of, url = read(code)
        except (OSError, ValueError):
            continue
        if total > 0 and len(rows) == total:
            return rows, total, as_of, url
        if partial is None or len(rows) > len(partial[0]):
            partial = (rows, total, as_of, url)
    if partial is None:
        raise IndustrySourceError("Online SW constituents are unavailable. No membership list could be verified.")
    return partial


def industry_constituents(market, source, code, offset=0, limit=25):
    """Page provider records; only a verified complete result can be reused as a scope."""
    details = _source_details(market, source)
    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError("Choose an offset of at least zero and a page size from 1 to 200.")
    if source == "local":
        groups = _local_industries(market)
        if code not in groups:
            raise ValueError("Unknown local industry. Choose an exact key from the industry directory.")
        members = groups[code]
        entry = _local_entry(code, members, market)
        names, _ = FileInfo.latest_instruments(market)
        rows, total, as_of = {symbol: names.get(symbol, "") for symbol in members}, len(members), None
    else:
        entries = _online_catalog(int(monotonic() // 600))
        entry = next((dict(item) for item in entries if item["code"] == code), None)
        if entry is None:
            raise ValueError("Unknown SW index code. Choose an exact key from the industry directory.")
        rows, total, as_of, url = _online_constituents(code)
        details["source_url"] = url
    listed = [{"SYMBOL": symbol, "NAME": name} for symbol, name in sorted(rows.items())]
    end = offset + limit
    return {"market": market, "source": source, "industry": entry, "as_of": as_of, **details,
            "rows": listed[offset:end], "total": total, "offset": offset,
            "next_offset": end if end < len(listed) else None, "complete": total > 0 and len(listed) == total}
