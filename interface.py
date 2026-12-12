import time
import asyncio
import logging
import weakref

from collections import OrderedDict
from telegram.error import BadRequest, TelegramError

from database import database
from keyboards import back_menu


# ==========================================
# AZHAR PLUS 2.1
# SMART BOTTOM INTERFACE
# ==========================================

logger = logging.getLogger(__name__)

_locks = weakref.WeakValueDictionary()
_screens = OrderedDict()

MAX_SCREENS = 1000
MAX_TEXT_LENGTH = 4096


# ==========================================
# DATABASE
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

            ALTER TABLE ui_messages
            ADD COLUMN IF NOT EXISTS
                needs_reposition BOOLEAN
                NOT NULL DEFAULT FALSE;
        """)

    print(
        "Azhar Plus 2.1 Smart Interface initialized!",
        flush=True
    )


# ==========================================
# USER LOCKS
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
                last_external_id,
                needs_reposition
            FROM ui_messages
            WHERE telegram_id = %s
        """, (int(tg_id),))

        row = cur.fetchone()

        return dict(row) if row else None


def get_main_message(tg_id):

    state = get_main_state(tg_id)

    return state["message_id"] if state else None


def save_main_message(tg_id, message_id):

    with database() as cur:

        cur.execute("""
            INSERT INTO ui_messages (
                telegram_id,
                message_id,
                updated_at,
                needs_reposition
            )

            VALUES (%s, %s, %s, FALSE)

            ON CONFLICT (telegram_id)
            DO UPDATE SET
                message_id = EXCLUDED.message_id,
                updated_at = EXCLUDED.updated_at,
                needs_reposition = FALSE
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
        """, (int(tg_id),))


