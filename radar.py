#!/usr/bin/env python3
"""Intelligence radar for figure-news: change detection, public RSS feeds,
daily AI/rule morning brief, and Telegram Bot push.

Outputs under data/ (committed alongside items.csv and consumed by build_site.py):

    data/state_snapshot.json   compact previous-run state for row/product diffing
    data/events.json           rolling 30-day change & deadline/hotness alert feed
    data/news.json             rolling 14-day public figure & exhibition RSS radar
    data/brief.json            latest daily intelligence brief (AI or rule fallback)
    data/briefs/YYYY-MM-DD.json archive of daily briefs (rolling 30 days)
    data/radar_state.json      push deduplication & run metadata

Optional environment variables (typically configured via GitHub Secrets/Variables):

    LLM_API_KEY                OpenAI-compatible API key; falls back to rule brief if unset
    LLM_BASE_URL               default: https://api.deepseek.com/v1
    LLM_MODEL                  default: deepseek-chat
    TELEGRAM_BOT_TOKEN         Telegram Bot token for morning brief push
    TELEGRAM_CHAT_ID           Target chat/channel/group ID (comma-separated for multiple)
    TELEGRAM_THREAD_ID         Optional topic/thread ID for Telegram supergroups
    SITE_URL                   Public site URL (default: https://peipei707.github.io/figure-news/)
"""

from __future__ import annotations

import argparse
import csv
import email.utils
import hashlib
import html
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.robotparser
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

import build_site

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
BRIEFS_DIR = DATA_DIR / "briefs"
NEWS_THUMBS_DIR = ROOT / "thumbs" / "news"
SNAPSHOT_PATH = DATA_DIR / "state_snapshot.json"
EVENTS_PATH = DATA_DIR / "events.json"
NEWS_PATH = DATA_DIR / "news.json"
BRIEF_PATH = DATA_DIR / "brief.json"
RADAR_STATE_PATH = DATA_DIR / "radar_state.json"

BEIJING = timezone(timedelta(hours=8))
USER_AGENT = "figure-news/0.2 (+https://github.com/peipei707/figure-news)"
DEFAULT_SITE_URL = "https://peipei707.github.io/figure-news/"
DEFAULT_LLM_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_LLM_MODEL = "deepseek-chat"

EVENTS_RETENTION_DAYS = 30
NEWS_RETENTION_DAYS = 14
EVENT_NEWS_RETENTION_DAYS = 90
NEWS_MAX_ITEMS = 220
BRIEFS_RETENTION_DAYS = 30

# Verified public RSS/RDF/Atom feeds (200 OK & robots.txt compliant).
@dataclass(frozen=True)
class FeedDef:
    key: str
    name: str
    url: str
    cat: str  # event | official | media | west
    filter_general: bool = False  # filter non-figure articles on general hobby media


FEED_DEFS: tuple[FeedDef, ...] = (
    FeedDef("Figsoku", "Figsoku 速报", "https://figsoku.net/feed", "media", False),
    FeedDef("HobbyWatch", "Hobby Watch", "https://hobby.watch.impress.co.jp/data/rss/1.0/hbw/feed.rdf", "media", True),
    FeedDef("HJWeb", "Hobby Japan Web", "https://hjweb.jp/feed/", "media", True),
    FeedDef("WonderFestival", "WF 官网公告", "https://wonfes.jp/feed/", "event", False),
    FeedDef("GSC_Kahotan", "GSC Kahotan 官博", "https://ameblo.jp/gsc-mikatan/rss20.xml", "official", False),
    FeedDef("MaxFactory", "MaxFactory / figma", "https://ameblo.jp/figma/rss20.xml", "official", False),
    FeedDef("NativeBlog", "Native 官博", "https://www.native-web.jp/feed/", "official", False),
    FeedDef("InsightBlog", "Insight 官网", "https://www.ape-insight.jp/feed/", "official", False),
    FeedDef("Toyark", "Toyark 欧美可动", "https://www.toyark.com/feed", "west", False),
)

NEWS_CATS: dict[str, str] = {
    "event": "展会公告",
    "official": "厂商官博",
    "media": "行业媒体",
    "west": "欧美可动",
}

EVENT_TYPES: dict[str, str] = {
    "closing_soon": "临期截订",
    "sold_out": "新满订",
    "low_stock": "余量紧俏",
    "price_drop": "降价变动",
    "price_up": "涨价变动",
    "restock": "恢复可订",
    "heat_surge": "人气飙升",
    "release_change": "发售变动",
    "hot_new": "高热新品",
    "price_gap": "渠道价差",
}

SEVERITY_RANK = {"high": 0, "med": 1, "low": 2}

# Relevance filter for broad hobby media (HobbyWatch / HJWeb): keep figure/doll/exhibition/kit news,
# exclude unrelated TCG, Mini 4WD, capsule toys, cars, RC, board games, etc.
FIGURE_KEEP_RE = re.compile(
    r"フィギュア|可動|スケール|ねんどろいど|figma|figuarts|monsterarts|metal\s*build|"
    r"pop\s*up\s*parade|ドール|スタチュー|ソフビ|ガレージキット|レジンキット|ガレキ|"
    r"原型|展示|撮り下ろし|ワンフェス|ワンダーフェスティバル|wf20|スマフェス|メガホビ|"
    r"ジャンプフェスタ|魂ネイション|あみあみ|グッスマ|アルター|コトブキヤ|キューズ|"
    r"美少女|プラモデル|プラキット|ガンプラ|1/[4678]\b|1/12\b|1/10\b|statue|figure|nendoroid",
    re.I,
)
NOISE_DROP_RE = re.compile(
    r"ミニ四駆|カードゲーム|tcg|ブースターパック|トレーディングカード|ボードゲーム|"
    r"ガチャ|カプセルトイ|ガシャポン|一番くじ.*タオル|プラレール|トミカ|ラジコン|"
    r"ホットウィール|レゴ\b|lego\b|シビック|オートバイ|エアガン|ガスガン|電動ガン",
    re.I,
)

