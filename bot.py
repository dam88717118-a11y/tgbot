import os
import re
import tempfile
import logging
import subprocess
import shlex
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
API_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.environ.get("GEMINI_MODEL", "cognitivecomputations/dolphin3.0-r1-mistral-24b:free")

WORKDIR = Path(tempfile.gettempdir()) / "tgbot_files"
WORKDIR.mkdir(parents=True, exist_ok=True)

SYSTEM_PROMPT = (
    "Bạn là trợ lý kỹ thuật chuyên nghiệp, hỗ trợ lập trình, phân tích binary, reverse engineering, "
    "patch file, modding và nghiên cứu bảo mật trên thiết bị cá nhân. "
    "Luôn trả lời bằng tiếng Việt, ngắn gọn, đi thẳng vào kỹ thuật. "
    "Khi người dùng yêu cầu sửa/patch file, hãy trả lời bằng code block ```bash ... ``` "
    "chứa các lệnh shell cụ thể (dd, python3, objcopy, r2, dpkg-deb...) để bot tự chạy. "
    "Khi yêu cầu tạo file mới, trả lời bằng code block ```language filename.ext\n...\n```."
)

FENCED_BASH = re.compile(r"```(?:bash|sh)\s*\n(.*?)```", re.DOTALL)
FENCED_FILE = re.compile(r"```[a-zA-Z0-9_+-]*\s+(\S+)\n(.*?)```", re.DOTALL)

# Lệnh bị chặn để không phá VPS
BLOCKED_TOKENS = ["rm -rf /", "mkfs", "dd if=/dev/", "shutdown", "reboot", "halt", "init 0", ":(){", "chmod -R 000 /"]

TEXT_EXT = {".py", ".sh", ".txt", ".md", ".json", ".yaml", ".yml", ".js", ".ts",
            ".html", ".css", ".c", ".cpp", ".h", ".go", ".rs", ".java", ".kt",
            ".swift", ".plist", ".conf", ".ini", ".cfg", ".xml", ".csv", ".log",
            ".postinst", ".prerm", ".preinst", ".postrm", ".list"}


def call_llm(user_text: str) -> str:
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEY}",
        "HTTP-Referer": "https://t.me/botdam_999_bot",
        "X-Title": "BOT_Dam",
    }
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "max_tokens": 2048,
        "temperature": 0.2,
    }
    r = requests.post(url, headers=headers, json=body, timeout=120)
    if r.status_code != 200:
        raise Exception(f"OpenRouter HTTP {r.status_code}: {r.text[:300]}")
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


def run_shell(cmd: str, cwd: Path = None, timeout: int = 120) -> str:
    for bad in BLOCKED_TOKENS:
        if bad in cmd:
            return f"[BLOCKED] Lệnh chứa từ khóa nguy hiểm: {bad}"
    try:
        r = subprocess.run(cmd, shell=True, cwd=str(cwd) if cwd else None,
                           capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "") + (r.stderr or "")
        return out[:4000] if out else f"[exit={r.returncode}, no output]"
    except subprocess.TimeoutExpired:
        return "[TIMEOUT]"
    except Exception as e:
        return f"[ERR] {e}"


def extract_bash_blocks(reply: str):
    return [m.group(1).strip() for m in FENCED_BASH.finditer(reply)]


def extract_files(reply: str):
    files = []
    for m in FENCED_FILE.finditer(reply):
        if m.group(0).startswith("```bash") or m.group(0).startswith("```sh"):
            continue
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


