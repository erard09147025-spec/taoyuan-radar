"""桃園二手／贈送撿漏雷達 (支援 GitHub Actions 雲端排程與本機雙模式)。

自動掃描 PTT 桃園相關買賣與贈送版面，進入文章內文萃取「價格」與「面交地點」，
並將「免費贈送」與「二手買賣」分流推播至 Telegram 對應的話題。
"""

import argparse
import html
import json
import os
import re
from pathlib import Path
import httpx

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

BSSTUDIO_DIR = Path(r"C:\Users\pc679\Projects\bsstudio-agents")
ENV_FILE = BSSTUDIO_DIR / ".env"
TOPICS_FILE = BSSTUDIO_DIR / "topics.json"
SEEN_FILE = Path(__file__).parent / "seen_urls.json"

# 桃園地區關鍵字
TAOYUAN_KEYWORDS = (
    "桃園", "中壢", "八德", "平鎮", "蘆竹", "南崁",
    "龜山", "楊梅", "龍潭", "大溪", "大園", "觀音",
    "新屋", "復興", "藝文", "青埔", "內壢", "林口長庚",
)

# 要掃描的 PTT 公開版面設定
BOARDS = [
    {"board": "Taoyuan", "label": "桃園板", "require_location": False, "include_tags": ("買賣", "交易", "贈送", "出清"), "pages": 2},
    {"board": "Give", "label": "贈送板", "require_location": True, "include_tags": (), "pages": 1},
    {"board": "HardwareSale", "label": "硬體板", "require_location": True, "include_tags": (), "pages": 1},
    {"board": "MacShop", "label": "蘋果板", "require_location": True, "include_tags": (), "pages": 1},
    {"board": "mobilesales", "label": "手機板", "require_location": True, "include_tags": (), "pages": 1},
    {"board": "nb-shopping", "label": "筆電板", "require_location": True, "include_tags": (), "pages": 1},
]

EXCLUDE_PATTERNS = ("公告", "版規", "徵求", "徵 ", "[徵]", "已售", "已送出", "刪除", "售出", "洽中")

PTT_BASE = "https://www.ptt.cc"
ENTRY_RE = re.compile(
    r'<div class="r-ent">.*?<div class="title">\s*(.*?)\s*</div>.*?'
    r'<div class="meta">.*?<div class="author">(.*?)</div>.*?'
    r'<div class="date">\s*(.*?)\s*</div>',
    re.S,
)
LINK_RE = re.compile(r'<a href="([^"]+)">(.*?)</a>', re.S)

PRICE_PATTERNS = [
    re.compile(r"(?:欲售價格|商品價格|售價|價格|金額|欲售|價錢|直購)\s*[：:＝=]\s*(?:NT\$?|NTD|\$)?\s*([\d,]+(?:\s*[kK])?\s*(?:元|塊)?)", re.I),
    re.compile(r"(?:NT\$|NTD|\$)\s*([\d,]+)", re.I),
    re.compile(r"(?:^|\s)([\d,]{2,7})\s*(?:元|塊)(?:\s|$|。|，)", re.M),
]
LOCATION_FIELD_RE = re.compile(
    r"(?:交易地點|面交地點|取貨地點|自取地點|地點|面交)\s*[：:＝=]?\s*([^\n\r]{2,28})"
)


def fetch_board_posts(client: httpx.Client, board: str, pages: int = 1) -> list[dict]:
    """抓取指定 PTT 版面最新幾頁的文章列表。"""
    posts: list[dict] = []
    next_url = f"{PTT_BASE}/bbs/{board}/index.html"

    for _ in range(pages):
        resp = client.get(next_url, timeout=15.0)
        resp.raise_for_status()
        body = resp.text

        for title_html, author, date_str in ENTRY_RE.findall(body):
            m = LINK_RE.search(title_html)
            if not m:
                continue
            href, raw_title = m.group(1), html.unescape(m.group(2)).strip()
            posts.append({
                "board": board,
                "title": raw_title,
                "url": f"{PTT_BASE}{href}",
                "author": author.strip(),
                "date": date_str.strip(),
            })

        prev_match = re.search(r'<a class="btn wide" href="([^"]+)">&lsaquo; 上頁</a>', body)
        if not prev_match:
            break
        next_url = f"{PTT_BASE}{prev_match.group(1)}"

    return posts


