import time
import uuid
import asyncio

from datetime import datetime

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database
from keyboards import is_admin
from interface import render, delete_input


# ==========================================
# AZHAR PLUS - MODERATION SYSTEM
# ==========================================

UNITS = {
    "seconds": (1, "ثانية"),
    "minutes": (60, "دقيقة"),
    "hours": (3600, "ساعة"),
    "days": (86400, "يوم")
}

MAX_DURATION = 3650 * 86400


def require_admin(admin_id):

    if not is_admin(admin_id):
        raise PermissionError(
            "Administrator access required"
        )


def init_moderation():

    with database() as cur:

        cur.execute("""
            ALTER TABLE admin_blocks

            ADD COLUMN IF NOT EXISTS
                expires_at TIMESTAMPTZ,

            ADD COLUMN IF NOT EXISTS
                reason TEXT DEFAULT '',

            ADD COLUMN IF NOT EXISTS
                notify_user BOOLEAN DEFAULT FALSE;
        """)

        cur.execute("""
            CREATE OR REPLACE VIEW
                active_admin_blocks AS

            SELECT *
            FROM admin_blocks

            WHERE expires_at IS NULL
            OR expires_at > NOW();
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS
                moderation_history (

                id BIGSERIAL PRIMARY KEY,

                telegram_id BIGINT NOT NULL,

                admin_id BIGINT NOT NULL,

                action TEXT NOT NULL,

                duration_seconds BIGINT,

                reason TEXT DEFAULT '',

                notify_requested BOOLEAN DEFAULT FALSE,

                notification_status TEXT DEFAULT
                    'not_requested',

                created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS
                idx_moderation_history_user

            ON moderation_history (
                telegram_id,
                id DESC
            );
        """)

    print(
        "Azhar Moderation initialized!",
        flush=True
    )


# ==========================================
# STUDENT INFORMATION
# ==========================================

def get_target(target_id):

    with database() as cur:

        cur.execute("""
            SELECT telegram_id, fullname

            FROM users

            WHERE telegram_id = %s
        """, (target_id,))

        row = cur.fetchone()

        return dict(row) if row else None


def get_active_block(target_id):

    with database() as cur:

        cur.execute("""
            SELECT *,

                CASE

                    WHEN expires_at IS NULL
                    THEN NULL

                    ELSE CEIL(
                        EXTRACT(
                            EPOCH FROM expires_at - NOW()
                        )
                    )::BIGINT

                END AS remaining_seconds

            FROM active_admin_blocks

            WHERE telegram_id = %s
        """, (target_id,))

        row = cur.fetchone()

        return dict(row) if row else None


def format_duration(seconds):

    if seconds is None:
        return "حظر دائم"

    seconds = max(0, int(seconds))

    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)

    parts = []

    if days:
        parts.append(f"{days} يوم")

    if hours:
        parts.append(f"{hours} ساعة")

    if minutes:
        parts.append(f"{minutes} دقيقة")

    if seconds:
        parts.append(f"{seconds} ثانية")

    return " و ".join(parts) or "0 ثانية"


# ==========================================
# APPLY BLOCK
# ==========================================

def apply_block(
    admin_id,
    target_id,
    duration,
    reason="",
    notify=False
):

    require_admin(admin_id)

    if is_admin(target_id):

        raise ValueError(
            "لا يمكن حظر حساب إداري."
        )

    if duration is not None:

        duration = int(duration)

        if not 1 <= duration <= MAX_DURATION:

            raise ValueError(
                "مدة الحظر غير صالحة."
            )

    reason = str(reason or "")[:500]

    with database() as cur:

        cur.execute("""
            SELECT pg_advisory_xact_lock(%s)
        """, (target_id,))

        cur.execute("""
            SELECT telegram_id
            FROM users
            WHERE telegram_id = %s
            FOR UPDATE
        """, (target_id,))

        if not cur.fetchone():

            raise ValueError(
                "المستخدم غير موجود."
            )

        cur.execute("""
            SELECT 1
            FROM active_admin_blocks
            WHERE telegram_id = %s
        """, (target_id,))

        action = (
            "update"
            if cur.fetchone()
            else "block"
        )

        cur.execute("""
            INSERT INTO admin_blocks (

                telegram_id,
                blocked_by,
                created_at,
                expires_at,
                reason,
                notify_user

            )

            VALUES (

                %s,
                %s,
                %s,

                CASE

                    WHEN %s::BIGINT IS NULL
                    THEN NULL

                    ELSE NOW() +
                        make_interval(
                            secs => %s::DOUBLE PRECISION
                        )

                END,

                %s,
                %s

            )

            ON CONFLICT (telegram_id)

            DO UPDATE SET

                blocked_by = EXCLUDED.blocked_by,

                created_at = EXCLUDED.created_at,

                expires_at = EXCLUDED.expires_at,

                reason = EXCLUDED.reason,

                notify_user = EXCLUDED.notify_user

            RETURNING expires_at
        """, (
            target_id,
            admin_id,
            int(time.time()),
            duration,
            duration,
            reason,
            bool(notify)
        ))

        expires_at = (
            cur.fetchone()["expires_at"]
        )

        cur.execute("""
            INSERT INTO moderation_history (

                telegram_id,
                admin_id,
                action,
                duration_seconds,
                reason,
                notify_requested,
                notification_status

            )

            VALUES (
                %s, %s, %s,
                %s, %s, %s, %s
            )

            RETURNING id
        """, (
            target_id,
            admin_id,
            action,
            duration,
            reason,
            bool(notify),
            "pending" if notify
            else "not_requested"
        ))

        history_id = cur.fetchone()["id"]

    return history_id, expires_at


