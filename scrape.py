#!/usr/bin/env python3
"""figure-news: a daily digest of new figures from 12 figure websites and shops.

Each run reads every source's "new items" listing, opens the detail page of
items it has not seen before, and writes:

    data/items.csv            every item seen so far, one row per item
    data/last_run.json        how each source did on the latest run
    daily/YYYY-MM-DD.md       the items first seen that day, with thumbnails
    thumbs/<source>/<id>.webp the product pictures, scaled down, for the pages
    README.md                 the latest day and an index of recent days

The crawler says who it is, follows robots.txt, waits between requests to
the same host, and skips a source whose site answers with a bot challenge
instead of trying to get past it.
"""

from __future__ import annotations

import argparse
import csv
import html as html_entities
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from PIL import Image

ROOT = Path(__file__).resolve().parent
ITEMS_CSV = ROOT / "data" / "items.csv"
LAST_RUN = ROOT / "data" / "last_run.json"
DAILY_DIR = ROOT / "daily"
THUMB_DIR = ROOT / "thumbs"
README = ROOT / "README.md"
PAGES_URL = "https://peipei707.github.io/figure-news/"  # the web page built by build_site.py

USER_AGENT = "figure-news/0.1 (personal hobby tracker)"
BEIJING = timezone(timedelta(hours=8))
TIMEOUT = 30
MAX_IMAGE_BYTES = 15 * 1024 * 1024
# Thumbnails fit inside this box. Product pictures are mostly upright, and the
# web page shows them in 3:4 tiles about 200px wide on screens of 2x density.
THUMB_BOX = (400, 560)
THUMB_QUALITY = 76
# Earlier versions saved 200px JPEG thumbnails. Each run replaces up to this
# many of them, newest first, with the larger picture; older ones are left.
THUMB_UPGRADES = int(os.environ.get("FIGURE_NEWS_THUMB_UPGRADES", "80"))
THUMB_UPGRADE_DAYS = 60

# Seconds between two requests to the same host. HPOI's robots.txt asks for 5.
DEFAULT_DELAY = float(os.environ.get("FIGURE_NEWS_DELAY", "3"))
HOST_DELAY = {"www.hpoi.net": 5.0, "rfx.hpoi.net": 5.0, "a.sofmap.com": 15.0, "solarisjapan.com": 6.0}
# Sofmap answers 403 to the sixth product page read within a few minutes, so its
# listing is the source of record and only a few product pages are read per run.
SOFMAP_DETAILS = int(os.environ.get("FIGURE_NEWS_SOFMAP_DETAILS", "3"))
# Detail pages opened per source per run; the rest wait for the next run.
MAX_DETAILS = int(os.environ.get("FIGURE_NEWS_MAX_DETAILS", "40"))
# HPOI categories to follow (100 = 手办), comma-separated, e.g. "100,500".
HPOI_CATEGORIES = [c.strip() for c in os.environ.get("FIGURE_NEWS_HPOI_CATEGORIES", "100").split(",") if c.strip()]
# HPOI also catalogues products that came out long ago. Anything released
# this many months back or earlier is folded away on the daily page.
BACKFILL_MONTHS = 3
BACKFILL = "旧品补录"
# HPOI 属性 words that mark an adult-oriented item, and the listing filter that
# shows only 观感成熟 items. HPOI lists these like any other entry, cover picture
# included, so they are recorded the same way and carry the mark.
ADULT_WORDS = ("观感成熟", "观感谨慎", "R18", "R-18", "18禁", "成人")
HPOI_ADULT_FILTER = "r18=315"


def is_face_crop_maker(maker: str, name: str = "") -> bool:
    """Makers whose retail listings put a safe face-only cutout as photo #0 and full-body shots after it."""
    blob = f"{maker} {name}".lower()
    return "insight" in blob or any(w in blob for w in ("肉感少女", "肉感美少年", "nikkan shoujo", "nikukan"))


APE_INSIGHT_FEED = "https://ape-insight.jp/feed/"
APE_INSIGHT_SKIP_WORDS = (
    "肉感美少年", "男の娘", "伪娘", "つるぺた", "貧乳", "贫乳", "ロリ", "萝莉",
    "ガレージキット", "garage kit", "今週の新商品情報", "出荷", "フォトギャラリー", "お知らせ",
)
UNCENSORED_IMG_HOSTS = ("ape-insight.jp", "topgkstore.com", "native-store.net")
PLACEHOLDER_IMG_RE = re.compile(
    r"no[_-]?image|now[_-]?printing|image[_-]?coming[_-]?soon|coming[_-]?soon|dummy[_-]?img",
    re.I,
)


def is_placeholder_img_url(url: str) -> bool:
    return not (url or "").strip() or bool(PLACEHOLDER_IMG_RE.search(url or ""))


def is_uncensored_img_url(url: str) -> bool:
    host = urlparse(url or "").netloc.lower()
    return any(host == h or host.endswith("." + h) for h in UNCENSORED_IMG_HOSTS)


def has_minor_risk_hint(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in ("肉感美少年", "男の娘", "伪娘", "つるぺた", "貧乳", "贫乳", "ロリ", "萝莉", "crossdressing", "noel-kun", "那个女孩的秘密", "あの娘の秘密"))

SOURCES = {
    "HPOI": "HPOI",
    "GoodSmile": "Good Smile 官网",
    "Native": "Native 官网",
    "MegaHobby": "MegaHouse 官网",
    "KDcolle": "KDcolle 官网",
    "TokyoFigure": "Tokyo Figure",
    "Sofmap": "Sofmap",
    "HLJ": "HLJ",
    "HobbyGenki": "Hobby-Genki",
    "NinNinGame": "Nin-Nin-Game",
    "Solaris": "Solaris Japan",
    "Figuya": "Figuya",
}

CSV_FIELDS = [
    "first_seen", "source", "id", "name", "name_alt", "maker", "series", "character", "category",
    "scale", "price", "currency", "price_note", "release", "preorder_start",
    "preorder_end", "status", "rating", "adult", "jan", "image_url", "thumb", "url",
    "size", "material", "sculptor", "painter", "bonus", "progress", "extra",
    "follows", "wants", "preorders", "owned", "score", "score_count", "views", "stats_date",
    "gallery", "channel", "buy_limit", "weight", "stock_note",
]
# Fields a detail page fills in; refresh_rows() copies these back onto stored rows.
DETAIL_FIELDS = [
    "name", "name_alt", "maker", "series", "character", "category", "scale", "price", "currency",
    "price_note", "release", "preorder_start", "preorder_end", "status", "rating", "adult", "jan", "image_url",
    "size", "material", "sculptor", "painter", "bonus", "progress", "extra",
    "follows", "wants", "preorders", "owned", "score", "score_count", "views", "stats_date",
    "gallery", "channel", "buy_limit", "weight", "stock_note",
]
# Days after an HPOI item is first seen when its page is read again for popularity, and how many
# days after the last of them a run that missed it may still take the reading.
STATS_AGES = (2, 7)
STATS_CATCH_UP = 3


@dataclass
class Item:
    source: str
    id: str
    url: str
    name: str = ""
    name_alt: str = ""
    maker: str = ""
    series: str = ""
    character: str = ""
    category: str = ""
    scale: str = ""
    price: str = ""
    currency: str = ""
    price_note: str = ""
    release: str = ""
    preorder_start: str = ""
    preorder_end: str = ""
    status: str = ""
    rating: str = ""  # HPOI's 观感 level: 观感安心 / 观感温和 / 观感成熟
    adult: str = ""  # "1" for items HPOI rates 观感成熟
    jan: str = ""
    image_url: str = ""
    thumb: str = ""
    first_seen: str = ""
    size: str = ""
    material: str = ""
    sculptor: str = ""
    painter: str = ""
    bonus: str = ""  # 特典
    progress: str = ""  # HPOI 进程: latest events, newest first
    extra: str = ""  # other facts, "label：value；label：value"
    follows: str = ""  # HPOI 关注
    wants: str = ""  # HPOI 想买
    preorders: str = ""  # HPOI 预订
    owned: str = ""  # HPOI 已入
    score: str = ""  # HPOI rating out of 5
    score_count: str = ""
    views: str = ""  # HPOI 条目访问 bucket, e.g. 少于1000
    stats_date: str = ""  # when the HPOI counts were read
    gallery: str = ""  # up to 6 official gallery photo URLs separated by "|"
    channel: str = ""  # distribution channel: 一般流通 / 官网限定 / 店铺限定 / 受注限定 / 魂限
    buy_limit: str = ""  # per-person order limit, e.g. 限购 3 件
    weight: str = ""  # item/package weight, e.g. 1200g / 1.96kg
    stock_note: str = ""  # live stock/discount signal, e.g. 余量紧俏 / 店价 -12%
    thumb_src: str = ""  # where the thumbnail is downloaded from; not stored

    def row(self) -> dict[str, str]:
        data = asdict(self)
        return {k: data[k] for k in CSV_FIELDS}


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# HTTP


class Blocked(Exception):
    """The site said no: robots.txt disallows the page, or a bot challenge."""


def looks_like_challenge(resp: requests.Response) -> bool:
    if resp.headers.get("cf-mitigated") == "challenge":
        return True
    if resp.headers.get("x-amzn-waf-action") in ("challenge", "captcha"):  # AWS WAF: HTTP 202, empty body
        return True
    if resp.status_code in (403, 429, 503):
        head = resp.text[:5000]
        return any(s in head for s in ("Just a moment", "Attention Required", "challenge-platform", "cf-chl"))
    return False


class Fetcher:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.robots: dict[str, RobotFileParser] = {}
        self.last_hit: dict[str, float] = {}
        self.refused: dict[str, str] = {}  # hosts that said no during this run, and how

    def _throttle(self, host: str) -> None:
        delay = HOST_DELAY.get(host, DEFAULT_DELAY)
        rules = self.robots.get(host)
        if rules is not None:
            delay = max(delay, float(rules.crawl_delay(USER_AGENT) or 0))
        wait = self.last_hit.get(host, float("-inf")) + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_hit[host] = time.monotonic()

    def _get(self, url: str, **kwargs) -> requests.Response:
        host = urlparse(url).netloc
        if host in self.refused:  # it already said no: do not knock again in this run
            raise Blocked(self.refused[host])
        for attempt in (1, 2, 3):
            self._throttle(host)
            try:
                resp = self.session.get(url, timeout=TIMEOUT, **kwargs)
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(2)
                continue
            if resp.status_code >= 500 and attempt < 3 and not looks_like_challenge(resp):
                resp.close()
                time.sleep(2)
                continue
            return resp
        raise AssertionError("unreachable")

    def _allow(self, url: str, referer: str | None = None) -> None:
        parts = urlparse(url)
        rules = self.robots.get(parts.netloc)
        if rules is None:
            rules = RobotFileParser()
            hdrs = {"Referer": referer} if referer else None
            resp = self._get(f"{parts.scheme}://{parts.netloc}/robots.txt", headers=hdrs)
            if looks_like_challenge(resp):
                raise Blocked(f"{parts.netloc} 返回人机验证")
            if resp.status_code in (401, 403):
                rules.disallow_all = True
            elif resp.status_code >= 400:
                rules.allow_all = True
            else:
                rules.parse(resp.text.splitlines())
            self.robots[parts.netloc] = rules
        if not rules.can_fetch(USER_AGENT, url):
            raise Blocked(f"robots.txt 不允许抓取 {url}")

    def text(self, url: str) -> str:
        self._allow(url)
        resp = self._get(url)
        if looks_like_challenge(resp):
            raise Blocked(f"{urlparse(url).netloc} 返回人机验证（HTTP {resp.status_code}）")
        if resp.status_code in (403, 429):  # refused or asked to slow down: stop asking for this run
            host = urlparse(url).netloc
            self.refused[host] = f"{host} 拒绝了请求（HTTP {resp.status_code}），这次先停"
            raise Blocked(self.refused[host])
        resp.raise_for_status()
        declared = "charset=" in resp.headers.get("Content-Type", "").lower()
        encoding = resp.encoding if declared and resp.encoding else "utf-8"
        if encoding.lower().replace("-", "_") in ("shift_jis", "sjis", "x_sjis", "windows_31j", "ms932"):
            encoding = "cp932"  # what Japanese sites that say Shift_JIS actually send (①, ～, ㈱ ...)
        return resp.content.decode(encoding, errors="replace")

    def image(self, url: str, referer: str | None = None) -> bytes:
        self._allow(url, referer=referer)
        hdrs = {"Referer": referer} if referer else None
        with self._get(url, stream=True, headers=hdrs) as resp:
            if resp.status_code == 429:  # for a picture a 403 can just mean "no such file"; a 429 cannot
                host = urlparse(url).netloc
                self.refused[host] = f"{host} 要求放慢（HTTP 429），这次先停"
                raise Blocked(self.refused[host])
            resp.raise_for_status()
            data = io.BytesIO()
            for chunk in resp.iter_content(64 * 1024):
                data.write(chunk)
                if data.tell() > MAX_IMAGE_BYTES:
                    raise ValueError("image too large")
            return data.getvalue()


# --------------------------------------------------------------------------
# Parsing helpers

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
CURRENCIES = {"yen": "JPY", "jpy": "JPY", "日元": "JPY", "円": "JPY", "¥": "JPY",
              "cny": "CNY", "rmb": "CNY", "元": "CNY", "人民币": "CNY",
              "usd": "USD", "美元": "USD", "$": "USD", "us$": "USD",
              "eur": "EUR", "欧元": "EUR", "€": "EUR"}


def norm_img_url(url: str, base: str = "") -> str:
    url = clean(url)
    if not url or url.startswith("data:"):
        return ""
    if base:
        url = urljoin(base, url)
    elif url.startswith("//"):
        url = "https:" + url
    return re.sub(r"(https?://[^/]+)//+", r"\1/", url)


def og_image(soup: BeautifulSoup, base: str = "") -> str:
    for attrs in ({"property": "og:image"}, {"name": "twitter:image"}, {"property": "og:image:secure_url"}):
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            url = norm_img_url(tag["content"], base)
            if url:
                return url
    return ""


def parse_ymd(text: str) -> str:
    """'2026年11月20日', '2026/11/5 12:00', '2027-01-12' -> 'YYYY-MM-DD' or ''."""
    m = re.search(r"(20\d{2})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})", clean(text))
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def has_adult_hint(text: str) -> bool:
    return bool(re.search(r"(?:18歳以上|R-?18|18禁|成人向|(?<![A-Za-z0-9])18\+|nsfw|cast-?off|adult only)", text or "", re.I))


def join_gallery(urls: list[str], limit: int = 6) -> str:
    seen, out = set(), []
    for u in urls:
        u = norm_img_url(u)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
            if len(out) >= limit:
                break
    return "|".join(out)


def parse_buy_limit(text: str) -> str:
    """Extract per-person order cap like 'お一人様3点まで' -> '限购 3 件'."""
    t = clean(text)
    m = (re.search(r"お(?:一人|ひとり)様[^\d]{0,12}(\d{1,2})\s*(?:個|点|体|セット|箱|本)まで", t)
         or re.search(r"(?:limit|max(?:imum)?)\s*(?:of\s*)?(\d{1,2})\s*(?:per\s*(?:person|customer|household|order))", t, re.I)
         or re.search(r"每人限购\s*(\d{1,2})", t))
    return f"限购 {m.group(1)} 件" if m else ""


def parse_weight(text: str) -> str:
    """Extract weight like '1200 g', '約1.96kg' -> '1.2kg' / '450g'."""
    m = re.search(r"(?:weight|重量|重さ)?\s*[：:（(]?\s*(?:約|约)?\s*(\d+(?:\.\d+)?)\s*(kg|g)\b", clean(text), re.I)
    if not m:
        return ""
    val, unit = float(m.group(1)), m.group(2).lower()
    if unit == "kg":
        return f"{val:g}kg" if 0.01 <= val <= 200 else ""
    if val >= 1000:
        return f"{val / 1000:.2f}".rstrip("0").rstrip(".") + "kg"
    return f"{round(val)}g" if val >= 5 else ""


def infer_channel(source: str, text: str, status: str = "") -> str:
    t = clean(text)
    if re.search(r"プレミアムバンダイ|魂ウェブ商店|p-?bandai|premium bandai", t, re.I):
        return "魂限 / 官限"
    if source == "Native" or re.search(r"ネイティブオンライン|native online", t, re.I):
        return "官网限定"
    if re.search(r"限定販売|ショップ限定|公式ショップ限定|オンライン(?:ストア)?限定|カドスト.*限定|store exclusive|online exclusive", t, re.I):
        return "官网限定"
    if re.search(r"あみあみ限定|アニメイト限定|限定版|exclusive|限定", status + " " + t[:400], re.I):
        return "流通限定"
    if "受注" in status:
        return "受注限定"
    return "一般流通"


def clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def first(value):
    """ld+json fields may hold one value or a list of them."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def name_of(value) -> str:
    value = first(value)
    if isinstance(value, dict):
        return clean(value.get("name"))
    return clean(value) if isinstance(value, str) else ""


def unescaped(value):
    """ld+json is script text, so its strings still hold entities: Heaven&#x27;s -> Heaven's."""
    if isinstance(value, str):
        return html_entities.unescape(value)
    if isinstance(value, list):
        return [unescaped(v) for v in value]
    if isinstance(value, dict):
        return {k: unescaped(v) for k, v in value.items()}
    return value


def ld_product(soup: BeautifulSoup) -> dict:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except ValueError:
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            if node.get("@type") == "Product":
                return unescaped(node)
            main = node.get("mainEntity")
            if isinstance(main, dict) and main.get("@type") == "Product":
                return unescaped(main)
    return {}


def label_pairs(soup: BeautifulSoup) -> dict[str, str]:
    """<dt>label</dt><dd>value</dd> and <th>/<td> pairs, first one wins."""
    pairs: dict[str, str] = {}
    for label in soup.find_all(["dt", "th"]):
        value = label.find_next_sibling(["dd", "td"])
        if value is not None:
            pairs.setdefault(clean(label.get_text(" ")), clean(value.get_text(" ")))
    return pairs


def key_values(text: str) -> dict[str, str]:
    """'定价: 7,480日元, 作品: [{link=works/1, value=A}, {link=works/2, value=B}]' -> dict.

    Splits on ', ' outside brackets; HPOI's multi-valued fields become 'A、B'.
    """
    text = text or ""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0 and text[i + 1:i + 2] == " ":
            parts.append(text[start:i])
            start = i + 2
    parts.append(text[start:])
    out: dict[str, str] = {}
    last = None
    for part in parts:
        m = re.match(r"\s*([^:：\[\]{}]{1,12})[:：]\s*(.*)", part, re.S)
        if m:
            last = m.group(1).strip()
            out[last] = m.group(2).strip()
        elif last:  # a ', ' that belongs to the previous value
            out[last] += ", " + part.strip()
    for key, value in out.items():
        if value.startswith("[") and "value=" in value:
            out[key] = "、".join(v.strip() for v in re.findall(r"value=([^}]*)\}", value))
    return out


def price_digits(value) -> str:
    """'7480.0', '￥9,800', 11000 -> '7480', '9800', '11000'."""
    m = re.search(r"\d+(?:\.\d+)?", str(value or "").replace(",", ""))
    return str(int(float(m.group(0)))) if m else ""


