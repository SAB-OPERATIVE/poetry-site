import base64
import html
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "").strip()
if not GITHUB_REPO:
    owner = os.getenv("VERCEL_GIT_REPO_OWNER", "").strip()
    slug = os.getenv("VERCEL_GIT_REPO_SLUG", "").strip()
    if owner and slug:
        GITHUB_REPO = f"{owner}/{slug}"

ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "").strip().lstrip("@")
SITE_TITLE = os.getenv("SITE_TITLE", "Блокнот сумасшедшего").strip()
SITE_SUBTITLE = os.getenv("SITE_SUBTITLE", "Стихи и заметки из Telegram-канала").strip()
DATA_FILE = "poems.json"

app = FastAPI(title=SITE_TITLE)


def github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


async def load_poems_from_github() -> tuple[list[dict[str, Any]], Optional[str]]:
    if not GITHUB_REPO:
        return [], None
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{DATA_FILE}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=github_headers())
        if resp.status_code == 404:
            return [], None
        resp.raise_for_status()
        payload = resp.json()
        raw_b64 = payload.get("content", "")
        decoded = base64.b64decode(raw_b64).decode("utf-8") if raw_b64 else "[]"
        poems = json.loads(decoded) if decoded.strip() else []
        return poems, payload.get("sha")


async def save_poems_to_github(poems: list[dict[str, Any]], sha: Optional[str]) -> None:
    if not GITHUB_REPO or not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_REPO or GITHUB_TOKEN is not configured")
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{DATA_FILE}"
    content_str = json.dumps(poems, ensure_ascii=False, indent=2)
    encoded = base64.b64encode(content_str.encode("utf-8")).decode("ascii")
    body: dict[str, Any] = {
        "message": "Update poems.json from Telegram bot",
        "content": encoded,
    }
    if sha:
        body["sha"] = sha
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.put(url, headers=github_headers(), json=body)
        resp.raise_for_status()


def extract_title_and_body(raw_text: str) -> tuple[str, str]:
    lines = [line.rstrip() for line in raw_text.strip().splitlines()]
    first_non_empty = next((line.strip() for line in lines if line.strip()), "Без названия")
    if first_non_empty.startswith("#") and len(first_non_empty) > 1:
        title = first_non_empty.lstrip("#").strip()
    else:
        title = first_non_empty[:80] + ("..." if len(first_non_empty) > 80 else "")
    return title, raw_text.strip()


async def send_tg_message(chat_id: int, text: str) -> None:
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            await client.post(url, json={"chat_id": chat_id, "text": text})
        except Exception:
            pass


async def upsert_poem_in_github(
    tg_chat_id: int,
    tg_message_id: int,
    raw_text: str,
    unix_ts: Optional[int] = None,
) -> tuple[int, bool]:
    poems, sha = await load_poems_from_github()
    title, body = extract_title_and_body(raw_text)
    dt = (
        datetime.fromtimestamp(unix_ts, tz=timezone.utc)
        if unix_ts
        else datetime.now(tz=timezone.utc)
    )
    iso_time = dt.strftime("%Y-%m-%d %H:%M UTC")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    for p in poems:
        if p.get("tg_chat_id") == tg_chat_id and p.get("tg_message_id") == tg_message_id:
            p["title"] = title
            p["body"] = body
            p["updated_at"] = now_iso
            await save_poems_to_github(poems, sha)
            return int(p["id"]), False

    next_id = max((int(p.get("id", 0)) for p in poems), default=0) + 1
    poems.append(
        {
            "id": next_id,
            "tg_chat_id": tg_chat_id,
            "tg_message_id": tg_message_id,
            "title": title,
            "body": body,
            "published_at": iso_time,
            "updated_at": None,
        }
    )
    await save_poems_to_github(poems, sha)
    return next_id, True


@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    update = await request.json()

    # 1. Channel post or edit
    post = update.get("channel_post") or update.get("edited_channel_post")
    if post:
        chat = post.get("chat", {})
        chat_id = chat.get("id")
        chat_username = (chat.get("username") or "").lstrip("@")
        if CHANNEL_USERNAME and chat_username.lower() != CHANNEL_USERNAME.lower():
            return {"ok": True}
        text = post.get("text") or post.get("caption")
        if text and chat_id:
            await upsert_poem_in_github(
                tg_chat_id=chat_id,
                tg_message_id=post["message_id"],
                raw_text=text,
                unix_ts=post.get("date"),
            )
        return {"ok": True}

    # 2. Private message or forwarded post
    msg = update.get("message")
    if not msg:
        return {"ok": True}
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return {"ok": True}

    chat_id = chat.get("id")
    sender_id = str(msg.get("from", {}).get("id", ""))
    if ADMIN_USER_ID and sender_id != ADMIN_USER_ID:
        await send_tg_message(chat_id, "Доступ закрыт: бот принимает стихи только от владельца.")
        return {"ok": True}

    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        await send_tg_message(chat_id, "Пришлите текст стихотворения или перешлите пост из канала.")
        return {"ok": True}

    if text.startswith("/start") or text.startswith("/help"):
        await send_tg_message(
            chat_id,
            "Бот подключён к сайту!\n\n"
            "• Добавьте меня администратором в ваш канал — новые посты будут появляться на сайте сами.\n"
            "• Перешлите старый пост сюда в личку — я сразу добавлю его на сайт.\n"
            "• /stats — сколько стихов на сайте\n"
            "• /delete <id> — удалить стих по номеру",
        )
        return {"ok": True}

    if text.startswith("/stats"):
        poems, _ = await load_poems_from_github()
        await send_tg_message(chat_id, f"Сейчас на сайте стихов: {len(poems)}.")
        return {"ok": True}

    if text.startswith("/delete"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].isdigit():
            await send_tg_message(chat_id, "Использование: /delete <id>")
            return {"ok": True}
        target_id = int(parts[1])
        poems, sha = await load_poems_from_github()
        new_poems = [p for p in poems if int(p.get("id", -1)) != target_id]
        if len(new_poems) == len(poems):
            await send_tg_message(chat_id, f"Стих #{target_id} не найден.")
        else:
            await save_poems_to_github(new_poems, sha)
            await send_tg_message(chat_id, f"Стих #{target_id} удалён с сайта.")
        return {"ok": True}

    poem_id, created = await upsert_poem_in_github(
        tg_chat_id=chat_id,
        tg_message_id=msg["message_id"],
        raw_text=text,
        unix_ts=msg.get("forward_date") or msg.get("date"),
    )
    status = "опубликован" if created else "обновлён"
    await send_tg_message(chat_id, f"Готово! Стих #{poem_id} {status} на сайте.")
    return {"ok": True}


