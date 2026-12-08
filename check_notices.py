import json
import os
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

STATE_FILE = Path("seen_ids.json")
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]
LOSTARK_API_KEY = os.getenv("LOSTARK_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

ENABLED_GAMES = ["로스트아크", "마비노기 모바일"]
KEYWORDS = ["점검", "업데이트", "완료"]  # 전체 공지를 받으려면 [] 로 변경

ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def fetch_lostark_notices() -> list[dict]:
    if not LOSTARK_API_KEY:
        return []
    url = "https://developer-lostark.game.onstove.com/news/notices"
    headers = {"accept": "application/json", "authorization": f"bearer {LOSTARK_API_KEY}"}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        return [
            {
                "id": item.get("Link", item.get("Title")),
                "title": item.get("Title", "제목 없음"),
                "url": item.get("Link", "https://lostark.game.onstove.com/News/Notice/List"),
                "category": item.get("Type", "공지"),
            }
            for item in resp.json()[:10]
        ]
    except Exception as e:
        print(f"[로스트아크] 조회 오류: {e}")
        return []


def extract_threads_from_json(obj, found: list[dict]) -> None:
    if isinstance(obj, dict):
        tid = obj.get("threadId") or obj.get("ThreadId") or obj.get("articleId")
        title = obj.get("title") or obj.get("Title") or obj.get("subject")
        if tid and title and isinstance(title, str):
            found.append({"tid": str(tid), "title": title.strip()})
        for v in obj.values():
            extract_threads_from_json(v, found)
    elif isinstance(obj, list):
        for item in obj:
            extract_threads_from_json(item, found)


def fetch_mabinogi_mobile_notices() -> list[dict]:
    base_url = "https://mabinogimobile.nexon.com"
    json_threads: list[dict] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )

            def on_response(resp):
                if "json" in resp.headers.get("content-type", ""):
                    try:
                        extract_threads_from_json(resp.json(), json_threads)
                    except Exception:
                        pass

            page.on("response", on_response)
            page.goto(f"{base_url}/News/Notice", wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(3000)
            final_url = page.url
            page_title = page.title()
            html = page.content()
            browser.close()

        results, seen_ids = [], set()

        for t in json_threads:
            full_url = f"{base_url}/News/Notice/{t['tid']}"
            if full_url in seen_ids:
                continue
            seen_ids.add(full_url)
            title = t["title"]
            category = "점검" if "점검" in title else ("업데이트" if "업데이트" in title else "공지")
            results.append({"id": full_url, "title": title, "url": full_url, "category": category})
            if len(results) >= 10:
                return results

        soup = BeautifulSoup(html, "html.parser")

        for el in soup.select("[data-threadid], [data-thread-id]"):
            tid = el.get("data-threadid") or el.get("data-thread-id")
            if not tid:
                continue
            full_url = f"{base_url}/News/Notice/{tid}"
            if full_url in seen_ids:
                continue
            title = " ".join(el.get_text(" ", strip=True).split())
            if not title or len(title) < 4:
                continue
            seen_ids.add(full_url)
            category = "점검" if "점검" in title else ("업데이트" if "업데이트" in title else "공지")
            results.append({"id": full_url, "title": title, "url": full_url, "category": category})
            if len(results) >= 10:
                return results

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/news/notice/" not in href.lower():
                continue
            if "?" in href and "headlineId" not in href:
                continue
            full_url = href if href.startswith("http") else f"{base_url}{href}"
            if full_url in seen_ids:
                continue
            title = " ".join(a.get_text(" ", strip=True).split())
            if not title or len(title) < 4:
                continue
            seen_ids.add(full_url)
            category = "점검" if "점검" in title else ("업데이트" if "업데이트" in title else "공지")
            results.append({"id": full_url, "title": title, "url": full_url, "category": category})
            if len(results) >= 10:
                return results

        if not results:
            body_preview = " ".join(soup.get_text(" ", strip=True).split())[:300]
            print(f"[마비노기 모바일 디버그] 최종 URL: {final_url}")
            print(f"[마비노기 모바일 디버그] 페이지 제목: {page_title}")
            print(f"[마비노기 모바일 디버그] 본문 일부: {body_preview}")
        return results
    except Exception as e:
        print(f"[마비노기 모바일] 조회 오류: {e}")
        return []


GAME_FETCHERS = {
    "로스트아크": fetch_lostark_notices,
    "마비노기 모바일": fetch_mabinogi_mobile_notices,
}


def get_page_html(url: str) -> str:
    if "nexon.com" in url:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()
            page.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page.goto(url, wait_until="networkidle", timeout=25000)
            page.wait_for_timeout(1500)
            html = page.content()
            browser.close()
            return html
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    resp.raise_for_status()
    return resp.text


def summarize_notice(url: str) -> tuple[str, str]:
    try:
        html = get_page_html(url)
        soup = BeautifulSoup(html, "html.parser")
        body = (
            soup.select_one(".fr-view")
            or soup.select_one(".board_view")
            or soup.select_one("article")
            or soup.body
        )
        if not body:
            return "", ""

        lines = [
            " ".join(line.split())
            for line in body.get_text("\n").splitlines()
            if len(line.strip()) > 3
        ]
        if not lines:
            return "", ""

        if ai_client:
            raw_text = "\n".join(lines)[:3000]
            prompt = (
                "다음 게임 공식 공지사항에서 인사말이나 상투적 문구는 모두 제외하고, "
                "유저에게 꼭 필요한 정보(점검 시간, 서버 오픈 여부, 주요 업데이트/보상 내용)만 추려 "
                "아래 JSON 형식으로만 답해줘.\n"
                '{"summary": "40자 이내의 한 줄 핵심 요약", '
                '"detail": "점검 시간·대상·주요 변경점을 3줄 이내로 간결하게 정리 (180자 이내)"}'
                f"\n\n[공지 본문]\n{raw_text}"
            )
            try:
                res = ai_client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json"
                    ),
                )
                parsed = json.loads(res.text)
                return parsed.get("summary", ""), parsed.get("detail", "")
            except Exception:
                pass

        ignore = ("안녕하세요", "모험가 여러분", "밀레시안 여러분", "감사합니다", "고맙습니다")
        filtered = [l for l in lines if not any(w in l for w in ignore)] or lines
        detail = " / ".join(filtered[1:5])[:180]
        return filtered[0][:80], detail
    except Exception:
        return "", ""