def currency_of(declared, price_text: str = "") -> str:
    code = CURRENCIES.get(str(declared or "").strip().lower())
    if code:
        return code
    for word in ("日元", "円", "美元", "人民币", "元"):
        if word in price_text:
            return CURRENCIES[word]
    return str(declared or "").upper()


def month_of(text: str) -> str:
    """Release dates as YYYY-MM where the text allows it."""
    text = clean(text)
    m = re.search(r"(20\d{2})\s*[年/.-]\s*(\d{1,2})", text)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{m.group(1)}-{int(m.group(2)):02d}"
    m = re.search(r"\b([A-Za-z]{3})[a-z]*\.?\s+(20\d{2})\b", text)
    if m and m.group(1).lower() in MONTHS:
        return f"{m.group(2)}-{MONTHS.index(m.group(1).lower()) + 1:02d}"
    return text


def is_backfill(release: str, today: date) -> bool:
    m = re.fullmatch(r"(\d{4})-(\d{2})", release)
    if not m:
        return False
    months = (today.year - int(m.group(1))) * 12 + today.month - int(m.group(2))
    return months >= BACKFILL_MONTHS


STATUS_ZH = (("予約受付中", "预订中"), ("ショップ限定", "官网限定"), ("予約受注", "受注"),
             ("特典付き", "附特典"), ("同梱不可", "不可同捆"), ("販", "贩"))


def zh_status(text: str) -> str:
    for ja, zh in STATUS_ZH:
        text = text.replace(ja, zh)
    return text


SALES_ZH = {"販売": "首发", "再販": "再贩", "再販予約受注": "再贩受注", "予約受注": "受注"}


def sales_history(text: str) -> str:
    """'【販売：2024年06月】【再販：2027年05月】' -> '首发 2024年06月、再贩 2027年05月'."""
    parts = re.findall(r"【([^：:】]+)[：:]\s*([^】]+)】", text)
    if not parts:
        return clean(text)
    return "、".join(f"{SALES_ZH.get(clean(k), zh_status(clean(k)))} {clean(v)}" for k, v in parts)


# --------------------------------------------------------------------------
# HPOI (www.hpoi.net)

HPOI_BASE = "https://www.hpoi.net/"


def hpoi_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for li in soup.find_all("li"):
        link = li.find("a", class_="hpoi-detail-grid-left", href=re.compile(r"hobby/\d+$"))
        if link is None:
            continue
        hid = re.search(r"(\d+)$", link["href"]).group(1)
        title = li.select_one(".hpoi-detail-grid-title a")
        info = {}
        for span in li.select(".hpoi-detail-grid-info span"):
            label = span.find("em")
            if label is not None:
                key = clean(label.get_text()).rstrip("：:")
                info[key] = clean(span.get_text().replace(label.get_text(), "", 1))
        img = link.find("img")
        items.append(Item(
            source="HPOI", id=hid, url=f"{HPOI_BASE}hobby/{hid}",
            name=clean(title.get_text()) if title else clean(img.get("alt") if img else ""),
            maker=info.get("厂商", ""), release=month_of(info.get("出荷", "")),
            thumb_src=img.get("src", "") if img else "",
        ))
    return items


def hpoi_info(soup: BeautifulSoup) -> dict[str, str]:
    """The 名称/出货/原型/... list; a row with an empty label continues the one above."""
    out: dict[str, str] = {}
    last = None
    for row in soup.select(".hpoi-infoList-item"):
        label, value = row.find("span"), row.find("p")
        label = clean(label.get_text()) if label else ""
        value = clean(value.get_text(" ")) if value else ""
        if label:
            last = label
            out[label] = value
        elif last and value:
            out[last] += "；" + value
    return out


def hpoi_stats(soup: BeautifulSoup, it: Item) -> None:
    """Popularity counts, rating, visits and the 进程 timeline."""
    counts = {}
    for button in soup.select(".hpoi-collection-box button[value]"):
        badge = button.select_one(".badge")
        counts[button["value"]] = re.sub(r"\D", "", badge.get_text()) if badge else ""
    it.follows = counts.get("care") or "0"
    it.wants = counts.get("want") or "0"
    it.preorders = counts.get("preorder") or "0"
    it.owned = counts.get("buy") or "0"
    text = clean(soup.get_text(" "))
    score = re.search(r"评分：\s*([\d.]+)\s*共有(\d+)个评分", text)
    it.score, it.score_count = (score.group(1), score.group(2)) if score else ("", "0")
    views = re.search(r"条目访问：\s*(\S+)", text)
    it.views = views.group(1) if views else ""
    events = []
    for slide in soup.select(".hpoi-process-box .items-process"):
        spans = [clean(s.get_text()) for s in slide.select(".item-time span")]
        detail = slide.select_one(".item-detail")
        desc = clean(detail.get_text(" ")) if detail else ""
        if spans and spans[0]:
            events.append(f"{spans[0]}：{desc}" if desc else spans[0])
    it.progress = " | ".join(events[:3])


def hpoi_official_pics(soup: BeautifulSoup) -> list[str]:
    """Official gallery photos from HPOI's .swiper-gallery (excluding user photos).

    When photos were uploaded on multiple days, earlier uploads hold the main
    studio key visuals while later ones are often version charts or bonus items;
    ordering by upload calendar day puts the main full-body shot first.
    """
    imgs = soup.select('.swiper-gallery img[src*="/gk/pic/"]')
    if not imgs:
        user_box = soup.select_one("#swiper-userPic")
        user_imgs = set(user_box.select('img[src*="/gk/pic/"]')) if user_box else set()
        imgs = [img for img in soup.select('img[src*="/gk/pic/"]') if img not in user_imgs]
    entries: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    for idx, img in enumerate(imgs):
        raw = img.get("src", "")
        if not raw:
            continue
        day_key = "9999-99-99"
        m = re.search(r"date=[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+[\d:]+\s+\S+\s+(20\d{2})", raw)
        if m and m.group(1).lower() in MONTHS:
            day_key = f"{m.group(3)}-{MONTHS.index(m.group(1).lower()) + 1:02d}-{int(m.group(2)):02d}"
        clean_u = norm_img_url(raw.split("?", 1)[0].replace("/gk/pic/s/", "/gk/pic/n/"), HPOI_BASE)
        if clean_u and clean_u not in seen:
            seen.add(clean_u)
            entries.append((day_key, idx, clean_u))
    entries.sort(key=lambda x: (x[0], x[1]))
    return [u for _, _, u in entries]


def hpoi_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    hpoi_stats(soup, it)
    labels = hpoi_info(soup)
    it.size = labels.get("尺寸", "")
    it.material = labels.get("材质", "")
    it.sculptor = labels.get("原型", "")
    it.painter = labels.get("涂装", "")
    it.extra = "；".join(f"{k}：{labels[k]}" for k in ("发行", "原画") if labels.get(k))
    bonus = soup.find(string=re.compile(r"^\s*特典[：:]"))
    it.bonus = clean(re.sub(r"^\s*特典[：:]", "", bonus)) if bonus else ""
    jan_m = re.search(r"field-keywords(?:=|%3d)(\d{12,14})", html, re.I)
    if jan_m and int(jan_m.group(1)):
        it.jan = jan_m.group(1)
    prod = ld_product(soup)
    cover_url = ""
    if prod:
        info = key_values(prod.get("description", ""))
        it.name = clean(prod.get("name")) or it.name
        it.name_alt = clean(first(prod.get("alternateName")) or "")
        it.maker = name_of(prod.get("manufacturer")) or info.get("制作", "") or it.maker
        it.series = info.get("作品", "")
        it.character = info.get("角色", "")
        it.category = " · ".join(x for x in (clean(prod.get("category")), info.get("系列", "")) if x)
        it.scale = info.get("比例", "") or labels.get("比例", "")
        cover_url = norm_img_url(first(prod.get("image")) or "", HPOI_BASE)
        price_text = info.get("定价", "")
        offer = first(prod.get("offers")) or {}
        it.price = price_digits(offer.get("price")) or price_digits(price_text)
        if it.price:
            it.currency = currency_of(offer.get("priceCurrency"), price_text)
        note = re.search(r"[（(]([^）)]*)[）)]", price_text)
        it.price_note = clean(note.group(1)) if note else ""
        attrs = info.get("属性", "")
        rating = re.search(r"观感\S+", attrs)
        it.rating = rating.group(0) if rating else ""
        if any(word in attrs for word in ADULT_WORDS):
            it.adult = "1"
        it.release = month_of(info.get("出货日") or info.get("发售日") or prod.get("releaseDate") or "") or it.release
    if not cover_url:
        cover = soup.select_one('.hpoi-ibox-img img[src], img[src*="/gk/cover/n/"], img[src*="/gk/cover/"]')
        cover_url = norm_img_url(cover.get("src", "") if cover else "", HPOI_BASE) or og_image(soup, HPOI_BASE) or norm_img_url(it.thumb_src, HPOI_BASE)
    pics = hpoi_official_pics(soup)
    # HPOI crops mature/cautious /gk/cover/ thumbnails to face close-ups; use full-body
    # official gallery photos from .swiper-gallery whenever available.
    if (it.adult or it.rating in ("观感成熟", "观感谨慎", "观感谨慎+")) and pics:
        it.image_url = pics[0]
        it.gallery = join_gallery(pics, limit=6)
    else:
        it.image_url = cover_url or (pics[0] if pics else "")
        it.gallery = join_gallery([it.image_url, *pics], limit=6)
    if not it.channel:
        it.channel = infer_channel("HPOI", f"{it.name} {labels.get('属性', '')} {it.extra}", it.status)


# --------------------------------------------------------------------------
# Good Smile Company official shop (www.goodsmile.com)

GSC_HOME = "https://www.goodsmile.com/ja"


def gsc_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for card in soup.select("a.c-top-product-list__item[href*='/ja/product/']"):
        m = re.search(r"/ja/product/(\d+)", card["href"])
        if not m or m.group(1) in seen:
            continue
        pid = m.group(1)
        seen.add(pid)
        section = card.find_parent("section")
        heading = section.find(["h2", "h3"]) if section else None
        tags = [clean(heading.get_text(" "))] if heading else []
        tags += [clean(li.get_text()) for li in card.select(".c-product-item__label li") if clean(li.get_text())]
        maker = card.select_one(".c-product-item__maker")
        title = card.select_one(".c-product-item__title")
        price = card.select_one(".c-product-item__price")
        img = card.find("img")
        items.append(Item(
            source="GoodSmile", id=pid, url=f"https://www.goodsmile.com/ja/product/{pid}",
            name=clean(title.get_text()) if title else "",
            maker=clean(maker.get_text()) if maker else "",
            price=price_digits(price.get_text()) if price else "", currency="JPY",
            status=zh_status(" · ".join(tags)),
            thumb_src=urljoin(GSC_HOME, img["src"]) if img and img.get("src") else "",
        ))
    return items


def gsc_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    if prod:
        # The card title is tidier; ld+json names carry 【再販】 prefixes and variant suffixes.
        it.name = it.name or clean(prod.get("name"))
        it.maker = it.maker or name_of(prod.get("brand"))
        it.category = clean(prod.get("category"))
        it.jan = clean(str(prod.get("gtin") or prod.get("gtin13") or ""))
        image = first(prod.get("image"))
        if isinstance(image, str) and image:
            it.image_url = urljoin(GSC_HOME, image)
        offer = first(prod.get("offers")) or {}
        it.price = price_digits(offer.get("price")) or it.price
        it.currency = currency_of(offer.get("priceCurrency")) or it.currency
        it.preorder_start = clean(offer.get("availabilityStarts"))[:10]
        it.preorder_end = clean(offer.get("availabilityEnds"))[:10]
    specs = label_pairs(soup)
    it.series = specs.get("作品名", "")
    it.character = specs.get("キャラクター名") or specs.get("キャラクター") or ""
    it.maker = specs.get("メーカー") or it.maker
    it.sculptor = specs.get("原型制作", "")
    it.painter = specs.get("彩色", "")
    spec = specs.get("仕様", "")
    size = re.search(r"(全高|全長|高さ|サイズ)[：:]?\s*約?\s*[\d.]+\s*(mm|cm)", spec)
    it.size = size.group(0) if size else ""
    scale = re.search(r"1/\d+", spec)
    it.scale = scale.group(0) if scale else ("ノンスケール" if "ノンスケール" in spec else "")
    for label, value in specs.items():
        if any(word in label for word in ("発売", "発送", "出荷")):
            it.release = month_of(value)
            break
    # The shop does not say when a new item ships. A rerun has a 関連情報 row,
    # 【販売：2024年06月】【再販：2027年05月】, and the latest month in it is this run's.
    history = specs.get("関連情報", "")
    months = [month_of(m) for m in re.findall(r"20\d{2}\s*年\s*\d{1,2}\s*月", history)]
    if months and not re.fullmatch(r"\d{4}-\d{2}", it.release):
        it.release = max(months)
    notes = [f"仕様：{spec}" if spec else "", f"发售记录：{sales_history(history)}" if history else ""]
    it.extra = "；".join(note for note in notes if note)
    gsc_imgs = [it.image_url] + [
        urljoin(GSC_HOME, img.get("src", ""))
        for img in soup.select(f"img[src*='/product/image/{it.id}/'], img[src*='gsc-webrevo-sdk-storage-prd/product/image/']")
    ]
    it.gallery = join_gallery(gsc_imgs, limit=6)
    page_text = clean(soup.get_text(" "))
    it.buy_limit = parse_buy_limit(page_text[:5000])
    it.channel = infer_channel("GoodSmile", f"{it.name} {page_text[:1500]}", it.status)


# --------------------------------------------------------------------------
# HobbyLink Japan (www.hlj.com): figures added in the last 7 days, preorders

# HLJ shows adult items only to signed-in, age-verified accounts, so anonymous
# results are the same with or without its AdultItem=0 filter.
HLJ_SEARCH = ("https://www.hlj.com/search/?GenreCode2=Figures&MacroType2=Completed+Models"
              "&StockLevel=All+Future+Release&dateAdded2=-7&Sort=std+desc&Page={page}")


HLJ_RERUN = re.compile(r"\((?:re-?release|re-?issue|re-?run)\)", re.I)


def hlj_total(html: str) -> str | None:
    """The '37 results' figure. Past the last page HLJ silently drops the filters."""
    m = re.search(r"([\d,]+)\s*results", html)
    return m.group(1) if m else None


def hlj_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for block in soup.select(".search-widget-block"):
        link = block.select_one(".product-item-name a[href]")
        if link is None:
            continue
        stock = block.find(id=re.compile(r"_stock$"))
        code = stock["id"][: -len("_stock")] if stock else link["href"].rstrip("/").rsplit("-", 1)[-1].upper()
        name = clean(link.get_text())
        img = block.find("img")
        thumb = img.get("src", "") if img else ""
        tags = ["预订中"] + (["再贩"] if HLJ_RERUN.search(name) else [])
        items.append(Item(
            source="HLJ", id=code, url=urljoin("https://www.hlj.com/", link["href"]), name=name,
            status=" · ".join(tags), thumb_src=urljoin("https://www.hlj.com/", thumb) if thumb else "",
        ))
    return items


def hlj_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    if prod:
        it.name = clean(prod.get("name")) or it.name
        it.maker = name_of(prod.get("brand"))
        it.jan = clean(str(prod.get("gtin13") or prod.get("gtin") or ""))
        image = first(prod.get("image"))
        it.image_url = image if isinstance(image, str) else ""
        offer = first(prod.get("offers")) or {}
        it.price = price_digits(offer.get("price"))
        it.currency = currency_of(offer.get("priceCurrency")) if it.price else ""
    for li in soup.find_all("li"):
        text = clean(li.get_text(" "))
        m = re.fullmatch(r"(Release Date|Order Deadline|Cancellation Deadline|Series|Manufacturer)\s*:\s*(.+)", text)
        if m:
            key, value = m.groups()
            if key == "Release Date":
                it.release = month_of(value)
            elif key == "Order Deadline":
                it.preorder_end = value
            elif key == "Cancellation Deadline":
                when = re.match(r"\d{4}-\d{2}-\d{2}", value)
                it.extra = f"取消截止：{when.group(0) if when else value}"
            elif key == "Series":
                it.series = value
            else:
                it.maker = value
        elif re.fullmatch(r"1/\d+ Scale", text):
            it.scale = text.split()[0]
    if not it.scale:
        scale = re.match(r"(1/\d+)\s", it.name)
        it.scale = scale.group(1) if scale else ""
    hlj_imgs = [it.image_url]
    for img in soup.select("img[src*='productimages/'], img[src*='productthumbs/']"):
        u = img.get("src", "")
        if it.id.lower() in u.lower():
            u = re.sub(r"/productthumbs/([^/]+)/thumb_([^?_]+)(?:_\d+)?(\.[a-z]+).*", r"/productimages/\1/\2\3", u, flags=re.I)
            hlj_imgs.append(urljoin("https://www.hlj.com/", u))
    it.gallery = join_gallery(hlj_imgs, limit=6)
    page_text = clean(soup.get_text(" "))
    if re.search(r"Order Stop|Out of Stock|Discontinued", page_text[:3000], re.I):
        it.stock_note = "预订已满"
    w_match = re.search(r"Item Size/Weight\s*[:：]\s*([^|\n]{5,60})", page_text, re.I)
    if w_match:
        it.weight = parse_weight(w_match.group(1))
    it.buy_limit = parse_buy_limit(page_text[:4000])
    it.channel = infer_channel("HLJ", it.name, it.status)


# --------------------------------------------------------------------------
# Sofmap (a.sofmap.com): figures and dolls whose pre-orders opened in the last 14 days.
# A large Japanese retailer; prices include tax and every listing carries its JAN.

# The calendar page fills itself from this list fragment, newest pre-order start first.
SOFMAP_LIST = ("https://a.sofmap.com/calendar_list_parts.aspx?pno={page}&search_type=reserv&product_type=ALL"
               "&dispcnt=100&date_from_add=-14&date_to_add=0&gid=002140020")
SOFMAP_OPEN, SOFMAP_FULL = "预订中", "预订已满"


def sofmap_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for li in soup.select("ul.product_list > li"):
        link = li.select_one("a.product_name[name]")
        sku = re.search(r"_(\d+)$", link["name"]) if link else None
        if not sku or sku.group(1) in seen:  # the fragment holds every item twice, once per layout
            continue
        seen.add(sku.group(1))
        img = li.find("img")
        src = img.get("src", "") if img else ""
        jan = re.search(r"/(\d{13})\.", src)  # .../product/large/4573102739810.jpg
        brand, price, opened = li.select_one(".brand"), li.select_one(".price"), li.select_one(".date")
        day = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})", opened.get_text() if opened else "")
        name = clean(link.get_text())
        scale = re.search(r"(?<![\d/])1/\d+(?!\d)", name)
        items.append(Item(
            source="Sofmap", id=sku.group(1), url=f"https://a.sofmap.com/product_detail.aspx?sku={sku.group(1)}",
            name=name, maker=clean(brand.get_text()) if brand else "", scale=scale.group(0) if scale else "",
            price=price_digits(price.get_text()) if price else "", currency="JPY",
            jan=jan.group(1) if jan else "",
            # the product page's first picture, 1000px, sits beside the listing's 250px one
            image_url=f"https://image.sofmap.com/images/product/pim/{jan.group(1)}_A01.jpg" if jan else "",
            preorder_start=f"{day.group(1)}-{int(day.group(2)):02d}-{int(day.group(3)):02d}" if day else "",
            status=" · ".join([SOFMAP_FULL if "soldout" in (li.get("class") or []) else SOFMAP_OPEN]
                              + (["再贩"] if "再販" in link.get_text() else [])),
            thumb_src=src,
        ))
    return items


