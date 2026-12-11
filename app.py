import asyncio
import html
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "").strip().lstrip("@")
SITE_TITLE = os.getenv("SITE_TITLE", "Блокнот сумасшедшего").strip()
SITE_SUBTITLE = os.getenv("SITE_SUBTITLE", "Стихи и заметки из Telegram-канала").strip()
DB_PATH = Path(os.getenv("DB_PATH", "poems.db"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("poetry_site")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS poems (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_chat_id INTEGER,
                tg_message_id INTEGER,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                published_at TEXT NOT NULL,
                updated_at TEXT,
                UNIQUE(tg_chat_id, tg_message_id)
            )
            """
        )
        conn.commit()


def extract_title_and_body(raw_text: str) -> tuple[str, str]:
    lines = [line.rstrip() for line in raw_text.strip().splitlines()]
    first_non_empty = next((line.strip() for line in lines if line.strip()), "Без названия")
    if first_non_empty.startswith("#") and len(first_non_empty) > 1:
        title = first_non_empty.lstrip("#").strip()
    else:
        title = first_non_empty[:80] + ("..." if len(first_non_empty) > 80 else "")
    return title, raw_text.strip()


def upsert_poem(
    tg_chat_id: int,
    tg_message_id: int,
    raw_text: str,
    unix_ts: Optional[int] = None,
) -> tuple[int, bool]:
    title, body = extract_title_and_body(raw_text)
    dt = (
        datetime.fromtimestamp(unix_ts, tz=timezone.utc)
        if unix_ts
        else datetime.now(tz=timezone.utc)
    )
    iso_time = dt.strftime("%Y-%m-%d %H:%M UTC")
    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM poems WHERE tg_chat_id = ? AND tg_message_id = ?",
            (tg_chat_id, tg_message_id),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE poems SET title = ?, body = ?, updated_at = ? WHERE id = ?",
                (title, body, now_iso, existing["id"]),
            )
            conn.commit()
            return int(existing["id"]), False

        cur = conn.execute(
            """
            INSERT INTO poems (tg_chat_id, tg_message_id, title, body, published_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (tg_chat_id, tg_message_id, title, body, iso_time),
        )
        conn.commit()
        return int(cur.lastrowid), True


def delete_poem_by_id(poem_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM poems WHERE id = ?", (poem_id,))
        conn.commit()
        return cur.rowcount > 0


async def send_tg_message(client: httpx.AsyncClient, chat_id: int, text: str) -> None:
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        await client.post(url, json={"chat_id": chat_id, "text": text}, timeout=15.0)
    except Exception as exc:
        logger.warning("Failed to send Telegram reply: %s", exc)


async def handle_update(client: httpx.AsyncClient, update: dict) -> None:
    # 1. New or edited post in a channel where the bot is an admin
    post = update.get("channel_post") or update.get("edited_channel_post")
    if post:
        chat = post.get("chat", {})
        chat_id = chat.get("id")
        chat_username = (chat.get("username") or "").lstrip("@")
        if CHANNEL_USERNAME and chat_username.lower() != CHANNEL_USERNAME.lower():
            return
        text = post.get("text") or post.get("caption")
        if not text or not chat_id:
            return
        poem_id, created = upsert_poem(
            tg_chat_id=chat_id,
            tg_message_id=post["message_id"],
            raw_text=text,
            unix_ts=post.get("date"),
        )
        action = "Added" if created else "Updated"
        logger.info("%s poem #%s from channel %s", action, poem_id, chat_username or chat_id)
        return

    # 2. Direct or forwarded message in private chat with the bot
    msg = update.get("message")
    if not msg:
        return
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return

    sender_id = str(msg.get("from", {}).get("id", ""))
    chat_id = chat.get("id")
    if ADMIN_USER_ID and sender_id != ADMIN_USER_ID:
        await send_tg_message(client, chat_id, "Доступ закрыт: бот принимает стихи только от владельца.")
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        await send_tg_message(client, chat_id, "Пришлите текст стихотворения или перешлите пост из канала.")
        return

    if text.startswith("/start") or text.startswith("/help"):
        await send_tg_message(
            client,
            chat_id,
            "Бот готов к работе.\n\n"
            "• Добавьте меня администратором в ваш канал — новые посты будут попадать на сайт автоматически.\n"
            "• Перешлите мне любой старый пост или отправьте текст стиха — он сразу появится на сайте.\n"
            "• Команды: /stats (количество стихов), /delete <id> (удалить стих по номеру).",
        )
        return

    if text.startswith("/stats"):
        with get_conn() as conn:
            total = conn.execute("SELECT COUNT(*) AS cnt FROM poems").fetchone()["cnt"]
        await send_tg_message(client, chat_id, f"Сейчас на сайте опубликовано стихов: {total}.")
        return

    if text.startswith("/delete"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].isdigit():
            await send_tg_message(client, chat_id, "Использование: /delete <id>")
            return
        poem_id = int(parts[1])
        if delete_poem_by_id(poem_id):
            await send_tg_message(client, chat_id, f"Стих #{poem_id} удалён с сайта.")
        else:
            await send_tg_message(client, chat_id, f"Стих #{poem_id} не найден.")
        return

    poem_id, created = upsert_poem(
        tg_chat_id=chat_id,
        tg_message_id=msg["message_id"],
        raw_text=text,
        unix_ts=msg.get("forward_date") or msg.get("date"),
    )
    status = "опубликован" if created else "обновлён"
    await send_tg_message(client, chat_id, f"Готово! Стих #{poem_id} {status} на сайте.")


async def telegram_polling_loop() -> None:
    if not BOT_TOKEN:
        logger.warning("BOT_TOKEN is not set. Website runs without Telegram polling.")
        return

    logger.info("Starting Telegram bot polling...")
    offset = 0
    base_url = f"https://api.telegram.org/bot{BOT_TOKEN}"
    async with httpx.AsyncClient() as client:
        while True:
            try:
                resp = await client.get(
                    f"{base_url}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": 25,
                        "allowed_updates": '["message","channel_post","edited_channel_post"]',
                    },
                    timeout=35.0,
                )
                data = resp.json()
                if data.get("ok"):
                    for upd in data.get("result", []):
                        offset = upd["update_id"] + 1
                        await handle_update(client, upd)
                else:
                    logger.warning("Telegram API error: %s", data)
                    await asyncio.sleep(5)
            except asyncio.CancelledError:
                logger.info("Telegram polling stopped.")
                break
            except Exception as exc:
                logger.warning("Polling error: %s", exc)
                await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    task = asyncio.create_task(telegram_polling_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title=SITE_TITLE, lifespan=lifespan)


def render_page(poems: list[sqlite3.Row], single: bool = False) -> str:
    cards_html = []
    for p in poems:
        safe_title = html.escape(p["title"])
        safe_body = html.escape(p["body"])
        safe_date = html.escape(p["published_at"])
        pid = p["id"]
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
            '<p class="empty">Пока здесь нет стихов. Добавьте бота в канал или перешлите ему первый пост.</p>'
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
def index(limit: int = Query(default=100, ge=1, le=500)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM poems ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return render_page(rows)


@app.get("/poems/{poem_id}", response_class=HTMLResponse)
def poem_detail(poem_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM poems WHERE id = ?", (poem_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Стих не найден")
    return render_page([row], single=True)


@app.get("/api/poems", response_class=JSONResponse)
def api_poems(limit: int = Query(default=100, ge=1, le=500)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, title, body, published_at, updated_at FROM poems ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"count": len(rows), "poems": [dict(r) for r in rows]}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
