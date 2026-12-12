import time
import asyncio
import logging
import weakref

from collections import OrderedDict

from telegram.error import (
    BadRequest,
    Forbidden,
    TelegramError
)

from database import database
from keyboards import back_menu


# ==========================================
# AZHAR PLUS
# SMART BOTTOM INTERFACE
# ==========================================

logger = logging.getLogger(__name__)

_locks = weakref.WeakValueDictionary()

_screens = OrderedDict()

MAX_SCREENS = 1000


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

            ALTER TABLE ui_messages
            ADD COLUMN IF NOT EXISTS
                last_external_id BIGINT
                NOT NULL DEFAULT 0;
        """)

    print(
        "Azhar Smart Interface initialized!",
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

def get_main_state(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT
                message_id,
                last_external_id
            FROM ui_messages
            WHERE telegram_id = %s
        """, (tg_id,))

        row = cur.fetchone()

        return dict(row) if row else None


def get_main_message(tg_id):

    state = get_main_state(tg_id)

    return (
        state["message_id"]
        if state else None
    )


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
            int(tg_id),
            int(message_id),
            int(time.time())
        ))


def forget_main_message(tg_id):

    with database() as cur:

        cur.execute("""
            DELETE FROM ui_messages
            WHERE telegram_id = %s
        """, (tg_id,))


def save_external_message(tg_id, message_id):

    with database() as cur:

        cur.execute("""
            UPDATE ui_messages

            SET last_external_id = GREATEST(
                last_external_id,
                %s
            )

            WHERE telegram_id = %s
        """, (
            int(message_id),
            int(tg_id)
        ))


# ==========================================
# SCREEN CACHE
# ==========================================

def remember_screen(
    tg_id,
    message_id,
    text,
    keyboard,
    parse_mode
):

    tg_id = int(tg_id)

    _screens[tg_id] = {
        "message_id": message_id,
        "text": text,
        "keyboard": keyboard,
        "parse_mode": parse_mode
    }

    _screens.move_to_end(tg_id)

    while len(_screens) > MAX_SCREENS:

        _screens.popitem(last=False)


def forget_screen(tg_id):

    _screens.pop(
        int(tg_id),
        None
    )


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

    except TelegramError:

        return False


async def remove_old_menu(
    context,
    tg_id,
    message_id
):

    if not message_id:
        return

    deleted = await safe_delete(
        context,
        tg_id,
        message_id
    )

    if deleted:
        return

    # If Telegram does not allow deletion,
    # disable buttons on the obsolete menu.

    try:

        await context.bot.edit_message_reply_markup(
            chat_id=tg_id,
            message_id=message_id,
            reply_markup=None
        )

    except TelegramError:
        pass


# ==========================================
# TRACK NEW MESSAGES
# ==========================================

async def mark_new_message(
    tg_id,
    message_id
):

    if not message_id:
        return

    tg_id = int(tg_id)

    lock = get_ui_lock(tg_id)

    async with lock:

        await asyncio.to_thread(
            save_external_message,
            tg_id,
            message_id
        )


# ==========================================
# DELETE USER INPUT
# ==========================================

async def delete_input(update, context):

    message = update.message

    if not message:
        return False

    if not update.effective_chat:
        return False

    if update.effective_chat.type != "private":
        return False

    deleted = await safe_delete(
        context,
        message.chat_id,
        message.message_id
    )

    try:

        await mark_new_message(
            message.chat_id,
            message.message_id
        )

    except Exception as error:

        logger.warning(
            "UI tracking: %s",
            type(error).__name__
        )

    return deleted


# ==========================================
# INTERNAL RENDER ENGINE
# ==========================================