def sofmap_detail(html: str, it: Item) -> None:
    """What the listing does not say: release month, series, product line, size."""
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    if prod:
        it.name = it.name or clean(prod.get("name"))
        image = first(prod.get("image"))
        it.image_url = image if isinstance(image, str) else it.image_url
        offer = first(prod.get("offers")) or {}
        it.price = price_digits(offer.get("price")) or it.price
    specs = label_pairs(soup)
    it.maker = specs.get("メーカー") or it.maker
    if re.fullmatch(r"\d{8,14}", specs.get("JANコード", "")):
        it.jan = specs["JANコード"]
    it.series = specs.get("作品タイトル/愛称", "")
    it.character = specs.get("キャラクター", "")
    it.release = month_of(specs.get("メーカー発売日") or specs.get("発売日") or "")
    # 在庫 starts with the state, "限定予約中 ..." or "限定数終了 ...", and goes on with boilerplate
    # that mentions 終了 either way, so only the first word counts.
    stock = specs.get("在庫", "").split(" ")[0]
    state = SOFMAP_FULL if "終了" in stock else SOFMAP_OPEN if "予約" in stock else ""
    if state:
        it.status = " · ".join([state] + [t for t in it.status.split(" · ") if t and t not in (SOFMAP_OPEN, SOFMAP_FULL)])
    # トップ > ホビー > フィギュア・ドール > フィギュア・ドール > フィギュアーツ: the last step is the product line
    crumbs = [clean(a.get_text()) for a in soup.select("ol.breadcrumb a")]
    it.category = crumbs[-1] if crumbs and crumbs[-1] not in ("トップ", "ホビー", "フィギュア・ドール") else ""
    text = clean(soup.get_text(" "))
    size = re.search(r"サイズ[：:]\s*([^・【※]{2,40})", text)
    it.size = clean(size.group(1)) if size else ""
    material = re.search(r"(?:材質|素材)[：:]\s*([^・【※]{2,40})", text)
    it.material = clean(material.group(1)) if material else ""
    it.buy_limit = parse_buy_limit(text[:4000])
    it.channel = infer_channel("Sofmap", it.name, it.status)
    if SOFMAP_FULL in it.status:
        it.stock_note = "预订已满"


# --------------------------------------------------------------------------
# Solaris Japan (solarisjapan.com): an export shop on Shopify. Its figure collection
# lists the newest products first; prices are in US dollars.

SOLARIS_LIST = "https://solarisjapan.com/collections/figures/products.json?limit=50&page={page}"


def solaris_list(text: str) -> list[Item]:
    try:
        products = json.loads(text).get("products", [])
    except (ValueError, AttributeError):
        return []
    items = []
    for p in products:
        if not isinstance(p, dict) or not p.get("id") or not p.get("handle"):
            continue
        tags = [t for t in p.get("tags") or [] if isinstance(t, str)]

        def meta(key: str) -> str:  # tags look like "meta-franchise-Blue Archive"
            return next((clean(t.split("-", 2)[2]) for t in tags if t.startswith(f"meta-{key}-")), "")

        variants = {v.get("title"): v for v in p.get("variants") or [] if isinstance(v, dict)}
        early = variants.get("Early Bird")  # the pre-order price, offered until release
        offer = early if early and early.get("available") else variants.get("Brand New") or early or {}
        price = re.fullmatch(r"\d+(?:\.\d+)?", str(offer.get("price") or ""))
        adult = "nsfw" in tags
        image = first(p.get("images")) or {}
        kind = meta("figure")
        title = clean(p.get("title"))
        # Titles read "Franchise - Character - Line - 1/7 (Maker)"; half the products have no franchise tag.
        parts = title.split(" - ")
        # Vendors read "A, B" or "A as ManufacturerB"; the first name is the maker.
        maker = re.split(r",| as Manufacturer", clean(p.get("vendor")))[0].strip()
        # The tag is the franchise in English ("Jojo's Bizarre Adventure") but sometimes only its family
        # ("Honkai" for "Honkai: Star Rail - ..."); then the title's own first part says more.
        franchise, head = meta("franchise"), parts[0] if len(parts) > 1 else ""
        series = head if head and (not franchise or franchise.lower() in head.lower()) else franchise
        p_imgs = [norm_img_url(im.get("src", "")) for im in (p.get("images") or []) if isinstance(im, dict) and im.get("src")]
        if is_face_crop_maker(maker, title) and len(p_imgs) >= 2:
            p_imgs = p_imgs[1:]
        primary_img = p_imgs[0] if p_imgs else norm_img_url(image.get("src") if isinstance(image, dict) else "")
        grams = offer.get("grams") or 0
        weight = parse_weight(f"{grams} g") if isinstance(grams, (int, float)) and grams >= 20 else ""
        stock_note = ""
        if early and not early.get("available") and offer.get("available"):
            stock_note = "早鸟已满"
        elif not offer.get("available"):
            stock_note = "预订已满"
        items.append(Item(
            source="Solaris", id=str(p["id"]), url=f"https://solarisjapan.com/products/{p['handle']}",
            name=title, maker=maker, series=series,
            character=meta("character"), category="" if kind == "General" else kind,
            price=str(round(float(price.group(0)))) if price else "", currency="USD" if price else "",
            status="预订中" if early and early.get("available") else "现货" if offer.get("available") else "预订已满",
            adult="1" if adult else "",
            image_url=primary_img,
            gallery=join_gallery(p_imgs, limit=6),
            weight=weight,
            stock_note=stock_note,
            channel=infer_channel("Solaris", title + " " + " ".join(tags)),
            thumb_src=primary_img,
        ))
    return items


def solaris_cdn_url(url: str) -> str:
    """Convert solarisjapan.com/cdn/shop/files/<id>_750x.jpg to direct cdn.shopify.com full-res URL."""
    m = re.match(r"https?://solarisjapan\.com/cdn/shop/files/([^?#]+)(.*)", url or "")
    if not m:
        return ""
    fname = re.sub(r"_\d+x(?=\.[A-Za-z0-9]+$)", "", m.group(1))
    return f"https://cdn.shopify.com/s/files/1/0318/2649/files/{fname}{m.group(2)}"


def solaris_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    face_crop = is_face_crop_maker(it.maker, it.name)
    if prod:
        code = clean(str(prod.get("gtin14") or prod.get("gtin13") or prod.get("gtin") or prod.get("sku") or ""))
        code = code[1:] if re.fullmatch(r"0\d{13}", code) else code
        it.jan = code if re.fullmatch(r"\d{8,14}", code) else ""
        it.maker = it.maker or name_of(prod.get("brand"))
        face_crop = is_face_crop_maker(it.maker, it.name)
        image = first(prod.get("image"))
        if isinstance(image, str) and not (face_crop and it.image_url):
            normed = norm_img_url(image)
            it.image_url = solaris_cdn_url(normed) or normed
    gal = []
    raw_imgs = prod.get("image") if isinstance(prod.get("image"), list) else ([prod.get("image")] if prod.get("image") else [])
    for u in raw_imgs:
        if isinstance(u, str):
            nu = norm_img_url(u)
            gal.append(solaris_cdn_url(nu) or nu)
    for img in soup.select("img[src*='/cdn/shop/files/'], img[src*='cdn.shopify.com/s/files/']"):
        nu = norm_img_url(img.get("src", ""))
        gal.append(solaris_cdn_url(nu) or nu)
    gal = list(dict.fromkeys(u for u in gal if u))
    if face_crop and len(gal) >= 2 and not it.gallery:
        gal = gal[1:]
        it.image_url = gal[0]
    if not it.image_url:
        og = og_image(soup, it.url)
        it.image_url = norm_img_url(it.thumb_src) or solaris_cdn_url(og) or og
    text = clean(soup.get_text(" "))
    release = re.search(r"Release Date\s+((?:\d{1,2}\.?\s+)?[A-Za-z]{3,9}\.?\s+20\d{2}|20\d{2}[-/.]\d{1,2})", text)
    it.release = month_of(release.group(1)) if release else ""
    size = re.search(r"Dimensions\s+((?:[A-Z]=\d+(?:\.\d+)?\s*mm\s*(?:\([^)]*\))?[\s,x×]*)+)", text)
    it.size = clean(re.sub(r"\([^)]*\)", "", size.group(1)).replace("=", " ")).rstrip(" ,x×") if size else ""
    scale = re.search(r"(?<![\d/])1/\d+(?!\d)", it.name)
    it.scale = scale.group(0) if scale else ""
    if not it.gallery:
        it.gallery = join_gallery([it.image_url, *gal], limit=6)
    if not it.weight:
        wt = re.search(r"Weight\s+([\d.,]+\s*(?:g|kg))", text, re.I)
        if wt:
            it.weight = parse_weight(wt.group(1))
    if not it.channel:
        it.channel = infer_channel("Solaris", it.name, it.status)


# --------------------------------------------------------------------------
# Native official site (www.native-web.jp): Native, BINDing, FROG, Rocket Boy,
# Second Axe, Pink・Cat, CAMELOT, Magic Bullets, etc.

NATIVE_BASE = "https://www.native-web.jp/"
NATIVE_FEEDS = [
    ["https://www.native-web.jp/creators/"],
    ["https://www.native-web.jp/characters/"],
]


def native_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.select("a[href]"):
        href = urljoin(NATIVE_BASE, a["href"])
        m = re.search(r"native-web\.jp/(creators|characters)/(\d+)/?$", href)
        if not m or m.group(2) in seen:
            continue
        seen.add(m.group(2))
        img = a.find("img")
        thumb = norm_img_url(img.get("src", "") if img else "", NATIVE_BASE)
        heading = a.find(["h2", "h3", "h4", "p"])
        name = clean(heading.get_text(" ")) if heading else clean(a.get_text(" "))
        name = re.sub(r"\s*発売時期[：:].*$", "", name).strip()
        items.append(Item(
            source="Native", id=m.group(2), url=href,
            name=name, thumb_src=thumb,
        ))
        if len(items) >= 12:
            break
    return items


def native_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    specs = label_pairs(soup)
    it.name = specs.get("商品名") or it.name
    it.series = specs.get("作品名") or ""
    it.maker = specs.get("発売元") or specs.get("販売元") or "ネイティブ"
    price_text = specs.get("価格", "")
    it.price = price_digits(price_text)
    if it.price:
        it.currency = "JPY"
    it.release = month_of(specs.get("発売", "")) or it.release
    it.material = specs.get("仕様", "")
    size_text = specs.get("サイズ", "")
    scale = re.search(r"1/\d+", size_text)
    it.scale = scale.group(0) if scale else ("ノンスケール" if "ノンスケール" in size_text else "")
    size = re.search(r"(?:全高|全長|高さ|サイズ)[：:]?\s*約?\s*[\d.]+\s*(?:mm|cm)(?:（[^）]*）)?", size_text)
    it.size = size.group(0) if size else size_text
    it.sculptor = specs.get("原型制作", "") or specs.get("原型", "")
    it.painter = specs.get("彩色制作", "") or specs.get("彩色", "")
    it.bonus = specs.get("特典", "")
    if has_adult_hint(specs.get("対象年齢", "") + " " + it.name):
        it.adult = "1"
    text = clean(soup.get_text(" "))
    window = re.search(r"予約受付期間\s*(20\d{2}年\d{1,2}月\d{1,2}日[^～〜\-]*)[～〜\-]\s*(20\d{2}年\d{1,2}月\d{1,2}日)", text)
    if window:
        it.preorder_start = parse_ymd(window.group(1))
        it.preorder_end = parse_ymd(window.group(2))
    tags = []
    if "予約受付中" in text or "Preorder Now" in text:
        tags.append("预订中")
    elif "予約受付終了" in text or "受付終了" in text:
        tags.append("预订已满")
    if "再販" in text[:1500]:
        tags.append("再贩")
    if "オンライン" in text[:2500] or "限定" in it.name:
        tags.append("官网限定")
    if it.bonus and it.bonus not in ("なし", "無し", "—", "-"):
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    native_imgs = [
        urljoin(NATIVE_BASE, img.get("src", ""))
        for img in soup.select("img[src*='wp-content/uploads']")
        if re.search(r"_\d{2}\.(?:jpg|jpeg|png|webp)$", img.get("src", ""), re.I)
    ]
    it.image_url = norm_img_url(native_imgs[0], NATIVE_BASE) if native_imgs else (og_image(soup, NATIVE_BASE) or norm_img_url(it.thumb_src, NATIVE_BASE))
    it.gallery = join_gallery([it.image_url, *native_imgs], limit=6)
    it.buy_limit = parse_buy_limit(specs.get("購入制限", "") + " " + text[:4000])
    it.channel = infer_channel("Native", text[:2000], it.status)
    if "预订已满" in it.status:
        it.stock_note = "预订已满"
    acc = specs.get("付属品", "")
    extra_parts = [f"仕様：{specs['仕様']}" if specs.get("仕様") else "", f"配件：{acc}" if acc and acc not in ("なし", "無し") else ""]
    it.extra = "；".join(p for p in extra_parts if p)


# --------------------------------------------------------------------------
# Tokyo Figure (tokyofigure.jp): Japanese distributor for ALTER, Stronger,
# Mimeyoi, Knead, APEX, Myethos, AniGame, Prime 1 Studio, Reverse Studio, etc.

TF_BASE = "https://tokyofigure.jp/"
TF_LIST = "https://tokyofigure.jp/products/list.php"


def tokyofigure_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, by_id = [], {}
    for a in soup.select("a[href*='/products/detail/']"):
        href = urljoin(TF_BASE, a["href"])
        m = re.search(r"/products/detail/(\d+)", href)
        if not m:
            continue
        pid = m.group(1)
        img = a.find("img")
        thumb = norm_img_url(img.get("src", "") if img else "", TF_BASE)
        name = clean(a.get_text(" "))
        if pid not in by_id:
            it = Item(source="TokyoFigure", id=pid, url=f"https://tokyofigure.jp/products/detail/{pid}",
                      name=name, thumb_src=thumb)
            by_id[pid] = it
            items.append(it)
        else:
            if name and not by_id[pid].name:
                by_id[pid].name = name
            if thumb and not by_id[pid].thumb_src:
                by_id[pid].thumb_src = thumb
        if len(items) >= 20:
            break
    return items


def tokyofigure_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if " / " in title:
        it.name = clean(title.split(" / ", 1)[1]) or it.name
    raw_pairs = label_pairs(soup)
    specs = {k.rstrip("：:"): v for k, v in raw_pairs.items()}
    it.maker = specs.get("メーカー") or specs.get("発売元") or it.maker
    it.series = specs.get("原作") or specs.get("作品名") or ""
    it.character = specs.get("キャラクター") or ""
    it.category = specs.get("商品カテゴリ") or ""
    it.preorder_start = parse_ymd(specs.get("予約開始", ""))
    it.preorder_end = parse_ymd(specs.get("予約終了", ""))
    jan = clean(specs.get("JANコード", ""))
    it.jan = jan if re.fullmatch(r"\d{8,14}", jan) else ""
    it.release = month_of(specs.get("発売時期") or specs.get("発売日") or "") or it.release
    it.sculptor = specs.get("原型") or specs.get("原型制作") or ""
    it.painter = specs.get("彩色") or specs.get("彩色制作") or ""
    it.material = specs.get("素材") or specs.get("材質") or ""
    it.size = specs.get("サイズ") or ""
    scale_src = specs.get("スケール") or it.name
    scale = re.search(r"1/\d+", scale_src)
    it.scale = scale.group(0) if scale else ("ノンスケール" if "ノンスケール" in scale_src else "")
    for sel in (".price", ".ec-price__price", "[class*='price']"):
        for el in soup.select(sel):
            txt = clean(el.get_text(" "))
            if "円" in txt:
                p = price_digits(txt)
                if p:
                    it.price, it.currency = p, "JPY"
                    break
        if it.price:
            break
    text = clean(soup.get_text(" "))
    if not it.price:
        m = re.search(r"税込価格[^\d]{0,20}([\d,]+)\s*円", text)
        if m:
            it.price, it.currency = price_digits(m.group(1)), "JPY"
    tags = []
    if any(w in text for w in ("予約注文する", "予約受付中", "予約する")):
        tags.append("预订中")
    elif any(w in text for w in ("予約終了", "販売終了", "SOLD OUT", "在庫切れ")):
        tags.append("预订已满")
    if "再販" in it.name:
        tags.append("再贩")
    if "限定" in it.name or "限定版" in text[:1500]:
        tags.append("官网限定")
    if "特典" in it.name or specs.get("特典"):
        tags.append("附特典")
        it.bonus = specs.get("特典", "")
    it.status = " · ".join(dict.fromkeys(tags))
    if has_adult_hint(text[:2500]):
        it.adult = "1"
    # Tokyo Figure's og:image is always a cropped 16:9 close-up banner, and the page header's
    # .panel-heading can also host a manufacturer logo under save_image (e.g. MAGI ARTS).
    # Restrict selection to the product gallery thumbnails (.ad-thumbs / .ad-image-wrapper).
    gal_nodes = soup.select(".ad-thumbs img[src*='save_image']") or soup.select(".ad-image-wrapper img[src*='save_image']")
    if not gal_nodes:
        gal_nodes = [
            img for img in soup.select("img[src*='save_image']")
            if not img.find_parent(class_="panel-heading")
        ]
    gal = [
        urljoin(TF_BASE, img.get("src", ""))
        for img in gal_nodes
        if "0218170745_67b43fd1499eb" not in (img.get("src") or "")
        and not img.find_parent(class_="panel-heading")
    ]
    it.gallery = join_gallery(gal, limit=6)
    if gal:
        it.image_url = norm_img_url(gal[0], TF_BASE)
    else:
        it.image_url = og_image(soup, TF_BASE) or norm_img_url(it.thumb_src, TF_BASE)
    it.buy_limit = parse_buy_limit(text[:4000])
    it.weight = parse_weight(specs.get("サイズ", "") + " " + specs.get("重量", ""))
    it.channel = infer_channel("TokyoFigure", it.name + " " + text[:1500], it.status)
    if "预订已满" in it.status:
        it.stock_note = "预订已满"


# --------------------------------------------------------------------------
# MegaHobby (www.megahobby.jp): MegaHouse official figure catalogue.

MH_BASE = "https://www.megahobby.jp/"
MH_LIST = "https://www.megahobby.jp/products/"


