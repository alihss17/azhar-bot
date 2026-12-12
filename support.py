import asyncio
import logging
import re

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database
from keyboards import is_admin
from interface import render, delete_input


# ==========================================
# AZHAR SUPPORT
# ==========================================

logger = logging.getLogger(__name__)

PAGE_SIZE = 6
HISTORY_SIZE = 4

MAX_DRAFT_MESSAGES = 12
MAX_DRAFT_TEXT = 24000
MAX_OPEN_TICKETS = 5

CATEGORIES = {
    "link": "مشكلة في ربط الحساب",
    "stolen": "الحساب مرتبط بشخص آخر",
    "ban": "اعتراض على الحظر",
    "bug": "مشكلة في البوت",
    "suggestion": "اقتراح تطوير",
    "other": "شكوى أخرى"
}

STATUSES = {
    "open": "جديد 🟡",
    "processing": "قيد المعالجة 🔵",
    "waiting_student": "بانتظار رد الطالب 🟠",
    "closed": "مغلق ✅"
}

MEDIA_LABELS = {
    "text": "نص",
    "photo": "صورة",
    "video": "فيديو",
    "document": "ملف"
}


# ==========================================
# HELPERS
# ==========================================

async def bg(function, *args):
    return await asyncio.to_thread(
        function, *args
    )


def require_admin(admin_id):

    if not is_admin(admin_id):
        raise PermissionError()


def private(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == "private"
    )


def short(value, limit=100):

    return str(
        value or ""
    ).strip()[:limit]


def text_size(value):

    return len(
        str(value or "").encode("utf-16-le")
    ) // 2


def format_date(value):

    if not value:
        return "غير محدد"

    return value.astimezone(
        Config.TIMEZONE
    ).strftime("%d/%m/%Y - %H:%M")


def clear_support_flow(context):

    for key in (
        "support_step",
        "support_draft",
        "support_target"
    ):

        context.user_data.pop(
            key, None
        )


async def remove_input(update, context):

    try:

        await delete_input(
            update,
            context
        )

    except TelegramError:
        pass


def student_back():

    return [
        [
            B(
                "↩ الدعم والمساعدة",
                callback_data="sup_menu"
            )
        ],
        [
            B(
                "🏠 الرئيسية",
                callback_data="home"
            )
        ]
    ]


def admin_back():

    return [
        [
            B(
                "↩ مركز الدعم",
                callback_data="asup_menu"
            )
        ],
        [
            B(
                "🛡 لوحة الإدارة",
                callback_data="admin"
            )
        ]
    ]


# ==========================================
# EXTRACT MESSAGE CONTENT
# ==========================================

def extract_content(message):

    if message.media_group_id:

        raise ValueError(
            "أرسل كل مرفق بشكل منفصل."
        )

    if message.photo:

        return {
            "kind": "photo",
            "body": message.caption or "",
            "file_id": message.photo[-1].file_id
        }

    if message.video:

        return {
            "kind": "video",
            "body": message.caption or "",
            "file_id": message.video.file_id
        }

    if message.document:

        return {
            "kind": "document",
            "body": message.caption or "",
            "file_id": message.document.file_id
        }

    if message.text:

        return {
            "kind": "text",
            "body": message.text,
            "file_id": None
        }

    raise ValueError(
        "أرسل نصاً أو صورة أو فيديو أو ملفاً."
    )


# ==========================================
# STUDENT IDENTITY
# ==========================================

def get_identity(telegram_id):

    with database() as cur:

        cur.execute("""
            SELECT
                telegram_id,
                moodle_id,
                fullname,
                university_number,
                telegram_username

            FROM users

            WHERE telegram_id = %s
        """, (telegram_id,))

        row = cur.fetchone()

        return dict(row) if row else None


# ==========================================
# CREATE SUPPORT TICKET
# ==========================================

