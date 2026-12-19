"""Post-scrape cover enrichment for figure-news.

Keeps scrape.py focused on the 12 site scrapers while centralizing:
1. TokyoFigure brand-logo cover repair
2. Missing/placeholder image backfill (origin re-check, CSV/JAN, Solaris, Ninoma)
3. Insight / Nikkan Shoujo official ape-insight.jp studio photos
4. HPOI cropped /gk/cover/ full-body replacement
5. Adult uncensored full-body photo upgrade via topgkstore.com (with quality & safety guards)
"""

from __future__ import annotations

import html as html_entities
import io
import json
import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import quote

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

if TYPE_CHECKING:
    import scrape as _scrape


APE_INSIGHT_FEED = "https://ape-insight.jp/feed/"
APE_INSIGHT_SKIP_WORDS = (
    "肉感美少年", "男の娘", "伪娘", "つるぺた", "貧乳", "贫乳", "ロリ", "萝莉",
    "ガレージキット", "garage kit", "今週の新商品情報", "出荷", "フォトギャラリー", "お知らせ",
)

GOODS_SKIP_RE = re.compile(
    r"tapestry|wall\s*scroll|dakimakura|pillow\s*cover|acrylic\s*stand|keychain|badge|"
    r"clear\s*file|poster|mouse\s*pad|blanket|towel|photobook|trading\s*card|sexy\s*card|"
    r"\brom\b|cd-?rom|dvd|blu-?ray|woohoo|挂画|抱枕|立牌|徽章|色纸|毛巾|写真|卡片|周边|小物|t-?shirt|hoodie",
    re.I,
)

MAKER_JP_EN = {
    "マジックバレット": "magic bullets", "ネイティブ": "native", "バインディング": "binding",
    "ロケットボーイ": "rocket boy", "インサイト": "insight", "肉感少女": "insight",
    "バイブラスター": "vibrastar", "フリーイング": "freeing",
}

MAINSTREAM_SKIP = (
    "medicos", "good smile", "max factory", "kotobukiya", "bandai", "megahouse",
    "furyu", "banpresto", "sega", "taito", "kadokawa", "aniplex", "bushiroad",
)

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
    "floral", "ninja", "protector", "water", "lily", "darkness", "collection",
}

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


# --------------------------------------------------------------------------
# Shared helpers


def _pixels(im: Image.Image):
    return list(im.get_flattened_data()) if hasattr(im, "get_flattened_data") else list(im.getdata())


def _apply_images(s: _scrape, fetcher, row: dict[str, str], imgs: list[str],
                  redrawn: set[str], tag: str, adult: bool = False) -> bool:
    if not imgs:
        return False
    row["image_url"] = imgs[0]
    row["gallery"] = s.join_gallery(imgs, limit=6)
    if adult and not row.get("adult"):
        row["adult"] = "1"
    it = s.Item(**{k: row.get(k, "") for k in s.CSV_FIELDS})
    if s.save_thumb(fetcher, it, force=True):
        row["thumb"] = it.thumb
        redrawn.add(row["first_seen"])
        s.log(f"   {tag} {row['source']} {row['id']} {row['name'][:38]} -> {imgs[0].rsplit('/', 1)[-1]}")
        return True
    return False


def _shopify_suggest(fetcher, host: str, query: str, limit: int = 5) -> list[dict]:
    url = f"https://{host}/search/suggest.json?q={quote(query)}&resources[type]=product&resources[limit]={limit}"
    data = json.loads(fetcher.text(url))
    return ((data.get("resources") or {}).get("results") or {}).get("products") or []


def _shopify_product_info(s: _scrape, fetcher, host: str, handle: str, maker_hint: str = "") -> tuple[list[str], bool]:
    raw = fetcher.text(f"https://{host}/products/{handle}.json")
    prod = json.loads(raw).get("product") or {}
    imgs = [
        s.norm_img_url(im.get("src", ""))
        for im in (prod.get("images") or [])
        if isinstance(im, dict) and im.get("src") and not s.is_placeholder_img_url(im.get("src", ""))
    ]
    vendor = s.clean(prod.get("vendor")) or maker_hint
    title = s.clean(prod.get("title"))
    if s.is_face_crop_maker(vendor, title) and len(imgs) >= 2:
        imgs = imgs[1:]
    raw_tags = prod.get("tags") or ""
    tag_list = raw_tags if isinstance(raw_tags, list) else [t.strip() for t in str(raw_tags).split(",")]
    is_nsfw = any(str(t).strip().lower() in ("nsfw", "18+", "adult", "r18", "r-18") for t in tag_list)
    return imgs, is_nsfw


def _topgk_search(fetcher, query: str, per_page: int = 8) -> list[dict]:
    raw = fetcher.text(f"https://topgkstore.com/wp-json/wc/store/v1/products?search={quote(query)}&per_page={per_page}")
    return json.loads(raw) if raw.strip().startswith("[") else []