def megahobby_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.select("a[href*='/products/item/']"):
        m = re.fullmatch(r"/products/item/(\d+)/?", a.get("href", ""))
        if not m or m.group(1) in seen:
            continue
        pid = m.group(1)
        seen.add(pid)
        txt = clean(a.get_text(" "))
        name = re.sub(r"\s*(?:発売日|希望小売価格|価格)[：:].*$", "", txt).strip()
        rel = re.search(r"発売日[：:]\s*([^\s希望]+)", txt)
        pr = re.search(r"価格[：:]\s*([\d,]+)\s*円", txt)
        img = a.find("img")
        thumb = norm_img_url(img.get("src", "") if img else "", MH_BASE)
        items.append(Item(
            source="MegaHobby", id=pid, url=f"https://www.megahobby.jp/products/item/{pid}/",
            name=name, maker="MegaHouse",
            price=price_digits(pr.group(1)) if pr else "", currency="JPY" if pr else "",
            release=month_of(rel.group(1)) if rel else "",
            thumb_src=thumb,
        ))
        if len(items) >= 15:
            break
    return items


def megahobby_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    crumbs = [clean(a.get_text()) for a in soup.select(".breadcrumb a, #breadcrumb a, .pankuzu a") if clean(a.get_text())]
    if len(crumbs) >= 2:
        it.category = " · ".join(c for c in crumbs[1:] if c not in ("トップページ", "商品情報"))
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if "｜" in title and not it.name:
        it.name = clean(title.split("｜", 1)[0])
    for dl in soup.select("dl")[:6]:
        t = clean(dl.get_text(" "))
        if not it.price and "円" in t:
            m = re.search(r"([\d,]+)\s*円", t)
            if m:
                it.price, it.currency = price_digits(m.group(1)), "JPY"
        if not it.release and re.search(r"20\d{2}年\d{1,2}月", t):
            it.release = month_of(t)
    text = clean(soup.get_text(" "))
    size = re.search(r"(?:全高|全長|サイズ)[：:]?\s*約?\s*[\d.]+\s*(?:mm|cm)", text)
    if size:
        it.size = size.group(0)
    scale = re.search(r"(?<![\d/])1/\d+(?!\d)", it.name + " " + text[:1500])
    if scale:
        it.scale = scale.group(0)
    series = re.search(r"『([^』]{2,40})』", text[:2000])
    if series:
        it.series = clean(series.group(1))
    tags = []
    if re.search(r"予約", text[:3000]):
        tags.append("预订中")
    if "再販" in it.name:
        tags.append("再贩")
    if "限定" in it.name:
        tags.append("官网限定")
    if "特典" in it.name or "付き】" in it.name:
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    it.image_url = og_image(soup, MH_BASE) or norm_img_url(it.thumb_src, MH_BASE)
    mh_imgs = [it.image_url] + [
        urljoin(MH_BASE, img.get("src", ""))
        for img in soup.select(f"img[src*='item_{it.id.zfill(10)}'], img[src*='_{it.id}_']")
    ]
    it.gallery = join_gallery(mh_imgs, limit=6)
    it.channel = infer_channel("MegaHobby", it.name + " " + text[:1500], it.status)
    set_c = re.search(r"■?\s*セット内容[：:\s]*([^■※\n]{4,140})", text)
    if set_c:
        it.extra = f"配件：{clean(set_c.group(1))}"


# --------------------------------------------------------------------------
# KDcolle (kdcolle.kadokawa.co.jp): KADOKAWA Collection official figures.

KDCOLLE_BASE = "https://kdcolle.kadokawa.co.jp/"
KDCOLLE_LIST = "https://kdcolle.kadokawa.co.jp/product/"


def kdcolle_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.select("a[href]"):
        href = urljoin(KDCOLLE_BASE, a["href"])
        m = re.search(r"/product/([^/]+)/([^/]+)\.html$", href)
        if not m or "/tag/" in href or "/page/" in href:
            continue
        pid = re.sub(r"^entry-", "", m.group(2))
        if pid in seen:
            continue
        seen.add(pid)
        box = a.find_parent(["li", "article", "div"]) or a
        img = a.find("img") or box.find("img")
        thumb = norm_img_url(img.get("src", "") if img else "", KDCOLLE_BASE)
        txt = clean(a.get_text(" "))
        name = re.sub(r"\s*20\d{2}年\d{1,2}月発売.*$", "", txt).strip()
        items.append(Item(
            source="KDcolle", id=pid, url=href,
            name=name, maker="KADOKAWA", thumb_src=thumb,
        ))
        if len(items) >= 20:
            break
    return items


def kdcolle_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    specs = label_pairs(soup)
    it.name = specs.get("商品名") or it.name
    it.series = specs.get("作品名") or ""
    it.category = specs.get("カテゴリー") or ""
    it.maker = specs.get("発売元") or specs.get("企画・制作") or "KADOKAWA"
    price_text = specs.get("価格（税込）") or specs.get("価格") or specs.get("価格（税別）") or ""
    it.price = price_digits(price_text)
    if it.price:
        it.currency = "JPY"
    it.release = month_of(specs.get("発売時期") or specs.get("発売日") or "") or it.release
    spec = specs.get("仕様") or ""
    size = re.search(r"(?:全高|全長|高さ|サイズ)[：:]?\s*約?\s*[\d.]+\s*(?:mm|cm)", spec)
    it.size = size.group(0) if size else ""
    scale = re.search(r"1/\d+", spec + " " + it.name)
    it.scale = scale.group(0) if scale else ("ノンスケール" if "ノンスケール" in spec + it.category else "")
    it.sculptor = specs.get("原型制作") or specs.get("原型") or ""
    it.painter = specs.get("彩色") or specs.get("彩色制作") or ""
    jan = clean(specs.get("JANコード", ""))
    if re.fullmatch(r"\d{8,14}", jan):
        it.jan = jan
    text = clean(soup.get_text(" "))
    window = re.search(r"予約期間\s*(20\d{2}年\d{1,2}月\d{1,2}日)[^～〜\-]{0,20}[～〜\-]\s*(20\d{2}年\d{1,2}月\d{1,2}日)", text)
    if window:
        it.preorder_start = parse_ymd(window.group(1))
        it.preorder_end = parse_ymd(window.group(2))
    bonus = re.search(r"予約特典[：:]\s*([^・※\n]{2,60})", text)
    if bonus:
        it.bonus = clean(bonus.group(1))
    tags = ["预订中"]
    if "再販" in it.name:
        tags.append("再贩")
    if "限定" in it.name or "スペシャルセット" in it.name or "限定販売" in text[:3000]:
        tags.append("官网限定")
    if it.bonus or "特典" in it.name:
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    if spec:
        it.extra = f"仕様：{spec}"
    it.image_url = og_image(soup, KDCOLLE_BASE) or norm_img_url(it.thumb_src, KDCOLLE_BASE)
    kd_imgs = [it.image_url] + [
        urljoin(KDCOLLE_BASE, img.get("src", ""))
        for img in soup.select("img[src*='/media/']")
        if not any(bad in (img.get("src") or "").lower() for bad in ("logo", "kadg", "banner", "icon"))
    ]
    it.gallery = join_gallery(kd_imgs, limit=6)
    it.buy_limit = parse_buy_limit(text[:4000])
    it.channel = infer_channel("KDcolle", it.name + " " + text[:2500], it.status)


# --------------------------------------------------------------------------
# Hobby-Genki (hobby-genki.com): Japanese export shop on PrestaShop.

GENKI_BASE = "https://hobby-genki.com/"
GENKI_LIST = "https://hobby-genki.com/en/12-figures"


def hobbygenki_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for card in soup.select("article.product-miniature"):
        pid = clean(card.get("data-id-product", ""))
        link = card.select_one("h2 a[href], h3 a[href], .product-title a[href], a.product-thumbnail[href]")
        if not link:
            continue
        href = urljoin(GENKI_BASE, link["href"])
        if not pid:
            m = re.search(r"/(\d+)-[^/]+\.html", href)
            pid = m.group(1) if m else ""
        if not pid or pid in seen:
            continue
        seen.add(pid)
        title_el = card.select_one("h2, h3, .product-title")
        name = clean(title_el.get_text(" ")) if title_el else clean(link.get_text(" "))
        img = card.find("img")
        thumb = norm_img_url((img.get("data-full-size-image-url") or img.get("src") or "") if img else "", GENKI_BASE)
        price_el = card.select_one(".price")
        price = price_digits(price_el.get_text()) if price_el else ""
        items.append(Item(
            source="HobbyGenki", id=pid, url=href, name=name,
            price=price, currency="JPY" if price else "",
            thumb_src=thumb,
        ))
        if len(items) >= 18:
            break
    return items


def hobbygenki_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    pd = soup.select_one("#product-details")
    data = {}
    if pd and pd.get("data-product"):
        try:
            data = json.loads(pd["data-product"])
        except ValueError:
            data = {}
    if data:
        it.name = clean(data.get("name")) or it.name
        amt = data.get("price_amount")
        if isinstance(amt, (int, float)) and amt > 0:
            it.price = str(round(amt))
            cur = soup.select_one("meta[itemprop='priceCurrency']")
            it.currency = currency_of(cur["content"] if cur and cur.get("content") else "", str(data.get("price", ""))) or "JPY"
        for code_key in ("reference", "ean13"):
            code = clean(str(data.get(code_key) or ""))
            if re.fullmatch(r"\d{8,14}", code):
                it.jan = code
                break
        avail_date = clean(str(data.get("available_date") or ""))
        if re.match(r"20\d{2}-\d{2}", avail_date):
            it.release = avail_date[:7]
        cat_name = clean(str(data.get("category_name") or ""))
        maker_name = clean(str(data.get("manufacturer_name") or ""))
        if maker_name:
            it.maker = maker_name
        elif cat_name and cat_name.lower() not in ("hobby", "figures", "scale figures", "pre-orders"):
            it.maker = cat_name
        cover = data.get("cover") or {}
        if isinstance(cover, dict):
            large = (cover.get("large") or {}).get("url") or (cover.get("bySize", {}).get("large_default") or {}).get("url")
            if large:
                it.image_url = norm_img_url(large, GENKI_BASE)
        gal = []
        for im in data.get("images") or []:
            if isinstance(im, dict):
                u = (im.get("large") or {}).get("url") or (im.get("bySize", {}).get("large_default") or {}).get("url")
                if u:
                    gal.append(u)
        it.gallery = join_gallery([it.image_url, *gal], limit=6)
        disc = clean(str(data.get("discount_percentage_absolute") or ""))
        qty = data.get("quantity")
        notes = []
        if disc:
            notes.append(f"店价 -{disc.lstrip('-')}")
        if data.get("availability") == "unavailable" or qty == 0:
            notes.append("预订已满")
        elif isinstance(qty, int) and 0 < qty <= 5:
            notes.append(f"仅剩 {qty} 件")
        it.stock_note = " · ".join(notes)
    if not it.image_url:
        it.image_url = og_image(soup, GENKI_BASE) or norm_img_url(it.thumb_src, GENKI_BASE)
    desc = soup.select_one("#description, .product-description")
    dtxt = clean(desc.get_text(" ")) if desc else ""
    if not it.maker:
        m = re.search(r"\[([A-Za-z0-9 &.'+-]{2,40})\]", dtxt[:220])
        if m:
            it.maker = clean(m.group(1))
    scale = re.search(r"(?<![\d/])1/\d+(?!\d)", it.name)
    if scale:
        it.scale = scale.group(0)
    tags = []
    if "预订已满" in it.stock_note:
        tags.append("预订已满")
    elif it.release and it.release >= datetime.now(BEIJING).strftime("%Y-%m"):
        tags.append("预订中")
    elif "pre-order" in (dtxt[:400] + " " + clean(soup.get_text(" ")[:2000])).lower():
        tags.append("预订中")
    else:
        tags.append("现货")
    if re.search(r"re-?issue|re-?release|re-?run", it.name, re.I):
        tags.append("再贩")
    if re.search(r"limited|exclusive", it.name, re.I):
        tags.append("官网限定")
    if re.search(r"bonus", it.name, re.I):
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    it.channel = infer_channel("HobbyGenki", it.name + " " + dtxt[:400], it.status)
    it.buy_limit = parse_buy_limit(dtxt[:2000])
    if has_adult_hint(it.name + " " + dtxt[:400]):
        it.adult = "1"


# --------------------------------------------------------------------------
# Nin-Nin-Game (www.nin-nin-game.com): Japanese export shop on PrestaShop.
# Note: robots.txt disallows ?p= and ?order= query parameters, so only clean
# category URLs are fetched.

NIN_BASE = "https://www.nin-nin-game.com/"
NIN_LIST = "https://www.nin-nin-game.com/en/figures"
NIN_ADULT_LIST = "https://www.nin-nin-game.com/en/plus18-figures"


def ninningame_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for card in soup.select(".product-container, .ajax_block_product, li.ajax_block_product"):
        link = card.select_one("a.product-name[href], a[title][href$='.html']")
        if not link:
            continue
        href = urljoin(NIN_BASE, link["href"])
        m = re.search(r"/(\d+)-[^/]+\.html$", href)
        if not m or m.group(1) in seen:
            continue
        name = clean(link.get("title") or link.get_text(" "))
        if re.search(r"2nd\s*hand|used|pre-?owned", name, re.I):
            continue
        seen.add(m.group(1))
        img = card.find("img")
        thumb = norm_img_url((img.get("data-original") or img.get("data-src") or img.get("src") or "") if img else "", NIN_BASE)
        items.append(Item(
            source="NinNinGame", id=m.group(1), url=href, name=name, thumb_src=thumb,
        ))
        if len(items) >= 20:
            break
    return items


def ninningame_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    ld_gal: list[str] = []
    if prod:
        it.name = clean(prod.get("name")) or it.name
        it.maker = name_of(prod.get("brand")) or it.maker
        code = clean(str(prod.get("gtin13") or prod.get("gtin") or prod.get("sku") or ""))
        if re.fullmatch(r"\d{8,14}", code):
            it.jan = code
        raw_imgs = prod.get("image") if isinstance(prod.get("image"), list) else ([prod.get("image")] if prod.get("image") else [])
        ld_gal = [norm_img_url(u, NIN_BASE) for u in raw_imgs if isinstance(u, str)]
        offer = first(prod.get("offers")) or {}
        raw_price = re.search(r"\d+(?:\.\d+)?", str(offer.get("price") or "").replace(",", ""))
        if raw_price:
            it.price = str(round(float(raw_price.group(0))))
            it.currency = currency_of(offer.get("priceCurrency")) or "USD"
    # Full-resolution product gallery sits in #thumbs_list a[href]. On +18 items (Native,
    # Insight, etc.), Nin-Nin-Game often appends a cropped face cutout at the end of the gallery
    # (ld_idx > 0) or puts one at index 0 for Insight, and marks it as ld+json's cover image.
    # Drop that safe cover ID so cards always get the full-body studio photo.
    thumbs_gal = [norm_img_url(a.get("href", ""), NIN_BASE) for a in soup.select("#thumbs_list a[href]")]
    thumbs_gal = list(dict.fromkeys(u for u in thumbs_gal if u))
    if len(thumbs_gal) >= 2:
        ld_id_m = re.search(r"/(\d+)(?:-[^/]+)?/", ld_gal[0]) if ld_gal else None
        ld_id = ld_id_m.group(1) if ld_id_m else ""
        ld_idx = next((i for i, u in enumerate(thumbs_gal) if ld_id and re.search(rf"/{re.escape(ld_id)}(?:-[^/]+)?/", u)), -1)
        if ld_idx > 0 or (is_face_crop_maker(it.maker, it.name) and ld_id):
            full_gal = [u for u in thumbs_gal if not (ld_id and re.search(rf"/{re.escape(ld_id)}(?:-[^/]+)?/", u))]
            chosen = full_gal or thumbs_gal
            it.image_url = chosen[0]
            it.gallery = join_gallery(chosen, limit=6)
        else:
            it.image_url = ld_gal[0] if ld_gal else thumbs_gal[0]
            it.gallery = join_gallery([it.image_url, *thumbs_gal], limit=6)
    elif thumbs_gal:
        it.image_url = thumbs_gal[0]
        it.gallery = join_gallery(thumbs_gal, limit=6)
    elif ld_gal:
        it.image_url = ld_gal[0]
        it.gallery = join_gallery(ld_gal, limit=6)
    if not it.image_url:
        it.image_url = og_image(soup, NIN_BASE) or norm_img_url(it.thumb_src, NIN_BASE)
    text = clean(soup.get_text(" "))
    rel = re.search(r"Release Date\s*[:：]\s*(20\d{2}[/-]\d{1,2}(?:[/-]\d{1,2})?|[A-Za-z]{3,9}\.?\s+20\d{2})", text, re.I)
    if rel:
        it.release = month_of(rel.group(1))
    series = re.search(
        r"Series\s*[:：]\s*([^|•\n]{2,60}?)(?:\s+(?:Character|Manufacturer|Japanese Original|Brand New|Release Date|Category|Details)\b|$)",
        text,
    )
    if series:
        it.series = clean(series.group(1))
    char = re.search(
        r"Character\s*[:：]\s*([^|•\n]{2,60}?)(?:\s+(?:Manufacturer|Series|Japanese Original|Brand New|Release Date|Category|Details)\b|$)",
        text,
    )
    if char:
        it.character = clean(char.group(1))
    if not it.maker:
        mk = re.search(r"\[([A-Za-z0-9 &.'+-]{2,40})\]\s*$", it.name)
        if mk:
            it.maker = clean(mk.group(1))
    scale = re.search(r"(?<![\d/])1/\d+(?!\d)", it.name)
    if scale:
        it.scale = scale.group(0)
    tags = []
    if re.search(r"Out of stock|Sold out|Notify me when available", text[:3000], re.I):
        tags.append("预订已满")
        it.stock_note = "预订已满"
    elif re.search(r"PRE-?ORDER", text[:3000], re.I):
        tags.append("预订中")
    else:
        tags.append("现货")
    if re.search(r"Last items in stock", text[:3500], re.I) and not it.stock_note:
        it.stock_note = "余量紧俏"
    if re.search(r"re-?issue|re-?release|re-?run", it.name, re.I):
        tags.append("再贩")
    if re.search(r"limited|exclusive", it.name + " " + text[:2500], re.I):
        tags.append("官网限定")
    if re.search(r"bonus", it.name, re.I):
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    it.channel = infer_channel("NinNinGame", it.name + " " + text[:1500], it.status)
    it.buy_limit = parse_buy_limit(text[:3500])
    if has_adult_hint(it.name + " " + text[:2000]):
        it.adult = "1"


# --------------------------------------------------------------------------
# Figuya (figuya.com): European specialist anime figure shop.

FIGUYA_BASE = "https://figuya.com/"
FIGUYA_LIST = "https://figuya.com/en/figures"


def figuya_list(html: str) -> list[Item]:
    soup = BeautifulSoup(html, "html.parser")
    items, seen = [], set()
    for a in soup.select("a[href*='/en/products/']"):
        img = a.find("img")
        if not img:
            continue
        href = urljoin(FIGUYA_BASE, a["href"].split("?", 1)[0])
        slug = href.rstrip("/").rsplit("/", 1)[-1]
        if not slug or slug in seen:
            continue
        seen.add(slug)
        thumb = norm_img_url(img.get("src") or img.get("data-src") or "", FIGUYA_BASE)
        items.append(Item(
            source="Figuya", id=slug, url=href,
            name=clean(img.get("alt") or a.get_text(" ")),
            thumb_src=thumb,
        ))
        if len(items) >= 16:
            break
    return items