def create_ticket(
    telegram_id,
    telegram_username,
    telegram_name,
    draft
):

    category = draft["category"]

    messages = draft["messages"]

    if category not in CATEGORIES:
        raise ValueError("نوع الطلب غير صالح.")

    if not messages:
        raise ValueError("أضف محتوى للطلب.")

    if len(messages) > MAX_DRAFT_MESSAGES:
        raise ValueError("عدد الرسائل كبير.")

    if sum(
        text_size(m["body"])
        for m in messages
    ) > MAX_DRAFT_TEXT:

        raise ValueError("النص طويل جداً.")

    with database() as cur:

        # Prevent simultaneous ticket creation.

        cur.execute("""
            SELECT pg_advisory_xact_lock(
                hashtext('azhar_support'),
                hashtext(%s)
            )
        """, (str(telegram_id),))

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM support_tickets

            WHERE telegram_id = %s

            AND status <> 'closed'
        """, (telegram_id,))

        if cur.fetchone()["total"] >= MAX_OPEN_TICKETS:

            raise ValueError(
                "لديك عدة طلبات مفتوحة بالفعل. "
                "تابع طلباتك الحالية أولاً."
            )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM support_tickets

            WHERE telegram_id = %s

            AND created_at >
                NOW() - INTERVAL '1 hour'
        """, (telegram_id,))

        if cur.fetchone()["total"] >= 5:

            raise ValueError(
                "حاول إرسال طلب جديد لاحقاً."
            )

        cur.execute("""
            SELECT
                moodle_id,
                fullname,
                university_number

            FROM users

            WHERE telegram_id = %s
        """, (telegram_id,))

        identity = cur.fetchone() or {}

        cur.execute("""
            INSERT INTO support_tickets (

                telegram_id,
                telegram_username,
                telegram_name,
                moodle_id,
                student_name,
                university_number,
                claimed_university_number,
                category

            )

            VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s
            )

            RETURNING *
        """, (
            telegram_id,
            telegram_username,
            telegram_name,
            identity.get("moodle_id"),
            identity.get("fullname"),
            identity.get("university_number"),
            draft.get("claimed_number"),
            category
        ))

        ticket = dict(
            cur.fetchone()
        )

        for item in messages:

            cur.execute("""
                INSERT INTO support_messages (

                    ticket_id,
                    sender_id,
                    sender_role,
                    message_type,
                    body,
                    file_id

                )

                VALUES (
                    %s, %s, 'student',
                    %s, %s, %s
                )
            """, (
                ticket["id"],
                telegram_id,
                item["kind"],
                item["body"],
                item["file_id"]
            ))

    return ticket


# ==========================================
# TICKET ACCESS CONTROL
# ==========================================

def get_ticket(
    actor_id,
    ticket_id,
    admin_mode=False
):

    if admin_mode:
        require_admin(actor_id)

    with database() as cur:

        if admin_mode:

            cur.execute("""
                SELECT *

                FROM support_tickets

                WHERE id = %s
            """, (ticket_id,))

        else:

            cur.execute("""
                SELECT *

                FROM support_tickets

                WHERE id = %s

                AND telegram_id = %s
            """, (
                ticket_id,
                actor_id
            ))

        row = cur.fetchone()

        return dict(row) if row else None


# ==========================================
# SUPPORT MESSAGE HISTORY
# ==========================================

def get_history(
    actor_id,
    ticket_id,
    page=0,
    admin_mode=False
):

    ticket = get_ticket(
        actor_id,
        ticket_id,
        admin_mode
    )

    if not ticket:
        raise PermissionError()

    page = max(0, int(page))

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM support_messages

            WHERE ticket_id = %s
        """, (ticket_id,))

        total = cur.fetchone()["total"]

        maximum = max(
            0,
            (total - 1) // HISTORY_SIZE
        )

        page = min(page, maximum)

        cur.execute("""
            SELECT *

            FROM support_messages

            WHERE ticket_id = %s

            ORDER BY id DESC

            LIMIT %s

            OFFSET %s
        """, (
            ticket_id,
            HISTORY_SIZE,
            page * HISTORY_SIZE
        ))

        messages = [
            dict(row)
            for row in cur.fetchall()
        ]

    return messages, page, maximum


# ==========================================
# ADD SUPPORT REPLY
# ==========================================

def add_reply(
    actor_id,
    ticket_id,
    content,
    admin_mode=False
):

    if admin_mode:
        require_admin(actor_id)

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM support_tickets

            WHERE id = %s

            FOR UPDATE
        """, (ticket_id,))

        ticket = cur.fetchone()

        if not ticket:

            raise ValueError(
                "الطلب غير موجود."
            )

        ticket = dict(ticket)

        if (
            not admin_mode
            and ticket["telegram_id"] != actor_id
        ):

            raise PermissionError()

        if ticket["status"] == "closed":

            raise ValueError(
                "هذا الطلب مغلق."
            )

        if not admin_mode:

            cur.execute("""
                SELECT pg_advisory_xact_lock(
                    hashtext('azhar_support'),
                    hashtext(%s)
                )
            """, (str(actor_id),))

            cur.execute("""
                SELECT COUNT(*) AS total

                FROM support_messages

                WHERE sender_id = %s

                AND sender_role = 'student'

                AND created_at >
                    NOW() - INTERVAL '1 hour'
            """, (actor_id,))

            if cur.fetchone()["total"] >= 40:

                raise ValueError(
                    "وصلت إلى حد الرسائل المؤقت."
                )

        role = (
            "admin" if admin_mode
            else "student"
        )

        cur.execute("""
            INSERT INTO support_messages (

                ticket_id,
                sender_id,
                sender_role,
                message_type,
                body,
                file_id

            )

            VALUES (
                %s, %s, %s,
                %s, %s, %s
            )
        """, (
            ticket_id,
            actor_id,
            role,
            content["kind"],
            content["body"],
            content["file_id"]
        ))

        status = (
            "waiting_student"
            if admin_mode
            else "processing"
        )

        cur.execute("""
            UPDATE support_tickets

            SET
                status = %s,

                updated_at = NOW(),

                assigned_admin = CASE
                    WHEN %s
                    THEN %s
                    ELSE assigned_admin
                END

            WHERE id = %s
        """, (
            status,
            admin_mode,
            actor_id,
            ticket_id
        ))

    return ticket