@app.get("/setup")
async def setup_webhook(request: Request):
    if not BOT_TOKEN:
        raise HTTPException(status_code=400, detail="Переменная BOT_TOKEN не задана")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if not host:
        raise HTTPException(status_code=400, detail="Не удалось определить домен сайта")
    webhook_url = f"https://{host}/api/webhook"
    tg_url = f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            tg_url,
            json={
                "url": webhook_url,
                "allowed_updates": ["message", "channel_post", "edited_channel_post"],
            },
        )
        data = resp.json()
    return {
        "webhook_url": webhook_url,
        "github_repo": GITHUB_REPO,
        "telegram_response": data,
    }


def render_page(poems: list[dict[str, Any]], single: bool = False) -> str:
    cards_html = []
    for p in poems:
        safe_title = html.escape(str(p.get("title", "")))
        safe_body = html.escape(str(p.get("body", "")))
        safe_date = html.escape(str(p.get("published_at", "")))
        pid = p.get("id")
        cards_html.append(
            f"""
            <article class="poem-card" id="poem-{pid}">
              <header class="poem-meta">
                <a href="/poems/{pid}" class="poem-link">#{pid}</a>
                <time>{safe_date}</time>
              </header>
              <h2 class="poem-title"><a href="/poems/{pid}">{safe_title}</a></h2>
              <div class="poem-body">{safe_body}</div>
            </article>
            """
        )

    if not cards_html:
        cards_html.append(
            '<p class="empty">Пока здесь нет стихов. Перешлите первый пост боту или опубликуйте в канале.</p>'
        )

    back_link = '<p class="back"><a href="/">← Все стихи</a></p>' if single else ""
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html.escape(SITE_TITLE)}</title>
  <style>
    :root {{
      --bg: #faf8f5;
      --card: #ffffff;
      --text: #1f1e1c;
      --muted: #6e6a64;
      --accent: #7a4b2a;
      --border: #e8e2d9;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Georgia, "Times New Roman", serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.7;
    }}
    .container {{
      max-width: 720px;
      margin: 0 auto;
      padding: 40px 20px 80px;
    }}
    .site-header {{
      margin-bottom: 36px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 20px;
    }}
    .site-header h1 {{
      margin: 0 0 6px;
      font-size: 2rem;
      font-weight: 700;
    }}
    .site-header p {{
      margin: 0;
      color: var(--muted);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 0.95rem;
    }}
    .poem-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 24px 28px;
      margin-bottom: 22px;
    }}
    .poem-meta {{
      display: flex;
      justify-content: space-between;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 0.82rem;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .poem-link, .poem-title a, .back a {{
      color: var(--accent);
      text-decoration: none;
    }}
    .poem-title {{
      margin: 0 0 14px;
      font-size: 1.25rem;
    }}
    .poem-title a {{
      color: var(--text);
    }}
    .poem-body {{
      white-space: pre-wrap;
      font-size: 1.05rem;
    }}
    .empty {{
      color: var(--muted);
      font-style: italic;
    }}
  </style>
</head>
<body>
  <main class="container">
    <header class="site-header">
      <h1>{html.escape(SITE_TITLE)}</h1>
      <p>{html.escape(SITE_SUBTITLE)}</p>
    </header>
    {back_link}
    {"".join(cards_html)}
  </main>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
async def index(limit: int = Query(default=100, ge=1, le=500)):
    poems, _ = await load_poems_from_github()
    poems_desc = list(reversed(poems))[:limit]
    return render_page(poems_desc)


@app.get("/poems/{poem_id}", response_class=HTMLResponse)
async def poem_detail(poem_id: int):
    poems, _ = await load_poems_from_github()
    found = next((p for p in poems if int(p.get("id", -1)) == poem_id), None)
    if not found:
        raise HTTPException(status_code=404, detail="Стих не найден")
    return render_page([found], single=True)


@app.get("/api/poems", response_class=JSONResponse)
async def api_poems(limit: int = Query(default=100, ge=1, le=500)):
    poems, _ = await load_poems_from_github()
    poems_desc = list(reversed(poems))[:limit]
    return {"count": len(poems_desc), "poems": poems_desc}