def figuya_detail(html: str, it: Item) -> None:
    soup = BeautifulSoup(html, "html.parser")
    prod = ld_product(soup)
    specs = label_pairs(soup)
    if prod:
        it.name = clean(prod.get("name")) or it.name
        it.maker = name_of(prod.get("brand")) or it.maker
        code = clean(str(prod.get("gtin13") or prod.get("gtin") or ""))
        if re.fullmatch(r"\d{8,14}", code):
            it.jan = code
        raw_imgs = prod.get("image") if isinstance(prod.get("image"), list) else ([prod.get("image")] if prod.get("image") else [])
        ld_gal = [norm_img_url(u, FIGUYA_BASE) for u in raw_imgs if isinstance(u, str)]
        # Figuya's HTML product gallery (width=300 thumbnails) keeps the full-body hero shot first,
        # whereas ld+json image[0] can be a cropped close-up detail shot.
        html_gal = [
            re.sub(r"/width=\d+,quality=\d+,", "/width=1600,quality=85,", norm_img_url(img.get("src", ""), FIGUYA_BASE))
            for img in soup.select('img[src*="figuya-media.com/cdn-cgi/image/width=300"]')
        ]
        gal = list(dict.fromkeys([*html_gal, *ld_gal]))
        if gal:
            it.image_url = gal[0]
            it.gallery = join_gallery(gal, limit=6)
        offer = first(prod.get("offers")) or {}
        raw_price = re.search(r"\d+(?:\.\d+)?", str(offer.get("price") or "").replace(",", ""))
        if raw_price:
            it.price = str(round(float(raw_price.group(0))))
            it.currency = currency_of(offer.get("priceCurrency")) or "EUR"
        avail = str(offer.get("availability") or "")
        tags = ["预订中"] if "PreOrder" in avail else ["现货"] if "InStock" in avail else ["预订已满"] if "OutOfStock" in avail else []
        if "OutOfStock" in avail:
            it.stock_note = "预订已满"
    else:
        tags = []
    if not it.image_url:
        it.image_url = og_image(soup, FIGUYA_BASE) or norm_img_url(it.thumb_src, FIGUYA_BASE)
    it.maker = specs.get("Manufacturer") or it.maker
    part_of = specs.get("Part of") or ""
    if part_of.lower() not in ("anime & manga", "gaming", "film & tv", "movies & tv", "comics", "other"):
        it.series = part_of
    raw_shows = re.sub(r"\s+\d+\s+to order.*$", "", specs.get("Shows") or "").strip()
    m_show = re.match(r"(.+?)\s*\(([^)]+)\)\s*$", raw_shows)
    if m_show:
        it.character = clean(m_show.group(1))
        if not it.series:
            it.series = clean(m_show.group(2))
    else:
        it.character = raw_shows
    if not it.jan and re.fullmatch(r"\d{8,14}", specs.get("EAN", "")):
        it.jan = specs["EAN"]
    rel_raw = specs.get("Release date") or ""
    it.release = "" if rel_raw.strip().lower() == "released" else (month_of(rel_raw) or it.release)
    it.size = specs.get("Size") or ""
    it.weight = parse_weight(specs.get("Weight") or "")
    it.material = specs.get("Material") or ""
    it.sculptor = specs.get("Sculpted by") or ""
    scale_src = specs.get("Scale") or it.name
    scale = re.search(r"1/\d+", scale_src)
    it.scale = scale.group(0) if scale else ("无比例" if "non-scale" in scale_src.lower() else "")
    if re.search(r"re-?release|re-?issue|re-?run", it.name + " " + it.url, re.I):
        tags.append("再贩")
    if re.search(r"limited|exclusive", it.name, re.I):
        tags.append("官网限定")
    if re.search(r"bonus", it.name, re.I):
        tags.append("附特典")
    it.status = " · ".join(dict.fromkeys(tags))
    it.channel = infer_channel("Figuya", it.name, it.status)
    if has_adult_hint(it.name + " " + specs.get("Category", "") + " " + specs.get("Age rating", "")):
        it.adult = "1"


# --------------------------------------------------------------------------
# Running a source


@dataclass
class Source:
    key: str
    feeds: list[list[str]]  # each feed: listing page URLs, first page first
    parse_list: Callable[[str], list[Item]]
    parse_detail: Callable[[str, Item], None]
    newest_first: bool  # stop paging once a page shows items we already have
    total_of: Callable[[str], str | None] | None = None  # result count, must stay the same on every page
    details: bool = True  # read each new item's own page; off where the listing has to be enough


SOURCE_DEFS = [
    Source("HPOI",
           [[f"{HPOI_BASE}hobby/all?order=add&category={c}"]
            + [f"{HPOI_BASE}hobby/all?order=add&category={c}&page={p}" for p in (2, 3)]
            for c in HPOI_CATEGORIES]
           # The full listing already includes 观感成熟 items; this one shows only them,
           # so they are not missed when a busy day pushes them off the first pages.
           + [[f"{HPOI_BASE}hobby/all?order=add&category={c}&{HPOI_ADULT_FILTER}"] for c in HPOI_CATEGORIES],
           hpoi_list, hpoi_detail, newest_first=True),
    Source("GoodSmile", [[GSC_HOME]], gsc_list, gsc_detail, newest_first=False),
    Source("Native", NATIVE_FEEDS, native_list, native_detail, newest_first=True),
    Source("MegaHobby", [[MH_LIST]], megahobby_list, megahobby_detail, newest_first=True),
    Source("KDcolle", [[KDCOLLE_LIST]], kdcolle_list, kdcolle_detail, newest_first=True),
    Source("TokyoFigure", [[TF_LIST]], tokyofigure_list, tokyofigure_detail, newest_first=True),
    Source("HLJ", [[HLJ_SEARCH.format(page=p) for p in (1, 2, 3, 4)]], hlj_list, hlj_detail,
           newest_first=False, total_of=hlj_total),
    Source("Sofmap", [[SOFMAP_LIST.format(page=p) for p in (1, 2)]], sofmap_list, sofmap_detail, newest_first=True,
           details=False),
    Source("HobbyGenki", [[GENKI_LIST]], hobbygenki_list, hobbygenki_detail, newest_first=True),
    Source("NinNinGame", [[NIN_LIST], [NIN_ADULT_LIST]], ninningame_list, ninningame_detail, newest_first=True),
    Source("Solaris", [[SOLARIS_LIST.format(page=p) for p in (1, 2)]], solaris_list, solaris_detail, newest_first=True),
    Source("Figuya", [[FIGUYA_LIST]], figuya_list, figuya_detail, newest_first=True),
]


def list_new(src: Source, fetcher: Fetcher, known: set[tuple[str, str]]) -> list[Item]:
    first_run = not any(key == src.key for key, _ in known)
    found: dict[str, Item] = {}
    for pages in src.feeds:
        previous: list[str] = []
        total, page_size = None, 0
        for n, url in enumerate(pages):
            html = fetcher.text(url)
            if src.total_of is not None:
                count = src.total_of(html)
                if n == 0:
                    total = count
                elif count != total:  # the site answered with a different result set
                    break
            listed = src.parse_list(html)
            if HPOI_ADULT_FILTER in url or url == NIN_ADULT_LIST:  # known adult before the detail page says so
                for it in listed:
                    it.adult = "1"
            ids = [it.id for it in listed]
            if not listed or ids == previous:  # empty page, or the site ignored the page number
                break
            previous = ids
            fresh = [it for it in listed if (src.key, it.id) not in known and it.id not in found]
            for it in fresh:
                found[it.id] = it
            if src.newest_first and (first_run or len(fresh) < len(listed)):
                break
            page_size = max(page_size, len(listed))
            if len(listed) < page_size:  # a short page is the last one
                break
    return list(found.values())


def thumb_file(source: str, item_id: str) -> Path:
    return THUMB_DIR / source / (re.sub(r"[^A-Za-z0-9_-]", "_", item_id) + ".webp")


def save_thumb(fetcher: Fetcher, it: Item, force: bool = False) -> bool:
    """Save the item's picture, scaled to fit THUMB_BOX, as thumbs/<source>/<id>.webp.

    The product page's own picture comes first: it is larger and usually shows
    the whole figure. The listing's small picture is the fallback. Returns True
    when a fresh thumbnail file was written.
    """
    dest = thumb_file(it.source, it.id)
    wrote = False
    if force or not dest.exists():
        parts = urlparse(it.url)
        site_referer = f"{parts.scheme}://{parts.netloc}/" if parts.scheme and parts.netloc else None
        site_domain = parts.netloc.lower().removeprefix("www.")
        urls = []
        for raw in (it.image_url, it.thumb_src):
            u = norm_img_url(raw)
            if not u or is_placeholder_img_url(u):
                continue
            cdn = solaris_cdn_url(u)
            if cdn:
                urls.append(cdn)
            urls.append(u)
        for url in dict.fromkeys(urls):
            try:
                img_host = urlparse(url).netloc.lower()
                if img_host.endswith("hpoi.net"):
                    ref = HPOI_BASE
                elif site_domain and img_host.endswith(site_domain):
                    ref = site_referer
                else:
                    ref = None
                img = Image.open(io.BytesIO(fetcher.image(url, referer=ref)))
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    img = Image.new("RGB", rgba.size, "white")
                    img.paste(rgba, mask=rgba.getchannel("A"))
                img = img.convert("RGB")
                img.thumbnail(THUMB_BOX, Image.Resampling.LANCZOS)
                dest.parent.mkdir(parents=True, exist_ok=True)
                img.save(dest, "WEBP", quality=THUMB_QUALITY, method=6)
                if not it.image_url:
                    it.image_url = url
                wrote = True
                break
            except Exception as exc:  # a missing thumbnail is not worth failing the item over
                log(f"   thumbnail {it.source} {it.id}: {type(exc).__name__}: {exc}")
        else:
            if not dest.exists():
                return False
    it.thumb = dest.relative_to(ROOT).as_posix()
    return wrote


def upgrade_thumbs(fetcher: Fetcher, rows: list[dict[str, str]], today: date) -> set[str]:
    """Give recent rows the larger picture.

    Rows with no picture come first (earlier versions saved none for 观感成熟
    entries), then the small JPEGs earlier versions saved are replaced. Newest
    items first, THUMB_UPGRADES per run. Returns the days whose daily page now
    points at a different file.
    """
    recent = [r for r in sorted(rows, key=lambda r: r["first_seen"], reverse=True)
              if r["image_url"] and 0 <= age_days(r, today) <= THUMB_UPGRADE_DAYS]
    days: set[str] = set()
    left = THUMB_UPGRADES
    for group in ([r for r in recent if not r["thumb"]], [r for r in recent if r["thumb"].endswith(".jpg")]):
        misses = 0
        for row in group[:left]:
            left -= 1
            it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
            it.thumb = ""
            save_thumb(fetcher, it)
            if it.thumb:
                if row["thumb"]:
                    (ROOT / row["thumb"]).unlink(missing_ok=True)
                row["thumb"] = it.thumb
                days.add(row["first_seen"])
                misses = 0
            else:
                misses += 1
                if misses >= 5:  # the site is refusing or down; the next run tries again
                    log("   stopped after 5 pictures in a row could not be fetched")
                    break
    return days


def run_source(src: Source, fetcher: Fetcher, known: set[tuple[str, str]], today: date) -> tuple[list[Item], dict]:
    try:
        listed = list_new(src, fetcher, known)
    except Blocked as exc:
        return [], {"status": "blocked", "new": 0, "note": str(exc)}
    except Exception as exc:
        return [], {"status": "error", "new": 0, "note": f"{type(exc).__name__}: {exc}"}
    done, note, blocked = [], "", False
    for it in listed[:MAX_DETAILS]:
        try:
            if src.details:
                src.parse_detail(fetcher.text(it.url), it)
        except Blocked as exc:
            note, blocked = str(exc), True
            break
        except Exception as exc:  # keep what the listing gave us
            log(f"   detail {src.key} {it.id}: {type(exc).__name__}: {exc}")
        if src.key == "HPOI":
            it.stats_date = today.isoformat()
            if is_backfill(it.release, today):
                it.status = BACKFILL
        if not it.image_url and it.thumb_src:
            it.image_url = norm_img_url(it.thumb_src)
        save_thumb(fetcher, it)
        it.first_seen = today.isoformat()
        done.append(it)
        log(f"   + {it.id} {it.name[:50]}")
    left = len(listed) - len(done)
    if left and not blocked:
        note = f"还有 {left} 件留到下次"
    return done, {"status": "blocked" if blocked else "ok", "new": len(done), "note": note}


SOURCE_BY_KEY = {src.key: src for src in SOURCE_DEFS}


def age_days(row: dict[str, str], today: date) -> int:
    try:
        return (today - date.fromisoformat(row["first_seen"])).days
    except ValueError:
        return -1


def stats_due(row: dict[str, str], today: date) -> bool:
    """Whether an HPOI item's popularity should be read again today.

    The counts are read when the item is first seen and again 2 and 7 days later. If no run
    happened on one of those days, the next run takes the reading instead; a second run on the
    same day does not take it twice.
    """
    age = age_days(row, today)
    reached = [a for a in STATS_AGES if a <= age]
    if not reached or age > STATS_AGES[-1] + STATS_CATCH_UP:
        return False
    try:
        read_at = (date.fromisoformat(row["stats_date"]) - date.fromisoformat(row["first_seen"])).days
    except ValueError:
        read_at = 0
    return read_at < reached[-1]


def is_censored_hpoi_row(row: dict[str, str]) -> bool:
    """True when an HPOI mature/cautious row still uses HPOI's cropped /gk/cover/ face thumbnail."""
    return (
        row["source"] == "HPOI"
        and "/gk/cover/" in row.get("image_url", "")
        and (bool(row.get("adult")) or row.get("rating", "") in ("观感谨慎+", "观感谨慎", "观感成熟"))
    )


def _shopify_product_info(fetcher: Fetcher, host: str, handle: str, maker_hint: str = "") -> tuple[list[str], bool]:
    """Fetch a Shopify product's non-placeholder full-res gallery URLs and NSFW flag."""
    raw = fetcher.text(f"https://{host}/products/{handle}.json")
    prod = json.loads(raw).get("product") or {}
    imgs = [
        norm_img_url(im.get("src", ""))
        for im in (prod.get("images") or [])
        if isinstance(im, dict) and im.get("src") and not is_placeholder_img_url(im.get("src", ""))
    ]
    vendor = clean(prod.get("vendor")) or maker_hint
    title = clean(prod.get("title"))
    if is_face_crop_maker(vendor, title) and len(imgs) >= 2:
        imgs = imgs[1:]
    raw_tags = prod.get("tags") or ""
    tag_list = raw_tags if isinstance(raw_tags, list) else [t.strip() for t in str(raw_tags).split(",")]
    is_nsfw = any(str(t).strip().lower() in ("nsfw", "18+", "adult", "r18", "r-18") for t in tag_list)
    return imgs, is_nsfw


def _shopify_full_images(fetcher: Fetcher, host: str, handle: str, maker_hint: str = "") -> list[str]:
    """Fetch a Shopify product's full-resolution gallery URLs, skipping face cutouts when needed."""
    imgs, _ = _shopify_product_info(fetcher, host, handle, maker_hint)
    return imgs


def ape_insight_post_images(body: str) -> list[str]:
    """Extract full-resolution studio product JPGs from an ape-insight.jp post.

    Insight names its full-body studio turnaround photos 011..015-*.jpg, promo scene
    shots 000-*.jpg, and upper-body close-ups 010-*.jpg. Placing 011..015 first ensures
    the primary card thumbnail is always a complete full-body shot without retail white dots.
    """
    raw = re.findall(r"https?://ape-insight\.jp/wp-content/uploads/[^\"'\s<>]+?\.jpe?g", body or "", re.I)
    urls = []
    seen: set[str] = set()
    for u in raw:
        u = re.sub(r"-\d+x\d+(?=\.jpe?g$)", "", u.split("?", 1)[0], flags=re.I).replace("http://", "https://")
        fname = u.rsplit("/", 1)[-1].lower()
        if any(fname.startswith(p) for p in ("blog-", "header-", "size", "siro", "set.", "gallery_")):
            continue
        if u not in seen:
            seen.add(u)
            urls.append(u)

    def rank(u: str) -> tuple[int, int]:
        fname = u.rsplit("/", 1)[-1].lower()
        m = re.match(r"^(\d{3})(?:[-_.]|$)", fname)
        num = int(m.group(1)) if m else 999
        if 11 <= num <= 15:
            return (0, num)
        if num == 0:
            return (1, num)
        if 16 <= num <= 25:
            return (2, num)
        if num == 10:
            return (3, num)
        return (4, num)

    return sorted(urls, key=rank)


GOODS_SKIP_RE = re.compile(
    r"tapestry|wall\s*scroll|dakimakura|pillow\s*cover|acrylic\s*stand|keychain|badge|"
    r"clear\s*file|poster|mouse\s*pad|blanket|towel|photobook|trading\s*card|sexy\s*card|"
    r"\brom\b|cd-?rom|dvd|blu-?ray|woohoo|挂画|抱枕|立牌|徽章|色纸|毛巾|写真|卡片|周边|小物|t-?shirt|hoodie",
    re.I,
)


def is_non_figure_goods(row: dict[str, str]) -> bool:
    cat = (row.get("category") or "").lower()
    if any(w in cat for w in ("周边", "挂画", "立牌", "徽章", "抱枕", "书", "配件", "card", "tapestry")):
        return True
    return bool(GOODS_SKIP_RE.search(f"{row.get('name', '')} {row.get('name_alt', '')}"))


