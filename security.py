import time
import asyncio
import logging

from datetime import datetime

from config import Config
from database import database
from keyboards import is_admin, back_menu
from interface import render

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K


logger = logging.getLogger(__name__)


# ==========================================
# AZHAR PLUS 2.0
# SECURITY & SYSTEM MONITOR
# ==========================================


def init_security():

    with database() as cur:

        cur.execute("""
            CREATE TABLE IF NOT EXISTS system_errors (
                id BIGSERIAL PRIMARY KEY,
                source TEXT NOT NULL,
                error_type TEXT NOT NULL,
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_activity (
                telegram_id BIGINT PRIMARY KEY
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,

                last_active BIGINT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS
                idx_azhar_error_time

            ON system_errors (created_at DESC);

            CREATE INDEX IF NOT EXISTS
                idx_azhar_user_activity

            ON user_activity (last_active);
        """)

    print(
        "Azhar Security initialized!",
        flush=True
    )


# ==========================================
# CENTRAL ACCESS CONTROL
# ==========================================

def get_access_state(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT

                EXISTS (
                    SELECT 1
                    FROM active_admin_blocks
                    WHERE telegram_id = %s
                ) AS blocked,

                EXISTS (
                    SELECT 1
                    FROM admin_settings
                    WHERE setting_key = 'maintenance'
                    AND setting_value = '1'
                ) AS maintenance,

                EXISTS (
                    SELECT 1
                    FROM admin_settings
                    WHERE setting_key = 'ai_paused'
                    AND setting_value = '1'
                ) AS ai_paused
        """, (tg_id,))

        return dict(cur.fetchone())


def can_access(tg_id):

    if is_admin(tg_id):
        return True, ""

    state = get_access_state(tg_id)

    if state["blocked"]:

        return False, "blocked"

    if state["maintenance"]:

        return False, "maintenance"

    return True, ""


def can_use_ai(tg_id):

    allowed, reason = can_access(tg_id)

    if not allowed:

        return False, reason

    state = get_access_state(tg_id)

    if state["ai_paused"]:

        return False, "ai_paused"

    if not Config.AI_ENABLED:

        return False, "ai_disabled"

    if not Config.AI_API_KEY or not Config.AI_MODEL:

        return False, "ai_disabled"

    return True, ""


def can_receive_notifications(tg_id):

    if get_access_state(tg_id)["blocked"]:
        return False

    with database() as cur:

        cur.execute("""
            SELECT 1
            FROM users
            WHERE telegram_id = %s
            AND notifications = 1
        """, (tg_id,))

        return cur.fetchone() is not None


# ==========================================
# ACCESS DENIED SCREENS
# ==========================================

async def show_access_denied(
    context,
    tg_id,
    reason
):

    messages = {

        "blocked": (
            "⛔ AZHAR PLUS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "تم إيقاف وصول حسابك إلى البوت.\n\n"
            "يمكنك التواصل مع إدارة البوت "
            "للاستفسار عن السبب."
        ),

        "maintenance": (
            "🛠 AZHAR PLUS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "البوت يخضع للصيانة حالياً.\n\n"
            "نعمل على تحسين النظام "
            "وتطوير الخصائص.\n\n"
            "شكراً لتفهمك."
        ),

        "ai_paused": (
            "✨ AZHAR AI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "تم إيقاف الذكاء الاصطناعي "
            "مؤقتاً من قبل الإدارة."
        ),

        "ai_disabled": (
            "✨ AZHAR AI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "خدمة الذكاء الاصطناعي "
            "غير متاحة حالياً."
        )
    }

    text = messages.get(
        reason,
        "⛔ الوصول غير متاح."
    )

    if reason in ("blocked", "maintenance"):

        keyboard = K([
            [
                B(
                    "🔄 إعادة المحاولة",
                    callback_data="home"
                )
            ]
        ])

    else:

        keyboard = back_menu()

    await render(
        context,
        tg_id,
        text,
        keyboard
    )


# ==========================================
# USER ACTIVITY TRACKING
# ==========================================

def track_activity(tg_id):

    with database() as cur:

        cur.execute("""
            INSERT INTO user_activity (
                telegram_id,
                last_active
            )

            SELECT telegram_id, %s
            FROM users
            WHERE telegram_id = %s

            ON CONFLICT (telegram_id)

            DO UPDATE SET
                last_active = GREATEST(
                    user_activity.last_active,
                    EXCLUDED.last_active
                )
        """, (
            int(time.time()),
            tg_id
        ))


def activity_stats():

    now = int(time.time())

    with database() as cur:

        cur.execute("""
            SELECT

                COUNT(*) FILTER (
                    WHERE last_active >= %s
                ) AS online,

                COUNT(*) FILTER (
                    WHERE last_active >= %s
                ) AS active_today,

                COUNT(*) FILTER (
                    WHERE last_active >= %s
                ) AS active_week,

                COUNT(*) FILTER (
                    WHERE last_active >= %s
                ) AS active_month

            FROM user_activity
        """, (
            now - 300,
            now - 86400,
            now - 604800,
            now - 2592000
        ))

        return dict(cur.fetchone())


# ==========================================
# SAFE ERROR LOGGING
# ==========================================

ALLOWED_SOURCES = {

    "telegram",
    "moodle",
    "database",
    "ai",
    "notifications",
    "admin",
    "interface",
    "startup",
    "unknown"
}


def record_error(source, error):

    if source not in ALLOWED_SOURCES:

        source = "unknown"

    error_type = type(error).__name__[:100]

    # Never store passwords, tokens,
    # cookies, raw requests or messages.

    try:

        with database() as cur:

            cur.execute("""
                INSERT INTO system_errors (
                    source,
                    error_type,
                    created_at
                )

                VALUES (%s, %s, %s)
            """, (
                source,
                error_type,
                int(time.time())
            ))

            cur.execute("""
                DELETE FROM system_errors

                WHERE id NOT IN (

                    SELECT id
                    FROM system_errors

                    ORDER BY id DESC

                    LIMIT 500
                )
            """)

    except Exception:

        logger.warning(
            "System error logging unavailable"
        )


def get_recent_errors(limit=10):

    limit = max(
        1,
        min(int(limit), 20)
    )

    with database() as cur:

        cur.execute("""
            SELECT
                id,
                source,
                error_type,
                created_at

            FROM system_errors

            ORDER BY id DESC

            LIMIT %s
        """, (limit,))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


# ==========================================
# ADMIN ERROR SCREEN
# ==========================================

async def show_error_log(
    context,
    admin_id
):

    if not is_admin(admin_id):
        return

    errors = await asyncio.to_thread(
        get_recent_errors,
        10
    )

    text = (
        "⚠️ AZHAR SYSTEM LOG\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "آخر أخطاء النظام:\n\n"
    )

    if not errors:

        text += (
            "✅ لا توجد أخطاء مسجلة."
        )

    for error in errors:

        date = datetime.fromtimestamp(
            error["created_at"],
            Config.TIMEZONE
        ).strftime(
            "%d/%m/%Y - %H:%M"
        )

        text += (
            f"🔴 خطأ #{error['id']}\n"
            f"📦 النظام: {error['source']}\n"
            f"⚠️ النوع: {error['error_type']}\n"
            f"🕐 التاريخ: {date}\n\n"
        )

    keyboard = K([
        [
            B(
                "🔄 تحديث السجل",
                callback_data="admin_errors"
            )
        ],
        [
            B(
                "↩ لوحة التحكم",
                callback_data="admin"
            )
        ]
    ])

    await render(
        context,
        admin_id,
        text,
        keyboard
    )


# ==========================================
# ADMIN ACTIVITY SCREEN
# ==========================================

async def show_activity(
    context,
    admin_id
):

    if not is_admin(admin_id):
        return

    stats = await asyncio.to_thread(
        activity_stats
    )

    text = (
        "📊 AZHAR LIVE ACTIVITY\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🟢 نشط آخر 5 دقائق: "
        f"{stats['online']}\n\n"

        f"📅 نشط آخر 24 ساعة: "
        f"{stats['active_today']}\n\n"

        f"🗓 نشط آخر 7 أيام: "
        f"{stats['active_week']}\n\n"

        f"📆 نشط آخر 30 يوماً: "
        f"{stats['active_month']}\n\n"

        "النشاط محسوب حسب آخر تفاعل "
        "للمستخدم مع البوت."
    )

    await render(
        context,
        admin_id,
        text,
        K([
            [
                B(
                    "🔄 تحديث",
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
# GLOBAL TELEGRAM ERROR HANDLER
# ==========================================

async def global_error_handler(
    update,
    context
):

    error = context.error

    await asyncio.to_thread(
        record_error,
        "telegram",
        error
    )

    logger.warning(
        "Telegram handler error: %s",
        type(error).__name__
                   )
    # ==========================================
# AZHAR ADVANCED SECURITY
# ==========================================

import asyncio
import account_control as ac

from keyboards import is_admin
from interface import render

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K


_original_can_access = can_access

_original_can_receive_notifications = (
    can_receive_notifications
)

_original_show_access_denied = (
    show_access_denied
)


# ==========================================
# ADVANCED ACCESS CONTROL
# ==========================================

def can_access(tg_id):

    allowed, reason = (
        _original_can_access(tg_id)
    )

    if not allowed:
        return False, reason

    if is_admin(tg_id):
        return True, None

    restriction = (
        ac.get_current_restriction(tg_id)
    )

    if restriction:

        return False, "account_restricted"

    return True, None


# ==========================================
# LOGIN SECURITY
# ==========================================

def can_link_account(
    telegram_id,
    moodle_id
):

    allowed, reason = (
        _original_can_access(telegram_id)
    )

    if not allowed:

        return False, reason, None

    restriction = (
        ac.get_account_restriction(
            telegram_id,
            moodle_id
        )
    ) if hasattr(
        ac,
        "get_account_restriction"
    ) else None

    if restriction is None:

        from database import (
            get_account_restriction
        )

        restriction = get_account_restriction(
            telegram_id,
            moodle_id
        )

    if restriction:

        return (
            False,
            "account_restricted",
            restriction
        )

    return True, None, None


# ==========================================
# NOTIFICATION SECURITY
# ==========================================

def can_receive_notifications(
    tg_id,
    *args,
    **kwargs
):

    allowed = (
        _original_can_receive_notifications(
            tg_id,
            *args,
            **kwargs
        )
    )

    if not allowed:
        return False

    restriction = (
        ac.get_current_restriction(tg_id)
    )

    return restriction is None


# ==========================================
# STUDENT RESTRICTION SCREEN
# ==========================================

async def show_access_denied(
    context,
    tg_id,
    reason
):

    if reason != "account_restricted":

        return await (
            _original_show_access_denied(
                context,
                tg_id,
                reason
            )
        )

    restriction = await asyncio.to_thread(
        ac.get_current_restriction,
        tg_id
    )

    if not restriction:

        await render(
            context,
            tg_id,
            "✅ يمكنك استخدام البوت مجدداً.",
            K([
                [
                    B(
                        "🏠 الرئيسية",
                        callback_data="home"
                    )
                ]
            ])
        )

        return

    if restriction["scope"] == "pair":

        text = (
            "⛔ تم تقييد ربط الحساب\n\n"
            "لا يمكنك استخدام هذا الحساب "
            "الجامعي من حساب تيليجرام الحالي."
        )

    else:

        text = (
            "🚫 الحساب الجامعي محظور\n\n"
            "لا يمكنك استخدام هذا الحساب "
            "الجامعي حالياً."
        )

    text += (
        "\n\n⏳ المدة المتبقية: "
        + ac.format_remaining(
            restriction["expires_at"]
        )
    )

    if restriction.get("reason"):

        text += (
            "\n\nالسبب: "
            + restriction["reason"]
        )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                B(
                    "🔗 ربط حساب آخر",
                    callback_data="relink"
                )
            ],
            [
                B(
                    "🔓 فك الربط",
                    callback_data="unlink"
                )
            ],
            [
                B(
                    "🎧 الدعم والمساعدة",
                    callback_data="sup_menu"
                )
            ],
            [
                B(
                    "🔄 تحديث الحالة",
                    callback_data="home"
                )
            ]
        ])
    )
    import traceback

_previous_record_error = record_error

def record_error(source, error):

    print(
        f"[AZHAR ERROR] {source}: "
        f"{type(error).__name__}",
        flush=True
    )

    for frame in traceback.extract_tb(
        error.__traceback__
    ):
        print(
            f"File: {frame.filename} | "
            f"Line: {frame.lineno} | "
            f"Function: {frame.name}",
            flush=True
        )

    if getattr(error, "pgcode", None):
        print(
            f"Database error code: {error.pgcode}",
            flush=True
        )

    return _previous_record_error(
        source,
        error
    )