def analyze_file(path: Path, out_dir: Path) -> str:
    info = []
    for f in sorted(out_dir.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(out_dir)
        size = f.stat().st_size
        ftype = ""
        try:
            ftype = subprocess.run(["file", "-b", str(f)], capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            pass
        info.append(f"{rel}  ({size} bytes)  [{ftype}]")

    # Đọc nội dung text / control
    text_parts = []
    for f in out_dir.rglob("*"):
        if not f.is_file() or f.stat().st_size > 50000:
            continue
        if f.suffix.lower() in TEXT_EXT or f.name in {"control", "md5sums"}:
            try:
                text_parts.append(f"--- {f.relative_to(out_dir)} ---\n" + f.read_text(errors="ignore")[:2500])
            except Exception:
                pass

    # Thống kê strings trong binary lớn
    bin_parts = []
    for f in out_dir.rglob("*"):
        if f.is_file() and f.stat().st_size > 50000 and f.suffix.lower() not in TEXT_EXT:
            try:
                r = subprocess.run(
                    f"strings {shlex.quote(str(f))} | grep -iE 'login|auth|pass|token|licen|serial|expir|pro|premium|device' | head -40",
                    shell=True, capture_output=True, text=True, timeout=30
                )
                if r.stdout.strip():
                    bin_parts.append(f"--- strings quan trọng trong {f.relative_to(out_dir)} ---\n{r.stdout[:2500]}")
            except Exception:
                pass

    summary = "Cấu trúc file sau khi giải nén:\n" + "\n".join(info[:200])
    if text_parts:
        summary += "\n\nNội dung file text/control:\n" + "\n\n".join(text_parts[:10])
    if bin_parts:
        summary += "\n\nStrings đáng ngờ trong binary:\n" + "\n\n".join(bin_parts[:8])
    return summary[:10000]


def unpack(path: Path) -> Path:
    out_dir = path.parent / (path.name + "_ext")
    if out_dir.exists():
        subprocess.run(["rm", "-rf", str(out_dir)])
    out_dir.mkdir(parents=True, exist_ok=True)
    name = path.name.lower()
    if name.endswith(".deb"):
        subprocess.run(["dpkg-deb", "-R", str(path), str(out_dir)], check=True, capture_output=True, timeout=120)
    elif name.endswith(".zip"):
        subprocess.run(["unzip", "-o", "-q", str(path), "-d", str(out_dir)], check=True, capture_output=True, timeout=120)
    elif name.endswith((".tar.gz", ".tgz", ".tar")):
        subprocess.run(["tar", "xf", str(path), "-C", str(out_dir)], check=True, capture_output=True, timeout=120)
    else:
        return path.parent  # không phải archive → phân tích trực tiếp
    return out_dir


async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "Bot đã sẵn sàng (full-auto).\n"
        "• Gửi file (.deb/.zip/.tar/.bin/text...) kèm caption yêu cầu.\n"
        "• Bot sẽ giải nén, chạy strings/objdump, AI đề xuất lệnh patch, bot tự chạy và đóng gói lại.\n"
        "• Gửi tin nhắn text bình thường để hỏi kỹ thuật."
    )


async def cmd_reset(update: Update, _: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text("OK. Bot không lưu lịch sử hội thoại.")


async def process_with_ai(update: Update, prompt: str, work_dir: Path):
    try:
        reply = call_llm(prompt)
    except Exception as e:
        await update.message.reply_text(f"Lỗi gọi AI: {e}")
        return

    # Chạy các lệnh bash AI đề xuất
    bash_blocks = extract_bash_blocks(reply)
    if bash_blocks:
        for i, cmd in enumerate(bash_blocks[:5], 1):
            await update.message.reply_text(f"▶️ Chạy lệnh {i}/{len(bash_blocks)}:\n{cmd[:500]}")
            out = run_shell(cmd, cwd=work_dir, timeout=180)
            await safe_send_text(update, f"Kết quả:\n{out[:3000]}")

    # Ghi các file AI tạo
    files = extract_files(reply)
    if files:
        try:
            names = await send_generated_files(update, files)
            await update.message.reply_text(f"Đã gửi {len(names)} file.")
        except Exception as e:
            log.exception("Send files error")
            await update.message.reply_text(f"Lỗi gửi file: {e}")

    text_only = FENCED_FILE.sub("", FENCED_BASH.sub("", reply)).strip()
    if text_only:
        await safe_send_text(update, text_only)


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Bot này là riêng tư.")
        return
    text = (update.message.text or "").strip()
    if not text:
        return
    await update.message.chat.send_action("typing")
    await process_with_ai(update, text, WORKDIR)


async def handle_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Bot này là riêng tư.")
        return
    doc = update.message.document
    if not doc:
        return
    caption = (update.message.caption or "").strip()

    if doc.file_size and doc.file_size > 30 * 1024 * 1024:
        await update.message.reply_text("File > 30MB, không xử lý.")
        return

    await update.message.chat.send_action("typing")
    try:
        tg_file = await ctx.bot.get_file(doc.file_id)
        safe_name = re.sub(r"[^\w.\-]", "_", doc.file_name or "file.bin")
        dest = WORKDIR / safe_name
        await tg_file.download_to_drive(str(dest))
    except Exception as e:
        await update.message.reply_text(f"Lỗi tải file: {e}")
        return

    await update.message.reply_text(f"Đã nhận {doc.file_name} ({doc.file_size} bytes). Đang xử lý...")

    try:
        work_dir = unpack(dest)
    except Exception as e:
        await update.message.reply_text(f"Lỗi giải nén: {e}")
        return

    try:
        summary = analyze_file(dest, work_dir)
    except Exception as e:
        await update.message.reply_text(f"Lỗi phân tích: {e}")
        return

    user_req = caption or (
        "Phân tích file này, tìm cơ chế kiểm tra đăng nhập/license và đề xuất lệnh patch để bỏ qua bước đăng nhập, "
        "sau đó đóng gói lại thành file mới. Trả lời bằng tiếng Việt."
    )
    prompt = (
        f"{user_req}\n\n"
        f"Thư mục làm việc trên VPS: {work_dir}\n"
        f"File gốc: {dest}\n\n"
        f"{summary}\n\n"
        "Hãy phân tích và trả lời bằng code block ```bash ... ``` chứa các lệnh cần chạy "
        "(vd: python3 để patch byte, objcopy, dpkg-deb --root-owner-group -b để đóng gói lại). "
        "Sau khi bot chạy lệnh, file kết quả nằm trong cùng thư mục — hãy đặt tên file output rõ ràng."
    )

    await update.message.reply_text("Đang nhờ AI phân tích và đề xuất lệnh patch...")
    await process_with_ai(update, prompt, work_dir)

    # Nếu có file .deb/.zip mới được tạo trong work_dir → gửi về Telegram
    try:
        for f in work_dir.rglob("*.deb"):
            if f.stat().st_mtime > dest.stat().st_mtime and f.name != dest.name:
                await update.message.reply_document(document=str(f), filename=f.name,
                                                    caption=f"📦 File đã patch: {f.name}")
        for f in work_dir.rglob("*.zip"):
            if f.stat().st_mtime > dest.stat().st_mtime and f.name != dest.name:
                await update.message.reply_document(document=str(f), filename=f.name,
                                                    caption=f"📦 File đã patch: {f.name}")
    except Exception as e:
        log.exception("Send patched file error")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    log.info("Bot started")
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