def enrich_insight_official(fetcher: Fetcher, rows: list[dict[str, str]], today: date) -> set[str]:
    """Upgrade recent Insight / 肉感少女 rows with official uncensored studio photos from ape-insight.jp."""
    targets = [
        r for r in rows
        if is_face_crop_maker(r.get("maker", ""), r.get("name", ""))
        and not is_uncensored_img_url(r.get("image_url", ""))
        and not has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')}")
        and not is_non_figure_goods(r)
        and 0 <= age_days(r, today) <= 30
    ]
    if not targets:
        return set()
    posts: list[tuple[str, str, list[str]]] = []
    try:
        feed_xml = fetcher.text(APE_INSIGHT_FEED)
        root = ET.fromstring(feed_xml.encode("utf-8"))
        ns = {"content": "http://purl.org/rss/1.0/modules/content/"}
        for item in root.findall("./channel/item"):
            title = clean(item.findtext("title"))
            link = clean(item.findtext("link"))
            if not link or "new-item_" not in link or re.search(r"new-item_20\d{2}-", link):
                continue
            if any(w in title.lower() for w in APE_INSIGHT_SKIP_WORDS):
                continue
            quoted = re.findall(r"「([^」]{2,24})」", title)
            if len(quoted) != 1:
                continue
            body = item.findtext("content:encoded", "", ns) or ""
            imgs = ape_insight_post_images(body)
            if not imgs:
                continue
            slug = link.rstrip("/").rsplit("/", 1)[-1].lower()
            slug = re.sub(r"^new-item_|_(?:1-\d+|2|garagekit.*)$", "", slug)
            posts.append((quoted[0], slug, imgs))
    except (Blocked, ET.ParseError, Exception) as exc:
        log(f"   ape-insight feed skipped: {type(exc).__name__}: {exc}")

    def fold(s: str) -> str:
        return re.sub(r"[\s・･\-_'\"()（）\[\]]+", "", (s or "").lower())

    by_jan: dict[str, list[str]] = {}
    matched_rows: list[tuple[dict[str, str], list[str]]] = []
    unmatched: list[dict[str, str]] = []
    for row in targets:
        blob = fold(f"{row.get('name_alt', '')} {row.get('name', '')} {row.get('character', '')}")
        imgs: list[str] = []
        for char_jp, slug, post_imgs in posts:
            c_key = fold(char_jp)
            if len(c_key) >= 2 and c_key in blob:
                imgs = post_imgs
                break
            s_toks = [t for t in re.findall(r"[a-z]{5,}", slug) if t not in ("nude", "garage", "parts")]
            if s_toks and any(tok in blob for tok in s_toks):
                imgs = post_imgs
                break
        if imgs:
            matched_rows.append((row, imgs))
            if re.fullmatch(r"\d{8,14}", row.get("jan", "")):
                by_jan.setdefault(row["jan"], imgs)
        else:
            unmatched.append(row)

    # WP REST API fallback for older / 2nd-batch Insight posts outside the latest 15 RSS items
    wp_lookups = 0
    wp_cache: dict[str, list[str]] = {}
    for row in unmatched:
        if wp_lookups >= 8:
            break
        jp_chars = re.findall(r"[\u30a0-\u30ff]{3,}|[\u4e00-\u9fff]{2,6}", f"{row.get('character', '')} {row.get('name_alt', '')}")
        jp_skip = {"肉感少女", "フィギュア", "スケール", "塗装済み", "完成品", "再販", "予約", "二次受注", "全裸", "邻家姐姐", "暴露狂"}
        q_tok = next((t for t in jp_chars if t not in jp_skip), "")
        if not q_tok:
            continue
        if q_tok not in wp_cache:
            wp_lookups += 1
            found_imgs: list[str] = []
            try:
                raw = fetcher.text(f"https://ape-insight.jp/wp-json/wp/v2/posts?search={quote(q_tok)}&per_page=3")
                wp_posts = json.loads(raw) if raw.strip().startswith("[") else []
                for wp in wp_posts:
                    wslug = (wp.get("slug") or "").lower()
                    wtitle = clean(html_entities.unescape((wp.get("title") or {}).get("rendered") or ""))
                    if "new-item_" not in wslug or re.search(r"new-item_20\d{2}-", wslug):
                        continue
                    if has_minor_risk_hint(wtitle):
                        continue
                    cand = ape_insight_post_images((wp.get("content") or {}).get("rendered") or "")
                    if cand:
                        found_imgs = cand
                        break
            except Exception as exc:
                log(f"   ape-insight wp-json {q_tok}: {type(exc).__name__}: {exc}")
            wp_cache[q_tok] = found_imgs
        if wp_cache[q_tok]:
            matched_rows.append((row, wp_cache[q_tok]))
            if re.fullmatch(r"\d{8,14}", row.get("jan", "")):
                by_jan.setdefault(row["jan"], wp_cache[q_tok])

    # Propagate matched ape-insight photos to sibling rows sharing the same JAN.
    matched_ids = {(r["source"], r["id"]) for r, _ in matched_rows}
    for row in targets:
        if (row["source"], row["id"]) not in matched_ids and row.get("jan") in by_jan:
            matched_rows.append((row, by_jan[row["jan"]]))

    redrawn: set[str] = set()
    for row, imgs in matched_rows:
        row["image_url"] = imgs[0]
        row["gallery"] = join_gallery(imgs, limit=6)
        it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
        if save_thumb(fetcher, it, force=True):
            row["thumb"] = it.thumb
            redrawn.add(row["first_seen"])
            log(f"   uncensored {row['source']} {row['id']} {row['name'][:38]} -> {imgs[0].rsplit('/', 1)[-1]}")
    return redrawn


NATIVE_DISTRIBUTED_MAKERS = (
    "native", "binding", "magic bullet", "magic bullets", "rocket boy", "frog",
    "second axe", "camelot", "progress", "pink-cat", "pink cat", "sky tube", "skytube",
    "alphamax", "lechery", "q-six", "orchid seed", "daiki",
)
MAKER_JP_EN = {
    "マジックバレット": "magic bullets",
    "ネイティブ": "native",
    "バインディング": "binding",
    "ロケットボーイ": "rocket boy",
    "インサイト": "insight",
    "肉感少女": "insight",
    "バイブラスター": "vibrastar",
    "フリーイング": "freeing",
}
ADULT_QUERY_STOP = {
    "original", "character", "illustration", "illustrator", "scale", "figure", "statue",
    "complete", "painted", "pvc", "abs", "resin", "garage", "kit", "cast", "off", "castoff",
    "limited", "edition", "bonus", "regular", "standard", "deluxe", "special", "exclusive",
    "version", "ver", "batch", "2nd", "3rd", "1st", "rerelease", "reissue", "rerun", "remodel",
    "nikkan", "shoujo", "nikukan", "voluptuous", "girl", "girls", "busty", "colossal", "breasts",
    "sexy", "adult", "nude", "naked", "futanari", "succubus", "bunny", "chan", "san", "kun",
    "sama", "series", "vol", "the", "and", "for", "with", "from", "into", "over", "under",
    "native", "insight", "binding", "magic", "bullets", "bullet", "rocket", "boy", "q-six",
    "qsix", "vibrastar", "freeing", "domimi", "caryatid", "nebula", "toys", "atelier", "studio",
    "anim", "siki", "pinkmango", "pink", "devil", "angel", "zero", "creative", "omaha", "meifa",
    "abilu", "design", "hotvenus", "pure", "eighteen", "honey", "animation", "anime",
    "dress", "dressing", "time", "white", "black", "blue", "red", "gold", "silver", "color",
    "costume", "outfit", "maid", "nurse", "shrine", "maiden", "school", "swimsuit", "bikini",
    "female", "hero", "sister", "housewife", "magical", "slave", "tribe", "amazon", "breeding",
    "exhibitionist", "toilet", "cabaret", "hostess", "cow", "empress", "mating", "gacha", "mesu",
    "annoyingly", "cute", "kouhai", "duty", "secret", "guide", "top", "locker", "room",
    "mahou", "akogarete", "gushing", "azur", "lane", "high", "nukitashi", "juukon", "sentai",
    "soldier", "juusoldiers", "haze", "reverb", "treasure", "treasured", "demon", "king", "lord",
    "floral", "ninja", "protector", "water", "lily", "darkness", "collection", "complete",
}


def _maker_aliases(row: dict[str, str]) -> set[str]:
    raw = f"{row.get('maker', '')} {row.get('name', '')}".lower()
    out: set[str] = set()
    for jp, en in MAKER_JP_EN.items():
        if jp in raw:
            out.add(en)
    for tok in re.findall(r"[a-z0-9][a-z0-9'-]{1,}", (row.get("maker") or "").lower()):
        if tok not in ("co", "ltd", "inc", "corp", "japan", "studio", "toys", "company"):
            out.add(tok)
    m_clean = re.sub(r"[^a-z0-9]+", " ", (row.get("maker") or "").lower()).strip()
    if m_clean:
        out.add(m_clean)
    if "native" in out or "マジックバレット" in raw:
        out.update({"native", "magic bullets", "magic bullet"})
    if "nikkan" in raw or "肉感少女" in raw or "insight" in out:
        out.update({"insight", "nikukan", "voluptuous"})
    if "fots" in out or "bfull" in out or "b'full" in raw:
        out.update({"insight", "fots", "b'full", "bfull"})
    if "zero" in out and "creative" in out:
        out.add("zerocreative")
    return {x for x in out if len(x) >= 3}


def _distinctive_tokens(row: dict[str, str]) -> list[str]:
    blob = f"{row.get('character', '')} {row.get('name', '')} {row.get('name_alt', '')}"
    # Strip trailing [Maker] or (Maker) tags and "by <illustrator>:" prefixes so we match the figure, not the artist
    blob = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", blob)
    blob = re.sub(r"\bby\s+[A-Za-z0-9_.\s-]{2,28}:", " ", blob, flags=re.I)
    maker_words = set(re.findall(r"[a-z0-9]{2,}", (row.get("maker") or "").lower()))
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9'-]{3,}", blob):
        w = m.group(0).lower().strip("'-")
        if len(w) < 4 or w in ADULT_QUERY_STOP or w in maker_words or w in seen:
            continue
        seen.add(w)
        out.append(w)
    # Prefer longer, rarer character/product tokens first
    out.sort(key=lambda t: (-len(t), t))
    return out


def _variant_flags(text: str) -> set[str]:
    low = (text or "").lower()
    flags: set[str] = set()
    if "futanari" in low or "ふたなり" in low:
        flags.add("futanari")
    if re.search(r"\bcow\b|奶牛|牛柄|牛コス", low):
        flags.add("cow")
    if re.search(r"\btan\b|tanned|suntan|日焼け|黑皮|小麦", low):
        flags.add("tan")
    if re.search(r"\bwhite\b", low):
        flags.add("white")
    if re.search(r"\bblack\b", low):
        flags.add("black")
    if re.search(r"\bdeluxe\b|\bdx\b|豪华", low):
        flags.add("dx")
    return flags