# ==========================================
# TICKET STATUS
# ==========================================

def change_status(
    admin_id,
    ticket_id,
    status
):

    require_admin(admin_id)

    if status not in STATUSES:

        raise ValueError(
            "حالة الطلب غير صالحة."
        )

    with database() as cur:

        cur.execute("""
            UPDATE support_tickets

            SET
                status = %s,

                assigned_admin = %s,

                updated_at = NOW(),

                closed_at = CASE
                    WHEN %s = 'closed'
                    THEN NOW()
                    ELSE NULL
                END

            WHERE id = %s

            RETURNING *
        """, (
            status,
            admin_id,
            status,
            ticket_id
        ))

        row = cur.fetchone()

        return dict(row) if row else None


# ==========================================
# SEARCH AND LIST TICKETS
# ==========================================

def list_tickets(
    actor_id,
    mode="all",
    search="",
    page=0,
    admin_mode=False
):

    conditions = []
    params = []

    if admin_mode:

        require_admin(actor_id)

    else:

        conditions.append(
            "telegram_id = %s"
        )

        params.append(actor_id)

    if mode == "active":

        conditions.append(
            "status <> 'closed'"
        )

    elif mode in STATUSES:

        conditions.append(
            "status = %s"
        )

        params.append(mode)

    if search:

        search = str(search).strip()[:100]

        pattern = f"%{search}%"

        conditions.append("""
            (
                CAST(id AS TEXT) = %s

                OR CAST(telegram_id AS TEXT) = %s

                OR student_name ILIKE %s

                OR telegram_name ILIKE %s

                OR university_number = %s

                OR claimed_university_number = %s

                OR LOWER(telegram_username)
                    = LOWER(%s)
            )
        """)

        params.extend([
            search.lstrip("#"),
            search,
            pattern,
            pattern,
            search,
            search,
            search.lstrip("@")
        ])

    where = (
        " WHERE " + " AND ".join(conditions)
        if conditions else ""
    )

    page = max(0, int(page))

    with database() as cur:

        cur.execute(
            "SELECT COUNT(*) AS total "
            "FROM support_tickets" + where,
            tuple(params)
        )

        total = cur.fetchone()["total"]

        maximum = max(
            0,
            (total - 1) // PAGE_SIZE
        )

        page = min(page, maximum)

        cur.execute("""
            SELECT *

            FROM support_tickets
        """ + where + """
            ORDER BY updated_at DESC, id DESC

            LIMIT %s

            OFFSET %s
        """, tuple(params) + (
            PAGE_SIZE,
            page * PAGE_SIZE
        ))

        tickets = [
            dict(row)
            for row in cur.fetchall()
        ]

    return tickets, total, page, maximum


# ==========================================
# SUPPORT STATISTICS
# ==========================================

def get_support_stats(admin_id):

    require_admin(admin_id)

    result = {
        status: 0
        for status in STATUSES
    }

    with database() as cur:

        cur.execute("""
            SELECT
                status,
                COUNT(*) AS total

            FROM support_tickets

            GROUP BY status
        """)

        for row in cur.fetchall():

            result[row["status"]] = (
                row["total"]
            )

    return result


# ==========================================
# SEND CONTENT TO TELEGRAM
# ==========================================

async def send_content(
    bot,
    chat_id,
    content,
    keyboard=None
):

    kind = content.get(
        "kind",
        content.get("message_type")
    )

    body = content.get("body") or ""

    if kind == "text":

        return await bot.send_message(
            chat_id=chat_id,
            text=body,
            reply_markup=keyboard,
            disable_web_page_preview=True
        )

    methods = {
        "photo": bot.send_photo,
        "video": bot.send_video,
        "document": bot.send_document
    }

    if kind not in methods:

        raise ValueError(
            "نوع الرسالة غير مدعوم."
        )

    return await methods[kind](
        chat_id=chat_id,
        **{
            kind: content["file_id"],
            "caption": body,
            "reply_markup": keyboard
        }
    )


# ==========================================
# ADMIN NOTIFICATIONS
# ==========================================

def identity_text(ticket):

    username = ticket.get(
        "telegram_username"
    )

    text = (
        f"الاسم الجامعي: "
        f"{short(ticket.get('student_name'), 150) or 'غير مرتبط'}\n"

        f"الرقم الجامعي: "
        f"{short(ticket.get('university_number'), 50) or 'غير متوفر'}\n"

        f"اسم تيليجرام: "
        f"{short(ticket.get('telegram_name'), 150) or 'غير متوفر'}\n"

        f"Telegram ID: "
        f"{ticket['telegram_id']}\n"

        f"المستخدم: "
        f"{'@' + username if username else 'غير متوفر'}\n"
    )

    claimed = ticket.get(
        "claimed_university_number"
    )

    if claimed:

        text += (
            f"رقم جامعي أرسله الطالب: "
            f"{claimed} (غير متحقق منه)\n"
        )

    return text


