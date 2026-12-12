import time
import asyncio
import logging
import weakref

from telegram.error import (
    BadRequest,
    Forbidden
)

from database import database
from keyboards import back_menu


# ==========================================
# AZHAR PLUS 2.0
# SINGLE MESSAGE INTERFACE
# ==========================================

logger = logging.getLogger(__name__)

_locks = weakref.WeakValueDictionary()


# ==========================================
# DATABASE INITIALIZATION
# ==========================================

def init_interface():

    with database() as cur:

        cur.execute("""
            CREATE TABLE IF NOT EXISTS ui_messages (
                telegram_id BIGINT PRIMARY KEY,
                message_id BIGINT NOT NULL,
                updated_at BIGINT NOT NULL
            );
        """)

    print(
        "Azhar Interface initialized!",
        flush=True
    )


# ==========================================
# USER LOCK
# ==========================================

def get_ui_lock(tg_id):

    tg_id = int(tg_id)

    lock = _locks.get(tg_id)

    if lock is None:

        lock = asyncio.Lock()

        _locks[tg_id] = lock

    return lock


# ==========================================
# MESSAGE STORAGE
# ==========================================

def get_main_message(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT message_id
            FROM ui_messages
            WHERE telegram_id = %s
        """, (tg_id,))

        row = cur.fetchone()

        if not row:
            return None

        return row["message_id"]


def save_main_message(tg_id, message_id):

    with database() as cur:

        cur.execute("""
            INSERT INTO ui_messages (
                telegram_id,
                message_id,
                updated_at
            )

            VALUES (%s, %s, %s)

            ON CONFLICT (telegram_id)

            DO UPDATE SET
                message_id = EXCLUDED.message_id,
                updated_at = EXCLUDED.updated_at

        """, (
            tg_id,
            message_id,
            int(time.time())
        ))


def forget_main_message(tg_id):

    with database() as cur:

        cur.execute("""
            DELETE FROM ui_messages
            WHERE telegram_id = %s
        """, (tg_id,))


# ==========================================
# SAFE MESSAGE DELETION
# ==========================================

async def safe_delete(
    context,
    chat_id,
    message_id
):

    if not message_id:
        return False

    try:

        await context.bot.delete_message(
            chat_id=chat_id,
            message_id=message_id
        )

        return True

    except (BadRequest, Forbidden):

        return False


# ==========================================
# DELETE USER INPUT
# ==========================================

async def delete_input(update, context):

    message = update.message

    if not message:
        return False

    if update.effective_chat.type != "private":
        return False

    return await safe_delete(
        context,
        message.chat_id,
        message.message_id
    )


# ==========================================
# MAIN RENDER ENGINE
# ==========================================

async def render(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None
):

    tg_id = int(tg_id)

    text = str(text or "").strip()

    if not text:

        text = "AZHAR PLUS"

    # Conservative Telegram message limit

    if len(text.encode("utf-16-le")) // 2 > 4096:

        raise ValueError(
            "UI message is too long"
        )

    lock = get_ui_lock(tg_id)

    async with lock:

        message_id = await asyncio.to_thread(
            get_main_message,
            tg_id
        )

        # Edit the existing main message

        if message_id:

            try:

                await context.bot.edit_message_text(
                    chat_id=tg_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=keyboard,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True
                )

                return message_id

            except BadRequest as error:

                reason = str(error).lower()

                # Same content:
                # nothing needs to be changed

                if "message is not modified" in reason:

                    return message_id

                # Only create a replacement if
                # the previous message cannot be edited

                replaceable_errors = (
                    "message to edit not found",
                    "message can't be edited",
                    "message can not be edited",
                    "message cannot be edited"
                )

                if not any(
                    item in reason
                    for item in replaceable_errors
                ):

                    raise

        # Create a new main message

        message = await context.bot.send_message(
            chat_id=tg_id,
            text=text,
            reply_markup=keyboard,
            parse_mode=parse_mode,
            disable_web_page_preview=True
        )

        await asyncio.to_thread(
            save_main_message,
            tg_id,
            message.message_id
        )

        # Remove obsolete menu buttons

        if message_id:

            try:

                await context.bot.edit_message_reply_markup(
                    chat_id=tg_id,
                    message_id=message_id,
                    reply_markup=None
                )

            except (BadRequest, Forbidden):

                pass

        return message.message_id


# ==========================================
# CALLBACK INTERFACE
# ==========================================

async def show(
    query,
    context,
    text,
    keyboard=None,
    parse_mode=None
):

    if not query or not query.message:
        return None

    if query.message.chat.type != "private":
        return None

    return await render(
        context=context,
        tg_id=query.from_user.id,
        text=text,
        keyboard=keyboard,
        parse_mode=parse_mode
    )


# ==========================================
# CHECK MAIN MESSAGE
# ==========================================

async def is_main_message(query):

    if not query or not query.message:
        return False

    if query.message.chat.type != "private":
        return False

    main_id = await asyncio.to_thread(
        get_main_message,
        query.from_user.id
    )

    return (
        main_id is not None
        and main_id == query.message.message_id
    )


# ==========================================
# LOADING SCREEN
# ==========================================

async def loading(
    context,
    tg_id,
    title="جاري تحميل البيانات",
    description=None
):

    text = (
        "⏳ AZHAR PLUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{title}...\n\n"
    )

    if description:

        text += f"{description}\n\n"

    text += "جاري معالجة طلبك."

    return await render(
        context,
        tg_id,
        text
    )


# ==========================================
# ERROR SCREEN
# ==========================================

async def show_error(
    context,
    tg_id,
    message=None,
    keyboard=None
):

    text = (
        "⚠️ AZHAR PLUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{message or 'حدث خطأ غير متوقع.'}\n\n"
        "يمكنك المحاولة مرة أخرى."
    )

    return await render(
        context,
        tg_id,
        text,
        keyboard or back_menu()
    )


# ==========================================
# SUCCESS SCREEN
# ==========================================

async def show_success(
    context,
    tg_id,
    message,
    keyboard=None
):

    text = (
        "✅ AZHAR PLUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{message}"
    )

    return await render(
        context,
        tg_id,
        text,
        keyboard or back_menu()
    )


# ==========================================
# RESET INTERFACE
# ==========================================

async def reset_interface(
    context,
    tg_id
):

    lock = get_ui_lock(tg_id)

    async with lock:

        message_id = await asyncio.to_thread(
            get_main_message,
            tg_id
        )

        if message_id:

            await safe_delete(
                context,
                tg_id,
                message_id
            )

        await asyncio.to_thread(
            forget_main_message,
            tg_id
        )


# ==========================================
# INDEPENDENT MESSAGES
# Notifications / Files / Announcements
# ==========================================

async def send_independent_message(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None
):

    return await context.bot.send_message(
        chat_id=tg_id,
        text=text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        disable_web_page_preview=True
          )