def _has_white_sidebars(raw: bytes) -> bool:
    """True when an image was padded into a square with solid pure-white bars on left & right."""
    if Image is None:
        return False
    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w < 100 or h < 100 or abs(w - h) > max(w, h) * 0.15:
                return False
            px = rgb.load()
            step = max(2, h // 40)
            ys = range(0, h, step)
            lw = sum(1 for y in ys if px[2, y][0] >= 248 and px[2, y][1] >= 248 and px[2, y][2] >= 248) / len(ys)
            rw = sum(1 for y in ys if px[w - 3, y][0] >= 248 and px[w - 3, y][1] >= 248 and px[w - 3, y][2] >= 248) / len(ys)
            return lw > 0.75 and rw > 0.75
    except Exception:
        return False


def _pick_fullbody_lead(fetcher: Fetcher, imgs: list[str]) -> list[str]:
    """Keep topgkstore's full-body lead photo at index 0; only promote index 1 if index 0 is
    a narrow cropped preview (<500px wide) or a white-sidebar padded square."""
    unique = list(dict.fromkeys(imgs))
    if len(unique) <= 1 or Image is None:
        return unique
    try:
        b0 = fetcher.image(unique[0])
        with Image.open(io.BytesIO(b0)) as im0:
            w0, h0 = im0.size
        bad0 = w0 < 500 or (w0 > h0 * 1.15) or _has_white_sidebars(b0)
        if bad0:
            for idx in range(1, min(len(unique), 4)):
                bi = fetcher.image(unique[idx])
                with Image.open(io.BytesIO(bi)) as imi:
                    wi, hi = imi.size
                if wi >= 550 and hi >= wi * 0.9 and not _has_white_sidebars(bi):
                    return [unique[idx]] + [u for j, u in enumerate(unique) if j != idx]
    except Exception:
        pass
    return unique


def enrich_castoff_leads(fetcher: Fetcher, rows: list[dict[str, str]], today: date,
                         max_age_days: int = 2) -> set[str]:
    """Repair any TokyoFigure rows whose gallery[0] was a brand .png logo (like MAGI ARTS)."""
    redrawn: set[str] = set()
    for r in rows:
        if r["source"] != "TokyoFigure":
            continue
        gals = [u for u in (r.get("gallery") or "").split("|") if u]
        img = r.get("image_url", "")
        if img.lower().endswith(".png") and len(gals) >= 2:
            clean_gals = [u for u in gals if not u.lower().endswith(".png")]
            if clean_gals:
                r["image_url"] = clean_gals[0]
                r["gallery"] = join_gallery(clean_gals, limit=6)
                it = Item(**{k: r.get(k, "") for k in CSV_FIELDS})
                if save_thumb(fetcher, it, force=True):
                    r["thumb"] = it.thumb
                    redrawn.add(r["first_seen"])
                    log(f"   fixed-logo {r['source']} {r['id']} {r['name'][:38]} -> {clean_gals[0].rsplit('/', 1)[-1]}")
    return redrawn


def _match_wc_variation(prod: dict, vflags: set[str]) -> int | None:
    """Return a matching WooCommerce variation ID when a combined topgkstore listing carries
    explicit version/color variations (e.g. black-color vs white-color for Vegnaria Normal vs Cow)."""
    variations = prod.get("variations") or []
    if not variations or not vflags:
        return None
    val_sets: list[tuple[int, str]] = []
    for v in variations:
        vid = v.get("id")
        if not vid:
            continue
        blob = " ".join(str(a.get("value") or "") for a in (v.get("attributes") or [])).lower()
        val_sets.append((int(vid), blob))
    all_blobs = " ".join(b for _, b in val_sets)
    for flag, pats in (
        ("cow", ("cow", "white")),
        ("white", ("white",)),
        ("black", ("black",)),
        ("tan", ("tan", "suntan", "brown")),
        ("futanari", ("futanari",)),
    ):
        if flag not in vflags:
            continue
        for pat in pats:
            # For cow -> white fallback, only use white when black also exists (dual-color listing)
            if flag == "cow" and pat == "white" and "black" not in all_blobs:
                continue
            for vid, blob in val_sets:
                if pat in blob:
                    return vid
    return None
def _scale_compatible(row_scale: str, title: str) -> bool:
    m_r = re.search(r"1/(\d+(?:\.\d+)?)", row_scale or "")
    m_t = re.search(r"1/(\d+(?:\.\d+)?)", title or "")
    if not m_r or not m_t:
        return True
    r_val, t_val = float(m_r.group(1)), float(m_t.group(1))
    # Allow 1/4.5 vs 1/5 rounding across stores (e.g. Q-six Vegnaria), reject 1/4 vs 1/7
    return abs(r_val - t_val) <= 0.6


def enrich_adult_uncensored(fetcher: Fetcher, rows: list[dict[str, str]], today: date,
                            max_lookups: int = 45) -> set[str]:
    """Replace censored retail/storefront adult figure photos (white dots, 🚫 icons, face crops)
    across all sources with clean studio photos from open robots-allowed catalogs (topgkstore.com).

    Strictly requires maker agreement, skips non-figure goods, and preserves minor-risk boundaries.
    """
    redrawn: set[str] = set()

    # 1) Propagate any existing ape-insight / topgkstore uncensored photos across matching JANs (0 requests)
    unc_by_jan: dict[str, dict[str, str]] = {}
    for r in rows:
        if re.fullmatch(r"\d{8,14}", r.get("jan", "")) and is_uncensored_img_url(r.get("image_url", "")):
            unc_by_jan.setdefault(r["jan"], r)

    candidates: list[dict[str, str]] = []
    mainstream_skip = (
        "medicos", "good smile", "max factory", "kotobukiya", "bandai", "megahouse",
        "furyu", "banpresto", "sega", "taito", "kadokawa", "aniplex", "bushiroad",
    )
    for r in sorted(rows, key=lambda x: x["first_seen"], reverse=True):
        is_adult = (
            bool(r.get("adult"))
            or r.get("rating", "") in ("观感成熟", "观感谨慎", "观感谨慎+")
            or is_face_crop_maker(r.get("maker", ""), r.get("name", ""))
        )
        if not is_adult or is_uncensored_img_url(r.get("image_url", "")):
            continue
        if age_days(r, today) < 0 or age_days(r, today) > 30:
            continue
        if is_non_figure_goods(r):
            continue
        if any(m in (r.get("maker") or "").lower() for m in mainstream_skip):
            continue
        if has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')} {r.get('character', '')}"):
            continue
        jan = r.get("jan", "")
        if jan and jan in unc_by_jan:
            donor = unc_by_jan[jan]
            r["image_url"] = donor["image_url"]
            if donor.get("gallery"):
                r["gallery"] = donor["gallery"]
            it = Item(**{k: r.get(k, "") for k in CSV_FIELDS})
            if save_thumb(fetcher, it, force=True):
                r["thumb"] = it.thumb
                redrawn.add(r["first_seen"])
                log(f"   uncensored-jan {r['source']} {r['id']} {r['name'][:38]}")
            continue
        candidates.append(r)

    if not candidates:
        return redrawn

    # 2) Group candidates by (JAN or primary token + variant) so multi-site listings do 1 lookup total
    groups: list[list[dict[str, str]]] = []
    by_gkey: dict[str, list[dict[str, str]]] = {}
    for r in candidates:
        toks = _distinctive_tokens(r)
        vflags = sorted(_variant_flags(f"{r.get('name', '')} {r.get('name_alt', '')}"))
        jan = r.get("jan", "")
        if re.fullmatch(r"\d{12,14}", jan):
            gkey = f"jan:{jan}"
        elif toks:
            gkey = f"tok:{toks[0]}|{'+'.join(vflags)}"
        else:
            continue
        if gkey not in by_gkey:
            grp: list[dict[str, str]] = []
            by_gkey[gkey] = grp
            groups.append(grp)
        by_gkey[gkey].append(r)

    query_cache: dict[str, list[dict]] = {}
    lookups = 0

    for grp in groups:
        if lookups >= max_lookups:
            break
        # Merge tokens & makers across all sibling rows in this group
        all_toks: list[str] = []
        all_makers: set[str] = set()
        all_vflags: set[str] = set()
        scale_hint = ""
        for r in grp:
            for t in _distinctive_tokens(r):
                if t not in all_toks:
                    all_toks.append(t)
            all_makers |= _maker_aliases(r)
            all_vflags |= _variant_flags(f"{r.get('name', '')} {r.get('name_alt', '')}")
            # Prefer exact decimal scale from name (e.g. "1/4.5") over truncated scale field ("1/4")
            m_ns = re.search(r"1/\d+(?:\.\d+)?", r.get("name", ""))
            if m_ns and ("." in m_ns.group(0) or not scale_hint):
                scale_hint = m_ns.group(0)
            elif not scale_hint and r.get("scale"):
                scale_hint = r["scale"]
        if not all_toks or not all_makers:
            continue

        # Try top 1-2 distinctive tokens on topgkstore.com WooCommerce Store API
        best_imgs: list[str] = []
        best_var_id: int | None = None
        for q_tok in all_toks[:2]:
            if q_tok not in query_cache:
                if lookups >= max_lookups:
                    break
                lookups += 1
                try:
                    raw = fetcher.text(f"https://topgkstore.com/wp-json/wc/store/v1/products?search={quote(q_tok)}&per_page=8")
                    query_cache[q_tok] = json.loads(raw) if raw.strip().startswith("[") else []
                except Blocked:
                    return redrawn
                except Exception as exc:
                    log(f"   topgkstore search {q_tok}: {type(exc).__name__}: {exc}")
                    query_cache[q_tok] = []

            prods = query_cache.get(q_tok) or []
            scored: list[tuple[int, list[str], str, int | None]] = []
            for p in prods:
                ptitle_raw = clean(html_entities.unescape(p.get("name") or ""))
                ptitle = ptitle_raw.lower()
                if has_minor_risk_hint(ptitle_raw):
                    continue
                if not _scale_compatible(scale_hint, ptitle):
                    continue
                # Must match at least one distinctive character/product token
                tok_hits = [t for t in all_toks if t in ptitle]
                if not tok_hits:
                    continue
                # Strict maker agreement is mandatory to prevent wrong-maker/wrong-character swaps
                maker_hit = any(m in ptitle for m in all_makers)
                if not maker_hit:
                    continue
                # Variant compatibility: check title first, then WooCommerce variations for combined listings
                p_vflags = _variant_flags(ptitle)
                var_id = _match_wc_variation(p, all_vflags)
                if ("white" in all_vflags and "white" not in p_vflags and not var_id) or (
                    "black" in all_vflags and "black" not in p_vflags and not var_id
                ):
                    continue
                if "cow" in all_vflags and "cow" not in p_vflags and not var_id:
                    continue
                if "tan" in all_vflags and "tan" not in p_vflags and not var_id:
                    continue
                if "futanari" in all_vflags and "futanari" not in p_vflags and not var_id:
                    continue
                if "futanari" not in all_vflags and "futanari" in p_vflags and "/" not in ptitle_raw:
                    continue

                imgs = [
                    norm_img_url(im.get("src", ""))
                    for im in (p.get("images") or [])
                    if isinstance(im, dict) and im.get("src") and not im.get("src", "").lower().endswith(".avif")
                ]
                if not imgs:
                    continue
                score = 10 + len(tok_hits) * 4 + (3 if (all_vflags & p_vflags) or var_id else 0)
                if len(imgs) >= 4:
                    score += 2
                scored.append((score, imgs, ptitle_raw, var_id))

            if scored:
                scored.sort(key=lambda x: x[0], reverse=True)
                _, cand_imgs, matched_title, var_id = scored[0]
                if var_id:
                    try:
                        vraw = fetcher.text(f"https://topgkstore.com/wp-json/wc/store/v1/products/{var_id}")
                        vprod = json.loads(vraw) if vraw.strip().startswith("{") else {}
                        vimgs = [
                            norm_img_url(im.get("src", ""))
                            for im in (vprod.get("images") or [])
                            if isinstance(im, dict) and im.get("src") and not im.get("src", "").lower().endswith(".avif")
                        ]
                        if vimgs:
                            cand_imgs = vimgs + [u for u in cand_imgs if u not in vimgs]
                    except Exception:
                        pass
                best_imgs = cand_imgs
                best_var_id = var_id
                log(f"   topgk-match [{q_tok}] -> {matched_title[:52]} ({len(best_imgs)} imgs{f', var={var_id}' if var_id else ''})")
                break

        if not best_imgs:
            continue

        # Pick full-body lead photo (never swap to zoomed-in close-ups or white-sidebar squares)
        lead_imgs = _pick_fullbody_lead(fetcher, list(best_imgs))
        # If even the chosen topgkstore lead image is a white-sidebar padded square, skip replacing an official full-body shot
        try:
            if _has_white_sidebars(fetcher.image(lead_imgs[0])):
                continue
        except Exception:
            pass

        for r in grp:
            r["image_url"] = lead_imgs[0]
            r["gallery"] = join_gallery(lead_imgs, limit=6)
            it = Item(**{k: r.get(k, "") for k in CSV_FIELDS})
            if save_thumb(fetcher, it, force=True):
                r["thumb"] = it.thumb
                redrawn.add(r["first_seen"])
                log(f"   uncensored-adult {r['source']} {r['id']} {r['name'][:38]} -> {lead_imgs[0].rsplit('/', 1)[-1]}")

    return redrawn


def enrich_censored_hpoi(fetcher: Fetcher, rows: list[dict[str, str]], today: date,
                         max_lookups: int = 15) -> set[str]:
    """Replace HPOI's cropped /gk/cover/ thumbnails on mature/cautious items with full-body photos.

    1. Reuse full-body photos from any non-HPOI row in rows sharing the same JAN.
    2. Look up remaining JAN-bearing items on Solaris Japan (robots-allowed Shopify suggest API).
    3. Look up remaining Chinese/indie studio items on open Shopify/WooCommerce PVC stores with strict matching.
    """
    donor_rank = ("Native", "GoodSmile", "KDcolle", "MegaHobby", "TokyoFigure",
                  "Solaris", "NinNinGame", "HobbyGenki", "Figuya", "Sofmap", "HLJ")
    donors_by_jan: dict[str, dict[str, str]] = {}
    for src in donor_rank:
        for r in rows:
            if r["source"] == src and re.fullmatch(r"\d{8,14}", r["jan"]) and r["image_url"]:
                if is_uncensored_img_url(r["image_url"]) or r["jan"] not in donors_by_jan:
                    donors_by_jan[r["jan"]] = r

    stop_tokens = {"scale", "figure", "statue", "ver", "version", "studio", "pvc", "abs", "resin",
                   "limited", "edition", "original", "model", "licensed", "bonus", "regular", "deluxe"}
    redrawn: set[str] = set()
    lookups = 0
    targets = [r for r in sorted(rows, key=lambda r: r["first_seen"], reverse=True)
               if is_censored_hpoi_row(r)
               and not has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')}")
               and 0 <= age_days(r, today) <= 30]
    for row in targets:
        imgs: list[str] = []
        jan = row.get("jan", "")
        donor = donors_by_jan.get(jan) if jan else None
        if donor:
            imgs = [u for u in donor.get("gallery", "").split("|") if u] or ([donor["image_url"]] if donor["image_url"] else [])
        if not imgs and re.fullmatch(r"\d{12,14}", jan) and lookups < max_lookups:
            lookups += 1
            try:
                data = json.loads(fetcher.text(f"https://solarisjapan.com/search/suggest.json?q={jan}&resources[type]=product"))
                prods = data.get("resources", {}).get("results", {}).get("products") or []
                if prods and prods[0].get("handle"):
                    imgs = _shopify_full_images(fetcher, "solarisjapan.com", prods[0]["handle"], row.get("maker", ""))
            except Blocked:
                pass
            except Exception as exc:
                log(f"   enrich Solaris {row['id']} ({jan}): {type(exc).__name__}: {exc}")
        if not imgs and lookups < max_lookups and row.get("maker"):
            maker_en = re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", row["maker"])
            title_tokens = [
                w.lower() for w in re.findall(r"[A-Za-z]{4,}", f"{row.get('name_alt', '')} {row.get('character', '')} {row.get('name', '')}")
                if w.lower() not in stop_tokens and w.lower() not in {m.lower() for m in maker_en}
            ]
            if maker_en and title_tokens:
                q_maker = maker_en[0]
                scale = row.get("scale", "")
                for host in ("mumujoytoyshop.com", "www.yesgk.com"):
                    if imgs or lookups >= max_lookups:
                        break
                    lookups += 1
                    try:
                        data = json.loads(fetcher.text(f"https://{host}/search/suggest.json?q={q_maker}&resources[type]=product"))
                        prods = data.get("resources", {}).get("results", {}).get("products") or []
                        for p in prods:
                            ptitle = (p.get("title") or "").lower()
                            if q_maker.lower() not in ptitle:
                                continue
                            if scale and scale.startswith("1/") and re.search(r"1/\d+", ptitle) and scale not in ptitle:
                                continue
                            if any(tok in ptitle for tok in title_tokens):
                                imgs = _shopify_full_images(fetcher, host, p["handle"], row["maker"])
                                if imgs:
                                    break
                    except Blocked:
                        continue
                    except Exception as exc:
                        log(f"   enrich {host} {row['id']}: {type(exc).__name__}: {exc}")
                if not imgs and lookups < max_lookups:
                    lookups += 1
                    try:
                        raw = fetcher.text(f"https://topgkstore.com/wp-json/wc/store/v1/products?search={title_tokens[0]}&per_page=5")
                        prods = json.loads(raw) if raw.strip().startswith("[") else []
                        for p in prods:
                            ptitle = clean(html_entities.unescape(p.get("name") or "")).lower()
                            if q_maker.lower() not in ptitle:
                                continue
                            if scale and scale.startswith("1/") and re.search(r"1/\d+", ptitle) and scale not in ptitle:
                                continue
                            if any(tok in ptitle for tok in title_tokens):
                                imgs = [norm_img_url(im.get("src", "")) for im in (p.get("images") or []) if isinstance(im, dict) and im.get("src")]
                                if imgs:
                                    break
                    except Blocked:
                        pass
                    except Exception as exc:
                        log(f"   enrich topgkstore {row['id']}: {type(exc).__name__}: {exc}")
        if imgs:
            row["image_url"] = imgs[0]
            row["gallery"] = join_gallery(imgs, limit=6)
            it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
            if save_thumb(fetcher, it, force=True):
                row["thumb"] = it.thumb
                redrawn.add(row["first_seen"])
                log(f"   full-body {row['source']} {row['id']} {row['name'][:40]} -> {imgs[0][:70]}")
    return redrawn


PRIZE_LINE_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("desktop cute", ("desktop cute", "esktop cute")),
    ("coreful", ("coreful",)),
    ("amp+", ("amp+", "artist masterpiece+", "artist masterpiece")),
    ("moflock", ("moflock",)),
    ("t-most", ("t-most", "tmost")),
    ("bicute", ("bicute bunnies", "bicute")),
    ("luminasta", ("luminasta",)),
    ("trio-try-it", ("trio-try-it",)),
    ("tenitol", ("tenitol",)),
    ("pop up parade", ("pop up parade",)),
    ("nendoroid", ("nendoroid",)),
)
BILINGUAL_PRIZE_TOKENS: dict[str, tuple[str, ...]] = {
    "nana": ("nana", "ナナ", "娜娜"),
    "yami": ("yami", "golden darkness", "金色の闇", "金色暗影"),
    "mikan": ("mikan", "美柑"),
    "momo": ("momo", "モモ", "梦梦"),
    "lala": ("lala", "ララ", "菈菈"),
    "marin": ("marin", "マリン", "海梦"),
    "kitagawa": ("kitagawa", "喜多川"),
    "chitanda": ("chitanda", "千反田"),
    "frieren": ("frieren", "フリーレン", "芙莉莲"),
    "teto": ("teto", "テト", "重音"),
    "omgkawaiiangel": ("omgkawaiiangel", "chouzetsu saikawa", "超絶最かわてんし", "超天"),
    "iroha": ("iroha", "彩叶"),
    "yachiyo": ("yachiyo", "ヤチヨ", "八千代"),
    "ouka": ("ouka", "桜翔"),
    "mizuka": ("mizuka", "瑞佳"),
    "chinese": ("chinese", "チャイナ", "旗袍"),
    "dress": ("dress", "ドレス", "旗袍", "连衣裙"),
    "room": ("room", "ルームウェア", "roomwear", "居家"),
    "wear": ("wear", "ルームウェア", "roomwear", "居家"),
    "yukata": ("yukata", "浴衣"),
    "cherry": ("cherry", "さくらんぼ", "樱桃"),
    "cushion": ("cushion", "クッション", "抱枕"),
    "lobelia": ("lobelia", "ロベリア", "罗贝莉亚"),
    "fluffy": ("fluffy", "mokomoko", "もこもこ"),
    "bunny": ("bunny", "バニー", "兔女郎"),
    "synthesizer": ("synthesizer", "synthv"),
    "concert": ("concert", "コンサート", "ライブ"),
}
PRIZE_STOP_WORDS = {
    "figure", "scale", "reissue", "renewal", "version", "ver", "the", "and", "for", "with",
    "beyond", "journey", "end", "darkness", "love", "ru", "dress", "darling", "princess",
    "cosmic", "grow", "show", "sunflower", "circus", "needy", "girl", "overdose", "desktop",
    "cute", "coreful", "amp", "moflock", "most", "taito", "prize", "edition", "limited",
    "series", "collection", "character", "original", "collaboration", "black", "white", "pink",
}


def _extract_prize_line(text: str) -> str:
    low = (text or "").lower()
    for canon, aliases in PRIZE_LINE_ALIASES:
        if any(a in low for a in aliases):
            return canon
    return ""


def _extract_ver_tokens(name: str) -> list[str]:
    """Extract distinctive version/outfit words inside '-... ver.-' or '(... Ver.)'."""
    m = re.search(r"[-~(（]\s*([^-~()（）]{2,40}?)\s*ver\.?\s*[-~)）]?", name or "", re.I)
    if not m:
        return []
    raw = m.group(1).lower()
    toks = [w for w in re.findall(r"[a-z0-9]{2,}", raw) if w not in ("ver", "version", "the", "ai", "of", "and")]
    return list(dict.fromkeys(toks))


def _token_matches_blob(tok: str, blob: str) -> bool:
    aliases = BILINGUAL_PRIZE_TOKENS.get(tok, (tok,))
    for a in aliases:
        if re.fullmatch(r"[a-z0-9]+", a):
            if len(a) <= 4:
                if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", blob):
                    return True
            elif a in blob:
                return True
        elif a in blob:
            return True
    return False


def _match_prize_title(row: dict[str, str], cand_title: str) -> bool:
    """Strictly verify a candidate figure title matches a missing-image prize/reissue row."""
    name = row.get("name", "")
    line = _extract_prize_line(name)
    if not line:
        return False
    cand_low = (cand_title or "").lower()
    if _extract_prize_line(cand_low) != line:
        return False

    name_low = name.lower()
    ver_toks = _extract_ver_tokens(name)

    # Special compound character check: Sakura Miku must never match regular Hatsune Miku
    if "sakura miku" in name_low:
        if not ("sakura" in cand_low and "miku" in cand_low):
            return False
    else:
        # Remove version suffix & line tokens before picking character tokens
        base = re.sub(r"[-~(（][^-~()（）]*ver\.?[-~)）]?", " ", name_low, flags=re.I)
        for _, aliases in PRIZE_LINE_ALIASES:
            for a in aliases:
                base = base.replace(a, " ")
        char_toks = [
            w for w in re.findall(r"[a-z]{4,}", base)
            if w not in PRIZE_STOP_WORDS and w not in ver_toks
        ]
        if not char_toks:
            return False
        # Require at least one distinctive character token match (prefer surname/name tokens)
        if not any(_token_matches_blob(t, cand_low) for t in char_toks):
            return False
        # If multiple distinctive words from a character name exist (e.g. "mikan", "yuki" or "iroha", "sakayori"),
        # reject wrong character from same franchise (e.g. Momo vs Mikan, Mea vs Nana)
        if "to love-ru" in name_low:
            char_keys = [k for k in ("nana", "yami", "mikan", "momo", "lala") if k in name_low]
            if char_keys and not all(_token_matches_blob(k, cand_low) for k in char_keys):
                return False

    # Version/outfit agreement: every distinctive version word MUST appear in candidate
    if ver_toks:
        for vt in ver_toks:
            if not _token_matches_blob(vt, cand_low):
                return False
    else:
        # Target has no special ver. — reject candidates that carry an unrelated specific ver.
        cand_ver = _extract_ver_tokens(cand_low)
        if cand_ver and not any(w in name_low for w in cand_ver):
            return False

    return True