async def notify_admins(
    context,
    ticket,
    content,
    new=True
):

    ticket_id = ticket["id"]

    title = (
        "📩 طلب دعم جديد"
        if new else
        "💬 رد جديد من الطالب"
    )

    text = (
        f"{title} — #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: "
        f"{CATEGORIES[ticket['category']]}\n\n"

        f"{identity_text(ticket)}\n"

        f"التاريخ: "
        f"{format_date(ticket['created_at'])}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{short(content.get('body'), 1200)}"
    )

    if content.get("kind") != "text":

        text += "\n\n📎 يوجد مرفق."

    rows = [
        [
            B(
                "📂 فتح الطلب",
                callback_data=(
                    f"asup_open_{ticket_id}"
                )
            )
        ]
    ]

    username = ticket.get(
        "telegram_username"
    )

    if (
        username
        and re.fullmatch(
            r"[A-Za-z0-9_]{5,32}",
            username
        )
    ):

        rows.append([
            B(
                "💬 التواصل عبر تيليجرام",
                url=f"https://t.me/{username}"
            )
        ])

    for admin_id in Config.ADMIN_IDS:

        try:

            await context.bot.send_message(
                chat_id=int(admin_id),
                text=text,
                reply_markup=K(rows),
                disable_web_page_preview=True
            )

        except TelegramError as error:

            logger.warning(
                "Support notification: %s",
                type(error).__name__
            )


# ==========================================
# STUDENT SUPPORT MENU
# ==========================================

async def show_support(
    context,
    telegram_id
):

    clear_support_flow(context)

    rows = []

    icons = {
        "link": "🔗",
        "stolen": "🔐",
        "ban": "🚫",
        "bug": "⚠️",
        "suggestion": "💡",
        "other": "📩"
    }

    for key, label in CATEGORIES.items():

        rows.append([
            B(
                f"{icons[key]} {label}",
                callback_data=(
                    f"sup_new_{key}"
                )
            )
        ])

    rows.extend([
        [
            B(
                "📋 طلباتي",
                callback_data="sup_list_all_0"
            )
        ],
        [
            B(
                "🏠 الرئيسية",
                callback_data="home"
            )
        ]
    ])

    await render(
        context,
        telegram_id,
        (
            "🎧 الدعم والمساعدة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "كيف يمكننا مساعدتك؟"
        ),
        K(rows)
    )


# ==========================================
# START NEW TICKET
# ==========================================

async def start_ticket(
    context,
    telegram_id,
    category
):

    if category not in CATEGORIES:
        return

    clear_support_flow(context)

    context.user_data["support_draft"] = {
        "category": category,
        "claimed_number": None,
        "messages": []
    }

    identity = await bg(
        get_identity,
        telegram_id
    )

    if (
        not identity
        or not identity.get("university_number")
        or category == "stolen"
    ):

        context.user_data[
            "support_step"
        ] = "number"

        await render(
            context,
            telegram_id,
            (
                "🎧 الدعم والمساعدة\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أدخل الرقم الجامعي المتعلق "
                "بالمشكلة."
            ),
            K([
                [
                    B(
                        "تخطي",
                        callback_data="sup_skip"
                    )
                ],
                [
                    B(
                        "❌ إلغاء",
                        callback_data="sup_menu"
                    )
                ]
            ])
        )

        return

    await show_compose(
        context,
        telegram_id
    )


# ==========================================
# COMPOSE SUPPORT TICKET
# ==========================================

async def show_compose(
    context,
    telegram_id
):

    draft = context.user_data.get(
        "support_draft"
    )

    if not draft:

        await show_support(
            context,
            telegram_id
        )

        return

    context.user_data[
        "support_step"
    ] = "compose"

    messages = draft["messages"]

    text = (
        "✍️ إنشاء طلب دعم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: "
        f"{CATEGORIES[draft['category']]}\n\n"

        "اشرح المشكلة، ويمكنك إضافة "
        "صور أو ملفات.\n\n"

        "سيصل طلبك وبيانات حسابك المتاحة "
        "إلى فريق الدعم.\n\n"

        "لا ترسل كلمة مرورك أو رموز التحقق."
    )

    if messages:

        text += (
            f"\n\n📎 عدد الرسائل المضافة: "
            f"{len(messages)}"
        )

        latest = messages[-1]

        text += (
            "\n\nآخر محتوى:\n"
            f"{short(latest['body'], 400) or MEDIA_LABELS[latest['kind']]}"
        )

    rows = []

    if messages:

        rows.extend([
            [
                B(
                    "✅ إرسال الطلب",
                    callback_data="sup_submit"
                )
            ],
            [
                B(
                    "🗑 حذف آخر رسالة",
                    callback_data="sup_remove"
                )
            ]
        ])

    rows.append([
        B(
            "❌ إلغاء",
            callback_data="sup_menu"
        )
    ])

    await render(
        context,
        telegram_id,
        text,
        K(rows)
    )


