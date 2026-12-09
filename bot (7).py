import asyncio
import html
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from datetime import datetime
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --- AUTO-LOAD .env ---
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    with open(_env_path, encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

# --- CONFIGURATION ---
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_USER_ID", "0"))
TZ = ZoneInfo(os.environ.get("BOT_TZ", "Asia/Kolkata"))
DATA_FILE = os.environ.get("BOT_DATA_FILE", "bot_data.json")

WHISPER_BIN = os.environ.get("WHISPER_BIN", os.path.expanduser("~/whisper.cpp/main"))
WHISPER_MODEL = os.environ.get(
    "WHISPER_MODEL", os.path.expanduser("~/whisper.cpp/models/ggml-base.en.bin")
)
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

MAX_STARS = 3
MAX_TG_LEN = 4000

BTN_TASKS = "Tasks"
BTN_ADD = "Add"
BTN_EXPORT = "Export"

MAIN_KB = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_TASKS), KeyboardButton(BTN_ADD), KeyboardButton(BTN_EXPORT)]],
    resize_keyboard=True,
    is_persistent=True,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

STATE_LOCK = asyncio.Lock()


# --- SCHEMA TYPES ---
TaskState = Literal["•", "*", "X", ">", "/"]


class Task(TypedDict):
    id: int
    text: str
    state: TaskState


class LogEntry(TypedDict):
    id: int
    time: str
    text: str
    task_refs: list[int]


class TriageItem(TypedDict):
    id: int
    text: str
    was_star: bool


class BotState(TypedDict):
    date: str
    pending_rollover: bool
    input_mode: str | None          # None | "add" | "edit:<task_id>"
    tasks: list[Task]
    entries: list[LogEntry]
    ack_map: dict[str, int]         # {str(bot_msg_id): entry_id}
    triage: list[TriageItem]


# --- PERSISTENCE ---
def default_state() -> BotState:
    return {
        "date": datetime.now(TZ).strftime("%Y-%m-%d"),
        "pending_rollover": False,
        "input_mode": None,
        "tasks": [],
        "entries": [],
        "ack_map": {},
        "triage": [],
    }


def load_state() -> BotState:
    if not os.path.exists(DATA_FILE):
        state = default_state()
        save_state(state)
        return state
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        base = default_state()
        for k, v in base.items():
            data.setdefault(k, v)
        for idx, item in enumerate(data.get("triage", []), start=1):
            item.setdefault("id", idx)
        for idx, entry in enumerate(data.get("entries", []), start=1):
            entry.setdefault("id", idx)
        return data  # type: ignore[return-value]
    except Exception as e:
        backup = f"{DATA_FILE}.corrupt.{int(datetime.now(TZ).timestamp())}.bak"
        try:
            shutil.copy2(DATA_FILE, backup)
            logger.error("Corrupted state backed up to %s: %s", backup, e)
        except Exception:
            logger.error("Failed to load or back up state: %s", e)
        return default_state()


def save_state(state: BotState) -> None:
    tmp_file = f"{DATA_FILE}.tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp_file, DATA_FILE)


def is_authorized(update: Update) -> bool:
    if ALLOWED_USER_ID == 0:
        return True
    user = update.effective_user
    return bool(user and user.id == ALLOWED_USER_ID)


def esc(text: str) -> str:
    return html.escape(text, quote=False)


# --- PURE DOMAIN HELPERS ---
def next_task_id(tasks: list[Task]) -> int:
    return max((t["id"] for t in tasks), default=0) + 1


def next_entry_id(entries: list[LogEntry]) -> int:
    return max((e["id"] for e in entries), default=0) + 1


def next_triage_id(triage: list[TriageItem]) -> int:
    return max((item["id"] for item in triage), default=0) + 1


def count_stars(tasks: list[Task]) -> int:
    return sum(1 for t in tasks if t["state"] == "*")


