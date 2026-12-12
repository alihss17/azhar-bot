import time
import uuid
import asyncio
import logging
import re

from urllib.parse import urlsplit

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K

from telegram.error import (
    Forbidden,
    RetryAfter,
    TelegramError
)

from config import Config
from database import database
from ai_engine import global_usage

from keyboards import (
    is_admin,
    admin_menu,
    admin_user_menu,
    back_button
)

from interface import (
    render,
    delete_input
)


# ==========================================
# AZHAR PLUS 2.0
# ADMIN CONTROL ENGINE
# ==========================================

logger = logging.getLogger(__name__)

ADMIN_PAGE_SIZE = 8
SEND_DELAY = 0.15


# ==========================================
# DATABASE INITIALIZATION
# ==========================================

def init_admin():

    with database() as cur:

        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_blocks (
                telegram_id BIGINT PRIMARY KEY,
                blocked_by BIGINT NOT NULL,
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_broadcasts (
                id BIGSERIAL PRIMARY KEY,
                request_id TEXT UNIQUE NOT NULL,
                admin_id BIGINT NOT NULL,
                scope TEXT NOT NULL,
                message_type TEXT NOT NULL,
                recipients INTEGER DEFAULT 0,
                success_count INTEGER DEFAULT 0,
                failed_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'running',
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_audit (
                id BIGSERIAL PRIMARY KEY,
                admin_id BIGINT NOT NULL,
                action TEXT NOT NULL,
                details TEXT DEFAULT '',
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_opt_out (
                telegram_id BIGINT PRIMARY KEY
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE
            );
        """)

        cur.execute("""
            INSERT INTO admin_settings (
                setting_key,
                setting_value
            )

            VALUES
                ('maintenance', '0'),
                ('ai_paused', '0')

            ON CONFLICT DO NOTHING
        """)

        cur.execute("""
            UPDATE admin_broadcasts
            SET status = 'interrupted'
            WHERE status = 'running'
        """)

    print(
        "Azhar Admin initialized!",
        flush=True
    )


# ==========================================
# ADMIN SECURITY
# ==========================================

def require_admin(admin_id):

    if not is_admin(admin_id):

        raise PermissionError(
            "Administrator access required"
        )


def authorized(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == "private"
        and is_admin(
            update.effective_user.id
        )
    )


def admin_back():

    return K([
        [
            B(
                "↩ لوحة التحكم",
                callback_data="admin"
            )
        ],
        back_button()
    ])


def audit(admin_id, action, details=""):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_audit (
                admin_id,
                action,
                details,
                created_at
            )

            VALUES (%s, %s, %s, %s)
        """, (
            admin_id,
            action,
            str(details)[:500],
            int(time.time())
        ))


# ==========================================
# SYSTEM SETTINGS
# ==========================================

def get_setting(key, default="0"):

    with database() as cur:

        cur.execute("""
            SELECT setting_value
            FROM admin_settings
            WHERE setting_key = %s
        """, (key,))

        row = cur.fetchone()

        return (
            row["setting_value"]
            if row else default
        )


def set_setting(admin_id, key, value):

    require_admin(admin_id)

    if key not in (
        "maintenance",
        "ai_paused"
    ):

        raise ValueError(
            "Invalid setting"
        )

    value = str(value)

    if value not in ("0", "1"):
        raise ValueError("Invalid value")

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_settings (
                setting_key,
                setting_value
            )

            VALUES (%s, %s)

            ON CONFLICT (setting_key)

            DO UPDATE SET
                setting_value =
                EXCLUDED.setting_value
        """, (
            key,
            value
        ))

    audit(
        admin_id,
        "setting_changed",
        f"{key}={value}"
    )


def maintenance_enabled():

    return get_setting(
        "maintenance"
    ) == "1"


def ai_paused():

    return get_setting(
        "ai_paused"
    ) == "1"


# ==========================================
# BLOCK / UNBLOCK
# ==========================================

def is_blocked(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT 1
            FROM admin_blocks
            WHERE telegram_id = %s
        """, (tg_id,))

        return cur.fetchone() is not None


def block_user(admin_id, target_id):

    require_admin(admin_id)

    if is_admin(target_id):

        raise ValueError(
            "لا يمكن حظر حساب إداري."
        )

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_blocks (
                telegram_id,
                blocked_by,
                created_at
            )

            VALUES (%s, %s, %s)

            ON CONFLICT DO NOTHING
        """, (
            target_id,
            admin_id,
            int(time.time())
        ))

    audit(
        admin_id,
        "user_blocked",
        str(target_id)
    )


def unblock_user(admin_id, target_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            DELETE FROM admin_blocks
            WHERE telegram_id = %s
        """, (target_id,))

    audit(
        admin_id,
        "user_unblocked",
        str(target_id)
    )