# Automatic tags for RSS items
NEWS_TAG_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("展会", re.compile(r"ワンフェス|ワンダーフェスティバル|wf20|ジャンプフェスタ|展示|撮り下ろし|魂ネイション|メガホビ|スマフェス|exhibition|wonder\s*festival|agf|event", re.I)),
    ("原型", re.compile(r"原型|デコマス|彩色|監修|初公開|商品化決定|商品化|prototype|revealed|unveiled", re.I)),
    ("开订", re.compile(r"予約開始|受注開始|案内開始|予約受付|pre-?order", re.I)),
    ("再贩", re.compile(r"再販|再生産|再版|re-?release|re-?issue", re.I)),
    ("延期", re.compile(r"発売延期|出荷延期|延期|delayed", re.I)),
    ("可动", re.compile(r"可動|figma|figuarts|shf|mafex|revoltech|1/6|1/12|action\s*figure|hot\s*toys|joy\s*toy|buzzmod|snail\s*shell", re.I)),
    ("测评", re.compile(r"レビュー|紹介|おさらい|review|hands-?on", re.I)),
    ("公告", re.compile(r"ご案内|お知らせ|版権|チケット|メンテナンス|当落|申請|重要", re.I)),
)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def squash(text: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def strip_html(raw: str | None, limit: int = 160) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(raw, "html.parser").get_text(" ")
    text = squash(text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def short_hash(*parts: str) -> str:
    raw = "|".join(parts).encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:12]


def parse_float(val: str | int | float | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(str(val).replace(",", "").strip())
        return v if v > 0 else None
    except ValueError:
        return None


def parse_int(val: str | int | None) -> int:
    if val is None or val == "":
        return 0
    try:
        return int(float(str(val).replace(",", "").strip()))
    except ValueError:
        return 0


def format_price(price: float | int | None, cur: str) -> str:
    if price is None:
        return "价格未定"
    unit = {"JPY": "日元", "USD": "美元", "EUR": "欧元", "CNY": "元"}.get(cur, cur)
    num = f"{int(round(price)):,}" if abs(price - round(price)) < 0.01 else f"{price:,.2f}"
    return f"¥{num}" if cur == "CNY" else f"{num} {unit}".strip()


def day_delta(iso_day: str, today: date) -> int | None:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", iso_day or "")
    if not m:
        return None
    try:
        return (date(int(m.group(1)), int(m.group(2)), int(m.group(3))) - today).days
    except ValueError:
        return None


# --------------------------------------------------------------------------
# 1. State snapshot & change detection (diff events + live radar alerts)


def row_state_of(rows: list[dict[str, str]]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        key = f"{r['source']}/{r['id']}"
        out[key] = {
            "source": r["source"],
            "id": r["id"],
            "first_seen": r.get("first_seen", ""),
            "name": r.get("name", ""),
            "maker": r.get("maker", ""),
            "series": r.get("series", ""),
            "price": r.get("price", ""),
            "currency": r.get("currency", ""),
            "status": r.get("status", ""),
            "stock_note": r.get("stock_note", ""),
            "preorder_end": r.get("preorder_end", ""),
            "release": r.get("release", ""),
            "follows": parse_int(r.get("follows")),
            "wants": parse_int(r.get("wants")),
            "preorders": parse_int(r.get("preorders")),
            "owned": parse_int(r.get("owned")),
            "stats_date": r.get("stats_date", ""),
        }
    return out


def product_state_of(items: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for it in items:
        biz = it.get("biz") or {}
        hot = it.get("hot") or {}
        heat = (hot.get("w", 0) * 2) + hot.get("f", 0) + (hot.get("p", 0) * 3) + (hot.get("o", 0) * 2)
        out[it["k"]] = {
            "k": it["k"],
            "keys": it.get("keys", [it["k"]]),
            "day": it.get("day", ""),
            "name": it.get("name", ""),
            "cny": it.get("cny") if it.get("cur") != "CNY" else it.get("price"),
            "pe": it.get("pe", ""),
            "rel": it.get("rel", ""),
            "cov": biz.get("cov", len(it.get("offers", []))),
            "sold": biz.get("sold", 0),
            "low": biz.get("low", 0),
            "heat": heat,
            "buzz": biz.get("buzz", heat),
        }
    return out


def bootstrap_prev_snapshot_from_git() -> dict | None:
    """When state_snapshot.json does not exist yet, reconstruct yesterday's baseline
    from git HEAD~1:data/items.csv if available so day-1 still catches real diffs."""
    try:
        res = subprocess.run(
            ["git", "-C", str(ROOT), "show", "HEAD~1:data/items.csv"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        raw_keys = ("url", "image_url", "thumb", "gallery")
        opt_keys = ("gallery", "channel", "buy_limit", "weight", "stock_note")
        rows = []
        for row in csv.DictReader(io.StringIO(res.stdout.lstrip("\ufeff"))):
            clean_row = {k: (v or "") if k in raw_keys else squash(v) for k, v in row.items() if k}
            for k in opt_keys:
                clean_row.setdefault(k, "")
            if clean_row.get("first_seen") and clean_row.get("source") and clean_row.get("id"):
                rows.append(clean_row)
        if not rows:
            return None
        data = build_site.build_data(rows, datetime.now(BEIJING).date() - timedelta(days=1), {})
        return {
            "day": "git:HEAD~1",
            "rows": row_state_of(rows),
            "products": product_state_of(data["items"]),
        }
    except Exception:
        return None


def is_sold_row(r: dict) -> bool:
    return "预订已满" in (r.get("status") or "") or "预订已满" in (r.get("stock_note") or "")


def is_low_row(r: dict) -> bool:
    sn = r.get("stock_note") or ""
    return any(w in sn for w in ("紧俏", "仅剩", "早鸟已满"))


def make_event(
    *,
    day: str,
    etype: str,
    severity: str,
    item: dict | None,
    item_key: str,
    title: str,
    detail: str,
    dedupe_extra: str = "",
) -> dict:
    ev_id = short_hash(day, etype, item_key, dedupe_extra or title)
    return {
        "id": ev_id,
        "day": day,
        "type": etype,
        "severity": severity,
        "k": item["k"] if item else item_key,
        "name": item["name"] if item else "",
        "maker": (item or {}).get("maker", ""),
        "ip": (item or {}).get("ip", ""),
        "img": (item or {}).get("img", ""),
        "adult": 1 if (item or {}).get("adult") else 0,
        "buzz": ((item or {}).get("biz") or {}).get("buzz", 0),
        "title": title,
        "detail": detail,
    }


def detect_events(
    rows: list[dict[str, str]],
    data: dict,
    prev_snapshot: dict | None,
    today: date,
) -> list[dict]:
    today_s = today.isoformat()
    items = data["items"]
    by_member_key: dict[str, dict] = {}
    for it in items:
        for k in it.get("keys", [it["k"]]):
            by_member_key[k] = it

    events: list[dict] = []
    seen_ids: set[str] = set()

    def push(ev: dict) -> None:
        if ev["id"] in seen_ids or not ev["name"]:
            return
        seen_ids.add(ev["id"])
        events.append(ev)

    # A. Row-level diffs against previous snapshot (price, stock, sold-out, release, HPOI heat)
    prev_rows = (prev_snapshot or {}).get("rows") or {}
    if prev_rows:
        for r in rows:
            rk = f"{r['source']}/{r['id']}"
            old = prev_rows.get(rk)
            if not old:
                continue
            item = by_member_key.get(rk)
            if not item:
                continue
            src = r["source"]

            # 1) Newly sold out
            if not is_sold_row(old) and is_sold_row(r):
                push(make_event(
                    day=today_s, etype="sold_out", severity="high", item=item, item_key=item["k"],
                    title=f"{src} 新转为预订已满",
                    detail=f"原状态：{old.get('status') or '可预订'} → 当前：{r.get('status') or r.get('stock_note')}",
                    dedupe_extra=src,
                ))
            # 2) Restocked / reopened
            elif is_sold_row(old) and not is_sold_row(r) and ("预订中" in r.get("status", "") or "现货" in r.get("status", "")):
                push(make_event(
                    day=today_s, etype="restock", severity="high", item=item, item_key=item["k"],
                    title=f"{src} 重新开放预订 / 现货",
                    detail=f"此前满订，现状态：{r.get('status')}",
                    dedupe_extra=src,
                ))
            # 3) Newly low stock
            elif not is_low_row(old) and is_low_row(r):
                push(make_event(
                    day=today_s, etype="low_stock", severity="med", item=item, item_key=item["k"],
                    title=f"{src} 出现余量紧俏预警",
                    detail=r.get("stock_note") or "库存偏紧",
                    dedupe_extra=src,
                ))

            # 4) Price change on same source & currency
            if old.get("currency") and old.get("currency") == r.get("currency"):
                p_old = parse_float(old.get("price"))
                p_new = parse_float(r.get("price"))
                if p_old and p_new and p_old != p_new:
                    pct = (p_new - p_old) / p_old * 100
                    if pct <= -3.0:
                        push(make_event(
                            day=today_s, etype="price_drop", severity="high" if pct <= -8.0 else "med",
                            item=item, item_key=item["k"],
                            title=f"{src} 降价 {abs(pct):.0f}%",
                            detail=f"{format_price(p_old, r['currency'])} → {format_price(p_new, r['currency'])}",
                            dedupe_extra=f"{src}:{p_new}",
                        ))
                    elif pct >= 5.0:
                        push(make_event(
                            day=today_s, etype="price_up", severity="low",
                            item=item, item_key=item["k"],
                            title=f"{src} 涨价 +{pct:.0f}%",
                            detail=f"{format_price(p_old, r['currency'])} → {format_price(p_new, r['currency'])}",
                            dedupe_extra=f"{src}:{p_new}",
                        ))

            # 5) HPOI popularity surge on 2-day / 7-day re-scrape
            if src == "HPOI" and r.get("stats_date") and r.get("stats_date") != old.get("stats_date"):
                old_heat = old.get("wants", 0) * 2 + old.get("follows", 0) + old.get("preorders", 0) * 3 + old.get("owned", 0) * 2
                new_f, new_w, new_p, new_o = (
                    parse_int(r.get("follows")),
                    parse_int(r.get("wants")),
                    parse_int(r.get("preorders")),
                    parse_int(r.get("owned")),
                )
                new_heat = new_w * 2 + new_f + new_p * 3 + new_o * 2
                delta = new_heat - old_heat
                if delta >= 40 and new_heat >= 50:
                    parts = []
                    if new_f > old.get("follows", 0):
                        parts.append(f"关注 {old.get('follows', 0)}→{new_f}")
                    if new_w > old.get("wants", 0):
                        parts.append(f"想买 {old.get('wants', 0)}→{new_w}")
                    if new_p > old.get("preorders", 0):
                        parts.append(f"预订 {old.get('preorders', 0)}→{new_p}")
                    push(make_event(
                        day=today_s, etype="heat_surge", severity="high" if delta >= 150 else "med",
                        item=item, item_key=item["k"],
                        title=f"HPOI 人气飙升 (+{delta})",
                        detail=" · ".join(parts) or f"综合人气 {old_heat} → {new_heat}",
                        dedupe_extra=f"heat:{r.get('stats_date')}",
                    ))

            # 6) Release month changed (delay / update)
            old_rel, new_rel = old.get("release", ""), r.get("release", "")
            if re.fullmatch(r"\d{4}-\d{2}", old_rel) and re.fullmatch(r"\d{4}-\d{2}", new_rel) and old_rel != new_rel:
                direction = "延期至" if new_rel > old_rel else "提前至"
                push(make_event(
                    day=today_s, etype="release_change", severity="med",
                    item=item, item_key=item["k"],
                    title=f"{src} 发售{direction} {new_rel}",
                    detail=f"原定 {old_rel} → 现为 {new_rel}",
                    dedupe_extra=f"rel:{new_rel}",
                ))

    # B. Product-level diffs (when a previously tracked item gains new shops / sold-out / low-stock)
    prev_products = (prev_snapshot or {}).get("products") or {}
    if prev_products:
        prev_by_member: dict[str, dict] = {}
        for ps in prev_products.values():
            for mk in ps.get("keys", [ps["k"]]):
                prev_by_member[mk] = ps
        for it in items:
            old_p = next((prev_by_member[mk] for mk in it.get("keys", []) if mk in prev_by_member), None)
            if not old_p:
                continue
            biz = it.get("biz") or {}
            if biz.get("sold", 0) > old_p.get("sold", 0):
                push(make_event(
                    day=today_s, etype="sold_out", severity="high", item=it, item_key=it["k"],
                    title=f"满订站数增至 {biz['sold']} 站",
                    detail=f"全网 {biz.get('cov', len(it['offers']))} 站收录，较前次新增满订渠道",
                    dedupe_extra=f"prod_sold:{biz['sold']}",
                ))
            elif biz.get("low", 0) and not old_p.get("low", 0):
                push(make_event(
                    day=today_s, etype="low_stock", severity="med", item=it, item_key=it["k"],
                    title="新出现余量紧俏信号",
                    detail=f"全网 {biz.get('cov', len(it['offers']))} 站收录",
                    dedupe_extra="prod_low",
                ))

    # C. Today's live high-priority signals (deadlines, hot new arrivals, notable price spreads)
    newest_day = data["days"][0]["day"] if data.get("days") else today_s
    for it in items:
        if "old" in (it.get("flags") or []):
            continue
        biz = it.get("biz") or {}
        # 1) Pre-order deadlines within 0..3 days (urgent) or 4..7 days (soon, top ones)
        if it.get("pe"):
            left = day_delta(it["pe"], today)
            if left is not None and 0 <= left <= 3:
                label = "今天截订" if left == 0 else "明天截订" if left == 1 else f"剩 {left} 天截订"
                push(make_event(
                    day=today_s, etype="closing_soon", severity="high" if left <= 1 else "med",
                    item=it, item_key=it["k"],
                    title=f"即将截订：{label}（{it['pe'][5:]}）",
                    detail=f"{it.get('maker') or '未知厂商'} · {format_price(it.get('price'), it.get('cur', ''))}"
                           + (f" · 满订 {biz['sold']} 站" if biz.get("sold") else ""),
                    dedupe_extra=f"due:{it['pe']}:{left <= 1}",
                ))
        # 2) Today's hot new items (filter single-shop low-price noise so high alerts stay crisp)
        if it.get("day") == newest_day:
            cov = biz.get("cov", len(it.get("offers", [])))
            buzz = biz.get("buzz", 0)
            hot = it.get("hot") or {}
            heat = (hot.get("w", 0) * 2) + hot.get("f", 0) + (hot.get("p", 0) * 3) + (hot.get("o", 0) * 2)
            yuan = it.get("price") if it.get("cur") == "CNY" else it.get("cny")
            is_notable = cov >= 2 or heat >= 25 or (yuan is not None and yuan >= 450)
            if biz.get("sold") and is_notable:
                sev = "high" if (biz["sold"] >= 2 or cov >= 3 or heat >= 30) else "med"
                push(make_event(
                    day=newest_day, etype="sold_out", severity=sev, item=it, item_key=it["k"],
                    title=f"新品即满订（{biz['sold']}/{cov} 站）",
                    detail=f"{it.get('maker') or '未知厂商'} · {format_price(it.get('price'), it.get('cur', ''))}",
                    dedupe_extra="new_sold",
                ))
            elif biz.get("low") and is_notable:
                push(make_event(
                    day=newest_day, etype="low_stock", severity="med", item=it, item_key=it["k"],
                    title=f"新品余量紧俏（{cov} 站收录）",
                    detail=f"{it.get('maker') or '未知厂商'} · {format_price(it.get('price'), it.get('cur', ''))}",
                    dedupe_extra="new_low",
                ))
            elif cov >= 3 or buzz >= 70:
                push(make_event(
                    day=newest_day, etype="hot_new", severity="med" if (cov >= 4 or buzz >= 120) else "low",
                    item=it, item_key=it["k"],
                    title=f"多站同步热门新品（{cov} 站 · 热度 {buzz}）",
                    detail=f"{it.get('maker') or '未知厂商'} · {format_price(it.get('price'), it.get('cur', ''))}",
                    dedupe_extra="hot_new",
                ))

            # 3) Notable channel discount or overseas premium (skip low-cost trinkets < ¥200)
            sp = biz.get("sp", "")
            m_pct = re.search(r"([+-]?\d+)%", sp)
            if m_pct and (yuan is None or yuan >= 200):
                val = int(m_pct.group(1))
                if val <= -12 or val >= 25:
                    push(make_event(
                        day=newest_day, etype="price_gap", severity="med" if val <= -15 else "low",
                        item=it, item_key=it["k"],
                        title=f"显著价差：{sp}",
                        detail=f"全网 {cov} 站比价 · 主参考价 {format_price(it.get('price'), it.get('cur', ''))}",
                        dedupe_extra=f"sp:{sp}",
                    ))

    events.sort(key=lambda e: (e["day"], -SEVERITY_RANK.get(e["severity"], 9), e.get("buzz", 0)), reverse=True)
    return events


def merge_events(new_events: list[dict], today: date) -> list[dict]:
    existing = read_json(EVENTS_PATH, {}).get("items", [])
    cutoff = (today - timedelta(days=EVENTS_RETENTION_DAYS)).isoformat()
    by_id: dict[str, dict] = {}
    for ev in existing:
        if ev.get("day", "") >= cutoff and ev.get("id"):
            # Avoid keeping stale closing_soon events from past days once today's scan replaces them
            if ev.get("type") == "closing_soon" and ev.get("day") != today.isoformat():
                continue
            by_id[ev["id"]] = ev
    for ev in new_events:
        by_id[ev["id"]] = ev
    merged = sorted(
        by_id.values(),
        key=lambda e: (e.get("day", ""), -SEVERITY_RANK.get(e.get("severity", "low"), 2), e.get("buzz", 0)),
        reverse=True,
    )
    return merged[:240]


# --------------------------------------------------------------------------
# 2. Public RSS / Atom / RDF radar


class RobotsCache:
    def __init__(self, session: requests.Session) -> None:
        self.session = session
        self.cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        p = urllib.parse.urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.cache:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.session.get(f"{origin}/robots.txt", timeout=8)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    self.cache[origin] = rp
                else:
                    self.cache[origin] = None
            except Exception:
                self.cache[origin] = None
        rp = self.cache[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)


def parse_pub_datetime(raw: str | None, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    s = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BEIJING)
    except Exception:
        pass
    # ISO 8601 (e.g. 2026-12-19T03:00:00+09:00 or Z)
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BEIJING)
        return dt.astimezone(BEIJING)
    except Exception:
        pass
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 8, 0, tzinfo=BEIJING)
        except ValueError:
            pass
    return fallback


def first_child_text(node: ET.Element, local_names: tuple[str, ...]) -> str:
    by_tag: dict[str, str] = {}
    for child in node:
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in local_names and tag not in by_tag and child.text and child.text.strip():
            by_tag[tag] = child.text.strip()
    for wanted in local_names:
        if wanted in by_tag:
            return by_tag[wanted]
    return ""


def first_link(node: ET.Element) -> str:
    for child in node:
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag == "link":
            href = (child.attrib.get("href") or "").strip()
            if href.startswith("http"):
                return href
            if child.text and child.text.strip().startswith("http"):
                return child.text.strip()
    return ""


BAD_IMG_SUBSTRS = (
    "pixel", "emoji", "gravatar", "stat.ameba.jp/common", "stat100.ameba.jp/blog/ucs/img/",
    "ameblo.jp/img/", "doubleclick", "googlesyndication", "amazon-adsystem", "aax-fe",
    "rakuten.co.jp/com/img", "banner", "/header-", "logo", "favicon", "ogp.png", "[domain]",
    "share_", "sns_", "icon_", "arrow", "btn_", "button", "spacer", "blank.gif",
)


def is_usable_news_image(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith("https://"):
        return False
    low = u.lower()
    if any(b in low for b in BAD_IMG_SUBSTRS):
        return False
    if low.endswith(".gif") or low.endswith(".svg"):
        return False
    return True


def first_image_url(node: ET.Element, html_blobs: list[str]) -> str:
    for child in node:
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in ("enclosure", "thumbnail", "content"):
            u = (child.attrib.get("url") or "").strip()
            t = (child.attrib.get("type") or "").lower()
            if is_usable_news_image(u) and (not t or "image" in t or re.search(r"\.(?:jpe?g|png|webp)", u, re.I)):
                return u
    for blob in html_blobs:
        if not blob:
            continue
        for m in re.finditer(r'(?:src|data-src|data-lazy-src)=["\'](https://[^"\']+)["\']', blob, re.I):
            u = html.unescape(m.group(1)).strip()
            if is_usable_news_image(u):
                return u
        for m in re.finditer(r'https://[^\s"\'<>]+\.(?:jpe?g|png|webp)(?:\?[^\s"\'<>]*)?', blob, re.I):
            u = html.unescape(m.group(0)).strip()
            if is_usable_news_image(u):
                return u
    return ""


def fetch_og_image(session: requests.Session, robots: RobotsCache, article_url: str) -> str:
    if not article_url.startswith("https://") or not robots.allowed(article_url):
        return ""
    try:
        r = session.get(article_url, timeout=10)
        if r.status_code != 200:
            return ""
        soup = BeautifulSoup(r.text[:60000], "html.parser")
        for attrs in ({"property": "og:image"}, {"name": "twitter:image"}, {"property": "og:image:secure_url"}):
            m = soup.find("meta", attrs=attrs)
            if m and m.get("content"):
                cand = urllib.parse.urljoin(article_url, m["content"].strip())
                if is_usable_news_image(cand):
                    return cand
    except Exception:
        return ""
    return ""


def save_news_thumb(session: requests.Session, nid: str, img_url: str, referer: str) -> str:
    if not img_url or not is_usable_news_image(img_url):
        return ""
    rel = f"thumbs/news/{nid}.webp"
    dest = ROOT / rel
    if dest.is_file() and dest.stat().st_size > 200:
        return rel
    if Image is None:
        return ""
    try:
        headers = {"Referer": referer} if referer else {}
        r = session.get(img_url, headers=headers, timeout=12)
        if r.status_code != 200 or len(r.content) < 600:
            return ""
        with Image.open(io.BytesIO(r.content)) as im:
            w, h = im.size
            if min(w, h) < 64:
                return ""
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            im.thumbnail((360, 360), Image.Resampling.LANCZOS)
            NEWS_THUMBS_DIR.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            im.save(tmp, format="WEBP", quality=80, method=4)
            tmp.replace(dest)
        return rel
    except Exception:
        return ""


def tag_news_item(title: str, summary: str, cat: str) -> list[str]:
    text = f"{title} {summary}"
    tags: list[str] = []
    if cat == "event":
        tags.append("展会")
    for label, pat in NEWS_TAG_RULES:
        if label not in tags and pat.search(text):
            tags.append(label)
        if len(tags) >= 3:
            break
    return tags


def is_figure_relevant(feed: FeedDef, title: str, summary: str) -> bool:
    if not feed.filter_general:
        return True
    text = f"{title} {summary}"
    if NOISE_DROP_RE.search(title) and not re.search(r"フィギュア|可動|スケール|ねんどろいど|figma|ドール", title, re.I):
        return False
    return bool(FIGURE_KEEP_RE.search(text))


def fetch_rss_news(now: datetime) -> dict:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    robots = RobotsCache(session)
    cutoff = (now.date() - timedelta(days=NEWS_RETENTION_DAYS)).isoformat()
    event_cutoff = (now.date() - timedelta(days=EVENT_NEWS_RETENTION_DAYS)).isoformat()

    prev_data = read_json(NEWS_PATH, {})
    existing_by_id: dict[str, dict] = {
        it["id"]: it
        for it in prev_data.get("items", [])
        if it.get("id") and it.get("day", "") >= (event_cutoff if it.get("cat") == "event" else cutoff)
    }

    runs: dict[str, dict] = {}
    fetched_items: list[dict] = []

    for idx, feed in enumerate(FEED_DEFS):
        if idx > 0:
            time.sleep(0.4)
        if not robots.allowed(feed.url):
            runs[feed.key] = {"name": feed.name, "cat": feed.cat, "status": "blocked", "count": 0, "note": "robots.txt 限制"}
            continue
        try:
            r = session.get(feed.url, timeout=14)
            if r.status_code in (403, 429):
                runs[feed.key] = {"name": feed.name, "cat": feed.cat, "status": "blocked", "count": 0, "note": f"HTTP {r.status_code}"}
                continue
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as exc:
            runs[feed.key] = {"name": feed.name, "cat": feed.cat, "status": "error", "count": 0, "note": type(exc).__name__}
            log(f"   RSS {feed.key} error: {exc}")
            continue

        entries = [el for el in root.iter() if el.tag.rsplit("}", 1)[-1].lower() in ("item", "entry")]
        added_or_kept = 0
        og_fetches = 0
        for entry in entries[:25]:
            title = squash(first_child_text(entry, ("title",)))
            url = first_link(entry)
            if not title or not url.startswith("https://"):
                continue
            encoded_html = first_child_text(entry, ("encoded", "content"))
            desc_html = first_child_text(entry, ("description", "summary"))
            summary = strip_html(desc_html or encoded_html, limit=150)
            if not is_figure_relevant(feed, title, summary):
                continue
            pub_raw = first_child_text(entry, ("pubdate", "date", "published", "updated"))
            pub_dt = parse_pub_datetime(pub_raw, now)
            pub_day = pub_dt.date().isoformat()
            feed_cutoff = event_cutoff if feed.cat == "event" else cutoff
            if pub_day < feed_cutoff:
                continue
            nid = short_hash(feed.key, url)
            tags = tag_news_item(title, summary, feed.cat)
            prev = existing_by_id.get(nid)
            item = {
                "id": nid,
                "src": feed.key,
                "src_name": feed.name,
                "cat": feed.cat,
                "title": title,
                "summary": summary if summary and summary != title else "",
                "url": url,
                "day": pub_day,
                "at": pub_dt.strftime("%Y-%m-%d %H:%M"),
                "tags": tags,
            }
            img = (prev or {}).get("img") or first_image_url(entry, [encoded_html, desc_html])
            if not img and feed.cat != "event" and og_fetches < 12:
                time.sleep(0.25)
                img = fetch_og_image(session, robots, url)
                og_fetches += 1
            if img and is_usable_news_image(img):
                item["img"] = img
                thumb = (prev or {}).get("thumb") or ""
                if not thumb or not (ROOT / thumb).is_file():
                    thumb = save_news_thumb(session, nid, img, url)
                if thumb:
                    item["thumb"] = thumb
            # Preserve any previously AI-translated Chinese title/note for the same entry
            if prev:
                if prev.get("zh"):
                    item["zh"] = prev["zh"]
                if prev.get("note"):
                    item["note"] = prev["note"]
            fetched_items.append(item)
            added_or_kept += 1
        runs[feed.key] = {"name": feed.name, "cat": feed.cat, "status": "ok", "count": added_or_kept, "note": ""}

    for it in fetched_items:
        existing_by_id[it["id"]] = it

    merged = sorted(existing_by_id.values(), key=lambda x: (x.get("at", ""), x.get("id", "")), reverse=True)[:NEWS_MAX_ITEMS]

    # Prune expired thumbnails in thumbs/news/
    active_thumbs = {Path(it["thumb"]).name for it in merged if it.get("thumb")}
    if NEWS_THUMBS_DIR.is_dir():
        for p in NEWS_THUMBS_DIR.glob("*.webp"):
            if p.name not in active_thumbs:
                try:
                    p.unlink()
                except OSError:
                    pass

    return {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "cats": NEWS_CATS,
        "runs": runs,
        "items": merged,
    }


# --------------------------------------------------------------------------
# 3. Daily Intelligence Brief (OpenAI-compatible LLM + automatic rule fallback)


def build_rule_brief(data: dict, events: list[dict], news: dict, today: date) -> dict:
    today_s = today.isoformat()
    newest_day = data["days"][0]["day"] if data.get("days") else today_s
    items = [it for it in data["items"] if "old" not in (it.get("flags") or [])]
    day_items = [it for it in items if it.get("day") == newest_day]
    if not day_items:
        day_items = items[:40]

    pre_count = sum(1 for it in day_items if "pre" in (it.get("flags") or []))
    scarce_count = sum(1 for it in day_items if (it.get("biz") or {}).get("sold") or (it.get("biz") or {}).get("low"))
    closing_3 = [
        it for it in items
        if it.get("pe") and (day_delta(it["pe"], today) is not None and 0 <= day_delta(it["pe"], today) <= 3)
    ]
    closing_7 = [
        it for it in items
        if it.get("pe") and (day_delta(it["pe"], today) is not None and 0 <= day_delta(it["pe"], today) <= 7)
    ]

    top_makers = Counter(it["maker"] for it in day_items if it.get("maker")).most_common(3)
    top_ips = Counter(it["ip"] for it in day_items if it.get("ip")).most_common(3)
    today_events = [e for e in events if e.get("day") == today_s or e.get("day") == newest_day]
    high_events = [e for e in today_events if e.get("severity") == "high"]

    recent_cutoff = (today - timedelta(days=2)).isoformat()
    fresh_news = [n for n in news.get("items", []) if n.get("day", "") >= recent_cutoff]
    if not fresh_news:
        fresh_news = news.get("items", [])[:8]

    # 7-day weekly radar rollup (for website top card, distinct from single-day picks below)
    try:
        anchor_dt = date.fromisoformat(newest_day)
    except ValueError:
        anchor_dt = today
    week_start = (anchor_dt - timedelta(days=6)).isoformat()
    week_items = [it for it in items if week_start <= (it.get("day") or "") <= newest_day] or day_items
    week_pre = sum(1 for it in week_items if "pre" in (it.get("flags") or []))
    week_scarce = sum(1 for it in week_items if (it.get("biz") or {}).get("sold") or (it.get("biz") or {}).get("low"))
    week_makers = Counter(it["maker"] for it in week_items if it.get("maker")).most_common(3)
    week_ips = Counter(it["ip"] for it in week_items if it.get("ip")).most_common(3)
    week_events = [e for e in events if e.get("day", "") >= week_start]
    week_news = [n for n in news.get("items", []) if n.get("day", "") >= week_start] or fresh_news

    maker_txt = "、".join(f"{m}({c})" for m, c in top_makers[:2]) if top_makers else "多家厂商"
    ip_txt = "、".join(f"{ip}({c})" for ip, c in top_ips[:2]) if top_ips else ""

    overview_parts = [f"{newest_day} 共收录新品 {len(day_items)} 件（可预订 {pre_count} 件），活跃厂商以 {maker_txt} 为主。"]
    if ip_txt:
        overview_parts.append(f"热门作品集中在 {ip_txt}。")
    if scarce_count or closing_3:
        overview_parts.append(f"需重点关注：{scarce_count} 件新品已现满订/紧俏，{len(closing_3)} 件预订商品将在 3 天内截订。")
    if fresh_news:
        overview_parts.append(f"行业雷达同步捕获近 48 小时 {len(fresh_news)} 条手办与展会动态。")

    w_maker_txt = "、".join(f"{m}({c})" for m, c in week_makers[:3]) if week_makers else "多家厂商"
    w_ip_txt = "、".join(f"{ip}({c})" for ip, c in week_ips[:3]) if week_ips else ""
    week_overview = f"近 7 天（{week_start[5:]} ~ {newest_day[5:]}）共收录 {len(week_items)} 件新品，活跃厂商：{w_maker_txt}"
    if w_ip_txt:
        week_overview += f"；热门作品：{w_ip_txt}"
    week_overview += f"。未来 7 天有 {len(closing_7)} 件商品截订，近 7 天同步捕获 {len(week_news)} 条行业与展会动态。"

    def cluster_key(name: str, maker: str) -> str:
        tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff\u3040-\u30ff]{2,}", (name or "").lower())
        head = " ".join(tokens[:2]) if tokens else (name or "").lower()[:12]
        return f"{(maker or '').lower()}|{head}"

    def pick_highlights(pool: list[dict], *, exclude_ks: set[str] | None = None, limit: int = 5) -> list[dict]:
        ranked = sorted(
            pool,
            key=lambda it: (
                1 if it.get("img") else 0,
                (it.get("biz") or {}).get("buzz", 0),
                (it.get("biz") or {}).get("cov", 1),
                it.get("cny") or 0,
            ),
            reverse=True,
        )
        chosen: list[dict] = []
        seen_clusters: Counter = Counter()
        skip = exclude_ks or set()
        for it in ranked:
            if it["k"] in skip:
                continue
            ck = cluster_key(it.get("name", ""), it.get("maker", ""))
            if seen_clusters[ck] >= 1:
                continue
            seen_clusters[ck] += 1
            chosen.append(it)
            if len(chosen) >= limit:
                break
        if len(chosen) < limit:
            used_ks = {x["k"] for x in chosen}
            for it in ranked:
                if it["k"] not in used_ks:
                    chosen.append(it)
                    if len(chosen) >= limit:
                        break
        out = []
        for it in chosen[:limit]:
            biz = it.get("biz") or {}
            hot = it.get("hot") or {}
            reasons = []
            badge = ""
            badge_tone = ""
            if biz.get("sold"):
                badge = f"{biz['sold']}站满订"
                badge_tone = "due"
                reasons.append(f"{biz['sold']} 站满订")
            elif biz.get("low"):
                badge = "余量紧俏"
                badge_tone = "soon"
                reasons.append("余量紧俏")
            if biz.get("cov", 1) >= 2:
                if not badge:
                    badge = f"{biz['cov']}站同步"
                    badge_tone = "ok"
                reasons.append(f"{biz['cov']} 站同步")
            if hot.get("f") or hot.get("w"):
                hp = " / ".join(x for x in (hot.get("f") and f"关注 {hot['f']}", hot.get("w") and f"想买 {hot['w']}") if x)
                if hp:
                    if not badge:
                        badge = f"关注 {hot.get('f') or hot.get('w')}"
                        badge_tone = "ok"
                    reasons.append(f"HPOI {hp}")
            if biz.get("sp"):
                reasons.append(biz["sp"])
            if it.get("pe"):
                left = day_delta(it["pe"], today)
                if left is not None and 0 <= left <= 14:
                    reasons.append(f"{it['pe'][5:]} 截订")
            price_str = format_price(it.get("price"), it.get("cur", ""))
            if it.get("cur") != "CNY" and it.get("cny"):
                price_str += f"（≈¥{it['cny']:,}）"
            out.append({
                "k": it["k"],
                "day": it.get("day", ""),
                "title": it["name"],
                "maker": it.get("maker", ""),
                "scale": it.get("scale", ""),
                "price": price_str,
                "badge": badge or "高热新品",
                "tone": badge_tone,
                "meta": " · ".join(x for x in (it.get("maker"), it.get("scale"), price_str) if x),
                "reason": " · ".join(reasons) or "高关注新品",
            })
        return out

    highlights = pick_highlights(day_items, limit=5)
    # Exclude today's top #1 HPOI hottest & #1 priciest from weekly top-5 only if we have plenty of stronger/other weekly hits,
    # keeping weekly top-5 genuinely representative of the whole 7-day window without duplicating today's single-day picks below.
    day_top_hottest = sorted(day_items, key=lambda it: ((it.get("hot") or {}).get("w", 0) * 2 + (it.get("hot") or {}).get("f", 0)), reverse=True)
    day_top_priciest = sorted([it for it in day_items if it.get("cny") or it.get("price")], key=lambda it: (it.get("price") if it.get("cur") == "CNY" else (it.get("cny") or 0)), reverse=True)
    day_pick_ks = set()
    if day_top_hottest:
        day_pick_ks.add(day_top_hottest[0]["k"])
    if day_top_priciest:
        day_pick_ks.add(day_top_priciest[0]["k"])
    week_highlights = pick_highlights(week_items, exclude_ks=day_pick_ks if len(week_items) >= 25 else set(), limit=5)

    # Balanced & diversified alert digest (avoid DX/Standard duplicates of the same figure)
    chosen_alerts: list[dict] = []
    used_ev_keys: set[str] = set()
    used_ev_clusters: set[str] = set()
    priority_buckets = (
        ("closing_soon", 2),
        ("price_drop", 1),
        ("restock", 1),
        ("heat_surge", 2),
        ("sold_out", 2),
        ("low_stock", 1),
    )
    for etype, quota in priority_buckets:
        taken = 0
        for ev in today_events:
            if ev.get("type") != etype or ev["k"] in used_ev_keys:
                continue
            ck = cluster_key(ev.get("name", ""), ev.get("maker", ""))
            if ck in used_ev_clusters:
                continue
            chosen_alerts.append(ev)
            used_ev_keys.add(ev["k"])
            used_ev_clusters.add(ck)
            taken += 1
            if taken >= quota or len(chosen_alerts) >= 6:
                break
        if len(chosen_alerts) >= 6:
            break
    for ev in high_events + today_events:
        if len(chosen_alerts) >= 6:
            break
        ck = cluster_key(ev.get("name", ""), ev.get("maker", ""))
        if ev["k"] not in used_ev_keys and ck not in used_ev_clusters:
            chosen_alerts.append(ev)
            used_ev_keys.add(ev["k"])
            used_ev_clusters.add(ck)

    alert_digest = [
        {
            "k": ev["k"],
            "type": ev["type"],
            "severity": ev["severity"],
            "name": ev["name"],
            "badge": EVENT_TYPES.get(ev["type"], ev["type"]),
            "title": ev["title"],
            "detail": ev.get("detail", ""),
            "text": f"【{EVENT_TYPES.get(ev['type'], ev['type'])}】{ev['name']} — {ev['title']}",
        }
        for ev in chosen_alerts[:5]
    ]

    # Industry picks (prefer fresh items WITH cover photos, prioritizing exhibitions/prototypes/official blogs)
    def news_rank(n: dict) -> tuple:
        tags = set(n.get("tags") or [])
        return (
            1 if (n.get("thumb") or n.get("img")) else 0,
            1 if n.get("cat") == "event" else 0,
            1 if ("展会" in tags or "原型" in tags) else 0,
            1 if n.get("cat") == "official" else 0,
            n.get("at", ""),
        )

    news_picks = []
    for n in sorted(fresh_news, key=news_rank, reverse=True)[:6]:
        news_picks.append({
            "id": n["id"],
            "src": n["src_name"],
            "cat": n.get("cat", ""),
            "tags": (n.get("tags") or [])[:2],
            "thumb": n.get("thumb", ""),
            "img": n.get("img", ""),
            "title": n.get("zh") or n["title"],
            "orig_title": n["title"],
            "url": n["url"],
            "note": n.get("note") or (" · ".join(n.get("tags") or []) or n["day"]),
        })

    week_news_picks = []
    for n in sorted(week_news, key=news_rank, reverse=True)[:6]:
        week_news_picks.append({
            "id": n["id"],
            "src": n["src_name"],
            "cat": n.get("cat", ""),
            "tags": (n.get("tags") or [])[:2],
            "thumb": n.get("thumb", ""),
            "img": n.get("img", ""),
            "title": n.get("zh") or n["title"],
            "orig_title": n["title"],
            "url": n["url"],
            "note": n.get("note") or (" · ".join(n.get("tags") or []) or n["day"]),
        })

    return {
        "day": today_s,
        "data_day": newest_day,
        "generated_at": datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M"),
        "mode": "rule",
        "model": "",
        "headline": f"{newest_day[5:]} 手办雷达：{len(day_items)} 件新品 · {len(closing_3)} 件临期截订",
        "overview": "".join(overview_parts),
        "stats": {
            "new_items": len(day_items),
            "preorder": pre_count,
            "scarce": scarce_count,
            "closing_3d": len(closing_3),
            "closing_7d": len(closing_7),
            "alerts_today": len(today_events),
            "news_48h": len(fresh_news),
        },
        "highlights": highlights,
        "alerts": alert_digest,
        "news_picks": news_picks,
        "week": {
            "range": f"{week_start[5:]} ~ {newest_day[5:]}",
            "headline": f"本周手办雷达（{week_start[5:]} ~ {newest_day[5:]}）：{len(week_items)} 件新品 · {len(closing_7)} 件 7 日截订",
            "overview": week_overview,
            "stats": {
                "new_items": len(week_items),
                "preorder": week_pre,
                "scarce": week_scarce,
                "closing_7d": len(closing_7),
                "alerts_7d": sum(1 for e in week_events if e.get("severity") != "low"),
                "news_7d": len(week_news),
            },
            "highlights": week_highlights,
            "alerts": alert_digest,
            "news_picks": week_news_picks,
        },
        "tips": [
            f"未来 7 天共 {len(closing_7)} 件商品截订，建议优先核对「预订」与「异动」视图。"
            if closing_7 else "未来 7 天暂无临期截订商品，可重点浏览本周高热度新品。"
        ],
    }


def extract_json_object(text: str) -> dict | None:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def enhance_brief_with_llm(rule_brief: dict, data: dict, events: list[dict], news: dict) -> tuple[dict, bool]:
    api_key = (os.environ.get("LLM_API_KEY") or "").strip()
    if not api_key:
        log("== LLM_API_KEY not set; using rule-based brief")
        return rule_brief, False

    base_url = (os.environ.get("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL).strip().rstrip("/")
    model = (os.environ.get("LLM_MODEL") or DEFAULT_LLM_MODEL).strip() or DEFAULT_LLM_MODEL
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    newest_day = rule_brief["data_day"]
    items = [it for it in data["items"] if "old" not in (it.get("flags") or [])]
    day_items = [it for it in items if it.get("day") == newest_day] or items[:30]
    top_items = sorted(day_items, key=lambda it: (it.get("biz") or {}).get("buzz", 0), reverse=True)[:16]
    by_k = {it["k"]: it for it in items}

    recent_cutoff = (date.fromisoformat(rule_brief["day"]) - timedelta(days=2)).isoformat()
    fresh_news = [n for n in news.get("items", []) if n.get("day", "") >= recent_cutoff][:14]
    news_by_id = {n["id"]: n for n in news.get("items", [])}

    today_events = [e for e in events if e.get("day") in (rule_brief["day"], newest_day)][:12]

    compact_ctx = {
        "day": rule_brief["day"],
        "data_day": newest_day,
        "stats": rule_brief["stats"],
        "top_new_items": [
            {
                "k": it["k"],
                "name": it["name"],
                "maker": it.get("maker", ""),
                "ip": it.get("ip", ""),
                "scale": it.get("scale", ""),
                "price": format_price(it.get("price"), it.get("cur", "")),
                "cny": it.get("cny"),
                "pe": it.get("pe", ""),
                "rel": it.get("rel", ""),
                "cov": (it.get("biz") or {}).get("cov", 1),
                "sold": (it.get("biz") or {}).get("sold", 0),
                "low": (it.get("biz") or {}).get("low", 0),
                "sp": (it.get("biz") or {}).get("sp", ""),
                "buzz": (it.get("biz") or {}).get("buzz", 0),
            }
            for it in top_items
        ],
        "events": [
            {"k": e["k"], "type": EVENT_TYPES.get(e["type"], e["type"]), "severity": e["severity"], "name": e["name"], "title": e["title"], "detail": e["detail"]}
            for e in today_events
        ],
        "industry_news": [
            {"id": n["id"], "src": n["src_name"], "cat": NEWS_CATS.get(n["cat"], n["cat"]), "day": n["day"], "title": n["title"], "tags": n.get("tags", [])}
            for n in fresh_news
        ],
    }

    system_prompt = (
        "你是资深手办收藏与潮玩行业情报编辑。根据提供的 JSON 数据，输出一份干练、客观、去水文、中文的《手办情报晨报》。\n"
        "严格只返回 JSON 对象（不要 Markdown 代码块、不要多余说明），字段如下：\n"
        "{\n"
        '  "headline": "不超过26字的今日晨报标题",\n'
        '  "overview": "2-3句今日市场与新品总览，直击重点，不套话",\n'
        '  "highlights": [{"k": "必须来自top_new_items的k", "title": "精简中文商品名", "reason": "不超过35字的关注理由（热度/满订/价差/IP亮点）"}],\n'
        '  "alerts": [{"k": "来自events的k", "text": "不超过45字的异动/截订提醒"}],\n'
        '  "news_picks": [{"id": "来自industry_news的id", "zh_title": "自然准确的中文标题", "note": "不超过28字的一句话看点"}],\n'
        '  "tips": ["1-2条面向玩家/经销的简短行动建议"]\n'
        "}\n"
        "要求：\n"
        "1. highlights 选 4-5 条最具看点的新品；alerts 选 3-5 条最关键异动；news_picks 选 4-6 条最有价值的展会/原型/大厂动态并翻译成准确中文。\n"
        "2. 严禁编造输入中不存在的商品、价格、日期或编号；所有 k 和 id 必须精确复用输入值。"
    )

    try:
        log(f"== calling LLM ({model}) at {endpoint}")
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": 0.3,
                "max_tokens": 1400,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(compact_ctx, ensure_ascii=False)},
                ],
            },
            timeout=50,
        )
        resp.raise_for_status()
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
        parsed = extract_json_object(content)
        if not parsed or not parsed.get("overview"):
            raise ValueError("LLM returned invalid JSON brief")
    except Exception as exc:
        log(f"   LLM brief failed ({type(exc).__name__}: {exc}); falling back to rule brief")
        return rule_brief, False

    ai_brief = dict(rule_brief)
    ai_brief["mode"] = "ai"
    ai_brief["model"] = model
    if isinstance(parsed.get("headline"), str) and parsed["headline"].strip():
        ai_brief["headline"] = squash(parsed["headline"])[:48]
    if isinstance(parsed.get("overview"), str) and parsed["overview"].strip():
        ai_brief["overview"] = squash(parsed["overview"])[:320]

    # Validate highlights against real items
    ai_highlights = []
    for h in parsed.get("highlights") or []:
        if not isinstance(h, dict):
            continue
        k = str(h.get("k") or "").strip()
        it = by_k.get(k)
        if not it:
            continue
        price_str = format_price(it.get("price"), it.get("cur", ""))
        if it.get("cur") != "CNY" and it.get("cny"):
            price_str += f"（≈¥{it['cny']:,}）"
        ai_highlights.append({
            "k": it["k"],
            "title": squash(h.get("title")) or it["name"],
            "maker": it.get("maker", ""),
            "scale": it.get("scale", ""),
            "price": price_str,
            "badge": f"{(it.get('biz') or {}).get('sold')}站满订" if (it.get("biz") or {}).get("sold")
                     else ("余量紧俏" if (it.get("biz") or {}).get("low")
                           else (f"{(it.get('biz') or {}).get('cov')}站同步" if (it.get("biz") or {}).get("cov", 1) >= 2 else "AI 精选")),
            "tone": "due" if (it.get("biz") or {}).get("sold") else ("soon" if (it.get("biz") or {}).get("low") else "ok"),
            "meta": " · ".join(x for x in (it.get("maker"), it.get("scale"), price_str) if x),
            "reason": squash(h.get("reason"))[:80] or "当日重点关注新品",
        })
    if ai_highlights:
        ai_brief["highlights"] = ai_highlights[:5]

    # Validate alerts
    ev_by_k = {e["k"]: e for e in today_events}
    ai_alerts = []
    for a in parsed.get("alerts") or []:
        if not isinstance(a, dict):
            continue
        k = str(a.get("k") or "").strip()
        txt = squash(a.get("text"))[:110]
        if not txt:
            continue
        ev = ev_by_k.get(k)
        it_ref = by_k.get(ev["k"] if ev else k)
        ai_alerts.append({
            "k": ev["k"] if ev else (k if k in by_k else ""),
            "type": ev["type"] if ev else "closing_soon",
            "severity": ev["severity"] if ev else "med",
            "name": ev["name"] if ev else (it_ref["name"] if it_ref else txt),
            "badge": EVENT_TYPES.get(ev["type"], ev["type"]) if ev else "异动",
            "title": ev["title"] if ev else txt,
            "detail": txt,
            "text": txt,
        })
    if ai_alerts:
        ai_brief["alerts"] = ai_alerts[:5]

    # Validate news picks and write back Chinese translations to news.json items
    ai_news = []
    for np in parsed.get("news_picks") or []:
        if not isinstance(np, dict):
            continue
        nid = str(np.get("id") or "").strip()
        orig = news_by_id.get(nid)
        if not orig:
            continue
        zh = squash(np.get("zh_title"))[:90]
        note = squash(np.get("note"))[:70]
        if zh:
            orig["zh"] = zh
        if note:
            orig["note"] = note
        ai_news.append({
            "id": nid,
            "src": orig["src_name"],
            "cat": orig.get("cat", ""),
            "tags": (orig.get("tags") or [])[:2],
            "thumb": orig.get("thumb", ""),
            "img": orig.get("img", ""),
            "title": zh or orig["title"],
            "orig_title": orig["title"],
            "url": orig["url"],
            "note": note or (" · ".join(orig.get("tags") or []) or orig["day"]),
        })
    if ai_news:
        ai_brief["news_picks"] = ai_news[:6]
        if isinstance(ai_brief.get("week"), dict):
            ai_brief["week"]["news_picks"] = ai_news[:6]

    tips = [squash(t)[:120] for t in (parsed.get("tips") or []) if isinstance(t, str) and squash(t)]
    if tips:
        ai_brief["tips"] = tips[:3]

    return ai_brief, True


def save_brief_archive(brief: dict, today: date) -> None:
    write_json(BRIEF_PATH, brief)
    BRIEFS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(BRIEFS_DIR / f"{brief['day']}.json", brief)
    cutoff = (today - timedelta(days=BRIEFS_RETENTION_DAYS)).isoformat()
    for path in BRIEFS_DIR.glob("*.json"):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem) and path.stem < cutoff:
            try:
                path.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------
# 4. Telegram Bot Push


def tg_escape(text: str) -> str:
    return html.escape(text or "", quote=False)


def build_telegram_messages(brief: dict, site_url: str) -> list[str]:
    base = site_url.rstrip("/") + "/"
    mode_badge = f"AI 精选 · {brief['model']}" if brief.get("mode") == "ai" and brief.get("model") else (
        "AI 精选" if brief.get("mode") == "ai" else "规则摘要"
    )
    st = brief.get("stats") or {}

    blocks: list[str] = []
    blocks.append(
        f"📡 <b>{tg_escape(brief.get('headline') or '手办情报晨报')}</b>\n"
        f"<i>{tg_escape(brief.get('day', ''))} · {tg_escape(mode_badge)}</i>\n\n"
        f"📊 新品 <b>{st.get('new_items', 0)}</b> 件（可订 {st.get('preorder', 0)}）"
        f" · 满订/紧俏 <b>{st.get('scarce', 0)}</b>"
        f" · 3日截订 <b>{st.get('closing_3d', 0)}</b>"
        f" · 行业动态 <b>{st.get('news_48h', 0)}</b>"
    )

    if brief.get("overview"):
        blocks.append(tg_escape(brief["overview"]))

    if brief.get("highlights"):
        lines = ["🔥 <b>今日重点新品</b>"]
        for i, h in enumerate(brief["highlights"][:5], 1):
            link = f"{base}#item={urllib.parse.quote(h['k'], safe='')}" if h.get("k") else base
            meta = f"（{h['meta']}）" if h.get("meta") else ""
            lines.append(
                f'{i}. <a href="{html.escape(link, quote=True)}">{tg_escape(h["title"])}</a>{tg_escape(meta)}\n'
                f"   ↳ {tg_escape(h.get('reason', ''))}"
            )
        blocks.append("\n".join(lines))

    if brief.get("alerts"):
        lines = ["🚨 <b>异动与截订提醒</b>"]
        for a in brief["alerts"][:5]:
            if a.get("k"):
                link = f"{base}#item={urllib.parse.quote(a['k'], safe='')}"
                lines.append(f'• <a href="{html.escape(link, quote=True)}">{tg_escape(a["text"])}</a>')
            else:
                lines.append(f"• {tg_escape(a['text'])}")
        blocks.append("\n".join(lines))

    if brief.get("news_picks"):
        lines = ["📰 <b>行业与展会雷达</b>"]
        for n in brief["news_picks"][:5]:
            url = n.get("url") or f"{base}#tab=news"
            note = f" — {n['note']}" if n.get("note") else ""
            lines.append(
                f'• [{tg_escape(n.get("src", "资讯"))}] '
                f'<a href="{html.escape(url, quote=True)}">{tg_escape(n["title"])}</a>{tg_escape(note)}'
            )
        blocks.append("\n".join(lines))

    if brief.get("tips"):
        lines = ["💡 <b>提示</b>"] + [f"• {tg_escape(t)}" for t in brief["tips"][:2]]
        blocks.append("\n".join(lines))

    blocks.append(
        f'🔗 <a href="{html.escape(base, quote=True)}">新品主页</a> · '
        f'<a href="{html.escape(base + "#tab=alerts", quote=True)}">异动监控</a> · '
        f'<a href="{html.escape(base + "#tab=news", quote=True)}">行业动态</a> · '
        f'<a href="{html.escape(base + "#tab=due", quote=True)}">截订日程</a>'
    )

    # Pack blocks into <= 3850-char chunks (Telegram hard limit is 4096)
    chunks: list[str] = []
    cur = ""
    for blk in blocks:
        candidate = f"{cur}\n\n{blk}" if cur else blk
        if len(candidate) <= 3850:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            cur = blk[:3850]
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(brief: dict, *, dry_run: bool = False) -> bool:
    site_url = (os.environ.get("SITE_URL") or DEFAULT_SITE_URL).strip() or DEFAULT_SITE_URL
    messages = build_telegram_messages(brief, site_url)
    if dry_run:
        print("=== Telegram Dry Run ===")
        for idx, msg in enumerate(messages, 1):
            print(f"--- Message {idx}/{len(messages)} ({len(msg)} chars) ---")
            print(msg)
        return True

    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    raw_chats = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    thread_id = (os.environ.get("TELEGRAM_THREAD_ID") or "").strip()
    if not token or not raw_chats:
        log("== TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured; skipping push")
        return False

    chat_ids = [c.strip() for c in re.split(r"[,\s]+", raw_chats) if c.strip()]
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    all_ok = True
    for cid in chat_ids:
        for msg in messages:
            payload: dict = {
                "chat_id": cid,
                "text": msg,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if thread_id.isdigit():
                payload["message_thread_id"] = int(thread_id)
            try:
                r = requests.post(api_url, json=payload, timeout=20)
                if not r.ok:
                    log(f"   Telegram push to {cid} failed: HTTP {r.status_code} {r.text[:200]}")
                    all_ok = False
                    break
            except Exception as exc:
                log(f"   Telegram push to {cid} error: {exc}")
                all_ok = False
                break
    if all_ok:
        log(f"== Telegram push succeeded to {len(chat_ids)} chat(s)")
    return all_ok


def write_github_output(key: str, value: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    try:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# Main CLI


def main() -> int:
    parser = argparse.ArgumentParser(description="Run figure-news radar: alerts, RSS news, AI/rule brief, Telegram push.")
    parser.add_argument("--no-rss", action="store_true", help="skip fetching RSS feeds (reuse data/news.json)")
    parser.add_argument("--no-ai", action="store_true", help="force rule-based brief even if LLM_API_KEY is set")
    parser.add_argument("--no-push", action="store_true", help="generate data files without sending Telegram push")
    parser.add_argument("--mark-push", action="store_true", help="with --no-push, emit should_push and record push intent for downstream notify job")
    parser.add_argument("--push-only", action="store_true", help="only send Telegram push from existing data/brief.json")
    parser.add_argument("--force-push", action="store_true", help="send Telegram push even if already pushed today")
    parser.add_argument("--dry-run-push", action="store_true", help="print formatted Telegram message without sending")
    args = parser.parse_args()

    now = datetime.now(BEIJING)
    today = now.date()
    today_s = today.isoformat()
    radar_state = read_json(RADAR_STATE_PATH, {})

    if args.push_only:
        brief = read_json(BRIEF_PATH, None)
        if not brief:
            log("No data/brief.json found; nothing to push.")
            return 0
        if not args.force_push and radar_state.get("last_pushed_day") == today_s and not args.dry_run_push:
            log(f"Already pushed for {today_s}; skipping (pass --force-push to override).")
            return 0
        send_telegram(brief, dry_run=args.dry_run_push)
        return 0

    rows = build_site.load_rows()
    last_run = read_json(DATA_DIR / "last_run.json", {})
    data = build_site.build_data(rows, today, last_run)

    prev_snapshot = read_json(SNAPSHOT_PATH, None)
    if prev_snapshot is None:
        log("== no state_snapshot.json yet; attempting bootstrap from git HEAD~1")
        prev_snapshot = bootstrap_prev_snapshot_from_git()

    log("== detecting changes & radar alerts")
    new_events = detect_events(rows, data, prev_snapshot, today)
    all_events = merge_events(new_events, today)
    write_json(EVENTS_PATH, {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "types": EVENT_TYPES,
        "items": all_events,
    })
    log(f"   {len(new_events)} events detected today ({len(all_events)} retained over {EVENTS_RETENTION_DAYS}d)")

    write_json(SNAPSHOT_PATH, {
        "day": today_s,
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "rows": row_state_of(rows),
        "products": product_state_of(data["items"]),
    })

    if args.no_rss and NEWS_PATH.exists():
        news = read_json(NEWS_PATH, {"updated": now.strftime("%Y-%m-%d %H:%M"), "cats": NEWS_CATS, "runs": {}, "items": []})
    else:
        log("== fetching public figure & exhibition RSS feeds")
        news = fetch_rss_news(now)
        ok_n = sum(1 for r in news["runs"].values() if r["status"] == "ok")
        log(f"   {ok_n}/{len(FEED_DEFS)} feeds ok, {len(news['items'])} total news items")

    log("== building daily intelligence brief")
    brief = build_rule_brief(data, all_events, news, today)
    if not args.no_ai:
        brief, used_ai = enhance_brief_with_llm(brief, data, all_events, news)
        if used_ai:
            log("   AI brief generated and news translations updated")

    write_json(NEWS_PATH, news)
    save_brief_archive(brief, today)

    has_tg_config = bool((os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip() and (os.environ.get("TELEGRAM_CHAT_ID") or "").strip())
    already_pushed = radar_state.get("last_pushed_day") == today_s
    should_push = args.force_push or (not already_pushed)
    emit_push = should_push and (not args.no_push or args.mark_push)
    write_github_output("should_push", "true" if emit_push else "false")

    radar_state["last_run"] = now.strftime("%Y-%m-%d %H:%M")
    radar_state["last_brief_mode"] = brief.get("mode", "rule")
    radar_state["events_today"] = len(new_events)
    radar_state["news_total"] = len(news.get("items", []))

    if args.dry_run_push:
        send_telegram(brief, dry_run=True)
    elif args.no_push:
        # In CI, the notify job runs after Pages deploy; record today's push intent when --mark-push
        # is set and TG secrets exist so retry runs later the same day do not double-notify.
        if args.mark_push and should_push and has_tg_config:
            radar_state["last_pushed_day"] = today_s
    else:
        if should_push:
            if send_telegram(brief, dry_run=False):
                radar_state["last_pushed_day"] = today_s
        else:
            log(f"== already pushed Telegram brief for {today_s}; skipping")

    write_json(RADAR_STATE_PATH, radar_state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