def parse_ids(args: list[str] | None) -> list[int]:
    if not args:
        return []
    ids: list[int] = []
    for a in args:
        cleaned = a.lstrip("#").strip(",")
        if cleaned.isdigit():
            ids.append(int(cleaned))
    return ids


def extract_task_refs(text: str) -> list[int]:
    return sorted({int(m) for m in re.findall(r"#(\d+)\b", text)})


def stage_leftovers(state: BotState) -> int:
    existing_texts = {item["text"] for item in state["triage"]}
    tid = next_triage_id(state["triage"])
    added = 0
    for t in state["tasks"]:
        if t["state"] in ("•", "*", ">") and t["text"] not in existing_texts:
            state["triage"].append({
                "id": tid,
                "text": t["text"],
                "was_star": t["state"] == "*",
            })
            existing_texts.add(t["text"])
            tid += 1
            added += 1
    return added


def reset_if_pending(state: BotState) -> bool:
    if not state.get("pending_rollover"):
        return False
    state["date"] = datetime.now(TZ).strftime("%Y-%m-%d")
    state["tasks"] = []
    state["entries"] = []
    state["ack_map"] = {}
    state["input_mode"] = None
    state["pending_rollover"] = False
    save_state(state)
    return True


def add_tasks_from_raw(state: BotState, raw: str) -> tuple[int, int]:
    chunks = [c.strip() for c in re.split(r"[;\n]+", raw) if c.strip()]
    added = 0
    downgraded = 0
    for item in chunks:
        want_star = False
        if item.startswith("*"):
            want_star = True
            item = item.lstrip("*").strip()
        elif item.startswith(("•", "+", ".")):
            item = item[1:].strip()
        if not item:
            continue
        st: TaskState
        if want_star and count_stars(state["tasks"]) < MAX_STARS:
            st = "*"
        else:
            if want_star:
                downgraded += 1
            st = "•"
        state["tasks"].append({
            "id": next_task_id(state["tasks"]),
            "text": item,
            "state": st,
        })
        added += 1
    return added, downgraded


def apply_task_action(state: BotState, tid: int, action: str) -> tuple[bool, str | None]:
    for t in state["tasks"]:
        if t["id"] == tid:
            old_state = t["state"]
            if action == "star":
                if old_state == "*":
                    t["state"] = "•"
                elif count_stars(state["tasks"]) >= MAX_STARS:
                    return False, f"Max {MAX_STARS} priority (*) tasks allowed. Unstar one first."
                else:
                    t["state"] = "*"
            elif action == "done":
                t["state"] = "X"
            elif action == "mig":
                t["state"] = ">"
            elif action == "cancel":
                t["state"] = "/"
            elif action == "rev":
                t["state"] = "•"
            return t["state"] != old_state, None
    return False, f"Task #{tid} not found."


# --- RENDERING & EXPORT ---
def render_tasks_view(state: BotState) -> tuple[str, InlineKeyboardMarkup | None]:
    tasks = state["tasks"]
    stars = count_stars(tasks)
    header = (
        f"<b>DAILY ACTION PLAN</b> ({esc(state['date'])}) — "
        f"Priority: <code>{stars}/{MAX_STARS}</code>\n"
    )

    if not tasks:
        return header + "\n<i>No tasks yet. Tap <b>Add</b> below.</i>", None

    order: dict[TaskState, int] = {"*": 0, "•": 1, ">": 2, "X": 3, "/": 4}
    sorted_tasks = sorted(tasks, key=lambda t: (order.get(t["state"], 9), t["id"]))

    lines = [header]
    keyboard: list[list[InlineKeyboardButton]] = []
    has_closed = False

    for t in sorted_tasks:
        st = t["state"]
        tid = t["id"]
        txt = esc(t["text"])
        if st == "X":
            lines.append(f"<code>[X]</code> <code>#{tid}</code> <s>{txt}</s>")
            has_closed = True
        elif st == "/":
            lines.append(f"<code>[/]</code> <code>#{tid}</code> <s>{txt}</s>")
            has_closed = True
        elif st == "*":
            lines.append(f"<code>[*]</code> <b>#{tid} {txt}</b>")
        elif st == ">":
            lines.append(f"<code>[&gt;]</code> <code>#{tid}</code> {txt}")
        else:
            lines.append(f"<code>[•]</code> <code>#{tid}</code> {txt}")

        if st in ("•", "*", ">"):
            star_label = "[*]" if st == "*" else "*"
            keyboard.append([
                InlineKeyboardButton(f"#{tid}", callback_data=f"edit:open:{tid}"),
                InlineKeyboardButton(star_label, callback_data=f"act:star:{tid}"),
                InlineKeyboardButton("X", callback_data=f"act:done:{tid}"),
                InlineKeyboardButton(">", callback_data=f"act:mig:{tid}"),
                InlineKeyboardButton("/", callback_data=f"act:cancel:{tid}"),
            ])

    if has_closed:
        keyboard.append([InlineKeyboardButton("Manage Closed", callback_data="mgr:open:0")])

    markup = InlineKeyboardMarkup(keyboard) if keyboard else None
    return "\n".join(lines), markup