# ==========================================
# ANNOUNCEMENT PREFERENCES
# ==========================================

def set_announcement_preference(
    tg_id,
    enabled
):

    with database() as cur:

        if enabled:

            cur.execute("""
                DELETE FROM admin_opt_out
                WHERE telegram_id = %s
            """, (tg_id,))

        else:

            cur.execute("""
                INSERT INTO admin_opt_out (
                    telegram_id
                )

                SELECT telegram_id
                FROM users
                WHERE telegram_id = %s

                ON CONFLICT DO NOTHING
            """, (tg_id,))


# ==========================================
# USER SEARCH
# ==========================================

def get_users(
    admin_id,
    search="",
    page=0
):

    require_admin(admin_id)

    search = str(search or "")[:100]

    pattern = f"%{search}%"

    page = max(0, int(page))

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM users

            WHERE fullname ILIKE %s

            OR CAST(
                telegram_id AS TEXT
            ) = %s
        """, (
            pattern,
            search
        ))

        total = cur.fetchone()["total"]

        max_page = max(
            0,
            (total - 1) // ADMIN_PAGE_SIZE
        )

        page = min(page, max_page)

        cur.execute("""
            SELECT
                u.telegram_id,
                u.fullname,
                u.notifications,

                EXISTS (
                    SELECT 1
                    FROM admin_blocks b

                    WHERE b.telegram_id =
                        u.telegram_id
                ) AS blocked

            FROM users u

            WHERE u.fullname ILIKE %s

            OR CAST(
                u.telegram_id AS TEXT
            ) = %s

            ORDER BY u.fullname, u.telegram_id

            LIMIT %s
            OFFSET %s
        """, (
            pattern,
            search,
            ADMIN_PAGE_SIZE,
            page * ADMIN_PAGE_SIZE
        ))

        users = [
            dict(row)
            for row in cur.fetchall()
        ]

    return users, total, page, max_page


def get_user_details(
    admin_id,
    target_id
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT
                telegram_id,
                fullname,
                notifications

            FROM users

            WHERE telegram_id = %s
        """, (target_id,))

        row = cur.fetchone()

        if not row:
            return None

        user = dict(row)

        cur.execute("""
            SELECT COUNT(*) AS completed

            FROM study_progress

            WHERE telegram_id = %s

            AND completed = TRUE
        """, (target_id,))

        user["completed"] = (
            cur.fetchone()["completed"]
        )

        cur.execute("""
            SELECT COALESCE(
                SUM(duration_minutes), 0
            ) AS minutes

            FROM study_sessions

            WHERE telegram_id = %s
        """, (target_id,))

        user["minutes"] = (
            cur.fetchone()["minutes"]
        )

    user["blocked"] = is_blocked(
        target_id
    )

    return user


# ==========================================
# ADMIN STATISTICS
# ==========================================

def get_admin_stats(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total
            FROM users
        """)

        total_users = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total
            FROM users
            WHERE notifications = 1
        """)

        subscribers = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total
            FROM admin_blocks
        """)

        blocked = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT
                COUNT(*) AS campaigns,

                COALESCE(
                    SUM(success_count), 0
                ) AS delivered,

                COALESCE(
                    SUM(failed_count), 0
                ) AS failed

            FROM admin_broadcasts
        """)

        broadcasts = dict(
            cur.fetchone()
        )

        cur.execute("""
            SELECT COUNT(*) AS total
            FROM quiz_results
        """)

        quizzes = (
            cur.fetchone()["total"]
        )

    usage = global_usage()

    return {
        "users": total_users,
        "subscribers": subscribers,
        "blocked": blocked,
        "campaigns": broadcasts["campaigns"],
        "delivered": broadcasts["delivered"],
        "failed": broadcasts["failed"],
        "quizzes": quizzes,
        "ai_used": usage["used"],
        "ai_limit": usage["limit"]
    }


# ==========================================
# RECIPIENTS
# ==========================================

