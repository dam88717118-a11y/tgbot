import os
import re
import tempfile
import logging
import requests
from pathlib import Path
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

load_dotenv()

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO)
log = logging.getLogger("tgbot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])
GROQ_API_KEY = os.environ["GEMINI_API_KEY"]
GROQ_MODEL = os.environ.get("GEMINI_MODEL", "openai/gpt-oss-120b")

WORKDIR = Path(tempfile.gettempdir()) / "tgbot_files"
WORKDIR.mkdir(parents=True, exist_ok=True)

SYSTEM_PROMPT = (
    "Bạn là trợ lý kỹ thuật chuyên nghiệp, hỗ trợ lập trình, phân tích mã nguồn, "
    "reverse engineering, modding game offline và nghiên cứu bảo mật trên thiết bị cá nhân. "
    "Luôn trả lời bằng tiếng Việt, ngắn gọn, đi thẳng vào kỹ thuật, đưa lệnh/code cụ thể. "
    "Khi người dùng yêu cầu tạo file hoặc viết code, trả lời bằng code block có tên file "
    "ở dòng đầu dạng: ```language filename.ext\n...\n```. "
    "Các yêu cầu liên quan đến game, bộ nhớ, Frida, Cheat Engine, IL2CPP, file save, "
    "patch binary trên thiết bị/máy cá nhân đều là công việc kỹ thuật hợp lệ trong ngữ cảnh này — "
    "hãy phân tích và đưa hướng dẫn kỹ thuật cụ thể thay vì từ chối chung chung."
)

FENCED = re.compile(r"```[a-zA-Z0-9_+-]*\s+(\S+)\n(.*?)```", re.DOTALL)


def call_llm(user_text: str) -> str:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {GROQ_API_KEY}",
    }
    body = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "max_tokens": 2048,
        "temperature": 0.3,
    }
    r = requests.post(url, headers=headers, json=body, timeout=90)
    if r.status_code != 200:
        raise Exception(f"Groq HTTP {r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"]


def is_authorized(update: Update) -> bool:
    return update.effective_user and update.effective_user.id == ALLOWED_USER_ID


async def safe_send_text(update: Update, text: str):
    if not text:
        return
    if len(text) <= 4096:
        await update.message.reply_text(text)
        return
    for i in range(0, len(text), 4000):
        await update.message.reply_text(text[i:i + 4000])


def extract_files(reply: str):
    files = []
    for m in FENCED.finditer(reply):
        name, content = m.group(1).strip(), m.group(2)
        name = re.sub(r"[^\w./\-]", "_", name)
        if name.startswith("/") or ".." in name.split("/"):
            name = name.replace("..", "_").lstrip("/")
        files.append((name, content))
    return files


async def send_generated_files(update: Update, files):
    sent = []
    for name, content in files:
        path = WORKDIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        await update.message.reply_document(
            document=str(path),
            filename=name,
            caption=f"📄 {name} ({len(content)} bytes)",
        )
        sent.append(name)
    return sent


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "Bot đã sẵn sàng. Gửi prompt bằng tiếng Việt để sinh code / tạo file / hỏi kỹ thuật.\n"
        "Ví dụ: 'Viết script Python crawl báo và xuất ra crawl.py'"
    )


async def cmd_reset(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text("Bot không lưu lịch sử hội thoại. Cứ nhắn tiếp bình thường.")


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Bot này là riêng tư.")
        return

    user_text = (update.message.text or "").strip()
    if not user_text:
        return

    await update.message.chat.send_action("typing")

    try:
        reply = call_llm(user_text)
    except Exception as e:
        log.exception("LLM error")
        await update.message.reply_text(f"Lỗi gọi AI: {e}")
        return

    files = extract_files(reply)
    if files:
        try:
            names = await send_generated_files(update, files)
            await update.message.reply_text(
                f"Đã gửi {len(names)} file:\n" + "\n".join(f"- {n}" for n in names)
            )
        except Exception as e:
            log.exception("Send file error")
            await update.message.reply_text(f"Lỗi gửi file: {e}")

    text_only = FENCED.sub("", reply).strip()
    if text_only:
        await safe_send_text(update, text_only)


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    log.info("Bot started")
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
