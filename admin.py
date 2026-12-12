import time
import asyncio
import logging

from urllib.parse import urlsplit

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K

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
                ('ai_paused', '0'),
                ('radar_enabled', '1')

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
        "ai_paused",
        "radar_enabled"
    ):

        raise ValueError(
            "Invalid setting"
        )

    value = str(value)

    if value not in ("0", "1"):

        raise ValueError(
            "Invalid value"
        )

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
            "setting_changed",
            f"{key}={value}",
            int(time.time())
        ))


def maintenance_enabled():

    return get_setting(
        "maintenance"
    ) == "1"


def ai_paused():

    return get_setting(
        "ai_paused"
    ) == "1"


def radar_enabled():

    return get_setting(
        "radar_enabled",
        "1"
    ) == "1"


# ==========================================
# ACTIVE BLOCK CHECK
# ==========================================

def is_blocked(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM active_admin_blocks

            WHERE telegram_id = %s
        """, (tg_id,))

        return cur.fetchone() is not None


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

    search = str(
        search or ""
    ).strip()[:100]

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

                    FROM active_admin_blocks b

                    WHERE b.telegram_id =
                        u.telegram_id

                ) AS blocked

            FROM users u

            WHERE u.fullname ILIKE %s

            OR CAST(
                u.telegram_id AS TEXT
            ) = %s

            ORDER BY
                u.fullname,
                u.telegram_id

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

    return (
        users,
        total,
        page,
        max_page
    )


# ==========================================
# USER DETAILS
# ==========================================

def get_user_details(
    admin_id,
    target_id
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT

                u.telegram_id,

                u.fullname,

                u.notifications,

                EXISTS (

                    SELECT 1

                    FROM active_admin_blocks b

                    WHERE b.telegram_id =
                        u.telegram_id

                ) AS blocked

            FROM users u

            WHERE u.telegram_id = %s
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

    return user


# ==========================================
# ADMIN STATISTICS
# ==========================================

def get_admin_stats(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT

                (
                    SELECT COUNT(*)
                    FROM users
                ) AS users,

                (
                    SELECT COUNT(*)
                    FROM users
                    WHERE notifications = 1
                ) AS subscribers,

                (
                    SELECT COUNT(*)
                    FROM active_admin_blocks
                ) AS blocked,

                (
                    SELECT COUNT(*)
                    FROM admin_broadcasts
                ) AS campaigns,

                (
                    SELECT COALESCE(
                        SUM(success_count), 0
                    )
                    FROM admin_broadcasts
                ) AS delivered,

                (
                    SELECT COALESCE(
                        SUM(failed_count), 0
                    )
                    FROM admin_broadcasts
                ) AS failed,

                (
                    SELECT COUNT(*)
                    FROM quiz_results
                ) AS quizzes,

                (
                    SELECT COUNT(*)
                    FROM admin_opt_out
                ) AS opted_out
        """)

        stats = dict(
            cur.fetchone()
        )

    usage = global_usage()

    stats["ai_used"] = usage["used"]

    stats["ai_limit"] = usage["limit"]

    return stats


# ==========================================
# MESSAGE EXTRACTION
# USED BY BROADCAST ENGINE
# ==========================================