def pick_color(title: str, category: str) -> int:
    text = f"{category} {title}"
    if "완료" in text:
        return 0x2ECC71
    if "점검" in text:
        return 0xE67E22
    if "업데이트" in text or "패치" in text:
        return 0x3498DB
    return 0x95A5A6


def send_webhook(game_name: str, item: dict, one_line: str, detail: str) -> None:
    desc = f"분류: **{item['category']}**"
    if one_line:
        desc += f" · {one_line}"

    embed = {
        "title": f"[{game_name}] {item['title']}",
        "url": item["url"],
        "description": desc,
        "color": pick_color(item["title"], item["category"]),
    }
    if detail:
        embed["fields"] = [
            {"name": "상세 내용 (클릭해서 보기)", "value": f"||{detail}||", "inline": False}
        ]

    for url in WEBHOOK_URL.split(","):
        url = url.strip()
        if url:
            requests.post(url, json={"embeds": [embed]}, timeout=10)


def main() -> None:
    state = load_state()
    changed = False

    for game_name in ENABLED_GAMES:
        fetcher = GAME_FETCHERS.get(game_name)
        if not fetcher:
            continue

        notices = fetcher()
        print(f"[{game_name}] 수집된 글 수: {len(notices)}")
        if not notices:
            continue

        known_ids = state.get(game_name, [])
        if not known_ids:
            state[game_name] = [n["id"] for n in notices]
            changed = True
            continue

        new_items = [n for n in reversed(notices) if n["id"] not in known_ids]
        for item in new_items:
            known_ids.append(item["id"])
            if KEYWORDS and not any(
                kw in item["title"] or kw in item["category"] for kw in KEYWORDS
            ):
                continue

            one_line, detail = summarize_notice(item["url"])
            send_webhook(game_name, item, one_line, detail)

        if new_items:
            state[game_name] = known_ids[-50:]
            changed = True

    if changed:
        save_state(state)


if __name__ == "__main__":
    main()