def enrich_missing_images(fetcher: Fetcher, rows: list[dict[str, str]], today: date,
                          max_lookups: int = 30, recheck_origin: bool = False) -> set[str]:
    """Backfill real product photos for recent items still using site placeholders (noImage.png / now_printing.gif).

    0. Optionally re-read HLJ origin pages (normal daily runs also do this in refresh_rows).
    1. Zero-request backfill from existing rows in items.csv (exact JAN or same-maker prize Renewal/Reissue).
    2. Exact manufacturer JAN lookup on Solaris Japan (robots-allowed Shopify suggest API) + NSFW tag sync.
    3. Strict line+character+version title lookup on Solaris Japan and Ninoma (both robots-allowed Shopify stores).
    """
    targets = [
        r for r in sorted(rows, key=lambda x: x["first_seen"], reverse=True)
        if 0 <= age_days(r, today) <= 30
        and (is_placeholder_img_url(r.get("image_url", "")) or not r.get("thumb"))
    ]
    if not targets:
        return set()

    redrawn: set[str] = set()

    # Pass 0: Optional direct origin re-check (for --enrich-only; skips Sofmap to respect 15s/3-item cap)
    if recheck_origin:
        for row in targets:
            if row["source"] != "HLJ" or not is_placeholder_img_url(row.get("image_url", "")):
                continue
            try:
                it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
                SOURCE_BY_KEY["HLJ"].parse_detail(fetcher.text(it.url), it)
                if it.image_url and not is_placeholder_img_url(it.image_url):
                    row["image_url"] = it.image_url
                    row["gallery"] = it.gallery or it.image_url
                    if save_thumb(fetcher, it, force=True):
                        row["thumb"] = it.thumb
                        redrawn.add(row["first_seen"])
                        log(f"   origin-backfill {row['source']} {row['id']} {row['name'][:40]} -> {it.image_url.rsplit('/', 1)[-1]}")
            except Blocked:
                break
            except Exception as exc:
                log(f"   origin-backfill {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

    # Build zero-request donors from existing rows with real images
    donors_by_jan: dict[str, dict[str, str]] = {}
    prize_donors: list[dict[str, str]] = []
    for r in rows:
        u = r.get("image_url", "")
        if is_placeholder_img_url(u) or is_censored_hpoi_row(r):
            continue
        if re.fullmatch(r"\d{12,14}", r.get("jan", "")):
            donors_by_jan.setdefault(r["jan"], r)
        if _extract_prize_line(f"{r.get('name', '')} {r.get('name_alt', '')}"):
            prize_donors.append(r)

    lookups = 0
    for row in targets:
        if not is_placeholder_img_url(row.get("image_url", "")) and row.get("thumb") and (ROOT / row["thumb"]).is_file():
            continue

        imgs: list[str] = []
        is_nsfw = False
        via = ""

        # Pass 1a: exact JAN in local CSV
        jan = row.get("jan", "")
        if jan and jan in donors_by_jan:
            d = donors_by_jan[jan]
            imgs = [u for u in (d.get("gallery") or "").split("|") if u and not is_placeholder_img_url(u)]
            if not imgs and d.get("image_url"):
                imgs = [d["image_url"]]
            if d.get("adult"):
                is_nsfw = True
            via = f"csv-jan({d['source']}:{d['id']})"

        # Pass 1b: same-maker prize figure Renewal/Reissue in local CSV
        if not imgs and _extract_prize_line(row.get("name", "")):
            r_maker = (row.get("maker") or "").lower()
            for d in prize_donors:
                if r_maker and r_maker not in (d.get("maker") or "").lower():
                    continue
                d_blob = f"{d.get('name', '')} {d.get('name_alt', '')}"
                if _match_prize_title(row, d_blob):
                    cand = [u for u in (d.get("gallery") or "").split("|") if u and not is_placeholder_img_url(u)]
                    if not cand and d.get("image_url"):
                        cand = [d["image_url"]]
                    if cand:
                        imgs = cand
                        via = f"csv-prize({d['source']}:{d['id']})"
                        break

        # Pass 2: exact manufacturer JAN lookup on Solaris Japan (exclude HLJ internal 220... prize barcodes)
        if not imgs and re.fullmatch(r"\d{12,14}", jan) and not jan.startswith("220") and lookups < max_lookups:
            lookups += 1
            try:
                data = json.loads(fetcher.text(f"https://solarisjapan.com/search/suggest.json?q={jan}&resources[type]=product&resources[limit]=3"))
                prods = ((data.get("resources") or {}).get("results") or {}).get("products") or []
                if prods and prods[0].get("handle"):
                    cand, nsfw = _shopify_product_info(fetcher, "solarisjapan.com", prods[0]["handle"], row.get("maker", ""))
                    if cand:
                        imgs = cand
                        is_nsfw = nsfw
                        via = f"solaris-jan({jan})"
            except Blocked:
                pass
            except Exception as exc:
                log(f"   missing-solaris-jan {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

        # Pass 3: strict title lookup on Solaris Japan & Ninoma for prize figures / reissues
        if not imgs and _extract_prize_line(row.get("name", "")) and lookups < max_lookups:
            line = _extract_prize_line(row.get("name", ""))
            ver_toks = _extract_ver_tokens(row.get("name", ""))
            name_low = row.get("name", "").lower()
            # Build a concise character + version (or line) query so JP-romanized stores (Solaris/Ninoma) still match
            base = re.sub(r"[-~(（][^-~()（）]*ver\.?[-~)）]?", " ", name_low, flags=re.I)
            for _, aliases in PRIZE_LINE_ALIASES:
                for a in aliases:
                    base = base.replace(a, " ")
            if "sakura miku" in name_low:
                q_parts = ["Sakura", "Miku"]
            else:
                q_parts = [
                    w for w in re.findall(r"[a-z]{3,}", base)
                    if w not in PRIZE_STOP_WORDS and w not in ver_toks
                ][:3]
            if ver_toks:
                q_parts += ver_toks[:2]
            else:
                q_parts.append(line)
            q_str = " ".join(dict.fromkeys(q_parts))
            for host in ("solarisjapan.com", "ninoma.com"):
                if imgs or lookups >= max_lookups:
                    break
                lookups += 1
                try:
                    raw = fetcher.text(
                        f"https://{host}/search/suggest.json?q={quote(q_str)}&resources[type]=product&resources[limit]=5"
                    )
                    prods = ((json.loads(raw).get("resources") or {}).get("results") or {}).get("products") or []
                    for p in prods:
                        ptitle = clean(p.get("title") or "")
                        pimg = norm_img_url(p.get("image") or (p.get("featured_image") or {}).get("url") or "")
                        if not pimg or is_placeholder_img_url(pimg):
                            continue
                        if not _match_prize_title(row, ptitle):
                            continue
                        handle = clean(p.get("handle") or "")
                        if not handle and p.get("url"):
                            m_h = re.search(r"/products/([^/?#]+)", p["url"])
                            handle = m_h.group(1) if m_h else ""
                        if handle:
                            cand, nsfw = _shopify_product_info(fetcher, host, handle, row.get("maker", ""))
                            if cand:
                                imgs = cand
                                is_nsfw = nsfw
                                via = f"{host}({ptitle[:32]})"
                                break
                        imgs = [pimg]
                        via = f"{host}({ptitle[:32]})"
                        break
                except Blocked:
                    continue
                except Exception as exc:
                    log(f"   missing-{host} {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

        if imgs:
            row["image_url"] = imgs[0]
            row["gallery"] = join_gallery(imgs, limit=6)
            if is_nsfw and not row.get("adult"):
                row["adult"] = "1"
            it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
            if save_thumb(fetcher, it, force=True):
                row["thumb"] = it.thumb
                redrawn.add(row["first_seen"])
                log(f"   missing-backfill {row['source']} {row['id']} [{via}] -> {imgs[0].rsplit('/', 1)[-1]}")
        elif is_placeholder_img_url(row.get("image_url", "")) and row.get("thumb"):
            # Clear stale placeholder thumb ref so future runs know this row still needs a photo
            row["thumb"] = ""

    return redrawn


def refresh_rows(fetcher: Fetcher, rows: list[dict[str, str]], pick: Callable[[dict[str, str]], bool],
                 today: date) -> tuple[int, set[str]]:
    """Read the detail page of each picked row again and keep what it now says."""
    done = 0
    redrawn: set[str] = set()
    refused: set[str] = set()  # a source that says no is left alone for the rest of the run
    for row in rows:
        if row["source"] in refused or not pick(row):
            continue
        prev_img = row.get("image_url", "")
        it = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
        try:
            SOURCE_BY_KEY[row["source"]].parse_detail(fetcher.text(it.url), it)
        except Blocked as exc:
            log(f"   refresh of {row['source']} stopped: {exc}")
            refused.add(row["source"])
            continue
        except Exception as exc:  # one bad page should not stop the rest
            log(f"   refresh {row['source']} {row['id']}: {type(exc).__name__}: {exc}")
            continue
        if row["source"] == "HPOI":
            it.stats_date = today.isoformat()
        fresh = it.row()
        # Preserve an already-enriched uncensored or full-body external image during stat refreshes,
        # and never downgrade a real photo back to a store placeholder.
        if prev_img and (
            is_uncensored_img_url(prev_img)
            or (not is_placeholder_img_url(prev_img) and is_placeholder_img_url(fresh.get("image_url", "")))
            or (row["source"] == "HPOI" and "/gk/cover/" not in prev_img and "/gk/cover/" in fresh.get("image_url", ""))
        ):
            fresh["image_url"] = prev_img
            fresh["gallery"] = row.get("gallery", "")
        for key in DETAIL_FIELDS:
            if fresh[key]:
                row[key] = fresh[key]
        if fresh["image_url"] and fresh["image_url"] != prev_img:
            it_img = Item(**{k: row.get(k, "") for k in CSV_FIELDS})
            if save_thumb(fetcher, it_img, force=True):
                row["thumb"] = it_img.thumb
                redrawn.add(row["first_seen"])
        done += 1
    return done, redrawn


# --------------------------------------------------------------------------
# Output


def load_rows() -> list[dict[str, str]]:
    if not ITEMS_CSV.exists():
        return []
    with ITEMS_CSV.open(newline="", encoding="utf-8-sig") as f:
        return [{k: row.get(k) or "" for k in CSV_FIELDS} for row in csv.DictReader(f)]


def save_rows(rows: list[dict[str, str]]) -> None:
    ITEMS_CSV.parent.mkdir(parents=True, exist_ok=True)
    tmp = ITEMS_CSV.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as f:  # BOM so Excel reads it as UTF-8
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(ITEMS_CSV)


def md(text: str) -> str:
    """Make text safe inside a Markdown table cell."""
    text = clean(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\|\[\]*_`])", r"\\\1", text)


CURRENCY_LABEL = {"JPY": "日元", "CNY": "元", "USD": "美元", "EUR": "欧元"}


def item_cell(r: dict[str, str]) -> str:
    lines = [f"**[{md(r['name']) or r['id']}]({r['url']})**"]
    if r["name_alt"]:
        lines.append(f"<sub>{md(r['name_alt'])}</sub>")
    meta = " · ".join(md(x) for x in (r["maker"], r["series"], r["character"]) if x)
    if meta:
        lines.append(meta)
    tags = " · ".join(md(x) for x in (r["category"], r["scale"], r["status"], "成人向" * bool(r["adult"])) if x)
    if tags:
        lines.append(f"<sub>{tags}</sub>")
    return "<br>".join(lines)


def price_cell(r: dict[str, str]) -> str:
    if not r["price"]:
        return "—"
    amount = f"{int(r['price']):,}" if r["price"].isdigit() else md(r["price"])
    text = f"{amount} {CURRENCY_LABEL.get(r['currency'], md(r['currency']))}".strip()
    if r["price_note"]:
        text += f"<br><sub>{md(r['price_note'])}</sub>"
    return text


def date_cell(r: dict[str, str]) -> str:
    parts = [md(r["release"]) or "未定"]
    if r["preorder_end"]:
        parts.append(f"<sub>截订 {md(r['preorder_end'])}</sub>")
    return "<br>".join(parts)


def table(rows: list[dict[str, str]]) -> list[str]:
    out = ["| 图 | 商品 | 价格 | 发售 |", "|---|---|---|---|"]
    for r in rows:
        img = f'<img src="../{r["thumb"]}" width="80">' if r["thumb"] else ""
        out.append(f"| {img} | {item_cell(r)} | {price_cell(r)} | {date_cell(r)} |")
    return out


def render_day(day: str, rows: list[dict[str, str]]) -> str:
    groups = {key: [r for r in rows if r["source"] == key] for key in SOURCES}
    summary = " · ".join(f"{SOURCES[k]} {len(v)}" for k, v in groups.items() if v)
    out = [f"# {day} 手办新品", "", f"共 {len(rows)} 件（{summary}）。点名称打开原页面。", ""]
    for key, items in groups.items():
        if not items:
            continue
        fresh = [r for r in items if r["status"] != BACKFILL]
        old = [r for r in items if r["status"] == BACKFILL]
        out += [f"## {SOURCES[key]}（{len(items)}）", ""]
        if fresh:
            out += table(fresh) + [""]
        if old:
            out += [f"<details><summary>{BACKFILL} {len(old)} 件：HPOI 新收录、但早已发售的老商品</summary>", "",
                    *table(old), "", "</details>", ""]
    return "\n".join(out)


def render_readme(rows: list[dict[str, str]], last_run: dict) -> str:
    counts = Counter(r["first_seen"] for r in rows if r["first_seen"])
    days = sorted(counts, reverse=True)
    source_names = "、".join(SOURCES.values())
    out = ["# figure-news 手办新品日报", "",
           f"每天清晨（北京时间）自动抓一次 {source_names} 共 {len(SOURCES)} 个网站的新品和商品图片，按天汇总成表。", ""]
    if days:
        out += [f"**最新一期：[{days[0]}](daily/{days[0]}.md)（{counts[days[0]]} 件）**", ""]
    out += [f"**公开网页：[{PAGES_URL}]({PAGES_URL})**（GitHub Pages，每天抓取后自动更新，最近 30 天）", "",
            "网页把同一件商品在几个来源的记录合成一张卡片，按类型分组，可以搜索、筛选、收藏，"
            "还有一个按截订时间排的「预订」视图。", ""]
    out += ["## 上次运行", "", f"{last_run['time']}（北京时间）", "",
            "| 来源 | 结果 | 新增 | 备注 |", "|---|---|---|---|"]
    labels = {"ok": "✅ 正常", "blocked": "⛔ 被网站拦截", "error": "⚠️ 出错"}
    for key, label in SOURCES.items():
        s = last_run["sources"].get(key, {})
        out.append(f"| {label} | {labels.get(s.get('status'), '—')} | {s.get('new', 0)} | {md(s.get('note', ''))} |")
    out += ["", "## 最近 30 天", ""]
    out += [f"- [{d}](daily/{d}.md) · {counts[d]} 件" for d in days[:30]] or ["（还没有数据）"]
    out += [
        "", "## 文件", "",
        "- `daily/日期.md`：当天第一次出现的商品，带缩略图",
        "- `data/items.csv`：抓到过的全部商品，一行一件，可以直接用 Excel 打开",
        "- `thumbs/`：商品图，缩到 400×560 以内的 WebP",
        "- `scrape.py`：抓取脚本；`.github/workflows/daily.yml`：每天定时运行",
        "- `build_site.py` 和 `page/`：生成网页版（输出到 build/，不进仓库）",
        "- `page/aliases.json`：作品、厂商在各个来源里的不同写法对照表，网页靠它统一成中文叫法，可以直接往里加",
        "", "## 字段", "",
        "| 字段 | 含义 |", "|---|---|",
        "| first_seen | 第一次抓到的日期 |",
        "| source / id / url | 来源站 / 站内编号 / 原页面 |",
        "| name / name_alt | 名称 / 日文原名（HPOI 提供） |",
        "| maker / series / character | 厂商 / 作品 / 角色 |",
        "| category / scale | 类型、产品线 / 比例 |",
        "| price / currency / price_note | 价格 / 币种（日元、美元、欧元、人民币）/ 备注（如 HPOI 的人民币参考价） |",
        "| release | 发售（出货）月份。Good Smile 官网只给再贩商品写，新品的月份来自其他同款来源 |",
        "| preorder_start / preorder_end | 预订开始 / 截止 |",
        "| status | 预订中、预订已满、现货、再贩、官网限定、旧品补录等 |",
        "| rating / adult | HPOI 的观感等级 / 成人向标记（1 = 是） |",
        "| size / material / sculptor / painter | 尺寸 / 材质 / 原型 / 涂装 |",
        "| bonus / progress / extra | 特典 / HPOI 进程（开订、出荷等最新动态）/ 其他信息（如 HLJ 取消截止日、Good Smile 再贩商品的发售记录） |",
        "| follows / wants / preorders / owned | HPOI 的关注 / 想买 / 预订 / 已入人数 |",
        "| score / score_count / views | HPOI 评分 / 评分人数 / 访问量 |",
        "| stats_date | 人气数据的读取日期（收录当天、第 2 天、第 7 天各读一次） |",
        "| jan | JAN 条码 |",
        "| image_url / thumb | 原图链接 / 缩略图路径 |",
        "", "## 运行时间", "",
        "定时任务在北京时间 2:23、4:17、6:07 各触发一次：哪一次先跑起来就由它抓取，"
        "后面的看到当天已经抓过就直接结束，所以每天只抓一遍；只有某个来源当次出错（不是被拒绝）时，后一次才会重抓。",
        "", "排三次是因为 GitHub 的定时任务不准时，忙的时候会晚几个小时"
        "（原来只排 7:37 一次，实际拖到过 11 点和 12 点多）。",
        "", "想马上抓一次：GitHub 仓库页 → Actions → daily → Run workflow。",
        "", "## 抓取规矩", "",
        "如实标明身份（`figure-news/0.1`），遵守各站 robots.txt，"
        "同一网站两次请求至少隔 3 秒（HPOI 按它的要求隔 5 秒；Sofmap 隔 15 秒，而且每次最多读 3 个商品页，"
        "其余只用它的列表），遇到人机验证直接跳过、不绕过，被拒绝（403、429）当次就停。",
        "", "试过但没有收录的：AmiAmi、HobbySearch、Hobby Stock（列表页）会弹人机验证；"
        "Animate、Joshin、Tokyo Otaku Mode 直接拒绝程序访问；电击 Hobby 的 robots.txt 不允许抓取；"
        "CDJapan 不允许抓搜索页和图片。",
        "", "## 成人向", "",
        "所有来源（包括 HPOI 观感成熟、Solaris Japan 标为 NSFW、Native 18+ 等）均照常收录并抓取商品封面图，同时标注「成人向」标签，"
        "网页的「筛选」里可以一键开关隐藏。HLJ 的成人向商品需要登录并通过年龄验证才可见，匿名访问不展示。",
        "", "_本文件由 scrape.py 自动生成，手动修改会在下次运行时被覆盖。_", "",
    ]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect new figures and thumbnails from 12 figure websites.")
    parser.add_argument("--refresh-days", type=int, default=0, metavar="N",
                        help="also re-read the detail page of every item first seen in the last N days")
    parser.add_argument("--enrich-only", action="store_true",
                        help="skip scraping 12 sites; only run uncensored/full-body image enrichment on recent rows")
    args = parser.parse_args()
    now = datetime.now(BEIJING)
    today = now.date()
    rows = load_rows()
    fetcher = Fetcher()

    if args.enrich_only:
        log("== full-body & uncensored enrich (enrich-only)")
        enriched_days = (
            enrich_missing_images(fetcher, rows, today, recheck_origin=True)
            | enrich_insight_official(fetcher, rows, today)
            | enrich_censored_hpoi(fetcher, rows, today)
            | enrich_adult_uncensored(fetcher, rows, today)
            | enrich_castoff_leads(fetcher, rows, today, max_age_days=30)
        )
        log(f"   enriched pictures updated on {len(enriched_days)} days")
        save_rows(rows)
        for day in sorted(enriched_days):
            DAILY_DIR.mkdir(exist_ok=True)
            (DAILY_DIR / f"{day}.md").write_text(render_day(day, [r for r in rows if r["first_seen"] == day]),
                                                 encoding="utf-8")
        return 0

    known = {(r["source"], r["id"]) for r in rows}
    status: dict[str, dict] = {}
    new_rows: list[dict[str, str]] = []
    for src in SOURCE_DEFS:
        log(f"== {src.key}")
        items, status[src.key] = run_source(src, fetcher, known, now.date())
        known |= {(src.key, it.id) for it in items}
        new_rows += [it.row() for it in items]
        log(f"   {status[src.key]}")
    rows += new_rows

    just_added = {(r["source"], r["id"]) for r in new_rows}
    # Sofmap's listing has no release month. Its product page does, but only a few may be read per
    # run, so they go to rows no other source has dated yet (same JAN), newest first.
    dated = {r["jan"] for r in rows if r["jan"] and r["release"] and r["source"] != "Sofmap"}
    undated = [r for r in sorted(rows, key=lambda r: r["first_seen"], reverse=True)
               if r["source"] == "Sofmap" and not r["release"] and r["jan"] not in dated
               and 0 <= age_days(r, today) <= 30]
    sofmap_now = {r["id"] for r in undated[:SOFMAP_DETAILS]}

    def pick(row: dict[str, str]) -> bool:
        if row["source"] == "Sofmap":
            return row["id"] in sofmap_now
        if (row["source"], row["id"]) in just_added:
            return False
        if args.refresh_days:
            return 0 <= age_days(row, today) < args.refresh_days
        if (not row["thumb"] or is_placeholder_img_url(row["image_url"])) and 0 <= age_days(row, today) <= 30:
            return True
        if row["source"] == "GoodSmile":
            # A rerun's page says when it ships. Rows without that month are read again during their
            # first week: it fills in rows saved before the month was parsed, and late additions.
            return "再贩" in row["status"] and not row["release"] and 0 <= age_days(row, today) <= 7
        if row["source"] == "HPOI" and is_censored_hpoi_row(row) and not row["jan"] and 0 <= age_days(row, today) <= 14:
            return True
        # Popularity grows after an announcement, so HPOI items are read again a few days on.
        return row["source"] == "HPOI" and row["status"] != BACKFILL and stats_due(row, today)

    log("== refresh")
    refreshed, refresh_days = refresh_rows(fetcher, rows, pick, today)
    log(f"   {refreshed} items re-read")
    log("== full-body enrich")
    enriched_days = (
        enrich_missing_images(fetcher, rows, today)
        | enrich_insight_official(fetcher, rows, today)
        | enrich_censored_hpoi(fetcher, rows, today)
        | enrich_adult_uncensored(fetcher, rows, today)
        | enrich_castoff_leads(fetcher, rows, today)
    )
    log(f"   full-body pictures updated on {len(enriched_days)} days")
    log("== thumbnails")
    redrawn = upgrade_thumbs(fetcher, rows, today) | refresh_days | enriched_days
    log(f"   larger pictures saved for items first seen on {len(redrawn)} days")
    save_rows(rows)
    last_run = {"time": now.strftime("%Y-%m-%d %H:%M"), "sources": status}
    LAST_RUN.write_text(json.dumps(last_run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for day in sorted({r["first_seen"] for r in new_rows} | redrawn):
        DAILY_DIR.mkdir(exist_ok=True)
        (DAILY_DIR / f"{day}.md").write_text(render_day(day, [r for r in rows if r["first_seen"] == day]),
                                             encoding="utf-8")
    README.write_text(render_readme(rows, last_run), encoding="utf-8")
    return 0 if any(s["status"] == "ok" for s in status.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