def remove_block(admin_id, target_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT pg_advisory_xact_lock(%s)
        """, (target_id,))

        cur.execute("""
            DELETE FROM admin_blocks

            WHERE telegram_id = %s

            RETURNING telegram_id
        """, (target_id,))

        if not cur.fetchone():
            return False

        cur.execute("""
            INSERT INTO moderation_history (

                telegram_id,
                admin_id,
                action

            )

            VALUES (%s, %s, 'unblock')
        """, (
            target_id,
            admin_id
        ))

    return True


def update_notification_status(
    history_id,
    status
):

    with database() as cur:

        cur.execute("""
            UPDATE moderation_history

            SET notification_status = %s

            WHERE id = %s
        """, (
            status,
            history_id
        ))


# ==========================================
# AUTOMATIC BLOCK MESSAGE
# ==========================================

def build_notice(duration, reason=""):

    text = (
        "⛔ AZHAR PLUS | إشعار إداري\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "تم تقييد وصولك إلى خدمات "
        "Azhar Plus من قبل إدارة البوت.\n\n"

        f"⏳ مدة الحظر: "
        f"{format_duration(duration)}\n\n"
    )

    if reason:

        text += f"📋 السبب:\n{reason}\n\n"

    if duration is None:

        text += (
            "يمكن رفع الحظر بقرار "
            "من إدارة البوت."
        )

    else:

        text += (
            "سيتم رفع الحظر تلقائياً "
            "عند انتهاء المدة المحددة."
        )

    return text


def blocked_text(block):

    if not block:

        return "حسابك غير محظور."

    text = (
        "⛔ AZHAR PLUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "وصولك إلى البوت مقيد حالياً.\n\n"

        "⏳ الوقت المتبقي:\n"

        f"{format_duration(block['remaining_seconds'])}"
    )

    if block.get("reason"):

        text += (
            "\n\n📋 السبب:\n"
            + block["reason"]
        )

    if block.get("expires_at"):

        expiry = block["expires_at"].astimezone(
            Config.TIMEZONE
        )

        text += (
            "\n\n📅 انتهاء الحظر:\n"

            + expiry.strftime(
                "%d/%m/%Y - %H:%M:%S"
            )
        )

    return text


# ==========================================
# MODERATION INTERFACE
# ==========================================

def moderation_back(target_id):

    return K([
        [
            B(
                "↩ العودة للطالب",
                callback_data=(
                    f"admin_info_{target_id}"
                )
            )
        ],
        [
            B(
                "🛡 لوحة التحكم",
                callback_data="admin"
            )
        ]
    ])


async def open_moderation(
    context,
    admin_id,
    target_id
):

    require_admin(admin_id)

    target = await asyncio.to_thread(
        get_target,
        target_id
    )

    if not target or is_admin(target_id):

        await render(
            context,
            admin_id,
            "لا يمكن حظر هذا المستخدم.",
            moderation_back(target_id)
        )

        return

    context.user_data.pop(
        "admin_step", None
    )

    context.user_data.pop(
        "admin_draft", None
    )

    context.user_data["mod_draft"] = {

        "target": target_id,

        "name": target["fullname"][:100],

        "duration": 3600,

        "reason": "",

        "notify": True,

        "nonce": "",

        "created_at": time.time()
    }

    await show_moderation(
        context,
        admin_id
    )


async def show_moderation(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = context.user_data.get(
        "mod_draft"
    )

    if not draft:
        return

    target_id = draft["target"]

    current = await asyncio.to_thread(
        get_active_block,
        target_id
    )

    draft["nonce"] = uuid.uuid4().hex[:12]

    context.user_data["mod_step"] = "preview"

    text = (
        "🛡 AZHAR MODERATION\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"👤 الطالب: {draft['name']}\n\n"

        f"📊 الحالة: "
        f"{'محظور' if current else 'غير محظور'}\n\n"

        f"⏳ المدة الجديدة: "
        f"{format_duration(draft['duration'])}\n\n"

        f"📋 السبب: "
        f"{draft['reason'] or 'غير محدد'}\n\n"

        f"🔔 إرسال إشعار: "
        f"{'نعم' if draft['notify'] else 'لا'}"
    )

    if current:

        text += (
            "\n\n⚠️ تأكيد الحظر سيستبدل "
            "المدة الحالية بالمدة الجديدة."
        )

    if draft["notify"]:

        text += (
            "\n\n━━━━━━━━━━━━━━━━━━\n"

            "👁 معاينة الرسالة:\n\n"

            + build_notice(
                draft["duration"],
                draft["reason"]
            )
        )

    rows = [

        [
            B(
                "10 ثوانٍ",
                callback_data="mod_set_10"
            ),

            B(
                "30 ثانية",
                callback_data="mod_set_30"
            ),

            B(
                "دقيقة",
                callback_data="mod_set_60"
            )
        ],

        [
            B(
                "5 دقائق",
                callback_data="mod_set_300"
            ),

            B(
                "30 دقيقة",
                callback_data="mod_set_1800"
            )
        ],

        [
            B(
                "ساعة",
                callback_data="mod_set_3600"
            ),

            B(
                "6 ساعات",
                callback_data="mod_set_21600"
            )
        ],

        [
            B(
                "يوم",
                callback_data="mod_set_86400"
            ),

            B(
                "7 أيام",
                callback_data="mod_set_604800"
            )
        ],

        [
            B(
                "⏱ مدة مخصصة",
                callback_data="mod_custom"
            ),

            B(
                "🚫 حظر دائم",
                callback_data="mod_permanent"
            )
        ],

        [
            B(
                "✏️ تحديد سبب الحظر",
                callback_data="mod_reason"
            )
        ],

        [
            B(
                "🔔 إرسال إشعار: نعم ✅"
                if draft["notify"]
                else "🔕 إرسال إشعار: لا ❌",

                callback_data="mod_toggle_notify"
            )
        ],

        [
            B(
                "✅ تأكيد الحظر",

                callback_data=(
                    f"mod_confirm_{draft['nonce']}"
                )
            )
        ]
    ]

    if current:

        rows.append([
            B(
                "🔓 فك الحظر الآن",
                callback_data="mod_unblock"
            )
        ])

    rows.extend([

        [
            B(
                "📋 سجل العقوبات",
                callback_data=(
                    f"mod_history_{target_id}"
                )
            )
        ],

        [
            B(
                "❌ إلغاء",
                callback_data="mod_cancel"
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
# CONFIRM MODERATION
# ==========================================

async def confirm_block(
    context,
    admin_id,
    nonce
):

    require_admin(admin_id)

    draft = context.user_data.get(
        "mod_draft"
    )

    if not draft:

        return

    if (
        context.user_data.get("mod_step")
        != "preview"

        or draft["nonce"] != nonce
    ):

        return

    if time.time() - draft["created_at"] > 1800:

        context.user_data.pop(
            "mod_draft", None
        )

        context.user_data.pop(
            "mod_step", None
        )

        await render(
            context,
            admin_id,
            "انتهت صلاحية طلب الحظر.",
            moderation_back(draft["target"])
        )

        return

    context.user_data["mod_step"] = "processing"

    try:

        history_id, expires_at = (
            await asyncio.to_thread(

                apply_block,

                admin_id,

                draft["target"],

                draft["duration"],

                draft["reason"],

                draft["notify"]
            )
        )

    except Exception:

        context.user_data["mod_step"] = "preview"

        raise

    notification = "لم يتم طلب إرسال إشعار"

    if draft["notify"]:

        try:

            await context.bot.send_message(

                chat_id=draft["target"],

                text=build_notice(
                    draft["duration"],
                    draft["reason"]
                )
            )

            notification = "تم قبول إرسال الإشعار ✅"

            status = "sent"

        except TelegramError:

            notification = "تعذر إرسال الإشعار ❌"

            status = "failed_or_unknown"

        await asyncio.to_thread(

            update_notification_status,

            history_id,

            status
        )

    text = (
        "✅ تم تنفيذ الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"👤 الطالب: {draft['name']}\n\n"

        f"⏳ المدة: "
        f"{format_duration(draft['duration'])}\n\n"

        f"🔔 الإشعار: {notification}\n\n"
    )

    if expires_at:

        expires_at = expires_at.astimezone(
            Config.TIMEZONE
        )

        text += (
            "📅 انتهاء الحظر:\n"

            + expires_at.strftime(
                "%d/%m/%Y - %H:%M:%S"
            )
        )

    else:

        text += "🚫 الحظر دائم."

    context.user_data.pop(
        "mod_draft", None
    )

    context.user_data.pop(
        "mod_step", None
    )

    await render(
        context,
        admin_id,
        text,
        moderation_back(draft["target"])
    )


# ==========================================
# MODERATION HISTORY
# ==========================================

def get_history(admin_id, target_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM moderation_history

            WHERE telegram_id = %s

            ORDER BY id DESC

            LIMIT 8
        """, (target_id,))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