def get_recipients(
    admin_id,
    scope,
    selected=None
):

    require_admin(admin_id)

    selected = list(
        set(selected or [])
    )

    if scope not in (
        "all",
        "one",
        "selected"
    ):

        raise ValueError(
            "Invalid recipient scope"
        )

    if scope == "one" and len(selected) != 1:

        raise ValueError(
            "Select exactly one user"
        )

    if scope == "selected" and not selected:

        return []

    with database() as cur:

        sql = """
            SELECT u.telegram_id

            FROM users u

            WHERE NOT EXISTS (
                SELECT 1
                FROM admin_blocks b

                WHERE b.telegram_id =
                    u.telegram_id
            )
        """

        params = []

        if scope != "all":

            sql += """
                AND u.telegram_id = ANY(%s)
            """

            params.append(selected)

        if scope != "one":

            sql += """
                AND NOT EXISTS (
                    SELECT 1
                    FROM admin_opt_out o

                    WHERE o.telegram_id =
                        u.telegram_id
                )
            """

        sql += " ORDER BY u.telegram_id"

        cur.execute(
            sql,
            tuple(params)
        )

        return [
            row["telegram_id"]
            for row in cur.fetchall()
        ]


def recipient_allowed(
    admin_id,
    scope,
    target_id
):

    check_scope = (
        "one"
        if scope == "one"
        else "selected"
    )

    recipients = get_recipients(
        admin_id,
        check_scope,
        [target_id]
    )

    return target_id in recipients


# ==========================================
# BROADCAST HISTORY
# ==========================================

def create_broadcast(
    admin_id,
    draft
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_broadcasts (
                request_id,
                admin_id,
                scope,
                message_type,
                recipients,
                created_at
            )

            VALUES (
                %s, %s, %s,
                %s, %s, %s
            )

            ON CONFLICT (request_id)
            DO NOTHING

            RETURNING id
        """, (
            draft["id"],
            admin_id,
            draft["scope"],
            draft["kind"],
            len(draft["recipients"]),
            int(time.time())
        ))

        row = cur.fetchone()

        return (
            row["id"]
            if row else None
        )


def update_broadcast(
    admin_id,
    broadcast_id,
    success,
    failed,
    status="running"
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            UPDATE admin_broadcasts

            SET
                success_count = %s,
                failed_count = %s,
                status = %s

            WHERE id = %s

            AND admin_id = %s
        """, (
            success,
            failed,
            status,
            broadcast_id,
            admin_id
        ))