def extract_main_text(article_html: str) -> str:
    """從 PTT 文章 HTML 萃取乾淨的本文（移除標頭、推文與簽名檔）。"""
    start = article_html.find('<div id="main-content"')
    if start == -1:
        return ""
    content = article_html[start:]

    for marker in ('<span class="f2">※ 發信站:', '<div class="push">'):
        idx = content.find(marker)
        if idx != -1:
            content = content[:idx]

    content = re.sub(r'<div class="article-metaline[^"]*">.*?</div>', "", content, flags=re.S)
    content = re.sub(r"<br\s*/?>", "\n", content, flags=re.I)
    content = re.sub(r"<[^>]+>", "", content)
    content = html.unescape(content)
    content = re.split(r"\n--\s*\n", content, maxsplit=1)[0]
    return content.strip()


def parse_price(title: str, body: str, is_free: bool) -> str:
    """從標題或內文解析價格。"""
    if is_free:
        return "免費贈送"

    text = f"{title}\n{body}"
    for pattern in PRICE_PATTERNS:
        m = pattern.search(text)
        if m:
            raw = m.group(1).strip().rstrip("元塊")
            if raw:
                return f"${raw}"
    return "見內文"


def parse_location(title: str, body: str) -> str:
    """從標題或內文解析面交／取貨地點。"""
    m = LOCATION_FIELD_RE.search(body)
    if m:
        loc = m.group(1).strip(" 。，,()[]")
        if loc and "詳見" not in loc:
            return loc[:20] + ("…" if len(loc) > 20 else "")

    combined = f"{title} {body}"
    found_kws = [kw for kw in TAOYUAN_KEYWORDS if kw in combined]
    if found_kws:
        return "／".join(dict.fromkeys(found_kws[:2]))
    return "桃園（詳內文）"


def enrich_post_detail(client: httpx.Client, post: dict, cfg: dict) -> dict | None:
    """抓取內文並解析價格與地點，同時檢查是否符合桃園地區條件。"""
    try:
        resp = client.get(post["url"], timeout=15.0)
        resp.raise_for_status()
    except Exception:
        return None

    body = extract_main_text(resp.text)
    if not body:
        return None

    combined = f"{post['title']}\n{body}"
    if cfg["require_location"] and not any(kw in combined for kw in TAOYUAN_KEYWORDS):
        return None

    is_free = cfg["board"] == "Give" or "贈送" in post["title"] or "[贈]" in post["title"]
    post["is_free"] = is_free
    post["label"] = cfg["label"]
    post["price"] = parse_price(post["title"], body, is_free)
    post["location"] = parse_location(post["title"], body)
    return post


def is_candidate_title(post: dict, cfg: dict) -> bool:
    """先用標題做第一層快速過濾，減少不必要的內文請求。"""
    title = post["title"]
    if any(ex in title for ex in EXCLUDE_PATTERNS):
        return False

    include_tags = cfg["include_tags"]
    if include_tags and not any(tag in title for tag in include_tags):
        return False

    return True