def is_non_figure_goods(row: dict[str, str]) -> bool:
    cat = (row.get("category") or "").lower()
    if any(w in cat for w in ("周边", "挂画", "立牌", "徽章", "抱枕", "书", "配件", "card", "tapestry")):
        return True
    return bool(GOODS_SKIP_RE.search(f"{row.get('name', '')} {row.get('name_alt', '')}"))


# --------------------------------------------------------------------------
# Image quality guards (reject white sidebars, magenta censor bars, TOPGK badge)


def _inspect_image_bytes(raw: bytes) -> dict[str, object]:
    """Return dimensions and quality flags for a candidate cover photo."""
    info: dict[str, object] = {"w": 0, "h": 0, "sidebars": False, "magenta": False, "badge": False}
    if Image is None:
        return info
    try:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            info["w"], info["h"] = w, h
            if w < 100 or h < 100:
                return info

            # 1) Pure-white vertical bars padding a portrait into a square
            if abs(w - h) <= max(w, h) * 0.15:
                px = rgb.load()
                ys = range(0, h, max(2, h // 40))
                lw = sum(1 for y in ys if px[2, y][0] >= 248 and px[2, y][1] >= 248 and px[2, y][2] >= 248) / len(ys)
                rw = sum(1 for y in ys if px[w - 3, y][0] >= 248 and px[w - 3, y][1] >= 248 and px[w - 3, y][2] >= 248) / len(ys)
                info["sidebars"] = lw > 0.75 and rw > 0.75

            # 2) Artificial bright neon-magenta censor brush bars (moeyo style)
            thumb = rgb.copy()
            thumb.thumbnail((200, 200))
            tpx = _pixels(thumb)
            bright_mag = sum(1 for r, g, b in tpx if r >= 205 and b >= 215 and g <= 85) / max(1, len(tpx))
            info["magenta"] = bright_mag >= 0.0045

            # 3) TOPGK STORE white-box + purple-ring corner sticker (signals blurred retail copy)
            br = rgb.crop((int(w * 0.86), int(h * 0.86), w, h))
            bpx = _pixels(br)
            br_white = sum(1 for r, g, b in bpx if r >= 235 and g >= 235 and b >= 235) / max(1, len(bpx))
            br_purp = sum(1 for r, g, b in bpx if r >= 55 and b >= 95 and g <= 75 and (b - g) >= 35) / max(1, len(bpx))
            info["badge"] = br_white > 0.30 and br_purp > 0.04
    except Exception:
        pass
    return info


def _pick_fullbody_lead(fetcher, imgs: list[str]) -> tuple[list[str], dict[str, object]]:
    """Prefer a clean, unbadged, full-body portrait photo as gallery[0]."""
    unique = list(dict.fromkeys(imgs))
    if not unique or Image is None:
        return unique, {}
    try:
        m0 = _inspect_image_bytes(fetcher.image(unique[0]))
        w0, h0 = int(m0["w"]), int(m0["h"])
        bad0 = w0 < 500 or (w0 > h0 * 1.15) or m0["sidebars"] or m0["magenta"] or m0["badge"]
        if not bad0:
            return unique, m0
        for idx in range(1, min(len(unique), 6)):
            mi = _inspect_image_bytes(fetcher.image(unique[idx]))
            wi, hi = int(mi["w"]), int(mi["h"])
            if wi >= 500 and hi >= wi * 0.9 and not (mi["sidebars"] or mi["magenta"] or mi["badge"]):
                return [unique[idx]] + [u for j, u in enumerate(unique) if j != idx], mi
        return unique, m0
    except Exception:
        return unique, {}


# --------------------------------------------------------------------------
# 1. TokyoFigure brand-logo cover repair


def fix_tokyofigure_logos(s: _scrape, fetcher, rows: list[dict[str, str]]) -> set[str]:
    """Repair any TokyoFigure rows whose gallery[0] was a brand .png logo (like MAGI ARTS)."""
    redrawn: set[str] = set()
    for r in rows:
        if r["source"] != "TokyoFigure":
            continue
        gals = [u for u in (r.get("gallery") or "").split("|") if u]
        if r.get("image_url", "").lower().endswith(".png") and len(gals) >= 2:
            clean_gals = [u for u in gals if not u.lower().endswith(".png")]
            if clean_gals:
                _apply_images(s, fetcher, r, clean_gals, redrawn, "fixed-logo")
    return redrawn


# --------------------------------------------------------------------------
# 2. Missing / placeholder image backfill (HLJ, Sofmap, HPOI, etc.)


def _extract_prize_line(text: str) -> str:
    low = (text or "").lower()
    for canon, aliases in PRIZE_LINE_ALIASES:
        if any(a in low for a in aliases):
            return canon
    return ""


def _extract_ver_tokens(name: str) -> list[str]:
    m = re.search(r"[-~(（]\s*([^-~()（）]{2,40}?)\s*ver\.?\s*[-~)）]?", name or "", re.I)
    if not m:
        return []
    toks = [w for w in re.findall(r"[a-z0-9]{2,}", m.group(1).lower()) if w not in ("ver", "version", "the", "ai", "of", "and")]
    return list(dict.fromkeys(toks))


def _token_matches_blob(tok: str, blob: str) -> bool:
    for a in BILINGUAL_PRIZE_TOKENS.get(tok, (tok,)):
        if re.fullmatch(r"[a-z0-9]+", a) and len(a) <= 4:
            if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", blob):
                return True
        elif a in blob:
            return True
    return False


def _match_prize_title(row: dict[str, str], cand_title: str) -> bool:
    name = row.get("name", "")
    line = _extract_prize_line(name)
    cand_low = (cand_title or "").lower()
    if not line or _extract_prize_line(cand_low) != line:
        return False

    name_low = name.lower()
    ver_toks = _extract_ver_tokens(name)

    if "sakura miku" in name_low:
        if not ("sakura" in cand_low and "miku" in cand_low):
            return False
    else:
        base = re.sub(r"[-~(（][^-~()（）]*ver\.?[-~)）]?", " ", name_low, flags=re.I)
        for _, aliases in PRIZE_LINE_ALIASES:
            for a in aliases:
                base = base.replace(a, " ")
        char_toks = [w for w in re.findall(r"[a-z]{4,}", base) if w not in PRIZE_STOP_WORDS and w not in ver_toks]
        if not char_toks or not any(_token_matches_blob(t, cand_low) for t in char_toks):
            return False
        if "to love-ru" in name_low:
            char_keys = [k for k in ("nana", "yami", "mikan", "momo", "lala") if k in name_low]
            if char_keys and not all(_token_matches_blob(k, cand_low) for k in char_keys):
                return False

    if ver_toks:
        return all(_token_matches_blob(vt, cand_low) for vt in ver_toks)
    cand_ver = _extract_ver_tokens(cand_low)
    return not (cand_ver and not any(w in name_low for w in cand_ver))


def enrich_missing_images(s: _scrape, fetcher, rows: list[dict[str, str]], today: date,
                          max_lookups: int = 30, recheck_origin: bool = False) -> set[str]:
    """Backfill real product photos for recent items still using site placeholders."""
    targets = [
        r for r in sorted(rows, key=lambda x: x["first_seen"], reverse=True)
        if 0 <= s.age_days(r, today) <= 30
        and (s.is_placeholder_img_url(r.get("image_url", "")) or not r.get("thumb"))
    ]
    if not targets:
        return set()

    redrawn: set[str] = set()
    if recheck_origin:
        for row in targets:
            if row["source"] != "HLJ" or not s.is_placeholder_img_url(row.get("image_url", "")):
                continue
            try:
                it = s.Item(**{k: row.get(k, "") for k in s.CSV_FIELDS})
                s.SOURCE_BY_KEY["HLJ"].parse_detail(fetcher.text(it.url), it)
                if it.image_url and not s.is_placeholder_img_url(it.image_url):
                    gals = [u for u in (it.gallery or "").split("|") if u] or [it.image_url]
                    _apply_images(s, fetcher, row, gals, redrawn, "origin-backfill")
            except s.Blocked:
                break
            except Exception as exc:
                s.log(f"   origin-backfill {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

    donors_by_jan: dict[str, dict[str, str]] = {}
    prize_donors: list[dict[str, str]] = []
    for r in rows:
        if s.is_placeholder_img_url(r.get("image_url", "")) or s.is_censored_hpoi_row(r):
            continue
        if re.fullmatch(r"\d{12,14}", r.get("jan", "")):
            donors_by_jan.setdefault(r["jan"], r)
        if _extract_prize_line(f"{r.get('name', '')} {r.get('name_alt', '')}"):
            prize_donors.append(r)

    lookups = 0
    for row in targets:
        if not s.is_placeholder_img_url(row.get("image_url", "")) and row.get("thumb") and (s.ROOT / row["thumb"]).is_file():
            continue

        imgs, is_nsfw, via = [], False, ""
        jan = row.get("jan", "")

        if jan and jan in donors_by_jan:
            d = donors_by_jan[jan]
            imgs = [u for u in (d.get("gallery") or "").split("|") if u and not s.is_placeholder_img_url(u)] or [d["image_url"]]
            is_nsfw, via = bool(d.get("adult")), f"csv-jan({d['source']}:{d['id']})"

        if not imgs and _extract_prize_line(row.get("name", "")):
            r_maker = (row.get("maker") or "").lower()
            for d in prize_donors:
                if r_maker and r_maker not in (d.get("maker") or "").lower():
                    continue
                if _match_prize_title(row, f"{d.get('name', '')} {d.get('name_alt', '')}"):
                    imgs = [u for u in (d.get("gallery") or "").split("|") if u and not s.is_placeholder_img_url(u)] or [d["image_url"]]
                    via = f"csv-prize({d['source']}:{d['id']})"
                    break

        if not imgs and re.fullmatch(r"\d{12,14}", jan) and not jan.startswith("220") and lookups < max_lookups:
            lookups += 1
            try:
                prods = _shopify_suggest(fetcher, "solarisjapan.com", jan, limit=3)
                if prods and prods[0].get("handle"):
                    imgs, is_nsfw = _shopify_product_info(s, fetcher, "solarisjapan.com", prods[0]["handle"], row.get("maker", ""))
                    if imgs:
                        via = f"solaris-jan({jan})"
            except (s.Blocked, Exception) as exc:
                s.log(f"   missing-solaris-jan {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

        if not imgs and _extract_prize_line(row.get("name", "")) and lookups < max_lookups:
            line = _extract_prize_line(row.get("name", ""))
            ver_toks = _extract_ver_tokens(row.get("name", ""))
            name_low = row.get("name", "").lower()
            base = re.sub(r"[-~(（][^-~()（）]*ver\.?[-~)）]?", " ", name_low, flags=re.I)
            for _, aliases in PRIZE_LINE_ALIASES:
                for a in aliases:
                    base = base.replace(a, " ")
            q_parts = ["Sakura", "Miku"] if "sakura miku" in name_low else [
                w for w in re.findall(r"[a-z]{3,}", base) if w not in PRIZE_STOP_WORDS and w not in ver_toks
            ][:3]
            q_str = " ".join(dict.fromkeys(q_parts + (ver_toks[:2] if ver_toks else [line])))
            for host in ("solarisjapan.com", "ninoma.com"):
                if imgs or lookups >= max_lookups:
                    break
                lookups += 1
                try:
                    for p in _shopify_suggest(fetcher, host, q_str, limit=5):
                        ptitle = s.clean(p.get("title") or "")
                        pimg = s.norm_img_url(p.get("image") or (p.get("featured_image") or {}).get("url") or "")
                        if not pimg or s.is_placeholder_img_url(pimg) or not _match_prize_title(row, ptitle):
                            continue
                        handle = s.clean(p.get("handle") or "")
                        if not handle and p.get("url"):
                            m_h = re.search(r"/products/([^/?#]+)", p["url"])
                            handle = m_h.group(1) if m_h else ""
                        if handle:
                            cand, nsfw = _shopify_product_info(s, fetcher, host, handle, row.get("maker", ""))
                            if cand:
                                imgs, is_nsfw, via = cand, nsfw, f"{host}({ptitle[:28]})"
                                break
                        imgs, via = [pimg], f"{host}({ptitle[:28]})"
                        break
                except s.Blocked:
                    continue
                except Exception as exc:
                    s.log(f"   missing-{host} {row['source']} {row['id']}: {type(exc).__name__}: {exc}")

        if imgs:
            _apply_images(s, fetcher, row, imgs, redrawn, f"missing-backfill[{via}]", adult=is_nsfw)
        elif s.is_placeholder_img_url(row.get("image_url", "")) and row.get("thumb"):
            row["thumb"] = ""

    return redrawn


# --------------------------------------------------------------------------
# 3. Insight / Nikkan Shoujo official ape-insight.jp studio photos


def ape_insight_post_images(body: str) -> list[str]:
    """Extract full-resolution studio product JPGs from an ape-insight.jp post."""
    raw = re.findall(r"https?://ape-insight\.jp/wp-content/uploads/[^\"'\s<>]+?\.jpe?g", body or "", re.I)
    urls, seen = [], set()
    for u in raw:
        u = re.sub(r"-\d+x\d+(?=\.jpe?g$)", "", u.split("?", 1)[0], flags=re.I).replace("http://", "https://")
        fname = u.rsplit("/", 1)[-1].lower()
        if any(fname.startswith(p) for p in ("blog-", "header-", "size", "siro", "set.", "gallery_")):
            continue
        if u not in seen:
            seen.add(u)
            urls.append(u)

    def rank(u: str) -> tuple[int, int]:
        m = re.match(r"^(\d{3})(?:[-_.]|$)", u.rsplit("/", 1)[-1].lower())
        num = int(m.group(1)) if m else 999
        if 11 <= num <= 15:
            return (0, num)
        if num == 0:
            return (1, num)
        if 16 <= num <= 25:
            return (2, num)
        return (3 if num == 10 else 4, num)

    return sorted(urls, key=rank)


def enrich_insight_official(s: _scrape, fetcher, rows: list[dict[str, str]], today: date) -> set[str]:
    """Upgrade recent Insight / B'full FOTS / Nikkan Shoujo rows with official ape-insight.jp studio photos."""
    def is_insight_family(r: dict[str, str]) -> bool:
        m = (r.get("maker") or "").lower()
        return s.is_face_crop_maker(m, r.get("name", "")) or "b'full" in m or "fots" in m

    targets = [
        r for r in rows
        if is_insight_family(r)
        and "ape-insight.jp" not in (r.get("image_url") or "")
        and not s.is_uncensored_img_url(r.get("image_url", ""))
        and not s.has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')}")
        and not is_non_figure_goods(r)
        and 0 <= s.age_days(r, today) <= 30
    ]
    if not targets:
        return set()

    posts: list[tuple[str, str, list[str]]] = []
    try:
        root = ET.fromstring(fetcher.text(APE_INSIGHT_FEED).encode("utf-8"))
        ns = {"content": "http://purl.org/rss/1.0/modules/content/"}
        for item in root.findall("./channel/item"):
            title = s.clean(item.findtext("title"))
            link = s.clean(item.findtext("link"))
            if not link or "new-item_" not in link or re.search(r"new-item_20\d{2}-", link):
                continue
            if any(w in title.lower() for w in APE_INSIGHT_SKIP_WORDS):
                continue
            quoted = re.findall(r"「([^」]{2,24})」", title)
            if len(quoted) != 1:
                continue
            imgs = ape_insight_post_images(item.findtext("content:encoded", "", ns) or "")
            if imgs:
                slug = re.sub(r"^new-item_|_(?:1-\d+|2|garagekit.*)$", "", link.rstrip("/").rsplit("/", 1)[-1].lower())
                posts.append((quoted[0], slug, imgs))
    except (s.Blocked, ET.ParseError, Exception) as exc:
        s.log(f"   ape-insight feed skipped: {type(exc).__name__}: {exc}")

    def fold(text: str) -> str:
        return re.sub(r"[\s・･\-_'\"()（）\[\]]+", "", (text or "").lower())

    by_jan: dict[str, list[str]] = {}
    for r in rows:
        if "ape-insight.jp" in (r.get("image_url") or "") and re.fullmatch(r"\d{8,14}", r.get("jan", "")):
            by_jan.setdefault(r["jan"], [u for u in (r.get("gallery") or "").split("|") if u] or [r["image_url"]])

    matched_rows: list[tuple[dict[str, str], list[str]]] = []
    unmatched: list[dict[str, str]] = []
    for row in targets:
        blob = fold(f"{row.get('name_alt', '')} {row.get('name', '')} {row.get('character', '')}")
        imgs: list[str] = []
        for char_jp, slug, post_imgs in posts:
            c_key = fold(char_jp)
            s_toks = [t for t in re.findall(r"[a-z]{5,}", slug) if t not in ("nude", "garage", "parts")]
            if (len(c_key) >= 2 and c_key in blob) or (s_toks and any(tok in blob for tok in s_toks)):
                imgs = post_imgs
                break
        if imgs:
            matched_rows.append((row, imgs))
            if re.fullmatch(r"\d{8,14}", row.get("jan", "")):
                by_jan.setdefault(row["jan"], imgs)
        else:
            unmatched.append(row)

    wp_lookups, wp_cache = 0, {}
    jp_skip = {"肉感少女", "フィギュア", "スケール", "塗装済み", "完成品", "再販", "予約", "二次受注", "全裸", "邻家姐姐", "暴露狂"}
    for row in unmatched:
        if wp_lookups >= 8:
            break
        jp_chars = re.findall(r"[\u30a0-\u30ff]{3,}|[\u4e00-\u9fff]{2,6}", f"{row.get('character', '')} {row.get('name_alt', '')}")
        q_tok = next((t for t in jp_chars if t not in jp_skip), "")
        if not q_tok:
            continue
        if q_tok not in wp_cache:
            wp_lookups += 1
            found: list[str] = []
            try:
                raw = fetcher.text(f"https://ape-insight.jp/wp-json/wp/v2/posts?search={quote(q_tok)}&per_page=3")
                for wp in (json.loads(raw) if raw.strip().startswith("[") else []):
                    wslug = (wp.get("slug") or "").lower()
                    wtitle = s.clean(html_entities.unescape((wp.get("title") or {}).get("rendered") or ""))
                    if "new-item_" not in wslug or re.search(r"new-item_20\d{2}-", wslug) or s.has_minor_risk_hint(wtitle):
                        continue
                    cand = ape_insight_post_images((wp.get("content") or {}).get("rendered") or "")
                    if cand:
                        found = cand
                        break
            except Exception as exc:
                s.log(f"   ape-insight wp-json {q_tok}: {type(exc).__name__}: {exc}")
            wp_cache[q_tok] = found
        if wp_cache[q_tok]:
            matched_rows.append((row, wp_cache[q_tok]))
            if re.fullmatch(r"\d{8,14}", row.get("jan", "")):
                by_jan.setdefault(row["jan"], wp_cache[q_tok])

    matched_ids = {(r["source"], r["id"]) for r, _ in matched_rows}
    for row in targets:
        if (row["source"], row["id"]) not in matched_ids and row.get("jan") in by_jan:
            matched_rows.append((row, by_jan[row["jan"]]))

    redrawn: set[str] = set()
    for row, imgs in matched_rows:
        _apply_images(s, fetcher, row, imgs, redrawn, "uncensored")
    return redrawn


# --------------------------------------------------------------------------
# 4. HPOI cropped /gk/cover/ full-body replacement


def enrich_censored_hpoi(s: _scrape, fetcher, rows: list[dict[str, str]], today: date,
                         max_lookups: int = 15) -> set[str]:
    """Replace HPOI's cropped /gk/cover/ thumbnails on mature/cautious items with full-body photos."""
    donor_rank = ("Native", "GoodSmile", "KDcolle", "MegaHobby", "TokyoFigure",
                  "Solaris", "NinNinGame", "HobbyGenki", "Figuya", "Sofmap", "HLJ")
    donors_by_jan: dict[str, dict[str, str]] = {}
    for src in donor_rank:
        for r in rows:
            if r["source"] == src and re.fullmatch(r"\d{8,14}", r["jan"]) and not s.is_placeholder_img_url(r["image_url"]):
                if s.is_uncensored_img_url(r["image_url"]) or r["jan"] not in donors_by_jan:
                    donors_by_jan[r["jan"]] = r

    stop_tokens = {"scale", "figure", "statue", "ver", "version", "studio", "pvc", "abs", "resin",
                   "limited", "edition", "original", "model", "licensed", "bonus", "regular", "deluxe"}
    redrawn: set[str] = set()
    lookups = 0
    targets = [
        r for r in sorted(rows, key=lambda r: r["first_seen"], reverse=True)
        if s.is_censored_hpoi_row(r)
        and not s.has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')}")
        and 0 <= s.age_days(r, today) <= 30
    ]
    for row in targets:
        imgs: list[str] = []
        jan = row.get("jan", "")
        donor = donors_by_jan.get(jan) if jan else None
        if donor:
            imgs = [u for u in donor.get("gallery", "").split("|") if u] or ([donor["image_url"]] if donor["image_url"] else [])

        if not imgs and re.fullmatch(r"\d{12,14}", jan) and lookups < max_lookups:
            lookups += 1
            try:
                prods = _shopify_suggest(fetcher, "solarisjapan.com", jan, limit=3)
                if prods and prods[0].get("handle"):
                    imgs, _ = _shopify_product_info(s, fetcher, "solarisjapan.com", prods[0]["handle"], row.get("maker", ""))
            except (s.Blocked, Exception) as exc:
                s.log(f"   enrich Solaris {row['id']} ({jan}): {type(exc).__name__}: {exc}")

        if not imgs and lookups < max_lookups and row.get("maker"):
            maker_en = re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", row["maker"])
            title_tokens = [
                w.lower() for w in re.findall(r"[A-Za-z]{4,}", f"{row.get('name_alt', '')} {row.get('character', '')} {row.get('name', '')}")
                if w.lower() not in stop_tokens and w.lower() not in {m.lower() for m in maker_en}
            ]
            if maker_en and title_tokens:
                q_maker, scale = maker_en[0], row.get("scale", "")
                for host in ("mumujoytoyshop.com", "www.yesgk.com"):
                    if imgs or lookups >= max_lookups:
                        break
                    lookups += 1
                    try:
                        for p in _shopify_suggest(fetcher, host, q_maker, limit=5):
                            ptitle = (p.get("title") or "").lower()
                            if q_maker.lower() not in ptitle:
                                continue
                            if scale.startswith("1/") and re.search(r"1/\d+", ptitle) and scale not in ptitle:
                                continue
                            if any(tok in ptitle for tok in title_tokens):
                                imgs, _ = _shopify_product_info(s, fetcher, host, p["handle"], row["maker"])
                                if imgs:
                                    break
                    except (s.Blocked, Exception) as exc:
                        s.log(f"   enrich {host} {row['id']}: {type(exc).__name__}: {exc}")

                if not imgs and lookups < max_lookups:
                    lookups += 1
                    try:
                        for p in _topgk_search(fetcher, title_tokens[0], per_page=5):
                            ptitle = s.clean(html_entities.unescape(p.get("name") or "")).lower()
                            if q_maker.lower() not in ptitle:
                                continue
                            if scale.startswith("1/") and re.search(r"1/\d+", ptitle) and scale not in ptitle:
                                continue
                            if any(tok in ptitle for tok in title_tokens):
                                imgs = [s.norm_img_url(im.get("src", "")) for im in (p.get("images") or []) if isinstance(im, dict) and im.get("src")]
                                if imgs:
                                    break
                    except (s.Blocked, Exception) as exc:
                        s.log(f"   enrich topgkstore {row['id']}: {type(exc).__name__}: {exc}")

        if imgs:
            _apply_images(s, fetcher, row, imgs, redrawn, "full-body")
    return redrawn


# --------------------------------------------------------------------------
# 5. Adult uncensored full-body upgrade via topgkstore.com


def _maker_aliases(row: dict[str, str]) -> set[str]:
    raw = f"{row.get('maker', '')} {row.get('name', '')}".lower()
    out = {en for jp, en in MAKER_JP_EN.items() if jp in raw}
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
    blob = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", blob)
    blob = re.sub(r"\bby\s+[A-Za-z0-9_.\s-]{2,28}:", " ", blob, flags=re.I)
    maker_words = set(re.findall(r"[a-z0-9]{2,}", (row.get("maker") or "").lower()))
    out, seen = [], set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9'-]{3,}", blob):
        w = m.group(0).lower().strip("'-")
        if len(w) >= 4 and w not in ADULT_QUERY_STOP and w not in maker_words and w not in seen:
            seen.add(w)
            out.append(w)
    out.sort(key=lambda t: (-len(t), t))
    return out


def _variant_flags(text: str) -> set[str]:
    low = (text or "").lower()
    flags: set[str] = set()
    for key, pat in (
        ("futanari", r"futanari|ふたなり"),
        ("cow", r"\bcow\b|奶牛|牛柄|牛コス"),
        ("tan", r"\btan\b|tanned|suntan|日焼け|黑皮|小麦"),
        ("white", r"\bwhite\b"),
        ("black", r"\bblack\b"),
        ("dx", r"\bdeluxe\b|\bdx\b|豪华"),
    ):
        if re.search(pat, low):
            flags.add(key)
    return flags


def _match_wc_variation(prod: dict, vflags: set[str]) -> int | None:
    variations = prod.get("variations") or []
    if not variations or not vflags:
        return None
    val_sets = [
        (int(v["id"]), " ".join(str(a.get("value") or "") for a in (v.get("attributes") or [])).lower())
        for v in variations if v.get("id")
    ]
    all_blobs = " ".join(b for _, b in val_sets)
    for flag, pats in (
        ("cow", ("cow", "white")), ("white", ("white",)), ("black", ("black",)),
        ("tan", ("tan", "suntan", "brown")), ("futanari", ("futanari", "b-2")),
    ):
        if flag not in vflags:
            continue
        for pat in pats:
            if flag == "cow" and pat == "white" and "black" not in all_blobs:
                continue
            for vid, blob in val_sets:
                if pat in blob:
                    return vid
    return None


def _scale_compatible(row_scale: str, title: str) -> bool:
    m_r, m_t = re.search(r"1/(\d+(?:\.\d+)?)", row_scale or ""), re.search(r"1/(\d+(?:\.\d+)?)", title or "")
    return True if (not m_r or not m_t) else abs(float(m_r.group(1)) - float(m_t.group(1))) <= 0.6


def enrich_adult_uncensored(s: _scrape, fetcher, rows: list[dict[str, str]], today: date,
                            max_lookups: int = 45) -> set[str]:
    """Replace censored adult figure photos with clean full-body studio photos from topgkstore.com."""
    redrawn: set[str] = set()
    unc_by_jan = {
        r["jan"]: r for r in rows
        if re.fullmatch(r"\d{8,14}", r.get("jan", "")) and s.is_uncensored_img_url(r.get("image_url", ""))
    }

    candidates: list[dict[str, str]] = []
    for r in sorted(rows, key=lambda x: x["first_seen"], reverse=True):
        is_adult = (
            bool(r.get("adult"))
            or r.get("rating", "") in ("观感成熟", "观感谨慎", "观感谨慎+")
            or s.is_face_crop_maker(r.get("maker", ""), r.get("name", ""))
        )
        if (not is_adult or s.is_uncensored_img_url(r.get("image_url", ""))
                or not (0 <= s.age_days(r, today) <= 30) or is_non_figure_goods(r)
                or any(m in (r.get("maker") or "").lower() for m in MAINSTREAM_SKIP)
                or s.has_minor_risk_hint(f"{r.get('name', '')} {r.get('name_alt', '')} {r.get('character', '')}")):
            continue
        jan = r.get("jan", "")
        if jan and jan in unc_by_jan:
            donor = unc_by_jan[jan]
            imgs = [u for u in (donor.get("gallery") or "").split("|") if u] or [donor["image_url"]]
            _apply_images(s, fetcher, r, imgs, redrawn, "uncensored-jan")
            continue
        candidates.append(r)

    if not candidates:
        return redrawn

    groups: list[list[dict[str, str]]] = []
    by_gkey: dict[str, list[dict[str, str]]] = {}
    for r in candidates:
        toks = _distinctive_tokens(r)
        vflags = sorted(_variant_flags(f"{r.get('name', '')} {r.get('name_alt', '')}"))
        jan = r.get("jan", "")
        gkey = f"jan:{jan}" if re.fullmatch(r"\d{12,14}", jan) else (f"tok:{toks[0]}|{'+'.join(vflags)}" if toks else "")
        if not gkey:
            continue
        if gkey not in by_gkey:
            by_gkey[gkey] = []
            groups.append(by_gkey[gkey])
        by_gkey[gkey].append(r)

    query_cache: dict[str, list[dict]] = {}
    lookups = 0
    for grp in groups:
        if lookups >= max_lookups:
            break
        all_toks, all_makers, all_vflags, scale_hint = [], set(), set(), ""
        for r in grp:
            for t in _distinctive_tokens(r):
                if t not in all_toks:
                    all_toks.append(t)
            all_makers |= _maker_aliases(r)
            all_vflags |= _variant_flags(f"{r.get('name', '')} {r.get('name_alt', '')}")
            m_ns = re.search(r"1/\d+(?:\.\d+)?", r.get("name", ""))
            if m_ns and ("." in m_ns.group(0) or not scale_hint):
                scale_hint = m_ns.group(0)
            elif not scale_hint and r.get("scale"):
                scale_hint = r["scale"]
        if not all_toks or not all_makers:
            continue

        best_imgs: list[str] = []
        for q_tok in all_toks[:2]:
            if q_tok not in query_cache:
                if lookups >= max_lookups:
                    break
                lookups += 1
                try:
                    query_cache[q_tok] = _topgk_search(fetcher, q_tok, per_page=8)
                except s.Blocked:
                    return redrawn
                except Exception as exc:
                    s.log(f"   topgkstore search {q_tok}: {type(exc).__name__}: {exc}")
                    query_cache[q_tok] = []

            scored = []
            for p in query_cache.get(q_tok) or []:
                ptitle_raw = s.clean(html_entities.unescape(p.get("name") or ""))
                ptitle = ptitle_raw.lower()
                if s.has_minor_risk_hint(ptitle_raw) or not _scale_compatible(scale_hint, ptitle):
                    continue
                tok_hits = [t for t in all_toks if t in ptitle]
                if not tok_hits or not any(m in ptitle for m in all_makers):
                    continue
                p_vflags = _variant_flags(ptitle)
                var_id = _match_wc_variation(p, all_vflags)
                if any(f in all_vflags and f not in p_vflags and not var_id for f in ("white", "black", "cow", "tan", "futanari")):
                    continue
                if "futanari" not in all_vflags and "futanari" in p_vflags and "/" not in ptitle_raw:
                    continue
                imgs = [
                    s.norm_img_url(im.get("src", ""))
                    for im in (p.get("images") or [])
                    if isinstance(im, dict) and im.get("src") and not im.get("src", "").lower().endswith(".avif")
                ]
                if not imgs:
                    continue
                score = 10 + len(tok_hits) * 4 + (3 if (all_vflags & p_vflags) or var_id else 0) + (2 if len(imgs) >= 4 else 0)
                # Prefer newer upload paths (e.g. 2026/12 clean galleries over older watermarked uploads)
                if "/2026/12/" in imgs[0] or "/2026/11/" in imgs[0]:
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
                            s.norm_img_url(im.get("src", ""))
                            for im in (vprod.get("images") or [])
                            if isinstance(im, dict) and im.get("src") and not im.get("src", "").lower().endswith(".avif")
                        ]
                        if vimgs:
                            cand_imgs = vimgs + [u for u in cand_imgs if u not in vimgs]
                    except Exception:
                        pass
                best_imgs = cand_imgs
                s.log(f"   topgk-match [{q_tok}] -> {matched_title[:52]} ({len(best_imgs)} imgs{f', var={var_id}' if var_id else ''})")
                break

        if not best_imgs:
            continue

        lead_imgs, meta = _pick_fullbody_lead(fetcher, list(best_imgs))
        # Reject leads that are still badged, magenta-censored, or white-sidebar squares
        if meta.get("sidebars") or meta.get("magenta") or meta.get("badge"):
            continue
        # Never overwrite a clean native-web.jp official portrait with a square 800x800 retail crop (e.g. asleep.#2)
        w_lead, h_lead = int(meta.get("w") or 0), int(meta.get("h") or 0)
        is_square = w_lead > 0 and h_lead > 0 and 0.95 <= (w_lead / h_lead) <= 1.05
        if is_square and any("native-web.jp" in (r.get("image_url") or "") for r in grp):
            continue

        for r in grp:
            _apply_images(s, fetcher, r, lead_imgs, redrawn, "uncensored-adult")

    return redrawn


# --------------------------------------------------------------------------
# Unified pipeline entry point


def run_all(s: _scrape, fetcher, rows: list[dict[str, str]], today: date, recheck_origin: bool = False) -> set[str]:
    return (
        fix_tokyofigure_logos(s, fetcher, rows)
        | enrich_missing_images(s, fetcher, rows, today, recheck_origin=recheck_origin)
        | enrich_insight_official(s, fetcher, rows, today)
        | enrich_censored_hpoi(s, fetcher, rows, today)
        | enrich_adult_uncensored(s, fetcher, rows, today)
    )