def render_manage_closed_view(state: BotState) -> tuple[str, InlineKeyboardMarkup]:
    closed = sorted(
        [t for t in state["tasks"] if t["state"] in ("X", "/")],
        key=lambda x: x["id"],
    )
    lines = ["<b>CLOSED TASKS</b> — Reopen, edit, or delete:\n"]
    keyboard: list[list[InlineKeyboardButton]] = []
    for t in closed:
        tid = t["id"]
        lines.append(f"<code>[{esc(t['state'])}]</code> <code>#{tid}</code> {esc(t['text'])}")
        keyboard.append([
            InlineKeyboardButton(f"#{tid} Edit", callback_data=f"edit:open:{tid}"),
            InlineKeyboardButton("Reopen", callback_data=f"mgr:rev:{tid}"),
            InlineKeyboardButton("Del", callback_data=f"mgr:del:{tid}"),
        ])
    keyboard.append([InlineKeyboardButton("Back", callback_data="mgr:back:0")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def render_triage_view(state: BotState) -> tuple[str, InlineKeyboardMarkup | None]:
    triage = state["triage"]
    if not triage:
        return "<b>MORNING TRIAGE</b>\nAll clear — no leftover tasks from previous cycle.", None

    lines = ["<b>MORNING TRIAGE</b> — Decide each leftover task:\n"]
    keyboard: list[list[InlineKeyboardButton]] = []
    for display_idx, item in enumerate(triage, start=1):
        prefix = "*" if item["was_star"] else "•"
        tid = item["id"]
        lines.append(f"{display_idx}. <code>{prefix}</code> {esc(item['text'])}")
        keyboard.append([
            InlineKeyboardButton(f"#{display_idx} Keep", callback_data=f"tri:keep:{tid}"),
            InlineKeyboardButton("Star *", callback_data=f"tri:star:{tid}"),
            InlineKeyboardButton("Drop /", callback_data=f"tri:drop:{tid}"),
        ])
    keyboard.append([InlineKeyboardButton("Finish Triage", callback_data="tri:done:0")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_obsidian_table(state: BotState) -> str:
    date_str = state["date"]
    tasks = state["tasks"]
    entries = state["entries"]
    task_lookup = {t["id"]: t for t in tasks}

    out = [
        f"### Daily Log — {date_str}",
        "",
        "| Time | Entry | Task / State |",
        "| :--- | :--- | :--- |",
    ]

    if not entries:
        out.append("| --:-- | _No interstitial entries logged_ | - |")
    else:
        for e in entries:
            clean_text = e["text"].replace("|", "\\|").replace("\n", " ")
            refs = e.get("task_refs", [])
            if refs:
                ref_strs = []
                for r in refs:
                    t = task_lookup.get(r)
                    if t:
                        ref_strs.append(f"#{r} [{t['state']}] {t['text']}")
                    else:
                        ref_strs.append(f"#{r}")
                ref_col = "; ".join(ref_strs).replace("|", "\\|")
            else:
                ref_col = "-"
            out.append(f"| {e['time']} | {clean_text} | {ref_col} |")

    out.extend([
        "",
        "| ID | State | Task |",
        "| :--- | :---: | :--- |",
    ])

    if not tasks:
        out.append("| - | - | _No tasks recorded_ |")
    else:
        for t in sorted(tasks, key=lambda x: x["id"]):
            clean_t = t["text"].replace("|", "\\|").replace("\n", " ")
            out.append(f"| #{t['id']} | `{t['state']}` | {clean_t} |")

    return "\n".join(out)


async def send_markdown_code_chunks(
    target_reply, table: str, prefix_html: str = ""
) -> None:
    lines = table.splitlines()
    chunks: list[str] = []
    buf: list[str] = []
    cur_len = len(prefix_html)

    for line in lines:
        escaped_len = len(esc(line)) + 1
        if buf and cur_len + escaped_len > MAX_TG_LEN - 60:
            chunks.append("\n".join(buf))
            buf = [line]
            cur_len = escaped_len
        else:
            buf.append(line)
            cur_len += escaped_len
    if buf:
        chunks.append("\n".join(buf))

    for i, chunk in enumerate(chunks):
        lead = prefix_html if i == 0 else ""
        body = f'{lead}<pre><code class="language-markdown">{esc(chunk)}</code></pre>'
        await target_reply(body, parse_mode=ParseMode.HTML, reply_markup=MAIN_KB)


# --- COMMAND HANDLERS ---
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    help_text = (
        "<b>DAILY LOG BOT</b>\n"
        "<b>Ritual:</b> <code>/wakeup</code> | <code>/sleep</code> | <code>/e</code> (export) | <code>/clear</code>\n"
        "<b>Tap UI:</b> Bottom bar = Tasks / Add / Export. Tap <b>#id</b> on a task to copy-edit, reopen, or delete. Tap <b>Manage Closed</b> for X and / tasks.\n"
        "<b>CLI:</b> <code>/t</code> | <code>/a</code> (<code>;</code>/newline, <code>*</code> star) | <code>/s</code> | <code>/d</code> | <code>/m</code> | <code>/c</code> | <code>/rev</code> | <code>/edit</code> | <code>/del</code>\n"
        "<b>States:</b> <code>•</code> open | <code>*</code> priority (max 3) | <code>X</code> done | <code>&gt;</code> mig | <code>/</code> cancel\n"
        "<b>Logs:</b> Text/voice = timestamped (<code>-</code> note, <code>•</code> action, <code>=</code> mood, <code>◯</code> event). <code>#id</code> links task. <code>• </code>/<code>+ </code>/<code>. </code> or voice <i>\"task/todo ...\"</i> auto-adds task.\n"
        "<b>Fixes:</b> Swipe-reply ACK = overwrite entry | Tap <b>Del</b> on ACK = delete entry."
    )
    await update.message.reply_text(help_text, parse_mode=ParseMode.HTML, reply_markup=MAIN_KB)


async def wakeup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        save_state(state)

    await update.message.reply_text(
        f"<b>DAY STARTED</b> (<code>{esc(state['date'])}</code>)",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_KB,
    )

    if state["triage"]:
        t_text, t_markup = render_triage_view(state)
        await update.message.reply_text(t_text, parse_mode=ParseMode.HTML, reply_markup=t_markup)
    else:
        text, markup = render_tasks_view(state)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def sleep_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    async with STATE_LOCK:
        state = load_state()
        staged = stage_leftovers(state)
        table = build_obsidian_table(state)
        state["pending_rollover"] = True
        state["input_mode"] = None
        save_state(state)

    prefix = (
        f"<b>DAY CLOSED</b> — <code>{staged}</code> task(s) staged for next "
        f"<code>/wakeup</code> triage.\n\n"
    )
    await send_markdown_code_chunks(update.message.reply_text, table, prefix_html=prefix)


async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    async with STATE_LOCK:
        state = load_state()
        state["input_mode"] = None
        table = build_obsidian_table(state)
        save_state(state)
    await send_markdown_code_chunks(update.message.reply_text, table)


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    async with STATE_LOCK:
        save_state(default_state())
    await update.message.reply_text(
        "<code>[CLEARED]</code> Today's log, tasks, and session state wiped.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_KB,
    )


async def tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        save_state(state)
        text, markup = render_tasks_view(state)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.text:
        return
    raw = update.message.text.partition(" ")[2].strip()
    if not raw:
        async with STATE_LOCK:
            state = load_state()
            reset_if_pending(state)
            state["input_mode"] = "add"
            save_state(state)
        cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="mode:cancel:0")]])
        await update.message.reply_text(
            "<b>ADD TASKS</b> — Send tasks (one per line or <code>;</code> separated, prefix <code>*</code> for priority):",
            parse_mode=ParseMode.HTML,
            reply_markup=cancel_kb,
        )
        return

    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        added, downgraded = add_tasks_from_raw(state, raw)
        save_state(state)
        text, markup = render_tasks_view(state)

    note = f"Added <code>{added}</code> task(s)."
    if downgraded:
        note += f" (<code>{downgraded}</code> added as <code>•</code> — max <code>{MAX_STARS}</code> <code>*</code> reached.)"
    await update.message.reply_text(f"{note}\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=markup)


async def _batch_state_change(
    update: Update, context: ContextTypes.DEFAULT_TYPE, action: str
) -> None:
    if not is_authorized(update) or not update.message:
        return
    ids = parse_ids(context.args)
    if not ids:
        await update.message.reply_text(
            "Provide task ID(s), e.g., <code>/d 1 2</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        warn = ""
        for tid in ids:
            _, err = apply_task_action(state, tid, action)
            if err and "Max" in err:
                warn = f"\n<i>{esc(err)}</i>"
        save_state(state)
        text, markup = render_tasks_view(state)

    await update.message.reply_text(text + warn, parse_mode=ParseMode.HTML, reply_markup=markup)


async def star_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _batch_state_change(update, context, "star")


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _batch_state_change(update, context, "done")


async def mig_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _batch_state_change(update, context, "mig")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _batch_state_change(update, context, "cancel")


async def rev_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _batch_state_change(update, context, "rev")


async def edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.text:
        return
    rest = update.message.text.partition(" ")[2].strip()
    parts = re.split(r"\s+", rest, maxsplit=1)
    if len(parts) < 2 or not parts[0].lstrip("#").isdigit():
        await update.message.reply_text(
            "Tap <b>#id</b> in <b>Tasks</b> to edit, or use <code>/edit &lt;id&gt; &lt;new text&gt;</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    tid = int(parts[0].lstrip("#"))
    new_text = parts[1].strip()
    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        for t in state["tasks"]:
            if t["id"] == tid:
                t["text"] = new_text
                break
        save_state(state)
        text, markup = render_tasks_view(state)

    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message:
        return
    ids = parse_ids(context.args)
    if not ids:
        await update.message.reply_text(
            "Tap <b>#id -&gt; Del</b> in <b>Tasks</b>, or use <code>/del &lt;id...&gt;</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        state["tasks"] = [t for t in state["tasks"] if t["id"] not in ids]
        save_state(state)
        text, markup = render_tasks_view(state)

    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


# --- INLINE BUTTON CALLBACKS ---
async def safe_edit(query, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            raise


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not is_authorized(update):
        await query.answer("Unauthorized", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await query.answer()
        return

    kind, action, target_id_str = parts
    target_id = int(target_id_str)

    async with STATE_LOCK:
        state = load_state()

        if kind == "mode" and action == "cancel":
            state["input_mode"] = None
            save_state(state)
            await query.answer("Canceled")
            await safe_edit(query, "<i>Canceled.</i>", None)
            return

        if kind == "edit" and action == "open":
            task = next((t for t in state["tasks"] if t["id"] == target_id), None)
            if not task:
                await query.answer("Task not found", show_alert=True)
                return
            state["input_mode"] = f"edit:{target_id}"
            save_state(state)
            await query.answer(f"Editing #{target_id}")
            row = [InlineKeyboardButton("Del", callback_data=f"edit:del:{target_id}")]
            if task["state"] != "•":
                row.append(InlineKeyboardButton("Reopen", callback_data=f"edit:rev:{target_id}"))
            row.append(InlineKeyboardButton("Cancel", callback_data="mode:cancel:0"))
            if query.message:
                await query.message.reply_text(
                    f"<b>EDIT #{target_id}</b> — Tap to copy, tweak, and send:\n"
                    f"<code>{esc(task['text'])}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([row]),
                )
            return

        if kind == "edit" and action == "del":
            state["tasks"] = [t for t in state["tasks"] if t["id"] != target_id]
            state["input_mode"] = None
            save_state(state)
            await query.answer(f"Deleted #{target_id}")
            text, markup = render_tasks_view(state)
            await safe_edit(query, f"Deleted <code>#{target_id}</code>.\n\n{text}", markup)
            return

        if kind == "edit" and action == "rev":
            apply_task_action(state, target_id, "rev")
            state["input_mode"] = None
            save_state(state)
            await query.answer(f"Reopened #{target_id}")
            text, markup = render_tasks_view(state)
            await safe_edit(query, text, markup)
            return

        if kind == "mgr":
            if action == "open":
                text, markup = render_manage_closed_view(state)
                await query.answer()
                await safe_edit(query, text, markup)
            elif action == "back":
                text, markup = render_tasks_view(state)
                await query.answer()
                await safe_edit(query, text, markup)
            elif action == "del":
                state["tasks"] = [t for t in state["tasks"] if t["id"] != target_id]
                save_state(state)
                await query.answer(f"Deleted #{target_id}")
                has_closed = any(t["state"] in ("X", "/") for t in state["tasks"])
                text, markup = render_manage_closed_view(state) if has_closed else render_tasks_view(state)
                await safe_edit(query, text, markup)
            elif action == "rev":
                apply_task_action(state, target_id, "rev")
                save_state(state)
                await query.answer(f"Reopened #{target_id}")
                has_closed = any(t["state"] in ("X", "/") for t in state["tasks"])
                text, markup = render_manage_closed_view(state) if has_closed else render_tasks_view(state)
                await safe_edit(query, text, markup)
            return

        if kind == "log" and action == "del":
            before = len(state["entries"])
            state["entries"] = [e for e in state["entries"] if e["id"] != target_id]
            state["ack_map"] = {k: v for k, v in state["ack_map"].items() if v != target_id}
            save_state(state)
            if len(state["entries"]) < before:
                await query.answer("Entry deleted")
                await safe_edit(query, "<i>[Entry deleted]</i>", None)
            else:
                await query.answer("Already deleted")
            return

        if kind == "act":
            changed, err = apply_task_action(state, target_id, action)
            if err:
                await query.answer(err, show_alert=True)
                return
            save_state(state)
            text, markup = render_tasks_view(state)
            await query.answer(f"Updated #{target_id}" if changed else "No change")
            await safe_edit(query, text, markup)
            return

        if kind == "tri":
            if action == "done" or not state["triage"]:
                state["triage"] = []
                save_state(state)
                text, markup = render_tasks_view(state)
                await query.answer("Triage complete")
                await safe_edit(query, text, markup)
            else:
                item = next((x for x in state["triage"] if x["id"] == target_id), None)
                if not item:
                    await query.answer("Already triaged")
                else:
                    if action == "star" and count_stars(state["tasks"]) >= MAX_STARS:
                        await query.answer(
                            f"Max {MAX_STARS} priority (*) tasks reached. Keep as • or unstar one first.",
                            show_alert=True,
                        )
                        return
                    state["triage"] = [x for x in state["triage"] if x["id"] != target_id]
                    if action == "keep":
                        state["tasks"].append({
                            "id": next_task_id(state["tasks"]),
                            "text": item["text"],
                            "state": "•",
                        })
                    elif action == "star":
                        state["tasks"].append({
                            "id": next_task_id(state["tasks"]),
                            "text": item["text"],
                            "state": "*",
                        })
                    save_state(state)
                    await query.answer("Triaged")

                if state["triage"]:
                    t_text, t_markup = render_triage_view(state)
                    await safe_edit(query, t_text, t_markup)
                else:
                    text, markup = render_tasks_view(state)
                    await safe_edit(query, text, markup)


# --- INTERSTITIAL LOGGING & VOICE ---
def transcribe_audio_sync(ogg_path: str) -> str:
    wav_path = ogg_path + ".wav"
    try:
        if os.path.exists(WHISPER_BIN) and os.path.exists(WHISPER_MODEL) and shutil.which("ffmpeg"):
            subprocess.run(
                ["ffmpeg", "-y", "-i", ogg_path, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            res = subprocess.run(
                [WHISPER_BIN, "-m", WHISPER_MODEL, "-f", wav_path, "-nt"],
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        if GROQ_API_KEY:
            boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
            with open(ogg_path, "rb") as f:
                audio_bytes = f.read()
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="model"\r\n\r\nwhisper-large-v3-turbo\r\n'
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="voice.ogg"\r\n'
                f"Content-Type: {mimetypes.guess_type(ogg_path)[0] or 'audio/ogg'}\r\n\r\n"
            ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                data=body,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("text", "").strip()
    except Exception as e:
        logger.error("Transcription failed: %s", e)
    finally:
        if os.path.exists(wav_path):
            os.remove(wav_path)
    return ""


async def _record_entry(
    update: Update, state: BotState, text: str, echo_text: bool = False
) -> None:
    if not update.message:
        return

    # 1. Swipe-reply to ACK overwrites the whole entry in place
    reply_msg = update.message.reply_to_message
    if reply_msg and str(reply_msg.message_id) in state["ack_map"]:
        entry_id = state["ack_map"][str(reply_msg.message_id)]
        entry = next((e for e in state["entries"] if e["id"] == entry_id), None)
        if entry:
            entry["text"] = text
            entry["task_refs"] = extract_task_refs(text)
            del_kb = InlineKeyboardMarkup([[InlineKeyboardButton("Del", callback_data=f"log:del:{entry_id}")]])
            ack = await update.message.reply_text(
                f"<code>[AMENDED {entry['time']}]</code> {esc(text)}",
                parse_mode=ParseMode.HTML,
                reply_markup=del_kb,
            )
            state["ack_map"][str(ack.message_id)] = entry_id
            save_state(state)
            return

    # 2. Auto-promote inline action lines starting with '• ', '+ ', or '. '
    promoted_ids: list[int] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("• ", "+ ", ". ")):
            task_txt = s[2:].strip()
            if task_txt:
                tid = next_task_id(state["tasks"])
                state["tasks"].append({
                    "id": tid,
                    "text": task_txt,
                    "state": "•",
                })
                promoted_ids.append(tid)

    now_str = datetime.now(TZ).strftime("%H:%M")
    entry_id = next_entry_id(state["entries"])
    state["entries"].append({
        "id": entry_id,
        "time": now_str,
        "text": text,
        "task_refs": extract_task_refs(text),
    })

    promo_note = (
        f" (+task {', '.join(f'#{i}' for i in promoted_ids)})" if promoted_ids else ""
    )
    if echo_text:
        ack_body = (
            f"<code>[{now_str}]</code>{promo_note} {esc(text)}\n"
            f"<i>(Swipe-reply to amend)</i>"
        )
    else:
        ack_body = f"<code>[{now_str}]</code> Logged.{promo_note} <i>(Swipe-reply to amend)</i>"

    del_kb = InlineKeyboardMarkup([[InlineKeyboardButton("Del", callback_data=f"log:del:{entry_id}")]])
    ack = await update.message.reply_text(ack_body, parse_mode=ParseMode.HTML, reply_markup=del_kb)
    state["ack_map"][str(ack.message_id)] = entry_id
    save_state(state)


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.text:
        return
    txt = update.message.text.strip()

    if txt == BTN_TASKS:
        await tasks_cmd(update, context)
        return
    if txt == BTN_ADD:
        await add_cmd(update, context)
        return
    if txt == BTN_EXPORT:
        await export_cmd(update, context)
        return

    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)

        mode = state.get("input_mode")
        if mode == "add":
            state["input_mode"] = None
            added, downgraded = add_tasks_from_raw(state, txt)
            save_state(state)
            text, markup = render_tasks_view(state)
            note = f"Added <code>{added}</code> task(s)."
            if downgraded:
                note += f" (<code>{downgraded}</code> added as <code>•</code> — max <code>{MAX_STARS}</code> <code>*</code> reached.)"
            await update.message.reply_text(f"{note}\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if mode and mode.startswith("edit:"):
            tid = int(mode.split(":", 1)[1])
            state["input_mode"] = None
            for t in state["tasks"]:
                if t["id"] == tid:
                    t["text"] = txt
                    break
            save_state(state)
            text, markup = render_tasks_view(state)
            await update.message.reply_text(f"Updated <code>#{tid}</code>.\n\n{text}", parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        await _record_entry(update, state, txt, echo_text=False)


async def voice_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update) or not update.message or not update.message.voice:
        return

    await context.bot.send_chat_action(
        chat_id=update.message.chat_id, action=ChatAction.TYPING
    )

    tg_file = await context.bot.get_file(update.message.voice.file_id)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        ogg_path = tmp.name

    try:
        await tg_file.download_to_drive(ogg_path)
        transcript = await asyncio.to_thread(transcribe_audio_sync, ogg_path)
    finally:
        if os.path.exists(ogg_path):
            os.remove(ogg_path)

    if not transcript:
        await update.message.reply_text(
            "<code>[VOICE ERROR]</code> Could not transcribe audio.",
            parse_mode=ParseMode.HTML,
        )
        return

    m = re.match(r"^(?:task|todo)[\s:,-]+(.+)$", transcript, re.IGNORECASE | re.DOTALL)
    if m:
        transcript = f"• {m.group(1).strip()}"

    async with STATE_LOCK:
        state = load_state()
        reset_if_pending(state)
        state["input_mode"] = None
        await _record_entry(update, state, transcript, echo_text=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.warning("Transient error: %s", context.error)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("wakeup", "Start day & triage leftovers"),
        BotCommand("sleep", "Close day & export table"),
        BotCommand("help", "Command reference"),
    ])


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler(["help", "start"], help_cmd))
    app.add_handler(CommandHandler("wakeup", wakeup_cmd))
    app.add_handler(CommandHandler("sleep", sleep_cmd))
    app.add_handler(CommandHandler(["export", "e"], export_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CommandHandler(["tasks", "t"], tasks_cmd))
    app.add_handler(CommandHandler(["add", "a"], add_cmd))
    app.add_handler(CommandHandler(["star", "s"], star_cmd))
    app.add_handler(CommandHandler(["done", "d"], done_cmd))
    app.add_handler(CommandHandler(["mig", "m"], mig_cmd))
    app.add_handler(CommandHandler(["cancel", "c"], cancel_cmd))
    app.add_handler(CommandHandler("rev", rev_cmd))
    app.add_handler(CommandHandler("edit", edit_cmd))
    app.add_handler(CommandHandler("del", del_cmd))

    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.VOICE, voice_message_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
    app.add_error_handler(error_handler)

    logger.info("Bot polling started...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()