# ==========================================
# SUBMIT SUPPORT TICKET
# ==========================================

async def submit_ticket(
    update,
    context
):

    user = update.effective_user

    draft = context.user_data.get(
        "support_draft"
    )

    if not draft or not draft["messages"]:
        return

    if (
        context.user_data.get("support_step")
        != "compose"
    ):
        return

    context.user_data[
        "support_step"
    ] = "sending"

    try:

        ticket = await bg(
            create_ticket,
            user.id,
            user.username,
            short(user.full_name, 150),
            draft
        )

    except ValueError as error:

        context.user_data[
            "support_step"
        ] = "compose"

        await render(
            context,
            user.id,
            f"⚠️ {error}",
            K([
                [
                    B(
                        "↩ العودة",
                        callback_data="sup_compose"
                    )
                ],
                *student_back()
            ])
        )

        return

    except Exception:

        context.user_data[
            "support_step"
        ] = "compose"

        raise

    first_message = draft["messages"][0]

    clear_support_flow(context)

    ticket_id = ticket["id"]

    await notify_admins(
        context,
        ticket,
        first_message,
        True
    )

    await render(
        context,
        user.id,
        (
            "✅ تم تسجيل طلبك\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"رقم الطلب: #{ticket_id}\n\n"

            "يمكنك متابعة الطلب والردود "
            "من قسم طلباتي."
        ),
        K([
            [
                B(
                    "📂 متابعة الطلب",
                    callback_data=(
                        f"sup_open_{ticket_id}"
                    )
                )
            ],
            *student_back()
        ])
    )


# ==========================================
# ADMIN SUPPORT DASHBOARD
# ==========================================

async def show_admin_support(
    context,
    admin_id
):

    require_admin(admin_id)

    clear_support_flow(context)

    stats = await bg(
        get_support_stats,
        admin_id
    )

    text = (
        "🎧 مركز الدعم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🟡 طلبات جديدة: {stats['open']}\n\n"

        f"🔵 قيد المعالجة: {stats['processing']}\n\n"

        f"🟠 بانتظار الطالب: "
        f"{stats['waiting_student']}\n\n"

        f"✅ طلبات مغلقة: {stats['closed']}"
    )

    await render(
        context,
        admin_id,
        text,
        K([
            [
                B(
                    f"📩 الطلبات الجديدة ({stats['open']})",
                    callback_data="asup_list_open_0"
                )
            ],
            [
                B(
                    "⏳ قيد المعالجة",
                    callback_data="asup_list_processing_0"
                )
            ],
            [
                B(
                    "🟠 بانتظار الطالب",
                    callback_data=(
                        "asup_list_waiting_student_0"
                    )
                )
            ],
            [
                B(
                    "✅ الطلبات المغلقة",
                    callback_data="asup_list_closed_0"
                )
            ],
            [
                B(
                    "📂 جميع الطلبات",
                    callback_data="asup_list_all_0"
                )
            ],
            [
                B(
                    "🔎 البحث عن طلب",
                    callback_data="asup_search"
                )
            ],
            [
                B(
                    "🔄 تحديث",
                    callback_data="asup_menu"
                )
            ],
            [
                B(
                    "↩ لوحة الإدارة",
                    callback_data="admin"
                )
            ]
        ])
    )


# ==========================================
# DISPLAY TICKET LIST
# ==========================================