def save_external_message(
    tg_id,
    message_id,
    force=False
):

    with database() as cur:

        cur.execute("""
            UPDATE ui_messages

            SET
                last_external_id = GREATEST(
                    last_external_id,
                    %s
                ),

                needs_reposition = (
                    needs_reposition
                    OR %s
                    OR %s > message_id
                )

            WHERE telegram_id = %s

        """, (
            int(message_id),
            bool(force),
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
        "message_id": int(message_id),
        "text": text,
        "keyboard": keyboard,
        "parse_mode": parse_mode
    }

    _screens.move_to_end(tg_id)

    while len(_screens) > MAX_SCREENS:

        _screens.popitem(last=False)


def forget_screen(tg_id):

    _screens.pop(int(tg_id), None)


def normalize_text(text):

    text = str(text or "").strip()

    if not text:
        text = "🎓 AZHAR PLUS"

    length = len(
        text.encode("utf-16-le")
    ) // 2

    if length > MAX_TEXT_LENGTH:

        raise ValueError(
            "UI message exceeds Telegram limit"
        )

    return text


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
            chat_id=int(chat_id),
            message_id=int(message_id)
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
        return False

    deleted = await safe_delete(
        context,
        tg_id,
        message_id
    )

    if deleted:
        return True

    # If Telegram refuses deletion,
    # disable the old menu buttons instead.

    try:

        await context.bot.edit_message_reply_markup(
            chat_id=int(tg_id),
            message_id=int(message_id),
            reply_markup=None
        )

    except TelegramError:

        pass

    return False


# ==========================================
# TRACK EXTERNAL MESSAGES
# ==========================================

async def mark_new_message(
    tg_id,
    message_id
):

    if not message_id:
        return

    tg_id = int(tg_id)

    async with get_ui_lock(tg_id):

        await asyncio.to_thread(
            save_external_message,
            tg_id,
            message_id,
            True
        )


# ==========================================
# DELETE USER INPUT
# ==========================================

async def delete_input(update, context):

    message = update.message
    chat = update.effective_chat

    if not message or not chat:
        return False

    if chat.type != "private":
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
            "UI input tracking: %s",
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

    tg_id = int(tg_id)
    text = normalize_text(text)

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

    needs_reposition = bool(
        state
        and state.get("needs_reposition")
    )

    move_to_bottom = bool(
        old_id
        and (
            external_id > old_id
            or needs_reposition
        )
    )

    # ======================================
    # EDIT THE CURRENT MENU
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
    # CREATE NEW MENU AT THE BOTTOM
    # ======================================

    message = await context.bot.send_message(
        chat_id=tg_id,
        text=text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        disable_web_page_preview=True
    )

    new_id = message.message_id

    try:

        await asyncio.to_thread(
            save_main_message,
            tg_id,
            new_id
        )

    except Exception:

        await remove_old_menu(
            context,
            tg_id,
            new_id
        )

        raise

    remember_screen(
        tg_id,
        new_id,
        text,
        keyboard,
        parse_mode
    )

    # Only remove the old UI message.
    # Never delete support notifications,
    # documents or independent messages.

    if old_id and old_id != new_id:

        await remove_old_menu(
            context,
            tg_id,
            old_id
        )

    return new_id


# ==========================================
# MAIN RENDER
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

    async with get_ui_lock(tg_id):

        return await _render_locked(
            context,
            tg_id,
            text,
            keyboard,
            parse_mode,
            new
        )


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

    tg_id = query.from_user.id

    async with get_ui_lock(tg_id):

        current_id = await asyncio.to_thread(
            get_main_message,
            tg_id
        )

        external = (
            current_id != query.message.message_id
        )

        if external:

            await asyncio.to_thread(
                save_external_message,
                tg_id,
                query.message.message_id,
                True
            )

        return await _render_locked(
            context,
            tg_id,
            text,
            keyboard,
            parse_mode,
            new=external
        )


# ==========================================
# VERIFY CURRENT MENU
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

    async with get_ui_lock(tg_id):

        message_id = await asyncio.to_thread(
            get_main_message,
            tg_id
        )

        await asyncio.to_thread(
            forget_main_message,
            tg_id
        )

        forget_screen(tg_id)

        if message_id:

            await remove_old_menu(
                context,
                tg_id,
                message_id
            )


# ==========================================
# AUTOMATIC BOTTOM REFRESH
# ==========================================

async def _refresh_locked(
    context,
    tg_id,
    message_id
):

    tg_id = int(tg_id)

    await asyncio.to_thread(
        save_external_message,
        tg_id,
        message_id,
        False
    )

    state = await asyncio.to_thread(
        get_main_state,
        tg_id
    )

    if not state:
        return None

    current_id = state["message_id"]

    if (
        message_id <= current_id
        and not state.get("needs_reposition")
        and state["last_external_id"] <= current_id
    ):

        return current_id

    screen = _screens.get(tg_id)

    # After a restart, the previous screen
    # may not exist in memory.

    if (
        screen is None
        or screen["message_id"] != current_id
    ):

        return await _render_locked(
            context,
            tg_id,
            (
                "🎓 AZHAR PLUS\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "اضغط للعودة إلى القائمة الرئيسية."
            ),
            back_menu(),
            new=True
        )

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

    async with get_ui_lock(tg_id):

        return await _refresh_locked(
            context,
            tg_id,
            message_id
        )


# ==========================================
# GENERIC INDEPENDENT MESSAGES
# ==========================================

async def send_independent(
    context,
    tg_id,
    method,
    **kwargs
):

    tg_id = int(tg_id)

    allowed_methods = {
        "send_message",
        "send_document",
        "send_photo",
        "send_video",
        "send_audio",
        "send_voice",
        "send_animation",
        "send_sticker"
    }

    if method not in allowed_methods:

        raise ValueError(
            "Unsupported independent message type"
        )

    kwargs.pop("chat_id", None)

    sender = getattr(context.bot, method)

    async with get_ui_lock(tg_id):

        message = await sender(
            chat_id=tg_id,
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
                "Independent message refresh: %s",
                type(error).__name__
            )

        return message


# ==========================================
# TEXT MESSAGES
# ==========================================

async def send_independent_message(
    context,
    tg_id,
    text,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    kwargs.setdefault(
        "disable_web_page_preview",
        True
    )

    return await send_independent(
        context,
        tg_id,
        "send_message",
        text=text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# DOCUMENTS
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

    return await send_independent(
        context,
        tg_id,
        "send_document",
        document=document,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# PHOTOS
# ==========================================

async def send_independent_photo(
    context,
    tg_id,
    photo,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    return await send_independent(
        context,
        tg_id,
        "send_photo",
        photo=photo,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# VIDEOS
# ==========================================

async def send_independent_video(
    context,
    tg_id,
    video,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    return await send_independent(
        context,
        tg_id,
        "send_video",
        video=video,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# AUDIO
# ==========================================

async def send_independent_audio(
    context,
    tg_id,
    audio,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    return await send_independent(
        context,
        tg_id,
        "send_audio",
        audio=audio,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# VOICE MESSAGES
# ==========================================

async def send_independent_voice(
    context,
    tg_id,
    voice,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    return await send_independent(
        context,
        tg_id,
        "send_voice",
        voice=voice,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# ANIMATIONS
# ==========================================

async def send_independent_animation(
    context,
    tg_id,
    animation,
    caption=None,
    keyboard=None,
    parse_mode=None,
    **kwargs
):

    return await send_independent(
        context,
        tg_id,
        "send_animation",
        animation=animation,
        caption=caption,
        reply_markup=keyboard,
        parse_mode=parse_mode,
        **kwargs
    )


# ==========================================
# AZHAR PLUS 2.1
# END OF SMART INTERFACE
# ==========================================
