import time
import asyncio
import logging
import secrets
import re

from urllib.parse import urlsplit
from datetime import datetime

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database, _delete_user_data

import ai_engine as ai
import keyboards as kb
import account_control as ac
import support

from interface import (
    render,
    delete_input,
    reset_interface,
    send_independent_message
)


# ==========================================
# AZHAR PLUS 2.1
# ADVANCED ADMIN CONTROL CENTER
# ==========================================

VERSION = "2.1.0"

logger = logging.getLogger(__name__)

ADMIN_PAGE_SIZE = 10
AUDIT_PAGE_SIZE = 6

is_admin = kb.is_admin
admin_menu = kb.admin_menu
admin_user_menu = kb.admin_user_menu
back_button = kb.back_button
global_usage = ai.global_usage

FEATURE_DEFAULTS = dict(
    kb.FEATURE_DEFAULTS
)

FEATURE_LABELS = dict(
    kb.FEATURE_LABELS
)

FEATURE_PREFIX = "feature:"

SYSTEM_DEFAULTS = {
    "maintenance": "0",
    "ai_paused": "0",
    "radar_enabled": "1"
}


# ==========================================
# GENERAL HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function,
        *args
    )


def btn(text, data):

    return B(
        text,
        callback_data=data
    )


def short(value, limit=100):

    return str(
        value or ""
    ).strip()[:limit]


def now_ts():

    return int(time.time())


def format_date(timestamp):

    if not timestamp:
        return "غير محدد"

    return datetime.fromtimestamp(
        int(timestamp),
        Config.TIMEZONE
    ).strftime("%d/%m/%Y - %H:%M")


def state_label(enabled):

    return (
        "مفعلة 🟢"
        if enabled
        else "متوقفة 🔴"
    )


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
        and is_admin(update.effective_user.id)
    )


def admin_back():

    return K([
        [
            btn(
                "↩ مركز التحكم",
                "admin"
            )
        ],
        back_button()
    ])


def clear_admin_flow(context):

    context.user_data.pop(
        "admin_step",
        None
    )

    context.user_data.pop(
        "admin_draft",
        None
    )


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

            CREATE INDEX IF NOT EXISTS
                idx_admin_audit_created

            ON admin_audit (
                created_at DESC,
                id DESC
            );
        """)

        defaults = dict(
            SYSTEM_DEFAULTS
        )

        for name, enabled in FEATURE_DEFAULTS.items():

            defaults[
                FEATURE_PREFIX + name
            ] = "1" if enabled else "0"

        cur.executemany("""
            INSERT INTO admin_settings (

                setting_key,

                setting_value
            )

            VALUES (%s, %s)

            ON CONFLICT (setting_key)

            DO NOTHING
        """, list(defaults.items()))

        cur.execute("""
            UPDATE admin_broadcasts

            SET status = 'interrupted'

            WHERE status = 'running'
        """)

    print(
        "Azhar Admin Control Center 2.1 initialized!",
        flush=True
    )


# ==========================================
# ADMIN AUDIT
# ==========================================

def audit_locked(
    cur,
    admin_id,
    action,
    details=""
):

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
        short(action, 100),
        short(details, 500),
        now_ts()
    ))


def audit(admin_id, action, details=""):

    require_admin(admin_id)

    with database() as cur:

        audit_locked(
            cur,
            admin_id,
            action,
            details
        )


# ==========================================
# SYSTEM SETTINGS
# ==========================================

def valid_setting(key):

    if key in SYSTEM_DEFAULTS:
        return True

    if key.startswith(FEATURE_PREFIX):

        name = key.removeprefix(
            FEATURE_PREFIX
        )

        return name in FEATURE_DEFAULTS

    return False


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
        if row
        else default
    )


def set_setting(admin_id, key, value):

    require_admin(admin_id)

    if not valid_setting(key):

        raise ValueError(
            "Invalid setting"
        )

    if isinstance(value, bool):

        value = "1" if value else "0"

    value = str(value)

    if value not in ("0", "1"):

        raise ValueError(
            "Invalid setting value"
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

        audit_locked(
            cur,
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


def radar_enabled():

    return get_setting(
        "radar_enabled",
        "1"
    ) == "1"


# ==========================================
# FEATURE CONTROL
# ==========================================

def get_features():

    features = dict(
        FEATURE_DEFAULTS
    )

    with database() as cur:

        cur.execute("""
            SELECT

                setting_key,

                setting_value

            FROM admin_settings

            WHERE setting_key LIKE %s
        """, (
            FEATURE_PREFIX + "%",
        ))

        for row in cur.fetchall():

            name = row[
                "setting_key"
            ].removeprefix(
                FEATURE_PREFIX
            )

            if name in features:

                features[name] = (
                    row["setting_value"] == "1"
                )

    return features


def get_effective_features():

    features = get_features()

    features["ai"] = bool(

        features.get("ai", True)

        and ai.ai_available()

        and not ai_paused()
    )

    return features


def feature_enabled(name):

    if name not in FEATURE_DEFAULTS:
        return False

    default = (
        "1"
        if FEATURE_DEFAULTS[name]
        else "0"
    )

    return get_setting(

        FEATURE_PREFIX + name,

        default

    ) == "1"


def effective_feature_enabled(name):

    if name not in FEATURE_DEFAULTS:
        return False

    features = get_effective_features()

    if not features.get(name, False):
        return False

    if (
        name.startswith("ai_")
        or name in (
            "smart_exam",
            "exam_sos"
        )
    ):

        if not features.get("ai"):
            return False

    if name == "ai_image":

        return ai.vision_available()

    if name == "ai_voice":

        return ai.audio_available()

    if name == "ai_flashcards":

        return features.get(
            "flashcards",
            False
        )

    if name == "ai_planner":

        return features.get(
            "planner",
            False
        )

    return True


def toggle_feature(
    admin_id,
    name
):

    require_admin(admin_id)

    if name not in FEATURE_DEFAULTS:

        raise ValueError(
            "الخاصية غير موجودة."
        )

    key = FEATURE_PREFIX + name

    default = (
        "1"
        if FEATURE_DEFAULTS[name]
        else "0"
    )

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_settings (

                setting_key,

                setting_value
            )

            VALUES (%s, %s)

            ON CONFLICT (setting_key)

            DO NOTHING
        """, (
            key,
            default
        ))

        cur.execute("""
            UPDATE admin_settings

            SET setting_value = CASE

                WHEN setting_value = '1'

                THEN '0'

                ELSE '1'

            END

            WHERE setting_key = %s

            RETURNING setting_value
        """, (key,))

        value = cur.fetchone()[
            "setting_value"
        ]

        audit_locked(

            cur,

            admin_id,

            "feature_changed",

            f"{name}={value}"
        )

    return value == "1"