async def show_ticket_list(
    context,
    actor_id,
    mode="all",
    page=0,
    admin_mode=False
):

    prefix = (
        "asup" if admin_mode else "sup"
    )

    search = ""

    if admin_mode and mode == "search":

        search = context.user_data.get(
            "support_search",
            ""
        )

    tickets, total, page, maximum = await bg(
        list_tickets,
        actor_id,
        mode,
        search,
        page,
        admin_mode
    )

    text = (
        "📋 طلبات الدعم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد الطلبات: {total}\n"

        f"الصفحة: {page + 1}/{maximum + 1}\n\n"
    )

    rows = []

    for ticket in tickets:

        tid = ticket["id"]

        category = CATEGORIES[
            ticket["category"]
        ]

        status = STATUSES[
            ticket["status"]
        ]

        text += (
            f"#{tid} — {category}\n"
            f"{status}\n"
        )

        if admin_mode:

            name = (
                ticket.get("student_name")
                or ticket.get("telegram_name")
                or "طالب"
            )

            text += f"👤 {short(name, 60)}\n"

        text += "\n"

        rows.append([
            B(
                f"#{tid} | {category}",
                callback_data=(
                    f"{prefix}_open_{tid}"
                )
            )
        ])

    if not tickets:

        text += "لا توجد طلبات."

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",
                callback_data=(
                    f"{prefix}_list_{mode}_{page - 1}"
                )
            )
        )

    if page < maximum:

        nav.append(
            B(
                "التالي ▶",
                callback_data=(
                    f"{prefix}_list_{mode}_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend(
        admin_back()
        if admin_mode
        else student_back()
    )

    await render(
        context,
        actor_id,
        text,
        K(rows)
    )


# ==========================================
# INDIVIDUAL SUPPORT TICKET
# ==========================================

async def show_ticket(
    context,
    actor_id,
    ticket_id,
    page=0,
    admin_mode=False
):

    ticket = await bg(
        get_ticket,
        actor_id,
        ticket_id,
        admin_mode
    )

    if not ticket:

        await render(
            context,
            actor_id,
            "الطلب غير موجود.",
            K(
                admin_back()
                if admin_mode
                else student_back()
            )
        )

        return

    history, page, maximum = await bg(
        get_history,
        actor_id,
        ticket_id,
        page,
        admin_mode
    )

    prefix = (
        "asup" if admin_mode else "sup"
    )

    text = (
        f"📩 طلب الدعم #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: "
        f"{CATEGORIES[ticket['category']]}\n\n"

        f"الحالة: "
        f"{STATUSES[ticket['status']]}\n\n"

        f"التاريخ: "
        f"{format_date(ticket['created_at'])}\n\n"
    )

    if admin_mode:

        text += (
            identity_text(ticket)
            + "\n"
        )

    text += (
        "━━━━━━━━━━━━━━━━━━\n\n"

        "💬 المحادثة:\n\n"
    )

    rows = []

    for item in reversed(history):

        role = (
            "الدعم"
            if item["sender_role"] == "admin"
            else "الطالب"
        )

        body = short(
            item["body"],
            350
        )

        text += (
            f"👤 {role}\n"

            f"{format_date(item['created_at'])}\n"

            f"{body or MEDIA_LABELS[item['message_type']]}\n"
        )

        if item["file_id"]:

            text += "📎 يوجد مرفق\n"

        text += "\n"

        if (
            item["file_id"]
            or len(item["body"] or "") > 350
        ):

            rows.append([
                B(
                    f"📄 عرض الرسالة #{item['id']}",
                    callback_data=(
                        f"{prefix}_msg_{ticket_id}_{item['id']}"
                    )
                )
            ])

    nav = []

    if page > 0:

        nav.append(
            B(
                "الأحدث",
                callback_data=(
                    f"{prefix}_view_{ticket_id}_{page - 1}"
                )
            )
        )

    if page < maximum:

        nav.append(
            B(
                "الأقدم",
                callback_data=(
                    f"{prefix}_view_{ticket_id}_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    if ticket["status"] != "closed":

        rows.append([
            B(
                "💬 الرد على الطلب",
                callback_data=(
                    f"{prefix}_reply_{ticket_id}"
                )
            )
        ])

    if admin_mode:

        if ticket.get("moodle_id"):

            rows.append([
                B(
                    "👤 حساب الطالب",
                    callback_data=(
                        f"admin_info_{ticket['telegram_id']}"
                    )
                )
            ])

        username = ticket.get(
            "telegram_username"
        )

        if (
            username
            and re.fullmatch(
                r"[A-Za-z0-9_]{5,32}",
                username
            )
        ):

            rows.append([
                B(
                    "📱 التواصل مع الطالب",
                    url=f"https://t.me/{username}"
                )
            ])

        if ticket["status"] == "closed":

            rows.append([
                B(
                    "🔓 إعادة فتح الطلب",
                    callback_data=(
                        f"asup_status_{ticket_id}_processing"
                    )
                )
            ])

        else:

            rows.extend([
                [
                    B(
                        "🔵 قيد المعالجة",
                        callback_data=(
                            f"asup_status_{ticket_id}_processing"
                        )
                    )
                ],
                [
                    B(
                        "🟠 انتظار الطالب",
                        callback_data=(
                            f"asup_status_{ticket_id}_waiting_student"
                        )
                    )
                ],
                [
                    B(
                        "✅ إغلاق الطلب",
                        callback_data=(
                            f"asup_status_{ticket_id}_closed"
                        )
                    )
                ]
            ])

    rows.append([
        B(
            "🔄 تحديث",
            callback_data=(
                f"{prefix}_open_{ticket_id}"
            )
        )
    ])

    rows.extend(
        admin_back()
        if admin_mode
        else student_back()
    )

    await render(
        context,
        actor_id,
        text,
        K(rows)
    )


# ==========================================
# VIEW FULL MESSAGE OR ATTACHMENT
# ==========================================

def get_support_message(
    actor_id,
    ticket_id,
    message_id,
    admin_mode=False
):

    ticket = get_ticket(
        actor_id,
        ticket_id,
        admin_mode
    )

    if not ticket:
        raise PermissionError()

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM support_messages

            WHERE id = %s

            AND ticket_id = %s
        """, (
            message_id,
            ticket_id
        ))

        row = cur.fetchone()

        return dict(row) if row else None


# ==========================================
# START REPLY
# ==========================================

async def start_reply(
    context,
    actor_id,
    ticket_id,
    admin_mode=False
):

    ticket = await bg(
        get_ticket,
        actor_id,
        ticket_id,
        admin_mode
    )

    if not ticket:
        return

    if ticket["status"] == "closed":

        await show_ticket(
            context,
            actor_id,
            ticket_id,
            0,
            admin_mode
        )

        return

    clear_support_flow(context)

    context.user_data[
        "support_step"
    ] = (
        "admin_reply"
        if admin_mode
        else "student_reply"
    )

    context.user_data[
        "support_target"
    ] = ticket_id

    prefix = (
        "asup" if admin_mode else "sup"
    )

    await render(
        context,
        actor_id,
        (
            f"💬 الرد على الطلب #{ticket_id}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "اكتب ردك أو أرسل مرفقاً.\n\n"

            "لا ترسل كلمات مرور أو رموز تحقق."
        ),
        K([
            [
                B(
                    "❌ إلغاء",
                    callback_data=(
                        f"{prefix}_open_{ticket_id}"
                    )
                )
            ]
        ])
    )


# ==========================================
# SUPPORT CALLBACK ROUTER
# ==========================================

async def handle_support_callback(
    update,
    context
):

    query = update.callback_query

    if not query:
        return False

    data = query.data or ""

    if not data.startswith((
        "sup_", "asup_"
    )):
        return False

    if not private(update):

        await query.answer(
            "استخدم المحادثة الخاصة.",
            show_alert=True
        )

        return True

    actor_id = update.effective_user.id

    admin_mode = data.startswith(
        "asup_"
    )

    if admin_mode and not is_admin(actor_id):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return True

    await query.answer()

    prefix = (
        "asup" if admin_mode else "sup"
    )

    action = data.removeprefix(
        prefix + "_"
    )

    if action == "menu":

        if admin_mode:

            await show_admin_support(
                context,
                actor_id
            )

        else:

            await show_support(
                context,
                actor_id
            )

    elif action.startswith("new_"):

        if admin_mode:
            return True

        await start_ticket(
            context,
            actor_id,
            action[4:]
        )

    elif action == "skip":

        if not admin_mode:

            await show_compose(
                context,
                actor_id
            )

    elif action == "compose":

        if not admin_mode:

            await show_compose(
                context,
                actor_id
            )

    elif action == "remove":

        draft = context.user_data.get(
            "support_draft"
        )

        if (
            not admin_mode
            and draft
            and draft["messages"]
        ):

            draft["messages"].pop()

            await show_compose(
                context,
                actor_id
            )

    elif action == "submit":

        if not admin_mode:

            await submit_ticket(
                update,
                context
            )

    elif action.startswith("list_"):

        clear_support_flow(context)

        mode, page = action[5:].rsplit(
            "_", 1
        )

        await show_ticket_list(
            context,
            actor_id,
            mode,
            int(page),
            admin_mode
        )

    elif action.startswith("open_"):

        clear_support_flow(context)

        await show_ticket(
            context,
            actor_id,
            int(action[5:]),
            0,
            admin_mode
        )

    elif action.startswith("view_"):

        ticket_id, page = action[5:].split(
            "_", 1
        )

        await show_ticket(
            context,
            actor_id,
            int(ticket_id),
            int(page),
            admin_mode
        )

    elif action.startswith("msg_"):

        ticket_id, message_id = (
            action[4:].split("_", 1)
        )

        item = await bg(
            get_support_message,
            actor_id,
            int(ticket_id),
            int(message_id),
            admin_mode
        )

        if item:

            await send_content(
                context.bot,
                actor_id,
                item
            )

    elif action.startswith("reply_"):

        await start_reply(
            context,
            actor_id,
            int(action[6:]),
            admin_mode
        )

    elif action == "search" and admin_mode:

        clear_support_flow(context)

        context.user_data[
            "support_step"
        ] = "admin_search"

        await render(
            context,
            actor_id,
            (
                "🔎 البحث عن طلب\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أدخل رقم الطلب أو الرقم الجامعي "
                "أو اسم الطالب."
            ),
            K(admin_back())
        )

    elif (
        action.startswith("status_")
        and admin_mode
    ):

        ticket_id, status = (
            action[7:].split("_", 1)
        )

        ticket_id = int(ticket_id)

        ticket = await bg(
            change_status,
            actor_id,
            ticket_id,
            status
        )

        if ticket:

            try:

                await context.bot.send_message(
                    chat_id=ticket["telegram_id"],
                    text=(
                        f"🎧 تحديث الطلب #{ticket_id}\n\n"

                        f"الحالة: {STATUSES[status]}"
                    ),
                    reply_markup=K([
                        [
                            B(
                                "📂 متابعة الطلب",
                                callback_data=(
                                    f"sup_open_{ticket_id}"
                                )
                            )
                        ]
                    ])
                )

            except TelegramError:
                pass

        await show_ticket(
            context,
            actor_id,
            ticket_id,
            0,
            True
        )

    return True


# ==========================================
# SUPPORT TEXT AND MEDIA ROUTER
# ==========================================

async def handle_support_message(
    update,
    context
):

    if not private(update):
        return False

    if not update.message:
        return False

    step = context.user_data.get(
        "support_step"
    )

    if not step:
        return False

    actor_id = update.effective_user.id

    message = update.message

    try:

        # UNIVERSITY NUMBER

        if step == "number":

            value = (
                message.text or ""
            ).strip()

            if (
                not value
                or not value.isdecimal()
                or len(value) > 30
            ):

                raise ValueError(
                    "أدخل رقماً جامعياً صحيحاً."
                )

            draft = context.user_data.get(
                "support_draft"
            )

            if not draft:
                return True

            draft["claimed_number"] = value

            await remove_input(
                update,
                context
            )

            await show_compose(
                context,
                actor_id
            )

        # BUILD SUPPORT REQUEST

        elif step == "compose":

            draft = context.user_data.get(
                "support_draft"
            )

            if not draft:
                return True

            content = extract_content(
                message
            )

            messages = draft["messages"]

            if len(messages) >= MAX_DRAFT_MESSAGES:

                raise ValueError(
                    "وصلت إلى الحد الأقصى للمرفقات والرسائل."
                )

            total_size = sum(
                text_size(item["body"])
                for item in messages
            )

            total_size += text_size(
                content["body"]
            )

            if total_size > MAX_DRAFT_TEXT:

                raise ValueError(
                    "وصلت إلى الحد الأقصى للنص."
                )

            messages.append(content)

            await remove_input(
                update,
                context
            )

            await show_compose(
                context,
                actor_id
            )

        # SEARCH SUPPORT TICKETS

        elif step == "admin_search":

            require_admin(actor_id)

            if not message.text:

                raise ValueError(
                    "أدخل بيانات البحث كنص."
                )

            context.user_data[
                "support_search"
            ] = short(message.text, 100)

            clear_support_flow(context)

            await remove_input(
                update,
                context
            )

            await show_ticket_list(
                context,
                actor_id,
                "search",
                0,
                True
            )

        # SEND REPLY

        elif step in (
            "admin_reply",
            "student_reply"
        ):

            admin_mode = (
                step == "admin_reply"
            )

            if admin_mode:
                require_admin(actor_id)

            ticket_id = context.user_data.get(
                "support_target"
            )

            if not ticket_id:
                return True

            content = extract_content(
                message
            )

            ticket = await bg(
                add_reply,
                actor_id,
                ticket_id,
                content,
                admin_mode
            )

            clear_support_flow(context)

            await remove_input(
                update,
                context
            )

            if admin_mode:

                delivered = True

                try:

                    await context.bot.send_message(
                        chat_id=ticket["telegram_id"],
                        text=(
                            "🎧 لديك رد جديد من الدعم\n\n"
                            f"رقم الطلب: #{ticket_id}"
                        )
                    )

                    await send_content(
                        context.bot,
                        ticket["telegram_id"],
                        content,
                        K([
                            [
                                B(
                                    "💬 متابعة الطلب",
                                    callback_data=(
                                        f"sup_open_{ticket_id}"
                                    )
                                )
                            ]
                        ])
                    )

                except TelegramError:

                    delivered = False

                if not delivered:

                    try:

                        await context.bot.send_message(
                            chat_id=actor_id,
                            text=(
                                "⚠️ تم حفظ الرد في الطلب، "
                                "لكن تعذر إرساله مباشرةً للطالب."
                            )
                        )

                    except TelegramError:
                        pass

            else:

                await notify_admins(
                    context,
                    ticket,
                    content,
                    False
                )

            await show_ticket(
                context,
                actor_id,
                ticket_id,
                0,
                admin_mode
            )

        return True

    except ValueError as error:

        rows = []

        if step == "compose":

            rows.append([
                B(
                    "↩ متابعة كتابة الطلب",
                    callback_data="sup_compose"
                )
            ])

        elif step == "number":

            rows.append([
                B(
                    "تخطي الرقم الجامعي",
                    callback_data="sup_skip"
                )
            ])

        rows.extend(
            admin_back()
            if step.startswith("admin_")
            else student_back()
        )

        await render(
            context,
            actor_id,
            f"⚠️ {error}",
            K(rows)
        )

        return True

    except PermissionError:

        clear_support_flow(context)

        await render(
            context,
            actor_id,
            "لا تملك صلاحية الوصول.",
            K(student_back())
        )

        return True