def get_broadcast_history(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM admin_broadcasts

            ORDER BY id DESC

            LIMIT 10
        """)

        return [
            dict(row)
            for row in cur.fetchall()
        ]


# ==========================================
# COMPOSE MESSAGE
# ==========================================

def new_draft(scope, selected=None):

    return {
        "id": uuid.uuid4().hex[:16],
        "scope": scope,
        "selected": selected or [],
        "recipients": [],
        "kind": None,
        "text": "",
        "file_id": None,
        "button": None,
        "created_at": time.time()
    }


def extract_message(message):

    if message.media_group_id:

        raise ValueError(
            "أرسل مرفقاً واحداً في كل رسالة."
        )

    if message.photo:

        return {
            "kind": "photo",
            "file_id": message.photo[-1].file_id,
            "text": message.caption or ""
        }

    if message.video:

        return {
            "kind": "video",
            "file_id": message.video.file_id,
            "text": message.caption or ""
        }

    if message.document:

        return {
            "kind": "document",
            "file_id": message.document.file_id,
            "text": message.caption or ""
        }

    if message.text:

        return {
            "kind": "text",
            "file_id": None,
            "text": message.text
        }

    raise ValueError(
        "أرسل نصاً أو صورة أو فيديو أو ملفاً."
    )


def get_message_keyboard(draft):

    button = draft.get("button")

    if not button:
        return None

    return K([
        [
            B(
                button["label"],
                url=button["url"]
            )
        ]
    ])


def parse_button(text):

    if "|" not in text:

        raise ValueError(
            "استخدم الصيغة: اسم الزر | الرابط"
        )

    label, url = [
        value.strip()
        for value in text.split("|", 1)
    ]

    parsed = urlsplit(url)

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or len(url) > 2000
        or any(c.isspace() for c in url)
        or "\\" in url
    ):

        raise ValueError(
            "أدخل رابط HTTPS صالحاً."
        )

    if not label or len(label) > 60:

        raise ValueError(
            "اسم الزر يجب أن يكون قصيراً."
        )

    return {
        "label": label,
        "url": url
    }


# ==========================================
# ADMIN MAIN SCREEN
# ==========================================

async def show_admin(context, admin_id):

    require_admin(admin_id)

    context.user_data.pop(
        "admin_step",
        None
    )

    text, keyboard = admin_menu(
        admin_id
    )

    await render(
        context,
        admin_id,
        text,
        keyboard
    )


# ==========================================
# USERS SCREEN
# ==========================================

async def show_users(
    context,
    admin_id,
    page=0
):

    require_admin(admin_id)

    search = context.user_data.get(
        "admin_search",
        ""
    )

    users, total, page, max_page = (
        await asyncio.to_thread(
            get_users,
            admin_id,
            search,
            page
        )
    )

    text = (
        "👥 إدارة المستخدمين\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"عدد النتائج: {total}\n"
        f"الصفحة: {page + 1}/{max_page + 1}\n\n"
    )

    rows = []

    for index, user in enumerate(
        users,
        start=page * ADMIN_PAGE_SIZE + 1
    ):

        name = user["fullname"][:70]

        tg_id = user["telegram_id"]

        status = (
            "🚫"
            if user["blocked"]
            else "✅"
        )

        text += (
            f"{index}. {status} {name}\n"
            f"ID: {tg_id}\n\n"
        )

        rows.append([
            B(
                f"{status} {name[:40]}",
                callback_data=(
                    f"admin_info_{tg_id}"
                )
            )
        ])

    if not users:

        text += "لا توجد نتائج."

    navigation = []

    if page > 0:

        navigation.append(
            B(
                "◀ السابق",
                callback_data=(
                    f"admin_page_{page - 1}"
                )
            )
        )

    if page < max_page:

        navigation.append(
            B(
                "التالي ▶",
                callback_data=(
                    f"admin_page_{page + 1}"
                )
            )
        )

    if navigation:
        rows.append(navigation)

    rows.extend([
        [
            B(
                "🔎 البحث عن طالب",
                callback_data="admin_search"
            )
        ],
        [
            B(
                "↩ لوحة التحكم",
                callback_data="admin"
            )
        ],
        back_button()
    ])

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


async def show_user_details(
    context,
    admin_id,
    target_id
):

    user = await asyncio.to_thread(
        get_user_details,
        admin_id,
        target_id
    )

    if not user:

        await render(
            context,
            admin_id,
            "لم يتم العثور على المستخدم.",
            admin_back()
        )

        return

    status = (
        "محظور 🚫"
        if user["blocked"]
        else "غير محظور ✅"
    )

    text = (
        "👤 معلومات المستخدم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: {user['fullname'][:150]}\n\n"
        f"Telegram ID: {target_id}\n\n"
        f"الحالة: {status}\n\n"

        f"المحاضرات المنجزة: "
        f"{user['completed']}\n\n"

        f"ساعات الدراسة: "
        f"{round(user['minutes'] / 60, 1)}"
    )

    await render(
        context,
        admin_id,
        text,
        admin_user_menu(
            admin_id,
            target_id
        )
    )


# ==========================================
# BROADCAST COMPOSITION
# ==========================================

async def start_compose(
    context,
    admin_id,
    scope,
    selected=None
):

    require_admin(admin_id)

    draft = new_draft(
        scope,
        selected
    )

    context.user_data["admin_draft"] = draft

    if (
        scope in ("one", "selected")
        and not selected
    ):

        context.user_data[
            "admin_step"
        ] = "recipients"

        await render(
            context,
            admin_id,
            (
                "🎯 تحديد المستلمين\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أرسل Telegram ID للطالب.\n\n"

                "لعدة طلاب، افصل الأرقام "
                "بفاصلة أو مسافة.\n\n"

                "يمكنك معرفة الأرقام من "
                "قائمة إدارة المستخدمين."
            ),
            admin_back()
        )

        return

    context.user_data[
        "admin_step"
    ] = "compose"

    await render(
        context,
        admin_id,
        (
            "📢 إنشاء رسالة جديدة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل الرسالة التي تريد نشرها.\n\n"

            "يدعم:\n"
            "📝 النصوص\n"
            "🖼 الصور\n"
            "🎥 الفيديوهات\n"
            "📎 الملفات\n\n"

            "لن يتم الإرسال قبل تأكيدك."
        ),
        admin_back()
    )


# ==========================================
# MESSAGE PREVIEW
# ==========================================

async def preview_message(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = context.user_data.get(
        "admin_draft"
    )

    if not draft or not draft.get("kind"):

        await show_admin(
            context,
            admin_id
        )

        return

    draft["recipients"] = (
        await asyncio.to_thread(
            get_recipients,
            admin_id,
            draft["scope"],
            draft["selected"]
        )
    )

    context.user_data[
        "admin_step"
    ] = "preview"

    types = {
        "text": "📝 نص",
        "photo": "🖼 صورة",
        "video": "🎥 فيديو",
        "document": "📎 ملف"
    }

    scopes = {
        "all": "جميع الطلاب المؤهلين",
        "one": "طالب محدد",
        "selected": "مجموعة مختارة"
    }

    count = len(
        draft["recipients"]
    )

    preview = draft["text"][:1800]

    if len(draft["text"]) > 1800:

        preview += "\n... بقية النص"

    text = (
        "👁 معاينة الرسالة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: {types[draft['kind']]}\n"

        f"المستلمون: "
        f"{scopes[draft['scope']]}\n"

        f"العدد: {count}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{preview or '(مرفق بدون نص)'}\n\n"

        "━━━━━━━━━━━━━━━━━━"
    )

    if draft.get("button"):

        text += (
            "\n\n🔗 الزر المرفق:\n"
            f"{draft['button']['label']}\n"
            f"{draft['button']['url'][:200]}"
        )

    rows = []

    if count:

        rows.append([
            B(
                f"✅ تأكيد الإرسال ({count})",
                callback_data=(
                    f"admin_confirm_{draft['id']}"
                )
            )
        ])

    else:

        text += (
            "\n\n⚠️ لا يوجد مستلمون مؤهلون."
        )

    rows.extend([
        [
            B(
                "🔗 إضافة أو تعديل زر",
                callback_data="admin_add_button"
            )
        ],
        [
            B(
                "✏️ تعديل الرسالة",
                callback_data="admin_edit_message"
            )
        ],
        [
            B(
                "❌ إلغاء الإرسال",
                callback_data="admin_cancel_send"
            )
        ]
    ])

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


# ==========================================
# SEND MESSAGE
# ==========================================

async def send_payload(
    context,
    target_id,
    draft
):

    keyboard = get_message_keyboard(
        draft
    )

    kind = draft["kind"]

    if kind == "text":

        await context.bot.send_message(
            chat_id=target_id,
            text=draft["text"],
            reply_markup=keyboard
        )

    elif kind == "photo":

        await context.bot.send_photo(
            chat_id=target_id,
            photo=draft["file_id"],
            caption=draft["text"],
            reply_markup=keyboard
        )

    elif kind == "video":

        await context.bot.send_video(
            chat_id=target_id,
            video=draft["file_id"],
            caption=draft["text"],
            reply_markup=keyboard
        )

    elif kind == "document":

        await context.bot.send_document(
            chat_id=target_id,
            document=draft["file_id"],
            caption=draft["text"],
            reply_markup=keyboard
        )

    else:

        raise ValueError(
            "Invalid message type"
        )


# ==========================================
# EXECUTE BROADCAST
# ==========================================

async def execute_broadcast(
    context,
    admin_id,
    request_id
):

    require_admin(admin_id)

    draft = context.user_data.get(
        "admin_draft"
    )

    if (
        not draft
        or draft["id"] != request_id
        or context.user_data.get(
            "admin_step"
        ) != "preview"
    ):

        return

    if time.time() - draft["created_at"] > 1800:

        context.user_data.pop(
            "admin_draft",
            None
        )

        context.user_data.pop(
            "admin_step",
            None
        )

        await render(
            context,
            admin_id,
            "انتهت صلاحية المسودة.",
            admin_back()
        )

        return

    context.user_data[
        "admin_step"
    ] = "sending"

    broadcast_id = (
        await asyncio.to_thread(
            create_broadcast,
            admin_id,
            draft
        )
    )

    if not broadcast_id:
        return

    recipients = draft["recipients"]

    total = len(recipients)

    success = 0
    failed = 0
    status = "interrupted"

    try:

        await render(
            context,
            admin_id,
            (
                "📤 جاري الإرسال\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"عدد المستلمين: {total}\n\n"
                "تم بدء عملية الإرسال."
            )
        )

        for target_id in recipients:

            require_admin(admin_id)

            try:

                allowed = (
                    await asyncio.to_thread(
                        recipient_allowed,
                        admin_id,
                        draft["scope"],
                        target_id
                    )
                )

                if not allowed:

                    failed += 1

                else:

                    try:

                        await send_payload(
                            context,
                            target_id,
                            draft
                        )

                    except RetryAfter as error:

                        delay = error.retry_after

                        if hasattr(
                            delay,
                            "total_seconds"
                        ):

                            delay = (
                                delay.total_seconds()
                            )

                        if float(delay) > 120:

                            raise

                        await asyncio.sleep(
                            float(delay) + 1
                        )

                        await send_payload(
                            context,
                            target_id,
                            draft
                        )

                    success += 1

            except Forbidden:

                failed += 1

            except TelegramError:

                failed += 1

            await asyncio.to_thread(
                update_broadcast,
                admin_id,
                broadcast_id,
                success,
                failed
            )

            processed = success + failed

            if (
                processed % 10 == 0
                or processed == total
            ):

                try:

                    await render(
                        context,
                        admin_id,
                        (
                            "📤 جاري الإرسال\n"
                            "━━━━━━━━━━━━━━━━━━\n\n"

                            f"التقدم: "
                            f"{processed}/{total}\n\n"

                            f"✅ نجح: {success}\n"

                            f"❌ فشل: {failed}"
                        )
                    )

                except TelegramError:

                    pass

            await asyncio.sleep(
                SEND_DELAY
            )

        status = "completed"

    finally:

        try:

            await asyncio.to_thread(
                update_broadcast,
                admin_id,
                broadcast_id,
                success,
                failed,
                status
            )

        finally:

            context.user_data.pop(
                "admin_draft",
                None
            )

            context.user_data.pop(
                "admin_step",
                None
            )

    await render(
        context,
        admin_id,
        (
            "📊 تقرير الإرسال\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"الحملة: #{broadcast_id}\n\n"

            f"👥 المستلمون: {total}\n\n"

            f"✅ تم قبول الإرسال: {success}\n\n"

            f"❌ فشل أو تم التخطي: {failed}\n\n"

            "انتهت عملية الإرسال."
        ),
        admin_back()
    )


# ==========================================
# ADMIN CALLBACK HANDLER
# ==========================================

async def handle_admin_callback(
    update,
    context
):

    query = update.callback_query

    if not authorized(update):

        if query:

            await query.answer(
                "غير مصرح لك.",
                show_alert=True
            )

        return

    admin_id = update.effective_user.id

    data = query.data

    await query.answer()

    if context.user_data.get(
        "admin_step"
    ) == "sending":

        return

    if data == "admin":

        context.user_data.pop(
            "admin_draft",
            None
        )

        await show_admin(
            context,
            admin_id
        )

    elif data in (
        "admin_broadcast",
        "admin_send_all"
    ):

        await start_compose(
            context,
            admin_id,
            "all"
        )

    elif data in (
        "admin_message",
        "admin_send_one"
    ):

        await start_compose(
            context,
            admin_id,
            "one"
        )

    elif data in (
        "admin_group",
        "admin_send_selected"
    ):

        await start_compose(
            context,
            admin_id,
            "selected"
        )

    elif data.startswith("admin_msg_"):

        target = int(
            data.removeprefix(
                "admin_msg_"
            )
        )

        await start_compose(
            context,
            admin_id,
            "one",
            [target]
        )

    elif data == "admin_users":

        context.user_data[
            "admin_search"
        ] = ""

        await show_users(
            context,
            admin_id
        )

    elif data.startswith("admin_page_"):

        page = int(
            data.removeprefix(
                "admin_page_"
            )
        )

        await show_users(
            context,
            admin_id,
            page
        )

    elif data == "admin_search":

        context.user_data[
            "admin_step"
        ] = "search"

        await render(
            context,
            admin_id,
            (
                "🔎 البحث عن طالب\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أرسل اسم الطالب "
                "أو Telegram ID."
            ),
            admin_back()
        )

    elif data.startswith("admin_info_"):

        target = int(
            data.removeprefix(
                "admin_info_"
            )
        )

        await show_user_details(
            context,
            admin_id,
            target
        )

    elif data.startswith("admin_block_"):

        target = int(
            data.removeprefix(
                "admin_block_"
            )
        )

        await render(
            context,
            admin_id,
            (
                "⚠️ تأكيد حظر المستخدم\n\n"

                f"Telegram ID: {target}\n\n"

                "هل تريد حظر هذا المستخدم؟"
            ),
            K([
                [
                    B(
                        "🚫 تأكيد الحظر",
                        callback_data=(
                            f"admin_doblock_{target}"
                        )
                    )
                ],
                [
                    B(
                        "❌ إلغاء",
                        callback_data=(
                            f"admin_info_{target}"
                        )
                    )
                ]
            ])
        )

    elif data.startswith("admin_doblock_"):

        target = int(
            data.removeprefix(
                "admin_doblock_"
            )
        )

        try:

            await asyncio.to_thread(
                block_user,
                admin_id,
                target
            )

        except ValueError as error:

            await render(
                context,
                admin_id,
                str(error),
                admin_back()
            )

            return

        await show_user_details(
            context,
            admin_id,
            target
        )

    elif data.startswith("admin_unblock_"):

        target = int(
            data.removeprefix(
                "admin_unblock_"
            )
        )

        await asyncio.to_thread(
            unblock_user,
            admin_id,
            target
        )

        await show_user_details(
            context,
            admin_id,
            target
        )

    elif data == "admin_stats":

        stats = await asyncio.to_thread(
            get_admin_stats,
            admin_id
        )

        await render(
            context,
            admin_id,
            (
                "📊 إحصائيات AZHAR PLUS\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                f"👥 الطلاب: {stats['users']}\n\n"

                f"🔔 الإشعارات مفعلة: "
                f"{stats['subscribers']}\n\n"

                f"🚫 المحظورون: "
                f"{stats['blocked']}\n\n"

                f"🧠 طلبات AI اليوم: "
                f"{stats['ai_used']}/"
                f"{stats['ai_limit']}\n\n"

                f"📝 الاختبارات التدريبية: "
                f"{stats['quizzes']}\n\n"

                f"📢 حملات الإرسال: "
                f"{stats['campaigns']}\n\n"

                f"✅ رسائل ناجحة: "
                f"{stats['delivered']}\n\n"

                f"❌ فشل أو تخطي: "
                f"{stats['failed']}"
            ),
            admin_back()
        )

    elif data == "admin_ai":

        usage = await asyncio.to_thread(
            global_usage
        )

        paused = await asyncio.to_thread(
            ai_paused
        )

        await render(
            context,
            admin_id,
            (
                "✨ إدارة AZHAR AI\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                f"الإعداد الأساسي: "
                f"{'مفعل' if Config.AI_ENABLED else 'متوقف'}\n\n"

                f"الإيقاف الإداري: "
                f"{'مفعل' if paused else 'غير مفعل'}\n\n"

                f"الاستخدام اليوم: "
                f"{usage['used']}/"
                f"{usage['limit']}\n\n"

                f"المتبقي: {usage['remaining']}\n\n"

                f"حد الطالب: "
                f"{Config.AI_DAILY_LIMIT} طلب"
            ),
            K([
                [
                    B(
                        "▶️ إلغاء الإيقاف الإداري"
                        if paused else
                        "⏸ إيقاف AI إدارياً",

                        callback_data=(
                            "admin_ai_resume"
                            if paused else
                            "admin_ai_pause"
                        )
                    )
                ],
                [
                    B(
                        "↩ لوحة التحكم",
                        callback_data="admin"
                    )
                ]
            ])
        )

    elif data in (
        "admin_ai_pause",
        "admin_ai_resume"
    ):

        await asyncio.to_thread(
            set_setting,
            admin_id,
            "ai_paused",
            "1" if data.endswith("pause") else "0"
        )

        await show_admin(
            context,
            admin_id
        )

    elif data in (
        "admin_maintenance",
        "admin_features"
    ):

        enabled = await asyncio.to_thread(
            maintenance_enabled
        )

        await render(
            context,
            admin_id,
            (
                "🛠 إدارة وضع الصيانة\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                f"الحالة: "
                f"{'مفعلة' if enabled else 'متوقفة'}\n\n"

                "عند تفعيل الصيانة، "
                "سيتم منع الوصول العادي "
                "بعد دمج الحماية بملف التشغيل."
            ),
            K([
                [
                    B(
                        "إلغاء وضع الصيانة"
                        if enabled else
                        "تفعيل وضع الصيانة",

                        callback_data=(
                            "admin_maintenance_off"
                            if enabled else
                            "admin_maintenance_on"
                        )
                    )
                ],
                [
                    B(
                        "↩ لوحة التحكم",
                        callback_data="admin"
                    )
                ]
            ])
        )

    elif data in (
        "admin_maintenance_on",
        "admin_maintenance_off"
    ):

        await asyncio.to_thread(
            set_setting,
            admin_id,
            "maintenance",
            "1" if data.endswith("_on") else "0"
        )

        await show_admin(
            context,
            admin_id
        )

    elif data == "admin_status":

        maintenance = (
            await asyncio.to_thread(
                maintenance_enabled
            )
        )

        await render(
            context,
            admin_id,
            (
                "⚡ حالة النظام\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "🤖 البوت: يستجيب ✅\n\n"
                "🗄 قاعدة البيانات: تستجيب ✅\n\n"

                f"🛠 الصيانة: "
                f"{'مفعلة' if maintenance else 'متوقفة'}\n\n"

                f"📱 الإصدار: {Config.APP_VERSION}\n\n"

                "لا يتضمن هذا الفحص اتصال "
                "Moodle أو مزود AI."
            ),
            admin_back()
        )

    elif data == "admin_history":

        records = await asyncio.to_thread(
            get_broadcast_history,
            admin_id
        )

        text = (
            "📋 سجل الإرسال\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
        )

        if not records:

            text += (
                "لا توجد حملات إرسال بعد."
            )

        statuses = {
            "running": "جاري الإرسال",
            "completed": "مكتملة",
            "interrupted": "متوقفة"
        }

        for record in records:

            state = statuses.get(
                record["status"],
                record["status"]
            )

            text += (
                f"📢 الحملة #{record['id']}\n"

                f"المستلمون: "
                f"{record['recipients']}\n"

                f"✅ {record['success_count']} | "

                f"❌ {record['failed_count']}\n"

                f"الحالة: {state}\n\n"
            )

        await render(
            context,
            admin_id,
            text,
            admin_back()
        )

    elif data == "admin_add_button":

        draft = context.user_data.get(
            "admin_draft"
        )

        if not draft:

            await show_admin(
                context,
                admin_id
            )

            return

        context.user_data[
            "admin_step"
        ] = "button"

        await render(
            context,
            admin_id,
            (
                "🔗 إضافة زر للرسالة\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أرسل اسم الزر والرابط "
                "بهذا الشكل:\n\n"

                "فتح المودل | "
                "https://moodle.alazhar.edu.ps"
            ),
            admin_back()
        )

    elif data == "admin_edit_message":

        if context.user_data.get(
            "admin_draft"
        ):

            context.user_data[
                "admin_step"
            ] = "compose"

            await render(
                context,
                admin_id,
                "✏️ أرسل الرسالة الجديدة.",
                admin_back()
            )

    elif data.startswith("admin_confirm_"):

        request_id = data.removeprefix(
            "admin_confirm_"
        )

        await execute_broadcast(
            context,
            admin_id,
            request_id
        )

    elif data == "admin_cancel_send":

        context.user_data.pop(
            "admin_draft",
            None
        )

        await show_admin(
            context,
            admin_id
        )

    else:

        await render(
            context,
            admin_id,
            "هذه الخاصية لم تُفعّل بعد.",
            admin_back()
        )


# ==========================================
# ADMIN INPUT HANDLER
# ==========================================

async def handle_admin_message(
    update,
    context
):

    if not authorized(update):

        return False

    admin_id = update.effective_user.id

    step = context.user_data.get(
        "admin_step"
    )

    if not step:

        return False

    if step in (
        "sending",
        "preview"
    ):

        return True

    message = update.message

    if not message:

        return False

    try:

        if step == "search":

            context.user_data[
                "admin_search"
            ] = (message.text or "").strip()[:100]

            context.user_data.pop(
                "admin_step",
                None
            )

            await delete_input(
                update,
                context
            )

            await show_users(
                context,
                admin_id
            )

        elif step == "recipients":

            raw = message.text or ""

            ids = [
                item
                for item in re.split(
                    r"[\s,،]+",
                    raw.strip()
                )
                if item
            ]

            if (
                not ids
                or len(ids) > 500
                or any(
                    not item.isascii()
                    or not item.isdigit()
                    or len(item) > 16
                    or int(item) <= 0
                    for item in ids
                )
            ):

                raise ValueError(
                    "أرسل أرقام Telegram ID صالحة."
                )

            targets = list(
                set(map(int, ids))
            )

            draft = context.user_data[
                "admin_draft"
            ]

            if (
                draft["scope"] == "one"
                and len(targets) != 1
            ):

                raise ValueError(
                    "اختر طالباً واحداً فقط."
                )

            draft["selected"] = targets

            context.user_data[
                "admin_step"
            ] = "compose"

            await delete_input(
                update,
                context
            )

            await render(
                context,
                admin_id,
                (
                    "📢 أرسل الرسالة الآن.\n\n"

                    f"عدد الأرقام المختارة: "
                    f"{len(targets)}"
                ),
                admin_back()
            )

        elif step == "compose":

            payload = extract_message(
                message
            )

            draft = context.user_data[
                "admin_draft"
            ]

            draft.update(payload)

            draft["id"] = (
                uuid.uuid4().hex[:16]
            )

            await delete_input(
                update,
                context
            )

            await preview_message(
                context,
                admin_id
            )

        elif step == "button":

            button = parse_button(
                message.text or ""
            )

            draft = context.user_data[
                "admin_draft"
            ]

            draft["button"] = button

            draft["id"] = (
                uuid.uuid4().hex[:16]
            )

            await delete_input(
                update,
                context
            )

            await preview_message(
                context,
                admin_id
            )

        else:

            return False

        return True

    except ValueError as error:

        await render(
            context,
            admin_id,
            f"⚠️ {error}\n\nحاول مرة أخرى.",
            admin_back()
        )

        return True