def extract_message(message):

    if message.media_group_id:

        raise ValueError(
            "أرسل مرفقاً واحداً في كل رسالة."
        )

    if message.photo:

        return {

            "kind": "photo",

            "file_id": (
                message.photo[-1].file_id
            ),

            "text": message.caption or ""
        }

    if message.video:

        return {

            "kind": "video",

            "file_id": (
                message.video.file_id
            ),

            "text": message.caption or ""
        }

    if message.document:

        return {

            "kind": "document",

            "file_id": (
                message.document.file_id
            ),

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


# ==========================================
# CUSTOM URL BUTTON
# ==========================================

def parse_button(text):

    if "|" not in text:

        raise ValueError(
            "استخدم الصيغة: اسم الزر | الرابط"
        )

    label, url = [

        value.strip()

        for value in text.split("|", 1)
    ]

    try:

        parsed = urlsplit(url)

        valid = (

            parsed.scheme == "https"

            and bool(parsed.hostname)

            and not parsed.username

            and not parsed.password

            and parsed.port in (None, 443)

            and len(url) <= 2000

            and not any(
                c.isspace()
                for c in url
            )

            and "\\" not in url
        )

    except ValueError:

        valid = False

    if not valid:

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
# MAIN ADMIN DASHBOARD
# ==========================================

async def show_admin(
    context,
    admin_id
):

    require_admin(admin_id)

    context.user_data.pop(
        "admin_step",
        None
    )

    context.user_data.pop(
        "admin_draft",
        None
    )

    text, keyboard = admin_menu(
        admin_id
    )

    stats = await asyncio.to_thread(
        get_admin_stats,
        admin_id
    )

    text = (
        "🛡 AZHAR ADMIN\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "👑 أهلاً بك في مركز التحكم.\n\n"

        f"👥 الطلاب المسجلون: "
        f"{stats['users']}\n"

        f"🚫 الحظر النشط: "
        f"{stats['blocked']}\n"

        f"📢 حملات الإرسال: "
        f"{stats['campaigns']}\n"

        f"✨ طلبات AI اليوم: "
        f"{stats['ai_used']}/"
        f"{stats['ai_limit']}\n\n"

        f"📱 الإصدار: {Config.APP_VERSION}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        "اختر العملية المطلوبة 👇"
    )

    rows = [
        list(row)
        for row in keyboard.inline_keyboard
    ]

    rows.insert(
        max(0, len(rows) - 1),

        [
            B(
                "📊 نشاط المستخدمين",
                callback_data="admin_activity"
            )
        ]
    )

    await render(
        context,
        admin_id,
        text,
        K(rows)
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

        name = str(
            user["fullname"] or "طالب"
        )[:70]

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
                f"{status} {name[:42]}",

                callback_data=(
                    f"admin_info_{tg_id}"
                )
            )
        ])

    if not users:

        text += "لا توجد نتائج."

    nav = []

    if page > 0:

        nav.append(

            B(
                "◀ السابق",

                callback_data=(
                    f"admin_page_{page - 1}"
                )
            )
        )

    if page < max_page:

        nav.append(

            B(
                "التالي ▶",

                callback_data=(
                    f"admin_page_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend([

        [
            B(
                "🔎 البحث عن طالب",
                callback_data="admin_search"
            )
        ],

        [
            B(
                "🔄 عرض جميع الطلاب",
                callback_data="admin_users"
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


# ==========================================
# INDIVIDUAL STUDENT SCREEN
# ==========================================

async def show_user_details(
    context,
    admin_id,
    target_id
):

    require_admin(admin_id)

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

    # Imported here to avoid circular imports.

    from moderation import (
        get_active_block,
        format_duration
    )

    block = await asyncio.to_thread(
        get_active_block,
        target_id
    )

    status = (

        "محظور 🚫"

        if block

        else "غير محظور ✅"
    )

    text = (
        "👤 معلومات المستخدم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: {user['fullname'][:150]}\n\n"

        f"Telegram ID: {target_id}\n\n"

        f"الحالة: {status}\n\n"

        f"📚 المحتوى المنجز: "
        f"{user['completed']}\n\n"

        f"⏱ ساعات الدراسة: "
        f"{round(user['minutes'] / 60, 1)}\n\n"

        f"🔔 إشعارات Moodle: "

        f"{'مفعلة' if user['notifications'] else 'متوقفة'}"
    )

    if block:

        remaining = format_duration(
            block["remaining_seconds"]
        )

        text += (

            "\n\n━━━━━━━━━━━━━━━━━━\n\n"

            f"⏳ الحظر المتبقي: {remaining}\n\n"

            f"📋 السبب: "
            f"{block.get('reason') or 'غير محدد'}"
        )

        if block.get("expires_at"):

            expiry = block[
                "expires_at"
            ].astimezone(
                Config.TIMEZONE
            )

            text += (

                "\n\n📅 انتهاء الحظر:\n"

                f"{expiry:%d/%m/%Y - %H:%M:%S}"
            )

    rows = [

        [
            B(
                "📨 إرسال رسالة",
                callback_data=(
                    f"admin_msg_{target_id}"
                )
            )
        ]
    ]

    if not is_admin(target_id):

        if block:

            rows.extend([

                [
                    B(
                        "⏱ تعديل مدة الحظر",

                        callback_data=(
                            f"admin_block_{target_id}"
                        )
                    )
                ],

                [
                    B(
                        "🔓 فك الحظر",

                        callback_data=(
                            f"admin_unblock_{target_id}"
                        )
                    )
                ]
            ])

        else:

            rows.append([

                B(
                    "🚫 حظر المستخدم",

                    callback_data=(
                        f"admin_block_{target_id}"
                    )
                )
            ])

        rows.append([

            B(
                "📋 سجل العقوبات",

                callback_data=(
                    f"mod_history_{target_id}"
                )
            )
        ])

    rows.extend([

        [
            B(
                "🔄 تحديث معلومات المستخدم",

                callback_data=(
                    f"admin_info_{target_id}"
                )
            )
        ],

        [
            B(
                "↩ إدارة المستخدمين",
                callback_data="admin_users"
            )
        ],

        [
            B(
                "🛡 لوحة التحكم",
                callback_data="admin"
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
# STATISTICS SCREEN
# ==========================================

async def show_statistics(
    context,
    admin_id
):

    require_admin(admin_id)

    stats = await asyncio.to_thread(

        get_admin_stats,

        admin_id
    )

    text = (
        "📊 AZHAR ADMIN STATISTICS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"👥 الطلاب: {stats['users']}\n\n"

        f"🔔 مشتركو الإشعارات: "
        f"{stats['subscribers']}\n\n"

        f"🚫 الحظر النشط: "
        f"{stats['blocked']}\n\n"

        f"🔕 أوقفوا الإعلانات: "
        f"{stats['opted_out']}\n\n"

        f"🧠 طلبات AI اليوم: "
        f"{stats['ai_used']}/"
        f"{stats['ai_limit']}\n\n"

        f"📝 الاختبارات التدريبية: "
        f"{stats['quizzes']}\n\n"

        f"📢 حملات الإرسال: "
        f"{stats['campaigns']}\n\n"

        f"✅ رسائل مقبولة للإرسال: "
        f"{stats['delivered']}\n\n"

        f"⚠️ فشل أو تخطي أو غير مؤكد: "
        f"{stats['failed']}"
    )

    await render(
        context,
        admin_id,
        text,

        K([

            [
                B(
                    "🔄 تحديث الإحصائيات",
                    callback_data="admin_stats"
                )
            ],

            [
                B(
                    "📊 نشاط المستخدمين",
                    callback_data="admin_activity"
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


# ==========================================
# AI ADMIN SCREEN
# ==========================================

async def show_ai_settings(
    context,
    admin_id
):

    require_admin(admin_id)

    usage = await asyncio.to_thread(
        global_usage
    )

    paused = await asyncio.to_thread(
        ai_paused
    )

    configured = bool(

        Config.AI_ENABLED

        and Config.AI_API_KEY

        and Config.AI_MODEL
    )

    text = (
        "✨ AZHAR AI CONTROL\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الإعداد الأساسي: "
        f"{'مفعل' if configured else 'متوقف'}\n\n"

        f"الإيقاف الإداري: "
        f"{'مفعل' if paused else 'غير مفعل'}\n\n"

        f"📊 الاستخدام اليوم: "
        f"{usage['used']}/{usage['limit']}\n\n"

        f"⏳ المتبقي: "
        f"{usage['remaining']}\n\n"

        f"👤 حد الطالب اليومي: "
        f"{Config.AI_DAILY_LIMIT} طلب"
    )

    if not configured:

        text += (
            "\n\n⚠️ الذكاء الاصطناعي "
            "غير مفعّل من إعدادات التشغيل."
        )

    await render(
        context,
        admin_id,
        text,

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
                    "🔄 تحديث",
                    callback_data="admin_ai"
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


# ==========================================
# MAINTENANCE SCREEN
# ==========================================

async def show_maintenance(
    context,
    admin_id
):

    require_admin(admin_id)

    enabled = await asyncio.to_thread(
        maintenance_enabled
    )

    text = (
        "🛠 AZHAR MAINTENANCE\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الحالة: "
        f"{'مفعلة ✅' if enabled else 'متوقفة ❌'}\n\n"

        "عند تفعيل وضع الصيانة، "
        "يتم تقييد الوصول العادي للطلاب "
        "مع استمرار وصول الإدارة.\n\n"

        "يمكنك إلغاء وضع الصيانة "
        "في أي وقت."
    )

    await render(
        context,
        admin_id,
        text,

        K([

            [
                B(

                    "▶️ إلغاء وضع الصيانة"

                    if enabled else

                    "🛠 تفعيل وضع الصيانة",

                    callback_data=(

                        "admin_maintenance_off"

                        if enabled else

                        "admin_maintenance_ask"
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


# ==========================================
# SYSTEM STATUS
# ==========================================

async def show_system_status(
    context,
    admin_id
):

    require_admin(admin_id)

    maintenance = await asyncio.to_thread(
        maintenance_enabled
    )

    radar = await asyncio.to_thread(
        radar_enabled
    )

    paused = await asyncio.to_thread(
        ai_paused
    )

    ai_configured = bool(

        Config.AI_ENABLED

        and Config.AI_API_KEY

        and Config.AI_MODEL
    )

    text = (
        "⚡ AZHAR SYSTEM STATUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "🤖 البوت: يستجيب ✅\n\n"

        "🗄 قاعدة البيانات: تستجيب ✅\n\n"

        f"🔔 RADAR: "
        f"{'مفعّل' if radar and not maintenance else 'متوقف'}\n\n"

        f"🛠 الصيانة: "
        f"{'مفعلة' if maintenance else 'متوقفة'}\n\n"

        f"✨ إعداد AI: "
        f"{'مفعل' if ai_configured and not paused else 'متوقف'}\n\n"

        f"📱 الإصدار: {Config.APP_VERSION}\n\n"

        "لا يتضمن هذا الفحص اختباراً "
        "مباشراً لاتصال Moodle أو مزود AI."
    )

    await render(
        context,
        admin_id,
        text,

        K([

            [
                B(
                    "🔄 تحديث الحالة",
                    callback_data="admin_status"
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


# ==========================================
# ADMIN CALLBACK ROUTER
# ==========================================

async def handle_admin_callback(
    update,
    context
):

    query = update.callback_query

    if not query:
        return False

    if not authorized(update):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return False

    admin_id = update.effective_user.id

    data = query.data or ""

    context.user_data.pop(
        "admin_step",
        None
    )

    await query.answer()

    if data == "admin":

        await show_admin(
            context,
            admin_id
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

            K([

                [
                    B(
                        "↩ إدارة المستخدمين",
                        callback_data="admin_users"
                    )
                ],

                [
                    B(
                        "🛡 لوحة التحكم",
                        callback_data="admin"
                    )
                ]
            ])
        )

    elif data.startswith("admin_info_"):

        target_id = int(

            data.removeprefix(
                "admin_info_"
            )
        )

        await show_user_details(
            context,
            admin_id,
            target_id
        )

    elif data == "admin_stats":

        await show_statistics(
            context,
            admin_id
        )

    elif data == "admin_ai":

        await show_ai_settings(
            context,
            admin_id
        )

    elif data in (

        "admin_ai_pause",

        "admin_ai_resume"
    ):

        await asyncio.to_thread(

            set_setting,

            admin_id,

            "ai_paused",

            "1" if data.endswith("pause")
            else "0"
        )

        await show_ai_settings(
            context,
            admin_id
        )

    elif data == "admin_maintenance":

        await show_maintenance(
            context,
            admin_id
        )

    elif data == "admin_maintenance_ask":

        await render(
            context,
            admin_id,
            (
                "⚠️ تأكيد وضع الصيانة\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "سيتم تقييد الوصول العادي "
                "لجميع الطلاب.\n\n"

                "هل تريد المتابعة؟"
            ),

            K([

                [
                    B(
                        "✅ تأكيد التفعيل",
                        callback_data=(
                            "admin_maintenance_on"
                        )
                    )
                ],

                [
                    B(
                        "❌ إلغاء",
                        callback_data=(
                            "admin_maintenance"
                        )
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

            "1" if data.endswith("_on")
            else "0"
        )

        await show_maintenance(
            context,
            admin_id
        )

    elif data == "admin_status":

        await show_system_status(
            context,
            admin_id
        )

    else:

        await render(
            context,
            admin_id,
            "هذه العملية غير متاحة.",
            admin_back()
        )

    return True


# ==========================================
# ADMIN TEXT INPUT
# ==========================================

async def handle_admin_message(
    update,
    context
):

    if not authorized(update):
        return False

    if not update.message:
        return False

    admin_id = update.effective_user.id

    step = context.user_data.get(
        "admin_step"
    )

    if step != "search":
        return False

    if not update.message.text:

        await render(
            context,
            admin_id,
            "⚠️ أرسل اسم الطالب أو رقمه كنص.",
            admin_back()
        )

        return True

    search = (

        update.message.text.strip()[:100]
    )

    context.user_data[
        "admin_search"
    ] = search

    context.user_data.pop(
        "admin_step",
        None
    )

    try:

        await delete_input(
            update,
            context
        )

    except Exception:

        logger.warning(
            "Unable to delete admin input"
        )

    await show_users(
        context,
        admin_id
    )

    return True