def load_seen() -> set[str]:
    if not SEEN_FILE.exists():
        return set()
    try:
        return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def save_seen(seen: set[str]) -> None:
    recent = sorted(seen)[-800:]
    SEEN_FILE.write_text(json.dumps(recent, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_optional_int(val: str | None) -> int | None:
    if not val:
        return None
    val = val.strip().lower()
    if val in ("", "null", "none"):
        return None
    return int(val)


def load_telegram_target(topic_name: str, is_free: bool) -> tuple[str, int | str, int | None] | None:
    """優先讀取雲端環境變數；若無則退回本機 bsstudio-agents 設定。"""
    if load_dotenv and ENV_FILE.exists():
        load_dotenv(ENV_FILE)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    env_chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if token and env_chat_id:
        env_thread = os.getenv("TG_FREE_THREAD_ID" if is_free else "TG_SALE_THREAD_ID")
        return token, env_chat_id, _parse_optional_int(env_thread)

    if not token or not TOPICS_FILE.exists():
        return None

    topics = json.loads(TOPICS_FILE.read_text(encoding="utf-8"))
    info = topics.get(topic_name.strip().lower())
    if not info:
        return None
    return token, info["chat_id"], info.get("thread_id")


def format_items_html(header: str, items: list[dict]) -> str:
    """格式化單一話題的推播訊息。"""
    lines = [f"{header}\n"]
    for idx, item in enumerate(items, start=1):
        safe_title = html.escape(item["title"])
        safe_price = html.escape(item["price"])
        safe_loc = html.escape(item["location"])
        icon = "🎁" if item["is_free"] else "💰"
        lines.append(
            f"{idx}. [{item['label']}] <a href=\"{item['url']}\">{safe_title}</a>\n"
            f"   {icon} <b>{safe_price}</b> ｜ 📍 {safe_loc} ({item['date']})"
        )
    return "\n".join(lines)


def send_telegram(token: str, chat_id: int | str, thread_id: int | None, text: str) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if thread_id is not None:
        payload["message_thread_id"] = thread_id

    resp = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json=payload,
        timeout=15.0,
    )
    resp.raise_for_status()


def push_category(topic_name: str, fallback_topic: str, header: str, items: list[dict], is_free: bool) -> bool:
    """推播至指定話題；若該話題尚未綁定則退回預設話題。"""
    if not items:
        return True

    target = load_telegram_target(topic_name, is_free=is_free)
    used_topic = topic_name
    if target is None and fallback_topic and fallback_topic != topic_name:
        print(f"[提示] 尚未設定話題「{topic_name}」，暫時推播至「{fallback_topic}」")
        target = load_telegram_target(fallback_topic, is_free=False)
        used_topic = fallback_topic

    if target is None:
        print(f"[錯誤] 找不到推播目標設定（請檢查環境變數或 topics.json）。")
        return False

    token, chat_id, thread_id = target
    msg = format_items_html(header, items)
    send_telegram(token, chat_id, thread_id, msg)
    print(f"已成功推播 {len(items)} 筆到 Telegram 話題「{used_topic}」！")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="桃園 PTT 二手／贈送撿漏雷達")
    parser.add_argument("--sale-topic", default="撿漏雷達", help="二手買賣推播話題名稱")
    parser.add_argument("--free-topic", default="免費贈送", help="免費贈送獨立話題名稱")
    parser.add_argument("--limit", type=int, default=12, help="單次最多處理筆數")
    parser.add_argument("--dry-run", action="store_true", help="只印出結果，不發送 Telegram 也不寫入已讀")
    parser.add_argument("--ignore-seen", action="store_true", help="測試用：忽略已讀紀錄")
    args = parser.parse_args()

    seen = set() if args.ignore_seen else load_seen()
    candidates: list[tuple[dict, dict]] = []
    seen_urls_run: set[str] = set()

    headers = {"User-Agent": "Mozilla/5.0 (compatible; TaoyuanRadar/0.3)"}
    cookies = {"over18": "1"}

    with httpx.Client(headers=headers, cookies=cookies, follow_redirects=True) as client:
        for cfg in BOARDS:
            try:
                posts = fetch_board_posts(client, cfg["board"], pages=cfg["pages"])
            except Exception as exc:
                print(f"[警告] 抓取 {cfg['board']} 失敗: {exc}")
                continue

            for post in posts:
                url = post["url"]
                if url in seen or url in seen_urls_run:
                    continue
                if is_candidate_title(post, cfg):
                    seen_urls_run.add(url)
                    candidates.append((post, cfg))

        enriched: list[dict] = []
        for post, cfg in candidates:
            if len(enriched) >= args.limit:
                break
            detail = enrich_post_detail(client, post, cfg)
            if detail:
                enriched.append(detail)

    if not enriched:
        print("本次掃描沒有新的符合條件文章。")
        return

    free_items = [x for x in enriched if x["is_free"]]
    sale_items = [x for x in enriched if not x["is_free"]]

    print(f"共解析 {len(enriched)} 筆（免費贈送 {len(free_items)} 筆／二手買賣 {len(sale_items)} 筆）：")
    for item in enriched:
        kind = "贈送" if item["is_free"] else "買賣"
        print(f"- [{kind}][{item['label']}] {item['title']} | 價格: {item['price']} | 地點: {item['location']}")

    if args.dry_run:
        print("\n[dry-run 模式] 未發送 Telegram 推播。")
        return

    ok_free = push_category(args.free_topic, args.sale_topic, "🎁 <b>桃園免費贈送｜即時快報</b>", free_items, is_free=True)
    ok_sale = push_category(args.sale_topic, args.sale_topic, "📡 <b>桃園二手撿漏｜價格與地點整理</b>", sale_items, is_free=False)

    if ok_free and ok_sale and not args.ignore_seen:
        seen.update(item["url"] for item in enriched)
        save_seen(seen)


if __name__ == "__main__":
    main()