async def show_history(
    context,
    admin_id,
    target_id
):

    records = await asyncio.to_thread(
        get_history,
        admin_id,
        target_id
    )

    text = (
        "📋 سجل العقوبات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    if not records:

        text += "لا توجد عقوبات مسجلة."

    labels = {

        "block": "حظر",

        "update": "تعديل الحظر",

        "unblock": "فك الحظر"
    }

    for record in records:

        created = record["created_at"].astimezone(
            Config.TIMEZONE
        )

        text += (
            f"📌 {labels.get(record['action'], 'إجراء')}\n"

            f"📅 {created:%d/%m/%Y - %H:%M}\n"
        )

        if record["action"] != "unblock":

            text += (
                "⏳ "

                + format_duration(
                    record["duration_seconds"]
                )

                + "\n"

                + f"السبب: {record['reason'][:100] or 'غير محدد'}\n"

                + f"الإشعار: {record['notification_status']}\n"
            )

        text += "\n"

    context.user_data.pop(
        "mod_step", None
    )

    context.user_data.pop(
        "mod_draft", None
    )

    await render(
        context,
        admin_id,
        text,
        moderation_back(target_id)
    )


# ==========================================
# CALLBACK HANDLER
# ==========================================

async def handle_moderation_callback(
    update,
    context
):

    query = update.callback_query

    if (
        not query

        or not update.effective_chat

        or update.effective_chat.type != "private"

        or not is_admin(update.effective_user.id)
    ):

        if query:

            await query.answer(
                "غير مصرح لك.",
                show_alert=True
            )

        return

    admin_id = update.effective_user.id

    data = query.data

    await query.answer()

    if data.startswith("admin_block_"):

        target_id = int(
            data.removeprefix("admin_block_")
        )

        await open_moderation(
            context,
            admin_id,
            target_id
        )

        return

    if data.startswith("admin_unblock_"):

        target_id = int(
            data.removeprefix("admin_unblock_")
        )

        removed = await asyncio.to_thread(
            remove_block,
            admin_id,
            target_id
        )

        await render(
            context,
            admin_id,
            "✅ تم فك الحظر."
            if removed else
            "لا يوجد حظر مسجل.",
            moderation_back(target_id)
        )

        return

    if data.startswith("mod_history_"):

        target_id = int(
            data.removeprefix("mod_history_")
        )

        await show_history(
            context,
            admin_id,
            target_id
        )

        return

    draft = context.user_data.get(
        "mod_draft"
    )

    if not draft:
        return

    if context.user_data.get(
        "mod_step"
    ) == "processing":

        return

    if data.startswith("mod_set_"):

        duration = int(
            data.removeprefix("mod_set_")
        )

        if 1 <= duration <= MAX_DURATION:

            draft["duration"] = duration

    elif data == "mod_permanent":

        draft["duration"] = None

    elif data == "mod_toggle_notify":

        draft["notify"] = not draft["notify"]

    elif data == "mod_custom":

        await render(
            context,
            admin_id,
            "⏱ تحديد مدة مخصصة\n\n"

            "اختر وحدة الزمن:",

            K([

                [
                    B(
                        "ثوانٍ",
                        callback_data="mod_unit_seconds"
                    ),

                    B(
                        "دقائق",
                        callback_data="mod_unit_minutes"
                    )
                ],

                [
                    B(
                        "ساعات",
                        callback_data="mod_unit_hours"
                    ),

                    B(
                        "أيام",
                        callback_data="mod_unit_days"
                    )
                ],

                [
                    B(
                        "↩ العودة",
                        callback_data="mod_preview"
                    )
                ]
            ])
        )

        context.user_data["mod_step"] = "unit"

        return

    elif data.startswith("mod_unit_"):

        unit = data.removeprefix(
            "mod_unit_"
        )

        if unit not in UNITS:
            return

        draft["unit"] = unit

        context.user_data["mod_step"] = "duration"

        await render(
            context,
            admin_id,
            "⏱ أرسل العدد المطلوب.\n\n"

            f"الوحدة: {UNITS[unit][1]}\n\n"

            "مثال: 15",

            K([[
                B(
                    "↩ العودة",
                    callback_data="mod_preview"
                )
            ]])
        )

        return

    elif data == "mod_reason":

        context.user_data["mod_step"] = "reason"

        await render(
            context,
            admin_id,
            "📋 أرسل سبب الحظر.\n\n"

            "أرسل 0 لإزالة السبب.",

            K([[
                B(
                    "↩ العودة",
                    callback_data="mod_preview"
                )
            ]])
        )

        return

    elif data.startswith("mod_confirm_"):

        await confirm_block(
            context,
            admin_id,
            data.removeprefix("mod_confirm_")
        )

        return

    elif data == "mod_unblock":

        await asyncio.to_thread(

            remove_block,

            admin_id,

            draft["target"]
        )

        await render(
            context,
            admin_id,
            "✅ تم فك الحظر.",
            moderation_back(draft["target"])
        )

        context.user_data.pop(
            "mod_draft", None
        )

        context.user_data.pop(
            "mod_step", None
        )

        return

    elif data == "mod_cancel":

        context.user_data.pop(
            "mod_draft", None
        )

        context.user_data.pop(
            "mod_step", None
        )

        await render(
            context,
            admin_id,
            "تم إلغاء العملية.",
            moderation_back(draft["target"])
        )

        return

    elif data != "mod_preview":

        return

    await show_moderation(
        context,
        admin_id
    )


# ==========================================
# ADMIN TEXT INPUT
# ==========================================

async def handle_moderation_message(
    update,
    context
):

    if (
        not update.effective_user

        or not update.effective_chat

        or update.effective_chat.type != "private"

        or not is_admin(update.effective_user.id)

        or not update.message
    ):

        return False

    admin_id = update.effective_user.id

    draft = context.user_data.get(
        "mod_draft"
    )

    step = context.user_data.get(
        "mod_step"
    )

    if not draft:

        return False

    if step not in (
        "duration",
        "reason"
    ):

        return False

    text = (
        update.message.text or ""
    ).strip()

    if step == "duration":

        if not text.isdecimal() or len(text) > 10:

            await render(
                context,
                admin_id,
                "⚠️ أرسل عدداً صحيحاً موجباً."
            )

            return True

        duration = (
            int(text)

            * UNITS[draft["unit"]][0]
        )

        if not 1 <= duration <= MAX_DURATION:

            await render(
                context,
                admin_id,
                "⚠️ مدة الحظر غير صالحة."
            )

            return True

        draft["duration"] = duration

    elif step == "reason":

        draft["reason"] = (

            "" if text == "0"

            else text[:500]
        )

    await delete_input(
        update,
        context
    )

    await show_moderation(
        context,
        admin_id
    )

    return True
    # ==========================================
# AZHAR ADVANCED MODERATION
# ==========================================

import re as _ac_re
import secrets as _ac_secrets
import asyncio as _ac_asyncio
import account_control as ac

from database import database as ac_database
from keyboards import is_admin as ac_is_admin
from interface import render as ac_render
from interface import delete_input as ac_delete_input
from telegram import InlineKeyboardButton as AB
from telegram import InlineKeyboardMarkup as AK
from telegram.error import TelegramError as ACError


_old_mod_callback = handle_moderation_callback
_old_mod_message = handle_moderation_message


AC_DURATIONS = {
    "60": "دقيقة",
    "300": "5 دقائق",
    "3600": "ساعة",
    "86400": "يوم",
    "604800": "أسبوع",
    "2592000": "30 يوم",
    "permanent": "دائم"
}

AC_SCOPES = {
    "moodle": "حظر الحساب الجامعي",
    "pair": "حظر الربط بين الحسابين"
}


async def ac_bg(function, *args):

    return await _ac_asyncio.to_thread(
        function, *args
    )


def ac_authorized(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == "private"
        and ac_is_admin(update.effective_user.id)
    )


def ac_clear(context):

    step = context.user_data.get(
        "mod_step", ""
    )

    if step.startswith("ac_"):

        context.user_data.pop(
            "mod_step", None
        )

        context.user_data.pop(
            "mod_draft", None
        )


def ac_back():

    return [
        [
            AB(
                "↩ الحسابات المحظورة",
                callback_data="mod_ac_list_0"
            )
        ],
        [
            AB(
                "🛡 لوحة الإدارة",
                callback_data="admin"
            )
        ]
    ]


def ac_draft(context):

    return context.user_data.get(
        "mod_draft"
    )


# ==========================================
# MODERATION OPTIONS
# ==========================================

async def ac_show_options(
    context,
    admin_id,
    target_id
):

    ac.require_admin(admin_id)

    ac_clear(context)

    student = await ac_bg(
        ac.get_student,
        admin_id,
        target_id
    )

    if not student:

        await ac_render(
            context,
            admin_id,
            "الحساب غير موجود.",
            AK(ac_back())
        )

        return

    text = (
        "🚫 إدارة الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الطالب: {student['fullname']}\n\n"

        f"الرقم الجامعي: "
        f"{student.get('university_number') or 'غير متوفر'}\n\n"

        "اختر نوع الحظر المطلوب."
    )

    await ac_render(
        context,
        admin_id,
        text,
        AK([
            [
                AB(
                    "🚫 حظر حساب تيليجرام",
                    callback_data=(
                        f"admin_block_{target_id}"
                    )
                )
            ],
            [
                AB(
                    "🎓 حظر الحساب الجامعي",
                    callback_data=(
                        f"mod_ac_begin_moodle_{target_id}"
                    )
                )
            ],
            [
                AB(
                    "🔗 حظر الربط بين الحسابين",
                    callback_data=(
                        f"mod_ac_begin_pair_{target_id}"
                    )
                )
            ],
            [
                AB(
                    "🔓 فك حظر تيليجرام",
                    callback_data=(
                        f"admin_unblock_{target_id}"
                    )
                )
            ],
            [
                AB(
                    "📋 حظر الحسابات والربط",
                    callback_data="mod_ac_list_0"
                )
            ],
            [
                AB(
                    "📂 سجل الحظر الجامعي",
                    callback_data=(
                        f"mod_ac_history_{student['moodle_id']}"
                    )
                )
            ],
            [
                AB(
                    "↩ حساب الطالب",
                    callback_data=(
                        f"admin_info_{target_id}"
                    )
                )
            ]
        ])
    )


# ==========================================
# START ACCOUNT RESTRICTION
# ==========================================

async def ac_start(
    context,
    admin_id,
    scope,
    target_id
):

    ac.require_admin(admin_id)

    if scope not in AC_SCOPES:
        return

    student = await ac_bg(
        ac.get_student,
        admin_id,
        target_id
    )

    if not student:

        await ac_render(
            context,
            admin_id,
            "الحساب غير موجود.",
            AK(ac_back())
        )

        return

    if ac_is_admin(target_id):

        await ac_render(
            context,
            admin_id,
            "لا يمكن حظر حساب الإدارة.",
            AK(ac_back())
        )

        return

    context.user_data["mod_draft"] = {
        "scope": scope,
        "target_id": target_id,
        "telegram_id": (
            target_id if scope == "pair" else 0
        ),
        "moodle_id": student["moodle_id"],
        "fullname": student["fullname"],
        "university_number": (
            student.get("university_number")
        ),
        "duration": None,
        "reason": "",
        "notify": True
    }

    await ac_show_duration(
        context,
        admin_id
    )


# ==========================================
# BAN DURATION
# ==========================================

async def ac_show_duration(
    context,
    admin_id
):

    draft = ac_draft(context)

    if not draft:
        return

    context.user_data["mod_step"] = (
        "ac_duration"
    )

    text = (
        f"🚫 {AC_SCOPES[draft['scope']]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الطالب: {draft['fullname']}\n\n"

        "حدد مدة الحظر."
    )

    rows = []

    for value, label in AC_DURATIONS.items():

        rows.append([
            AB(
                label,
                callback_data=(
                    f"mod_ac_duration_{value}"
                )
            )
        ])

    rows.extend([
        [
            AB(
                "⏱ مدة مخصصة",
                callback_data="mod_ac_custom"
            )
        ],
        [
            AB(
                "❌ إلغاء",
                callback_data=(
                    f"mod_ac_pick_{draft['target_id']}"
                )
            )
        ]
    ])

    await ac_render(
        context,
        admin_id,
        text,
        AK(rows)
    )


async def ac_custom_duration(
    context,
    admin_id
):

    context.user_data["mod_step"] = (
        "ac_custom"
    )

    await ac_render(
        context,
        admin_id,
        (
            "⏱ مدة الحظر المخصصة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل المدة والوحدة.\n\n"

            "أمثلة:\n"

            "30 ثانية\n"
            "15 دقيقة\n"
            "12 ساعة\n"
            "7 أيام"
        ),
        AK([
            [
                AB(
                    "↩ العودة",
                    callback_data="mod_ac_durations"
                )
            ]
        ])
    )


def ac_parse_duration(text):

    match = _ac_re.fullmatch(
        r"(\d{1,9})\s*(.+)",
        text.strip()
    )

    if not match:

        raise ValueError(
            "أدخل مدة صحيحة، مثل 15 دقيقة."
        )

    amount = int(match.group(1))

    unit = match.group(2).strip()

    units = {
        "ثانية": 1,
        "ثواني": 1,
        "ثوان": 1,
        "دقيقة": 60,
        "دقائق": 60,
        "ساعة": 3600,
        "ساعات": 3600,
        "يوم": 86400,
        "أيام": 86400,
        "ايام": 86400,
        "أسبوع": 604800,
        "اسبوع": 604800,
        "أسابيع": 604800
    }

    if unit not in units:

        raise ValueError(
            "وحدة المدة غير صحيحة."
        )

    duration = amount * units[unit]

    if not 1 <= duration <= ac.MAX_DURATION:

        raise ValueError(
            "مدة الحظر خارج الحد المسموح."
        )

    return duration


def ac_duration_label(duration):

    if duration is None:
        return "دائم"

    parts = []

    for seconds, label in (
        (86400, "يوم"),
        (3600, "ساعة"),
        (60, "دقيقة"),
        (1, "ثانية")
    ):

        count, duration = divmod(
            duration, seconds
        )

        if count:

            parts.append(
                f"{count} {label}"
            )

    return " و".join(parts)


# ==========================================
# BAN REASON
# ==========================================

async def ac_ask_reason(
    context,
    admin_id
):

    context.user_data["mod_step"] = (
        "ac_reason"
    )

    await ac_render(
        context,
        admin_id,
        (
            "📝 سبب الحظر\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "اكتب سبب الحظر أو اضغط تخطي."
        ),
        AK([
            [
                AB(
                    "تخطي",
                    callback_data="mod_ac_skip"
                )
            ],
            [
                AB(
                    "↩ تعديل المدة",
                    callback_data="mod_ac_durations"
                )
            ]
        ])
    )


# ==========================================
# CONFIRMATION SCREEN
# ==========================================

async def ac_show_confirm(
    context,
    admin_id
):

    draft = ac_draft(context)

    if not draft:
        return

    context.user_data["mod_step"] = (
        "ac_confirm"
    )

    draft["nonce"] = (
        _ac_secrets.token_hex(5)
    )

    if draft["scope"] == "pair":

        effect = (
            "لن يستطيع حساب تيليجرام الحالي "
            "استخدام هذا الحساب الجامعي فقط.\n\n"

            "يمكنه ربط حساب جامعي آخر."
        )

    else:

        effect = (
            "لن يمكن استخدام هذا الحساب الجامعي "
            "من أي حساب تيليجرام."
        )

    text = (
        "⚠️ تأكيد الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: {AC_SCOPES[draft['scope']]}\n\n"

        f"الطالب: {draft['fullname']}\n\n"

        f"الرقم الجامعي: "
        f"{draft['university_number'] or 'غير متوفر'}\n\n"

        f"المدة: "
        f"{ac_duration_label(draft['duration'])}\n\n"

        f"السبب: "
        f"{draft['reason'] or 'غير محدد'}\n\n"

        f"إرسال إشعار: "
        f"{'نعم ✅' if draft['notify'] else 'لا'}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{effect}"
    )

    await ac_render(
        context,
        admin_id,
        text,
        AK([
            [
                AB(
                    "✅ تأكيد الحظر",
                    callback_data=(
                        f"mod_ac_confirm_{draft['nonce']}"
                    )
                )
            ],
            [
                AB(
                    "🔔 تغيير خيار الإشعار",
                    callback_data="mod_ac_notify"
                )
            ],
            [
                AB(
                    "✏️ تعديل السبب",
                    callback_data="mod_ac_reason"
                ),
                AB(
                    "⏱ تعديل المدة",
                    callback_data="mod_ac_durations"
                )
            ],
            [
                AB(
                    "❌ إلغاء",
                    callback_data=(
                        f"mod_ac_pick_{draft['target_id']}"
                    )
                )
            ]
        ])
    )


# ==========================================
# FIND LINKED RECIPIENT
# ==========================================

def ac_get_linked_recipient(
    scope,
    moodle_id,
    telegram_id
):

    with ac_database() as cur:

        cur.execute("""
            SELECT telegram_id

            FROM users

            WHERE moodle_id = %s

            AND (
                %s = 'moodle'
                OR telegram_id = %s
            )
        """, (
            moodle_id,
            scope,
            telegram_id
        ))

        return [
            row["telegram_id"]
            for row in cur.fetchall()
        ]


# ==========================================
# APPLY RESTRICTION
# ==========================================

async def ac_confirm_block(
    context,
    admin_id,
    nonce
):

    ac.require_admin(admin_id)

    draft = ac_draft(context)

    if not draft:
        return

    if context.user_data.get(
        "mod_step"
    ) != "ac_confirm":
        return

    if draft.get("nonce") != nonce:
        return

    context.user_data["mod_step"] = (
        "ac_saving"
    )

    try:

        restriction = await ac_bg(
            ac.apply_restriction,
            admin_id,
            draft["scope"],
            draft["moodle_id"],
            draft["telegram_id"],
            draft["university_number"],
            draft["duration"],
            draft["reason"],
            draft["notify"]
        )

    except ValueError as error:

        await ac_render(
            context,
            admin_id,
            f"⚠️ {error}",
            AK(ac_back())
        )

        ac_clear(context)

        return

    except Exception:

        ac_clear(context)
        raise

    ac_clear(context)

    sent = 0
    failed = 0

    if restriction["notify_user"]:

        recipients = await ac_bg(
            ac_get_linked_recipient,
            restriction["scope"],
            restriction["moodle_id"],
            restriction["telegram_id"]
        )

        for recipient in recipients:

            if ac_is_admin(recipient):
                continue

            try:

                await context.bot.send_message(
                    chat_id=recipient,

                    text=ac.restriction_text(
                        restriction
                    ),

                    reply_markup=AK([
                        [
                            AB(
                                "🎧 الدعم والمساعدة",
                                callback_data="sup_menu"
                            )
                        ]
                    ])
                )

                sent += 1

            except ACError:

                failed += 1

    text = (
        "✅ تم تطبيق الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: "
        f"{AC_SCOPES[restriction['scope']]}\n\n"

        f"المدة: "
        f"{ac.format_remaining(restriction['expires_at'])}"
    )

    if restriction["notify_user"]:

        text += (
            f"\n\nالإشعارات المرسلة: {sent}"
            f"\nالإشعارات المتعذرة: {failed}"
        )

    else:

        text += "\n\nلم يُرسل إشعار."

    await ac_render(
        context,
        admin_id,
        text,
        AK(ac_back())
    )


# ==========================================
# LIST ACTIVE RESTRICTIONS
# ==========================================

def ac_list_restrictions(
    admin_id,
    page=0
):

    ac.require_admin(admin_id)

    size = 8

    page = max(0, int(page))

    with ac_database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM active_account_restrictions
        """)

        total = cur.fetchone()["total"]

        maximum = max(
            0,
            (total - 1) // size
        )

        page = min(page, maximum)

        cur.execute("""
            SELECT *

            FROM active_account_restrictions

            ORDER BY
                created_at DESC,
                scope,
                moodle_id,
                telegram_id

            LIMIT %s

            OFFSET %s
        """, (
            size,
            page * size
        ))

        records = [
            dict(row)
            for row in cur.fetchall()
        ]

    return records, total, page, maximum


async def ac_show_list(
    context,
    admin_id,
    page=0
):

    ac_clear(context)

    records, total, page, maximum = (
        await ac_bg(
            ac_list_restrictions,
            admin_id,
            page
        )
    )

    text = (
        "🚫 الحسابات الجامعية والربط\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الحظر النشط: {total}\n"

        f"الصفحة: {page + 1}/{maximum + 1}\n\n"
    )

    rows = []

    for item in records:

        number = (
            item["university_number"]
            or f"ID {item['moodle_id']}"
        )

        text += (
            f"🎓 {number}\n"

            f"{AC_SCOPES[item['scope']]}\n"

            f"⏳ {ac.format_remaining(item['expires_at'])}\n\n"
        )

        rows.append([
            AB(
                f"🚫 {number}",
                callback_data=(
                    f"mod_ac_view_"
                    f"{item['scope']}_"
                    f"{item['moodle_id']}_"
                    f"{item['telegram_id']}"
                )
            )
        ])

    if not records:

        text += "لا يوجد حظر نشط."

    nav = []

    if page > 0:

        nav.append(
            AB(
                "◀ السابق",
                callback_data=(
                    f"mod_ac_list_{page - 1}"
                )
            )
        )

    if page < maximum:

        nav.append(
            AB(
                "التالي ▶",
                callback_data=(
                    f"mod_ac_list_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend([
        [
            AB(
                "🔄 تحديث",
                callback_data="mod_ac_list_0"
            )
        ],
        [
            AB(
                "↩ لوحة الإدارة",
                callback_data="admin"
            )
        ]
    ])

    await ac_render(
        context,
        admin_id,
        text,
        AK(rows)
    )


# ==========================================
# RESTRICTION DETAILS
# ==========================================

def ac_get_record(
    admin_id,
    scope,
    moodle_id,
    telegram_id
):

    ac.require_admin(admin_id)

    with ac_database() as cur:

        cur.execute("""
            SELECT *

            FROM active_account_restrictions

            WHERE scope = %s

            AND moodle_id = %s

            AND telegram_id = %s
        """, (
            scope,
            moodle_id,
            telegram_id
        ))

        row = cur.fetchone()

        return dict(row) if row else None


async def ac_show_record(
    context,
    admin_id,
    scope,
    moodle_id,
    telegram_id
):

    item = await ac_bg(
        ac_get_record,
        admin_id,
        scope,
        moodle_id,
        telegram_id
    )

    if not item:

        await ac_show_list(
            context,
            admin_id
        )

        return

    text = (
        "🚫 تفاصيل الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: {AC_SCOPES[scope]}\n\n"

        f"الرقم الجامعي: "
        f"{item['university_number'] or 'غير متوفر'}\n\n"

        f"Moodle ID: {moodle_id}\n\n"

        f"المدة المتبقية: "
        f"{ac.format_remaining(item['expires_at'])}\n\n"

        f"السبب: "
        f"{item['reason'] or 'غير محدد'}"
    )

    if scope == "pair":

        text += (
            f"\n\nTelegram ID: {telegram_id}"
        )

    await ac_render(
        context,
        admin_id,
        text,
        AK([
            [
                AB(
                    "🔓 فك الحظر",
                    callback_data=(
                        f"mod_ac_remove_"
                        f"{scope}_"
                        f"{moodle_id}_"
                        f"{telegram_id}"
                    )
                )
            ],
            [
                AB(
                    "📋 سجل الحظر",
                    callback_data=(
                        f"mod_ac_history_{moodle_id}"
                    )
                )
            ],
            *ac_back()
        ])
    )


# ==========================================
# UNBLOCK CONFIRMATION
# ==========================================

async def ac_ask_remove(
    context,
    admin_id,
    scope,
    moodle_id,
    telegram_id
):

    item = await ac_bg(
        ac_get_record,
        admin_id,
        scope,
        moodle_id,
        telegram_id
    )

    if not item:

        await ac_show_list(
            context,
            admin_id
        )

        return

    nonce = _ac_secrets.token_hex(5)

    context.user_data["mod_step"] = (
        "ac_remove"
    )

    context.user_data["mod_draft"] = {
        "scope": scope,
        "moodle_id": moodle_id,
        "telegram_id": telegram_id,
        "nonce": nonce
    }

    await ac_render(
        context,
        admin_id,
        (
            "🔓 فك الحظر\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"{AC_SCOPES[scope]}\n\n"

            "هل تريد إزالة هذا الحظر؟"
        ),
        AK([
            [
                AB(
                    "✅ تأكيد فك الحظر",
                    callback_data=(
                        f"mod_ac_unblock_{nonce}"
                    )
                )
            ],
            [
                AB(
                    "❌ إلغاء",
                    callback_data="mod_ac_list_0"
                )
            ]
        ])
    )


async def ac_remove_block(
    context,
    admin_id,
    nonce
):

    ac.require_admin(admin_id)

    draft = ac_draft(context)

    if not draft:
        return

    if context.user_data.get(
        "mod_step"
    ) != "ac_remove":
        return

    if draft.get("nonce") != nonce:
        return

    removed = await ac_bg(
        ac.remove_restriction,
        admin_id,
        draft["scope"],
        draft["moodle_id"],
        draft["telegram_id"]
    )

    ac_clear(context)

    await ac_render(
        context,
        admin_id,
        (
            "✅ تم فك الحظر."
            if removed else
            "الحظر غير موجود."
        ),
        AK(ac_back())
    )


# ==========================================
# RESTRICTION HISTORY
# ==========================================

async def ac_show_history(
    context,
    admin_id,
    moodle_id
):

    records = await ac_bg(
        ac.get_restriction_history,
        admin_id,
        moodle_id
    )

    text = (
        "📋 سجل الحظر\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    for item in records[:10]:

        action = (
            "🚫 حظر"
            if item["action"] == "blocked"
            else "🔓 فك الحظر"
        )

        date = item["created_at"].astimezone(
            Config.TIMEZONE
        ).strftime("%d/%m/%Y - %H:%M")

        text += (
            f"{action}\n"

            f"{AC_SCOPES[item['scope']]}\n"

            f"📅 {date}\n"

            f"السبب: "
            f"{(item['reason'] or 'غير محدد')[:150]}\n\n"
        )

    if not records:

        text += "لا توجد عمليات سابقة."

    await ac_render(
        context,
        admin_id,
        text,
        AK(ac_back())
    )


# ==========================================
# ADVANCED MODERATION CALLBACKS
# ==========================================

async def handle_moderation_callback(
    update,
    context
):

    query = update.callback_query

    if not query:
        return False

    data = query.data or ""

    if not data.startswith("mod_ac_"):

        ac_clear(context)

        return await _old_mod_callback(
            update,
            context
        )

    if not ac_authorized(update):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return True

    admin_id = update.effective_user.id

    await query.answer()

    action = data.removeprefix(
        "mod_ac_"
    )

    if action.startswith("pick_"):

        await ac_show_options(
            context,
            admin_id,
            int(action[5:])
        )

    elif action.startswith("begin_"):

        scope, target_id = (
            action[6:].split("_", 1)
        )

        await ac_start(
            context,
            admin_id,
            scope,
            int(target_id)
        )

    elif action.startswith("list_"):

        await ac_show_list(
            context,
            admin_id,
            int(action[5:])
        )

    elif action.startswith("view_"):

        scope, mid, tid = (
            action[5:].split("_", 2)
        )

        await ac_show_record(
            context,
            admin_id,
            scope,
            int(mid),
            int(tid)
        )

    elif action.startswith("remove_"):

        scope, mid, tid = (
            action[7:].split("_", 2)
        )

        await ac_ask_remove(
            context,
            admin_id,
            scope,
            int(mid),
            int(tid)
        )

    elif action.startswith("unblock_"):

        await ac_remove_block(
            context,
            admin_id,
            action[8:]
        )

    elif action.startswith("history_"):

        ac_clear(context)

        await ac_show_history(
            context,
            admin_id,
            int(action[8:])
        )

    else:

        draft = ac_draft(context)

        step = context.user_data.get(
            "mod_step", ""
        )

        if not draft or not step.startswith("ac_"):
            return True

        if action == "durations":

            await ac_show_duration(
                context,
                admin_id
            )

        elif action == "custom":

            if step != "ac_duration":
                return True

            await ac_custom_duration(
                context,
                admin_id
            )

        elif action.startswith("duration_"):

            if step != "ac_duration":
                return True

            value = action[9:]

            if value not in AC_DURATIONS:
                return True

            draft["duration"] = (
                None
                if value == "permanent"
                else int(value)
            )

            await ac_ask_reason(
                context,
                admin_id
            )

        elif action == "reason":

            await ac_ask_reason(
                context,
                admin_id
            )

        elif action == "skip":

            if step != "ac_reason":
                return True

            draft["reason"] = ""

            await ac_show_confirm(
                context,
                admin_id
            )

        elif action == "notify":

            if step != "ac_confirm":
                return True

            draft["notify"] = (
                not draft["notify"]
            )

            await ac_show_confirm(
                context,
                admin_id
            )

        elif action.startswith("confirm_"):

            await ac_confirm_block(
                context,
                admin_id,
                action[8:]
            )

    return True


# ==========================================
# ADVANCED MODERATION TEXT INPUT
# ==========================================

async def handle_moderation_message(
    update,
    context
):

    step = context.user_data.get(
        "mod_step", ""
    )

    if not step.startswith("ac_"):

        return await _old_mod_message(
            update,
            context
        )

    if not ac_authorized(update):
        return False

    if not update.message:
        return False

    admin_id = update.effective_user.id

    draft = ac_draft(context)

    if not draft:
        return False

    if step not in (
        "ac_custom",
        "ac_reason"
    ):
        return False

    text = (
        update.message.text or ""
    ).strip()

    try:

        if not text:

            raise ValueError(
                "أدخل البيانات كنص."
            )

        if step == "ac_custom":

            draft["duration"] = (
                ac_parse_duration(text)
            )

        elif step == "ac_reason":

            draft["reason"] = text[:1000]

        try:

            await ac_delete_input(
                update,
                context
            )

        except ACError:
            pass

        if step == "ac_custom":

            await ac_ask_reason(
                context,
                admin_id
            )

        else:

            await ac_show_confirm(
                context,
                admin_id
            )

    except ValueError as error:

        await ac_render(
            context,
            admin_id,
            f"⚠️ {error}\n\nحاول مرة أخرى.",
            AK([
                [
                    AB(
                        "❌ إلغاء",
                        callback_data="mod_ac_list_0"
                    )
                ]
            ])
        )

    return True