def toggle_radar(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_settings (

                setting_key,

                setting_value
            )

            VALUES (
                'radar_enabled',
                '0'
            )

            ON CONFLICT (setting_key)

            DO UPDATE SET

                setting_value = CASE

                    WHEN admin_settings.setting_value = '1'

                    THEN '0'

                    ELSE '1'

                END

            RETURNING setting_value
        """)

        enabled = (
            cur.fetchone()["setting_value"]
            == "1"
        )

        audit_locked(

            cur,

            admin_id,

            "radar_setting_changed",

            str(int(enabled))
        )

    return enabled


# ==========================================
# CALLBACK FEATURE IDENTIFICATION
# ==========================================

def feature_for_callback(data):

    data = str(
        data or ""
    )

    if (
        data == "grades"
        or data.startswith("grades_")
    ):

        return "grades"

    if (
        data == "planner"
        or data.startswith((
            "planner_",
            "st_plan",
            "st_task",
            "st_daily_"
        ))
    ):

        return "planner"

    if (
        data == "flashcards"
        or data.startswith((
            "st_card",
            "st_rate_"
        ))
    ):

        return "flashcards"

    if (
        data == "analytics"
        or data == "exam_results"
        or data.startswith("st_results_")
    ):

        return "analytics"

    if (
        data == "focus"
        or data.startswith("focus_")
    ):

        return "focus"

    if (
        data == "study"
        or data.startswith((
            "st_",
            "progress_"
        ))
    ):

        return "study"

    if (
        data == "smart_exam"
        or data.startswith("exam_")
        and data != "exam_sos"
    ):

        return "smart_exam"

    if (
        data == "exam_sos"
        or data.startswith("ai_sos_")
    ):

        return "exam_sos"

    ai_routes = {

        "ai_chat": "ai_chat",

        "ai_pdf": "ai_pdf",

        "ai_image": "ai_image",

        "ai_voice": "ai_voice",

        "ai_lecture": "ai_lecture",

        "ai_summary": "ai_summary",

        "ai_translate": "ai_translate",

        "ai_flashcards": "ai_flashcards",

        "ai_planner": "ai_planner"
    }

    for prefix, name in ai_routes.items():

        if (
            data == prefix
            or data.startswith(prefix + "_")
        ):

            return name

    if data.startswith("ai_source_"):

        parts = data.split("_")

        source_features = {
            "exam": "smart_exam",
            "flashcards": "ai_flashcards",
            "lecture": "ai_lecture",
            "summary": "ai_summary",
            "translate": "ai_translate",
            "sos": "exam_sos"
        }

        if len(parts) >= 3:

            return source_features.get(
                parts[2],
                "ai"
            )

    if data.startswith("ai_courseact_"):

        mode = data.rsplit(
            "_", 1
        )[-1]

        return {

            "lecture": "ai_lecture",

            "summary": "ai_summary",

            "flashcards": "ai_flashcards",

            "exam": "smart_exam"

        }.get(mode, "ai")

    if (
        data == "ai"
        or data.startswith("ai_")
    ):

        return "ai"

    return None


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
# ADVANCED USER SEARCH
# ==========================================

def get_users(
    admin_id,
    search="",
    page=0
):

    require_admin(admin_id)

    students, total, page, maximum = (
        ac.search_students(
            admin_id,
            search,
            page
        )
    )

    for student in students:

        student["blocked"] = any([

            student.get("telegram_blocked"),

            student.get("moodle_blocked"),

            student.get("pair_blocked")
        ])

    return (
        students,
        total,
        page,
        maximum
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

                u.moodle_id,

                u.fullname,

                u.university_number,

                u.telegram_username,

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

        student = dict(row)

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM study_progress

            WHERE telegram_id = %s

            AND completed = TRUE
        """, (target_id,))

        student["completed"] = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COALESCE(
                SUM(duration_minutes),
                0
            ) AS total

            FROM study_sessions

            WHERE telegram_id = %s
        """, (target_id,))

        student["minutes"] = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM study_tasks

            WHERE telegram_id = %s

            AND completed = FALSE
        """, (target_id,))

        student["pending_tasks"] = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM flashcards

            WHERE telegram_id = %s
        """, (target_id,))

        student["flashcards"] = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM quiz_results

            WHERE telegram_id = %s
        """, (target_id,))

        student["quizzes"] = (
            cur.fetchone()["total"]
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM support_tickets

            WHERE telegram_id = %s
        """, (target_id,))

        student["tickets"] = (
            cur.fetchone()["total"]
        )

    return student


def get_advanced_user_details(
    admin_id,
    target_id
):

    require_admin(admin_id)

    student = get_user_details(
        admin_id,
        target_id
    )

    if not student:
        return None

    from moderation import get_active_block

    student["telegram_block"] = (
        get_active_block(target_id)
    )

    restrictions = ac.get_active_restrictions(

        admin_id,

        student["moodle_id"]
    )

    student["restrictions"] = [

        item

        for item in restrictions

        if item["scope"] == "moodle"

        or (

            item["scope"] == "pair"

            and item["telegram_id"] == target_id
        )
    ]

    student["ai_usage"] = ai.usage_info(
        target_id
    )

    return student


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
                    FROM active_account_restrictions
                ) AS restrictions,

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
                ) AS opted_out,

                (
                    SELECT COUNT(*)
                    FROM flashcards
                ) AS flashcards,

                (
                    SELECT COUNT(*)
                    FROM study_tasks
                ) AS tasks,

                (
                    SELECT COUNT(*)
                    FROM study_tasks
                    WHERE completed = TRUE
                ) AS completed_tasks,

                (
                    SELECT COALESCE(
                        SUM(duration_minutes), 0
                    )
                    FROM study_sessions
                ) AS study_minutes,

                (
                    SELECT COUNT(*)
                    FROM support_tickets
                ) AS tickets,

                (
                    SELECT COUNT(*)
                    FROM support_tickets
                    WHERE status = 'open'
                ) AS new_tickets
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
                c.isspace() or ord(c) < 32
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
            "اسم الزر يجب ألا يتجاوز 60 حرفاً."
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

    clear_admin_flow(context)

    stats = await bg(

        get_admin_stats,

        admin_id
    )

    maintenance = await bg(
        maintenance_enabled
    )

    features = await bg(
        get_effective_features
    )

    text = (
        "🛡 AZHAR CONTROL CENTER\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "👑 مركز التحكم والإدارة\n\n"

        f"👥 الطلاب المسجلون: "
        f"{stats['users']}\n"

        f"🚫 حظر تيليجرام: "
        f"{stats['blocked']}\n"

        f"🔒 قيود الحسابات: "
        f"{stats['restrictions']}\n"

        f"📩 طلبات الدعم الجديدة: "
        f"{stats['new_tickets']}\n"

        f"✨ طلبات AI اليوم: "
        f"{stats['ai_used']}/{stats['ai_limit']}\n\n"

        f"🛠 الصيانة: "
        f"{'مفعلة' if maintenance else 'متوقفة'}\n"

        f"🤖 الذكاء الاصطناعي: "
        f"{state_label(features['ai'])}\n\n"

        f"📱 الإصدار المستهدف: {VERSION}"
    )

    rows = [

        [
            btn(
                "👥 إدارة الطلاب",
                "admin_users"
            ),

            btn(
                "🔎 البحث",
                "admin_search"
            )
        ],

        [
            btn(
                f"🎧 مركز الدعم ({stats['new_tickets']})",
                "asup_menu"
            )
        ],

        [
            btn(
                "📢 مركز المراسلات",
                "admin_broadcast"
            )
        ],

        [
            btn(
                "🚫 إدارة الحظر والربط",
                "mod_ac_list_0"
            )
        ],

        [
            btn(
                "📊 الإحصائيات",
                "admin_stats"
            ),

            btn(
                "📈 نشاط الطلاب",
                "admin_activity"
            )
        ],

        [
            btn(
                "⚙️ إدارة الخصائص",
                "admin_features_page_0"
            )
        ],

        [
            btn(
                "✨ إدارة الذكاء الاصطناعي",
                "admin_ai"
            )
        ],

        [
            btn(
                "🛠 وضع الصيانة",
                "admin_maintenance"
            ),

            btn(
                "⚡ حالة النظام",
                "admin_status"
            )
        ],

        [
            btn(
                "📋 سجل المراسلات",
                "admin_history"
            )
        ],

        [
            btn(
                "🗂 سجل الإدارة",
                "admin_audit_0"
            ),

            btn(
                "⚠️ سجل الأخطاء",
                "admin_errors"
            )
        ],

        back_button()
    ]

    await render(

        context,

        admin_id,

        text,

        K(rows)
    )


# ==========================================
# FEATURE MANAGEMENT SCREEN
# ==========================================

async def show_features(
    context,
    admin_id,
    page=0,
    notice=None
):

    require_admin(admin_id)

    features = await bg(
        get_features
    )

    radar = await bg(
        radar_enabled
    )

    caps = ai.capabilities()

    paused = await bg(
        ai_paused
    )

    items = list(
        FEATURE_LABELS.items()
    )

    page_size = 8

    maximum = max(

        0,

        (len(items) - 1) // page_size
    )

    page = min(

        max(0, int(page)),

        maximum
    )

    active = sum(

        1

        for enabled in features.values()

        if enabled
    )

    text = (
        "⚙️ إدارة خصائص Azhar Plus\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🟢 الخصائص المسموحة: "
        f"{active}/{len(features)}\n\n"

        "اضغط على أي خاصية لتغيير إعدادها.\n\n"

        "🟢 مسموح باستخدامها\n"
        "🔴 متوقفة إدارياً\n\n"

        "الإيقاف لا يحذف بيانات الطلاب.\n\n"

        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    if not caps["enabled"]:

        text += (
            "\n\n⚠️ AI غير مهيأ في إعدادات Render."
        )

    elif paused:

        text += (
            "\n\n⏸ AI متوقف إدارياً."
        )

    if notice:

        text += f"\n\n{notice}"

    keyboard = kb.admin_features_menu(

        admin_id,

        features,

        page,

        radar
    )

    rows = [

        list(row)

        for row in keyboard.inline_keyboard
    ]

    # Use a dedicated route to remain compatible
    # with the older bot.py router.

    for index, row in enumerate(rows):

        rows[index] = [

            btn(
                button.text,
                "admin_feature_radar"
            )

            if button.callback_data == "admin_radar_toggle"

            else button

            for button in row
        ]

    await render(

        context,

        admin_id,

        text,

        K(rows)
    )


# ==========================================
# USER LIST SCREEN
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

    users, total, page, maximum = await bg(

        get_users,

        admin_id,

        search,

        page
    )

    text = (
        "👥 إدارة الطلاب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد النتائج: {total}\n"

        f"الصفحة: {page + 1}/{maximum + 1}\n\n"
    )

    if search:

        text += (
            f"🔎 البحث: {short(search)}\n\n"
        )

    rows = []

    for student in users:

        name = short(

            student.get("fullname") or "طالب",

            70
        )

        number = (

            student.get("university_number")

            or "غير متوفر"
        )

        status = (

            "🚫"

            if student["blocked"]

            else "🟢"
        )

        text += (

            f"{status} {name}\n"

            f"🎓 {short(number, 50)}\n\n"
        )

        rows.append([

            btn(

                f"{status} {name[:40]}",

                f"admin_info_{student['telegram_id']}"
            )
        ])

    if not users:

        text += "لا توجد نتائج."

    rows.extend(

        kb.pagination(

            page,

            maximum,

            "admin_page_"
        )
    )

    rows.extend([

        [
            btn("🔎 البحث", "admin_search"),

            btn("🔄 عرض الجميع", "admin_users")
        ],

        [
            btn(
                "↩ مركز التحكم",
                "admin"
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
# STUDENT DETAILS SCREEN
# ==========================================

async def show_user_details(
    context,
    admin_id,
    target_id
):

    require_admin(admin_id)

    student = await bg(

        get_advanced_user_details,

        admin_id,

        target_id
    )

    if not student:

        await render(

            context,

            admin_id,

            "الحساب غير موجود أو غير مرتبط.",

            admin_back()
        )

        return

    username = student.get(
        "telegram_username"
    )

    number = (

        student.get("university_number")

        or "غير متوفر"
    )

    usage = student[
        "ai_usage"
    ]

    text = (
        "👤 معلومات الطالب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: {short(student['fullname'], 150)}\n\n"

        f"🎓 الرقم الجامعي: {short(number, 50)}\n\n"

        f"Telegram ID: {target_id}\n"

        f"Moodle ID: {student['moodle_id']}\n\n"

        f"المستخدم: "
        f"{'@' + username if username else 'غير متوفر'}\n\n"

        f"🔔 الإشعارات: "
        f"{state_label(bool(student['notifications']))}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📚 المحتوى المنجز: "
        f"{student['completed']}\n"

        f"⏱ ساعات الدراسة: "
        f"{round(student['minutes'] / 60, 1)}\n"

        f"📋 المهام المتبقية: "
        f"{student['pending_tasks']}\n"

        f"🧠 البطاقات: "
        f"{student['flashcards']}\n"

        f"📝 الاختبارات التدريبية: "
        f"{student['quizzes']}\n"

        f"✨ استخدام AI اليوم: "
        f"{usage['used']}/{usage['limit']}\n"

        f"📩 طلبات الدعم: "
        f"{student['tickets']}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        "🔒 حالة الحظر:\n\n"
    )

    tg_block = student[
        "telegram_block"
    ]

    text += (

        "تيليجرام: "

        + (

            "محظور 🚫"

            if tg_block

            else "غير محظور ✅"
        )

        + "\n\n"
    )

    for scope, label in (

        ("moodle", "الحساب الجامعي"),

        ("pair", "الربط بين الحسابين")
    ):

        restriction = next(

            (

                item

                for item in student["restrictions"]

                if item["scope"] == scope
            ),

            None
        )

        if restriction:

            remaining = ac.format_remaining(

                restriction["expires_at"]
            )

            text += (

                f"{label}: محظور 🚫\n"

                f"المدة: {remaining}\n\n"
            )

        else:

            text += (

                f"{label}: غير محظور ✅\n\n"
            )

    rows = [

        [
            btn(
                "💬 إرسال رسالة",
                f"admin_msg_{target_id}"
            )
        ]
    ]

    if (

        username

        and re.fullmatch(

            r"[A-Za-z0-9_]{5,32}",

            username
        )
    ):

        rows.append([

            B(

                "📱 التواصل عبر تيليجرام",

                url=f"https://t.me/{username}"
            )
        ])

    if not is_admin(target_id):

        rows.extend([

            [
                btn(

                    "🚫 إدارة الحظر",

                    f"mod_ac_pick_{target_id}"
                )
            ],

            [
                btn(

                    "🔓 فك الربط الإداري",

                    f"admin_ac_unlink_{target_id}"
                )
            ]
        ])

    rows.extend([

        [
            btn(

                f"🎧 طلبات الدعم ({student['tickets']})",

                f"admin_ac_tickets_{target_id}"
            )
        ],

        [
            btn(

                "📋 سجل حظر تيليجرام",

                f"mod_history_{target_id}"
            )
        ],

        [
            btn(

                "📂 سجل حظر الحساب الجامعي",

                f"mod_ac_history_{student['moodle_id']}"
            )
        ],

        [
            btn(

                "🔄 تحديث",

                f"admin_info_{target_id}"
            )
        ],

        [
            btn(

                "↩ إدارة الطلاب",

                "admin_users"
            )
        ],

        [
            btn(

                "🛡 مركز التحكم",

                "admin"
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
# ADMIN STATISTICS SCREEN
# ==========================================

async def show_statistics(
    context,
    admin_id
):

    require_admin(admin_id)

    stats = await bg(

        get_admin_stats,

        admin_id
    )

    text = (
        "📊 AZHAR STATISTICS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "👥 المستخدمون\n\n"

        f"المسجلون: {stats['users']}\n"

        f"مشتركو الإشعارات: {stats['subscribers']}\n"

        f"أوقفوا الإعلانات: {stats['opted_out']}\n"

        f"حظر تيليجرام: {stats['blocked']}\n"

        f"قيود الحسابات: {stats['restrictions']}\n\n"

        "📚 الدراسة\n\n"

        f"ساعات الدراسة المسجلة: "
        f"{round(stats['study_minutes'] / 60, 1)}\n"

        f"المهام: {stats['tasks']}\n"

        f"المهام المكتملة: {stats['completed_tasks']}\n"

        f"البطاقات التعليمية: {stats['flashcards']}\n"

        f"الاختبارات التدريبية: {stats['quizzes']}\n\n"

        "✨ الذكاء الاصطناعي\n\n"

        f"طلبات اليوم: "
        f"{stats['ai_used']}/{stats['ai_limit']}\n\n"

        "📢 المراسلات\n\n"

        f"الحملات: {stats['campaigns']}\n"

        f"الرسائل المقبولة للإرسال: {stats['delivered']}\n"

        f"الفشل أو التخطي أو غير المؤكد: {stats['failed']}\n\n"

        "🎧 الدعم\n\n"

        f"جميع الطلبات: {stats['tickets']}\n"

        f"الطلبات الجديدة: {stats['new_tickets']}"
    )

    await render(

        context,

        admin_id,

        text,

        K([

            [
                btn(
                    "🔄 تحديث",
                    "admin_stats"
                )
            ],

            [
                btn(
                    "📈 نشاط الطلاب",
                    "admin_activity"
                )
            ],

            [
                btn(
                    "↩ مركز التحكم",
                    "admin"
                )
            ]
        ])
    )


# ==========================================
# AI SETTINGS
# ==========================================

async def show_ai_settings(
    context,
    admin_id
):

    require_admin(admin_id)

    usage = await bg(
        global_usage
    )

    paused = await bg(
        ai_paused
    )

    features = await bg(
        get_features
    )

    caps = ai.capabilities()

    active = bool(

        caps["enabled"]

        and not paused

        and features.get("ai", True)
    )

    text = (
        "✨ AZHAR INTELLIGENCE CONTROL\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الخدمة: {state_label(active)}\n\n"

        f"إعداد Render: "
        f"{'مكتمل' if caps['enabled'] else 'غير مكتمل أو متوقف'}\n"

        f"الإيقاف الإداري: "
        f"{'نعم' if paused else 'لا'}\n"

        f"مفتاح الخاصية: "
        f"{state_label(features.get('ai', True))}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📊 طلبات اليوم: "
        f"{usage['used']}/{usage['limit']}\n"

        f"⏳ المتبقي: "
        f"{usage['remaining']}\n"

        f"👤 حد الطالب اليومي: "
        f"{Config.AI_DAILY_LIMIT} طلب\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"💬 نموذج النصوص:\n"

        f"{short(caps['text_model'], 100) or 'غير محدد'}\n\n"

        f"📷 نموذج الصور:\n"

        f"{short(caps['vision_model'], 100) or 'غير محدد'}\n\n"

        f"🎙 نموذج الصوت:\n"

        f"{short(caps['audio_model'], 100) or 'غير محدد'}"
    )

    if not caps["enabled"]:

        text += (

            "\n\n⚠️ تشغيل الخدمة يحتاج إلى إعداد "
            "المتغيرات المطلوبة في Render."
        )

    rows = [

        [
            btn(

                "▶️ إلغاء الإيقاف الإداري"

                if paused

                else "⏸ إيقاف AI إدارياً",

                "admin_ai_resume"

                if paused

                else "admin_ai_pause"
            )
        ],

        [
            btn(

                "⚙️ إدارة خصائص الذكاء الاصطناعي",

                "admin_features_page_1"
            )
        ],

        [
            btn(

                "🔄 تحديث",

                "admin_ai"
            )
        ],

        [
            btn(

                "↩ مركز التحكم",

                "admin"
            )
        ]
    ]

    await render(

        context,

        admin_id,

        text,

        K(rows)
    )


# ==========================================
# MAINTENANCE MODE
# ==========================================

async def show_maintenance(
    context,
    admin_id
):

    require_admin(admin_id)

    enabled = await bg(
        maintenance_enabled
    )

    text = (
        "🛠 وضع الصيانة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الحالة: {state_label(enabled)}\n\n"

        "عند تفعيل الصيانة يتم تقييد "
        "الاستخدام العادي للطلاب، مع استمرار "
        "وصول الإدارة.\n\n"

        "تبقى البيانات محفوظة، ويمكن "
        "إلغاء الصيانة في أي وقت."
    )

    await render(

        context,

        admin_id,

        text,

        K([

            [
                btn(

                    "▶️ إلغاء وضع الصيانة"

                    if enabled

                    else "🛠 تفعيل وضع الصيانة",

                    "admin_maintenance_off"

                    if enabled

                    else "admin_maintenance_ask"
                )
            ],

            [
                btn(
                    "↩ مركز التحكم",
                    "admin"
                )
            ]
        ])
    )


# ==========================================
# SYSTEM STATUS
# ==========================================

def get_system_status(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute(
            "SELECT 1 AS ready"
        )

        ready = (
            cur.fetchone()["ready"] == 1
        )

    maintenance = maintenance_enabled()

    radar = radar_enabled()

    features = get_effective_features()

    return {

        "database": ready,

        "maintenance": maintenance,

        "radar": radar and not maintenance,

        "ai": features["ai"],

        "vision": (
            features["ai"]
            and features.get("ai_image")
            and ai.vision_available()
        ),

        "audio": (
            features["ai"]
            and features.get("ai_voice")
            and ai.audio_available()
        )
    }


async def show_system_status(
    context,
    admin_id
):

    require_admin(admin_id)

    status = await bg(

        get_system_status,

        admin_id
    )

    text = (
        "⚡ AZHAR SYSTEM STATUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "🤖 البوت: يستجيب ✅\n\n"

        f"🗄 قاعدة البيانات: "
        f"{'تستجيب ✅' if status['database'] else 'غير متاحة'}\n\n"

        f"🔔 رادار Moodle: "
        f"{state_label(status['radar'])}\n\n"

        f"🛠 الصيانة: "
        f"{state_label(status['maintenance'])}\n\n"

        f"✨ إعداد AI: "
        f"{state_label(status['ai'])}\n\n"

        f"📷 إعداد تحليل الصور: "
        f"{state_label(status['vision'])}\n\n"

        f"🎙 إعداد الصوت: "
        f"{state_label(status['audio'])}\n\n"

        f"📱 الإصدار المستهدف: {VERSION}\n\n"

        "لا يتضمن هذا الفحص اختبار اتصال "
        "مباشر بخوادم Moodle أو Groq."
    )

    await render(

        context,

        admin_id,

        text,

        K([

            [
                btn(
                    "🔄 تحديث الحالة",
                    "admin_status"
                )
            ],

            [
                btn(
                    "⚠️ سجل الأخطاء",
                    "admin_errors"
                )
            ],

            [
                btn(
                    "↩ مركز التحكم",
                    "admin"
                )
            ]
        ])
    )


# ==========================================
# AUDIT HISTORY
# ==========================================

def get_audit_history(
    admin_id,
    page=0
):

    require_admin(admin_id)

    page = max(
        0,
        int(page)
    )

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM admin_audit
        """)

        total = cur.fetchone()[
            "total"
        ]

        maximum = max(

            0,

            (total - 1) // AUDIT_PAGE_SIZE
        )

        page = min(
            page,
            maximum
        )

        cur.execute("""
            SELECT *

            FROM admin_audit

            ORDER BY created_at DESC, id DESC

            LIMIT %s

            OFFSET %s
        """, (

            AUDIT_PAGE_SIZE,

            page * AUDIT_PAGE_SIZE
        ))

        rows = [

            dict(row)

            for row in cur.fetchall()
        ]

    return (
        rows,
        total,
        page,
        maximum
    )


