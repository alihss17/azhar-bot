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