async def _render_locked(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None,
    new=False
):

    state = await asyncio.to_thread(
        get_main_state,
        tg_id
    )

    old_id = (
        state["message_id"]
        if state else None
    )

    external_id = (
        state["last_external_id"]
        if state else 0
    )

    # A newer message exists below the menu.

    move_to_bottom = bool(
        old_id
        and external_id > old_id
    )

    # ======================================
    # EDIT CURRENT MENU
    # ======================================

    if (
        old_id
        and not new
        and not move_to_bottom
    ):

        try:

            await context.bot.edit_message_text(
                chat_id=tg_id,
                message_id=old_id,
                text=text,
                reply_markup=keyboard,
                parse_mode=parse_mode,
                disable_web_page_preview=True
            )

            remember_screen(
                tg_id,
                old_id,
                text,
                keyboard,
                parse_mode
            )

            return old_id

        except BadRequest as error:

            reason = str(error).lower()

            if "message is not modified" in reason:

                remember_screen(
                    tg_id,
                    old_id,
                    text,
                    keyboard,
                    parse_mode
                )

                return old_id

            replaceable_errors = (
                "message to edit not found",
                "message can't be edited",
                "message can not be edited",
                "message cannot be edited",
                "there is no text in the message"
            )

            if not any(
                item in reason
                for item in replaceable_errors
            ):

                raise

    # ======================================
    # SEND NEW MENU AT THE BOTTOM
    # ======================================

    message = await context.bot.send_message(
        chat_id=tg_id,
        text=text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        disable_web_page_preview=True
    )

    try:

        await asyncio.to_thread(
            save_main_message,
            tg_id,
            message.message_id
        )

    except Exception:

        await remove_old_menu(
            context,
            tg_id,
            message.message_id
        )

        raise

    remember_screen(
        tg_id,
        message.message_id,
        text,
        keyboard,
        parse_mode
    )

    # Delete the obsolete menu only after
    # the new menu was successfully saved.

    if old_id and old_id != message.message_id:

        await remove_old_menu(
            context,
            tg_id,
            old_id
        )

    return message.message_id


# ==========================================
# MAIN RENDER ENGINE
# ==========================================

async def render(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None,
    new=False
):

    tg_id = int(tg_id)

    text = str(text or "").strip()

    if not text:

        text = "AZHAR PLUS"

    if len(
        text.encode("utf-16-le")
    ) // 2 > 4096:

        raise ValueError(
            "UI message is too long"
        )

    lock = get_ui_lock(tg_id)

    async with lock:

        return await _render_locked(
            context,
            tg_id,
            text,
            keyboard,
            parse_mode,
            new
        )


# ==========================================
# FORCE NEW MENU
# ==========================================

async def render_new(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None
):

    return await render(
        context=context,
        tg_id=tg_id,
        text=text,
        keyboard=keyboard,
        parse_mode=parse_mode,
        new=True
    )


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

    return bool(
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

    tg_id = int(tg_id)

    lock = get_ui_lock(tg_id)

    async with lock:

        message_id = await asyncio.to_thread(
            get_main_message,
            tg_id
        )

        if message_id:

            await remove_old_menu(
                context,
                tg_id,
                message_id
            )

        await asyncio.to_thread(
            forget_main_message,
            tg_id
        )

        forget_screen(tg_id)


# ==========================================
# MOVE CURRENT MENU TO BOTTOM
# ==========================================

async def _refresh_locked(
    context,
    tg_id,
    message_id
):

    await asyncio.to_thread(
        save_external_message,
        tg_id,
        message_id
    )

    state = await asyncio.to_thread(
        get_main_state,
        tg_id
    )

    screen = _screens.get(tg_id)

    if not state or not screen:

        return None

    if (
        screen["message_id"]
        != state["message_id"]
    ):

        return None

    if message_id <= state["message_id"]:

        return state["message_id"]

    return await _render_locked(
        context,
        tg_id,
        screen["text"],
        screen["keyboard"],
        screen["parse_mode"],
        new=True
    )


async def refresh_after_message(
    context,
    tg_id,
    message_id
):

    tg_id = int(tg_id)

    lock = get_ui_lock(tg_id)

    async with lock:

        return await _refresh_locked(
            context,
            tg_id,
            message_id
        )


# ==========================================
# INDEPENDENT MESSAGES
# Notifications / Announcements
# ==========================================

async def send_independent_message(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None
):

    tg_id = int(tg_id)

    lock = get_ui_lock(tg_id)

    async with lock:

        message = await context.bot.send_message(
            chat_id=tg_id,
            text=text,
            reply_markup=keyboard,
            parse_mode=parse_mode,
            disable_web_page_preview=True
        )

        try:

            await _refresh_locked(
                context,
                tg_id,
                message.message_id
            )

        except Exception as error:

            logger.warning(
                "UI refresh: %s",
                type(error).__name__
            )

        return message


# ==========================================
# INDEPENDENT DOCUMENTS
# ==========================================

async def send_independent_document(
    context,
    tg_id,
    document,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    tg_id = int(tg_id)

    lock = get_ui_lock(tg_id)

    async with lock:

        message = await context.bot.send_document(
            chat_id=tg_id,
            document=document,
            caption=caption,
            reply_markup=keyboard,
            parse_mode=parse_mode,
            **kwargs
        )

        try:

            await _refresh_locked(
                context,
                tg_id,
                message.message_id
            )

        except Exception as error:

            logger.warning(
                "UI document refresh: %s",
                type(error).__name__
            )

        return message


# ==========================================
# END OF SMART INTERFACE
# ==========================================