async def show_audit_history(
    context,
    admin_id,
    page=0
):

    require_admin(admin_id)

    history, total, page, maximum = await bg(

        get_audit_history,

        admin_id,

        page
    )

    labels = {

        "feature_changed": "تغيير خاصية",

        "setting_changed": "تغيير إعداد",

        "radar_setting_changed": "تغيير الرادار",

        "admin_unlink": "فك ربط إداري"
    }

    text = (
        "🗂 سجل عمليات الإدارة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد العمليات: {total}\n"

        f"الصفحة: {page + 1}/{maximum + 1}\n\n"
    )

    for item in history:

        action = labels.get(

            item["action"],

            item["action"]
        )

        text += (

            f"📌 {short(action, 100)}\n"

            f"👤 الإدارة: {item['admin_id']}\n"

            f"📅 {format_date(item['created_at'])}\n"

            f"{short(item['details'], 150)}\n\n"
        )

    if not history:

        text += "لا توجد عمليات مسجلة."

    rows = kb.pagination(

        page,

        maximum,

        "admin_audit_"
    )

    rows.extend([

        [
            btn(
                "🔄 تحديث",
                "admin_audit_0"
            )
        ],

        [
            btn(
                "↩ مركز التحكم",
                "admin"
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
# ADMIN ACCOUNT UNLINK
# ==========================================

def admin_unlink_account(
    admin_id,
    target_id,
    expected_moodle_id
):

    require_admin(admin_id)

    target_id = int(target_id)

    if is_admin(target_id):

        raise ValueError(
            "لا يمكن فك ربط حساب الإدارة."
        )

    with database() as cur:

        cur.execute("""
            SELECT pg_advisory_xact_lock(
                %s::BIGINT
            )
        """, (target_id,))

        cur.execute("""
            SELECT

                telegram_id,

                moodle_id,

                fullname,

                university_number

            FROM users

            WHERE telegram_id = %s

            FOR UPDATE
        """, (target_id,))

        student = cur.fetchone()

        if not student:

            return None

        if (

            int(student["moodle_id"])

            != int(expected_moodle_id)
        ):

            raise ValueError(

                "تم تغيير ربط الحساب. "

                "افتح معلومات الطالب مجدداً."
            )

        student = dict(student)

        _delete_user_data(

            cur,

            target_id
        )

        audit_locked(

            cur,

            admin_id,

            "admin_unlink",

            (

                f"telegram_id={target_id};"

                f"moodle_id={expected_moodle_id}"
            )
        )

    return student


# ==========================================
# UNLINK CONFIRMATION
# ==========================================

async def ask_admin_unlink(
    context,
    admin_id,
    target_id
):

    require_admin(admin_id)

    if is_admin(target_id):

        await render(

            context,

            admin_id,

            "لا يمكن فك ربط حساب الإدارة.",

            admin_back()
        )

        return

    student = await bg(

        ac.get_student,

        admin_id,

        target_id
    )

    if not student:

        await render(

            context,

            admin_id,

            "الحساب غير موجود.",

            admin_back()
        )

        return

    nonce = secrets.token_hex(8)

    context.user_data[
        "admin_draft"
    ] = {

        "action": "unlink",

        "target_id": target_id,

        "moodle_id": student["moodle_id"],

        "nonce": nonce,

        "created": time.monotonic()
    }

    text = (
        "⚠️ فك ربط الحساب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الطالب: {short(student['fullname'], 150)}\n\n"

        f"الرقم الجامعي: "
        f"{student.get('university_number') or 'غير متوفر'}\n\n"

        "سيتم حذف جلسة الربط والبيانات "
        "الدراسية المرتبطة بالحساب.\n\n"

        "سيتم الاحتفاظ بطلبات الدعم وسجلات الإدارة.\n\n"

        "إذا كان الحساب مسروقاً، طبّق حظر "
        "الربط بين الحسابين أولاً.\n\n"

        "هل تريد المتابعة؟"
    )

    await render(

        context,

        admin_id,

        text,

        K([

            [
                btn(

                    "✅ تأكيد فك الربط",

                    f"admin_ac_do_{nonce}"
                )
            ],

            [
                btn(

                    "❌ إلغاء",

                    f"admin_info_{target_id}"
                )
            ]
        ])
    )


async def confirm_admin_unlink(
    context,
    admin_id,
    nonce
):

    require_admin(admin_id)

    draft = context.user_data.get(
        "admin_draft"
    )

    if (

        not draft

        or draft.get("action") != "unlink"

        or draft.get("nonce") != nonce
    ):

        await render(

            context,

            admin_id,

            "طلب التأكيد غير صالح أو انتهت مهلته.",

            admin_back()
        )

        return

    if (

        time.monotonic()

        - draft["created"] > 300
    ):

        clear_admin_flow(context)

        await render(

            context,

            admin_id,

            "انتهت مهلة التأكيد.",

            admin_back()
        )

        return

    clear_admin_flow(context)

    try:

        student = await bg(

            admin_unlink_account,

            admin_id,

            draft["target_id"],

            draft["moodle_id"]
        )

    except ValueError as error:

        await render(

            context,

            admin_id,

            f"⚠️ {error}",

            admin_back()
        )

        return

    if not student:

        await render(

            context,

            admin_id,

            "الحساب غير مرتبط حالياً.",

            admin_back()
        )

        return

    target_id = draft[
        "target_id"
    ]

    student_data = (
        context.application.user_data.get(
            target_id
        )
    )

    if student_data is not None:

        for key in tuple(student_data.keys()):

            if (

                key == "moodle_cache"

                or key.startswith("study_")

                or key.startswith("ai_")

                or key.startswith("exam_")

                or key.startswith("link_")

                or key == "unlink_confirmation"
            ):

                student_data.pop(
                    key,
                    None
                )

    delivered = True

    try:

        await reset_interface(

            context,

            target_id
        )

    except Exception as error:

        logger.warning(

            "Admin unlink UI reset: %s",

            type(error).__name__
        )

    try:

        await send_independent_message(

            context,

            target_id,

            (

                "🔓 تم فك ربط حسابك الجامعي "
                "بواسطة الإدارة.\n\n"

                "يمكنك التواصل مع الدعم "
                "للاستفسار."
            ),

            keyboard=K([

                [
                    btn(

                        "🎧 الدعم والمساعدة",

                        "sup_menu"
                    )
                ],

                back_button()
            ])
        )

    except TelegramError:

        delivered = False

    text = (

        "✅ تم فك ربط الحساب.\n\n"

        f"الطالب: {short(student['fullname'], 150)}"
    )

    if not delivered:

        text += (

            "\n\n⚠️ تعذر إرسال إشعار للطالب."
        )

    await render(

        context,

        admin_id,

        text,

        admin_back()
    )


# ==========================================
# ADMIN SEARCH SCREEN
# ==========================================

async def ask_search(
    context,
    admin_id
):

    require_admin(admin_id)

    clear_admin_flow(context)

    context.user_data[
        "admin_step"
    ] = "advanced_search"

    await render(

        context,

        admin_id,

        (

            "🔎 البحث عن طالب\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل إحدى البيانات التالية:\n\n"

            "• الاسم أو جزء منه\n"

            "• الرقم الجامعي\n"

            "• Telegram ID\n"

            "• اسم المستخدم @username"
        ),

        K([

            [
                btn(

                    "❌ إلغاء",

                    "admin_users"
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

    data = query.data or ""

    if not (

        data == "admin"

        or data.startswith("admin_")
    ):

        return False

    if not authorized(update):

        await query.answer(

            "غير مصرح لك.",

            show_alert=True
        )

        return True

    admin_id = update.effective_user.id

    try:

        await query.answer()

    except TelegramError:

        pass

    context.user_data.pop(

        "admin_step",

        None
    )

    if not data.startswith("admin_ac_do_"):

        context.user_data.pop(

            "admin_draft",

            None
        )

    try:

        # ==================================
        # ADMIN DASHBOARD
        # ==================================

        if data == "admin":

            await show_admin(

                context,

                admin_id
            )

        # ==================================
        # USER MANAGEMENT
        # ==================================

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

            await ask_search(

                context,

                admin_id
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

        # ==================================
        # SUPPORT TICKETS
        # ==================================

        elif data.startswith("admin_ac_tickets_"):

            target = int(

                data.removeprefix(
                    "admin_ac_tickets_"
                )
            )

            support.clear_support_flow(
                context
            )

            context.user_data[
                "support_search"
            ] = str(target)

            await support.show_ticket_list(

                context,

                admin_id,

                "search",

                0,

                True
            )

        # ==================================
        # ACCOUNT UNLINK
        # ==================================

        elif data.startswith("admin_ac_unlink_"):

            target = int(

                data.removeprefix(
                    "admin_ac_unlink_"
                )
            )

            await ask_admin_unlink(

                context,

                admin_id,

                target
            )

        elif data.startswith("admin_ac_do_"):

            nonce = data.removeprefix(
                "admin_ac_do_"
            )

            await confirm_admin_unlink(

                context,

                admin_id,

                nonce
            )

        # ==================================
        # STATISTICS
        # ==================================

        elif data == "admin_stats":

            await show_statistics(

                context,

                admin_id
            )

        # ==================================
        # FEATURES
        # ==================================

        elif data == "admin_features":

            await show_features(

                context,

                admin_id
            )

        elif data.startswith("admin_features_page_"):

            page = int(

                data.removeprefix(
                    "admin_features_page_"
                )
            )

            await show_features(

                context,

                admin_id,

                page
            )

        elif data.startswith("admin_feature_toggle_"):

            name = data.removeprefix(

                "admin_feature_toggle_"
            )

            if name not in FEATURE_LABELS:

                raise ValueError(
                    "الخاصية غير موجودة."
                )

            enabled = await bg(

                toggle_feature,

                admin_id,

                name
            )

            page = (

                list(FEATURE_LABELS).index(name)

                // 8
            )

            label = FEATURE_LABELS[name]

            notice = (

                f"{label}\n"

                f"الإعداد: {state_label(enabled)}"
            )

            await show_features(

                context,

                admin_id,

                page,

                notice
            )

        elif data in (

            "admin_feature_radar",

            "admin_radar_toggle"
        ):

            enabled = await bg(

                toggle_radar,

                admin_id
            )

            await show_features(

                context,

                admin_id,

                0,

                f"رادار Moodle: {state_label(enabled)}"
            )

        # ==================================
        # AI MANAGEMENT
        # ==================================

        elif data == "admin_ai":

            await show_ai_settings(

                context,

                admin_id
            )

        elif data in (

            "admin_ai_pause",

            "admin_ai_resume"
        ):

            paused = (
                data == "admin_ai_pause"
            )

            await bg(

                set_setting,

                admin_id,

                "ai_paused",

                paused
            )

            await show_ai_settings(

                context,

                admin_id
            )

        # ==================================
        # MAINTENANCE
        # ==================================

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

                    "سيتم تقييد الاستخدام العادي "
                    "للطلاب.\n\n"

                    "هل تريد المتابعة؟"
                ),

                K([

                    [
                        btn(

                            "✅ تأكيد التفعيل",

                            "admin_maintenance_on"
                        )
                    ],

                    [
                        btn(

                            "❌ إلغاء",

                            "admin_maintenance"
                        )
                    ]
                ])
            )

        elif data in (

            "admin_maintenance_on",

            "admin_maintenance_off"
        ):

            enabled = data.endswith(
                "_on"
            )

            await bg(

                set_setting,

                admin_id,

                "maintenance",

                enabled
            )

            await show_maintenance(

                context,

                admin_id
            )

        # ==================================
        # SYSTEM STATUS
        # ==================================

        elif data == "admin_status":

            await show_system_status(

                context,

                admin_id
            )

        # ==================================
        # AUDIT HISTORY
        # ==================================

        elif data.startswith("admin_audit_"):

            page = int(

                data.removeprefix(
                    "admin_audit_"
                )
            )

            await show_audit_history(

                context,

                admin_id,

                page
            )

        # ==================================
        # SYSTEM MONITOR
        # ==================================

        elif data == "admin_errors":

            import security

            await security.show_error_log(

                context,

                admin_id
            )

        elif data == "admin_activity":

            import security

            await security.show_activity(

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

    except ValueError:

        await render(

            context,

            admin_id,

            "⚠️ تعذر تنفيذ العملية المطلوبة.",

            admin_back()
        )

    except PermissionError:

        await render(

            context,

            admin_id,

            "⛔ لا تملك صلاحية تنفيذ العملية.",

            admin_back()
        )

    return True


# ==========================================
# ADMIN MESSAGE ROUTER
# ==========================================

async def handle_admin_message(
    update,
    context
):

    if not authorized(update):

        return False

    step = context.user_data.get(
        "admin_step"
    )

    if step not in (

        "search",

        "advanced_search"
    ):

        return False

    if not update.message:

        return False

    admin_id = update.effective_user.id

    search = short(

        update.message.text,

        100
    )

    if not search:

        await render(

            context,

            admin_id,

            "أرسل بيانات البحث كنص.",

            admin_back()
        )

        return True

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

    except TelegramError:

        pass

    await show_users(

        context,

        admin_id,

        0
    )

    return True


# ==========================================
# AZHAR PLUS 2.1
# END OF ADMIN CONTROL CENTER
# ==========================================
