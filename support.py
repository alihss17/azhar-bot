import asyncio
import logging
import re
import threading

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database
from keyboards import is_admin

from interface import (
    render,
    delete_input,
    send_independent,
    send_independent_message
)


# ==========================================
# AZHAR PLUS 2.1
# ADVANCED SUPPORT ENGINE
# ==========================================

logger = logging.getLogger(__name__)

PAGE_SIZE = 6
HISTORY_SIZE = 4

MAX_DRAFT_MESSAGES = 12
MAX_DRAFT_TEXT = 24000
MAX_OPEN_TICKETS = 5

_schema_lock = threading.Lock()
_schema_ready = False

CATEGORIES = {
    "link": "مشكلة في ربط الحساب",
    "stolen": "الحساب مرتبط بشخص آخر",
    "ban": "اعتراض على الحظر",
    "bug": "مشكلة في البوت",
    "suggestion": "اقتراح تطوير",
    "other": "شكوى أخرى"
}

STATUSES = {
    "open": "🟡 جديد",
    "processing": "🔵 قيد المعالجة",
    "waiting_student": "🟠 بانتظار رد الطالب",
    "closed": "✅ مغلق"
}

MEDIA_LABELS = {
    "text": "نص",
    "photo": "صورة",
    "video": "فيديو",
    "document": "ملف"
}


# ==========================================
# DATABASE MIGRATION
# ==========================================

def init_support():

    global _schema_ready

    if _schema_ready:
        return

    with _schema_lock:

        if _schema_ready:
            return

        with database() as cur:

            cur.execute("""
                SELECT pg_advisory_xact_lock(
                    hashtext('azhar_support_v21')
                )
            """)

            cur.execute("""
                ALTER TABLE support_tickets

                ADD COLUMN IF NOT EXISTS
                    public_status TEXT DEFAULT NULL;

                CREATE TABLE IF NOT EXISTS
                    support_status_history (

                    id BIGSERIAL PRIMARY KEY,

                    ticket_id BIGINT NOT NULL
                        REFERENCES support_tickets(id)
                        ON DELETE CASCADE,

                    actor_id BIGINT NOT NULL,

                    old_status TEXT,

                    new_status TEXT NOT NULL,

                    old_public_status TEXT,

                    new_public_status TEXT,

                    action TEXT NOT NULL,

                    created_at TIMESTAMPTZ
                        NOT NULL DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS
                    idx_support_status_history_ticket

                ON support_status_history(
                    ticket_id,
                    id DESC
                );
            """)

        _schema_ready = True

        print(
            "Azhar Plus 2.1 Support initialized!",
            flush=True
        )


# ==========================================
# HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function,
        *args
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

    return str(value or "").strip()[:limit]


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


def status_label(status):

    return STATUSES.get(
        status,
        "غير محدد"
    )


def clear_support_flow(context):

    for key in (
        "support_step",
        "support_draft",
        "support_target",
        "support_status_draft"
    ):

        context.user_data.pop(
            key,
            None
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


def ticket_back(ticket_id, admin_mode=False):

    prefix = "asup" if admin_mode else "sup"

    return [
        [
            B(
                "↩ العودة للطلب",
                callback_data=f"{prefix}_open_{ticket_id}"
            )
        ]
    ]


def can_reply(ticket, admin_mode=False):

    if admin_mode:

        return ticket["status"] != "closed"

    # The student sees only the published state.
    # An internally closed ticket does not reveal
    # its status through the reply button.

    return ticket.get("public_status") != "closed"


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
# STATUS AUDIT HISTORY
# ==========================================

def record_status_history(
    cur,
    ticket_id,
    actor_id,
    old_status,
    new_status,
    old_public_status,
    new_public_status,
    action
):

    cur.execute("""
        INSERT INTO support_status_history (

            ticket_id,
            actor_id,
            old_status,
            new_status,
            old_public_status,
            new_public_status,
            action

        )

        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s
        )
    """, (
        ticket_id,
        actor_id,
        old_status,
        new_status,
        old_public_status,
        new_public_status,
        action
    ))


def get_status_history(
    admin_id,
    ticket_id,
    page=0
):

    require_admin(admin_id)
    init_support()

    page = max(0, int(page))

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM support_status_history

            WHERE ticket_id = %s
        """, (ticket_id,))

        total = cur.fetchone()["total"]

        maximum = max(
            0,
            (total - 1) // PAGE_SIZE
        )

        page = min(page, maximum)

        cur.execute("""
            SELECT *

            FROM support_status_history

            WHERE ticket_id = %s

            ORDER BY id DESC

            LIMIT %s OFFSET %s
        """, (
            ticket_id,
            PAGE_SIZE,
            page * PAGE_SIZE
        ))

        rows = [
            dict(row)
            for row in cur.fetchall()
        ]

    return rows, page, maximum


# ==========================================
# CREATE SUPPORT TICKET
# ==========================================

def create_ticket(
    telegram_id,
    telegram_username,
    telegram_name,
    draft
):

    init_support()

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

        raise ValueError(
            "النص طويل جداً."
        )

    with database() as cur:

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
                "لديك عدة طلبات قيد المتابعة. "
                "استخدم طلباتك الحالية أولاً."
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
                category,
                public_status

            )

            VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                NULL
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

        record_status_history(
            cur,
            ticket["id"],
            telegram_id,
            None,
            ticket["status"],
            None,
            None,
            "created"
        )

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

    init_support()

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
# MESSAGE HISTORY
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

            LIMIT %s OFFSET %s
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

    init_support()

    with database() as cur:

        if not admin_mode:

            cur.execute("""
                SELECT pg_advisory_xact_lock(
                    hashtext('azhar_support'),
                    hashtext(%s)
                )
            """, (str(actor_id),))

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

        if not can_reply(ticket, admin_mode):

            raise ValueError(
                "لا يمكن إضافة رد لهذا الطلب حالياً."
            )

        if not admin_mode:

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
            "admin"
            if admin_mode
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

        new_status = (
            "waiting_student"
            if admin_mode
            else "processing"
        )

        # Automatic internal changes do not publish
        # or modify the public status.

        cur.execute("""
            UPDATE support_tickets

            SET

                status = %s,

                updated_at = NOW(),

                closed_at = NULL,

                assigned_admin = CASE

                    WHEN %s THEN %s

                    ELSE assigned_admin

                END

            WHERE id = %s

            RETURNING *
        """, (
            new_status,
            admin_mode,
            actor_id,
            ticket_id
        ))

        updated = dict(
            cur.fetchone()
        )

        if ticket["status"] != new_status:

            record_status_history(
                cur,
                ticket_id,
                actor_id,
                ticket["status"],
                new_status,
                ticket.get("public_status"),
                updated.get("public_status"),
                "admin_reply"
                if admin_mode
                else "student_reply"
            )

    return updated


# ==========================================
# CHANGE STATUS AND PRIVACY
# ==========================================

def change_status(
    admin_id,
    ticket_id,
    status,
    visibility="hidden"
):

    require_admin(admin_id)
    init_support()

    if status not in STATUSES:

        raise ValueError(
            "حالة الطلب غير صالحة."
        )

    if visibility not in (
        "hidden",
        "silent",
        "notify"
    ):

        raise ValueError(
            "خيار الخصوصية غير صالح."
        )

    public_status = (
        None
        if visibility == "hidden"
        else status
    )

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM support_tickets

            WHERE id = %s

            FOR UPDATE
        """, (ticket_id,))

        old = cur.fetchone()

        if not old:
            return None

        cur.execute("""
            UPDATE support_tickets

            SET

                status = %s,

                public_status = %s,

                assigned_admin = %s,

                updated_at = NOW(),

                closed_at = CASE

                    WHEN %s = 'closed'

                    THEN COALESCE(closed_at, NOW())

                    ELSE NULL

                END

            WHERE id = %s

            RETURNING *
        """, (
            status,
            public_status,
            admin_id,
            status,
            ticket_id
        ))

        updated = dict(
            cur.fetchone()
        )

        record_status_history(
            cur,
            ticket_id,
            admin_id,
            old["status"],
            status,
            old.get("public_status"),
            public_status,
            visibility
        )

    return updated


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

    if admin_mode:
        require_admin(actor_id)

    init_support()

    conditions = []
    params = []

    if not admin_mode:

        conditions.append(
            "telegram_id = %s"
        )

        params.append(actor_id)

        # Internal status filters must not leak
        # private ticket information.

        mode = "all"
        search = ""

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
        if conditions
        else ""
    )

    page = max(0, int(page))

    ordering = (
        "updated_at DESC, id DESC"
        if admin_mode
        else "id DESC"
    )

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

        cur.execute(
            "SELECT * FROM support_tickets"
            + where
            + f" ORDER BY {ordering}"
            + " LIMIT %s OFFSET %s",
            tuple(params) + (
                PAGE_SIZE,
                page * PAGE_SIZE
            )
        )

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
    init_support()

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

            if row["status"] in result:

                result[row["status"]] = row["total"]

    return result


# ==========================================
# INDEPENDENT TELEGRAM MESSAGES
# ==========================================

async def send_content(
    context,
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

        return await send_independent_message(
            context,
            chat_id,
            body,
            keyboard=keyboard
        )

    if kind not in (
        "photo",
        "video",
        "document"
    ):

        raise ValueError(
            "نوع الرسالة غير مدعوم."
        )

    return await send_independent(
        context,
        chat_id,
        f"send_{kind}",
        **{
            kind: content["file_id"],
            "caption": body,
            "reply_markup": keyboard
        }
    )


# ==========================================
# STUDENT IDENTITY DISPLAY
# ==========================================

def identity_text(ticket):

    username = ticket.get(
        "telegram_username"
    )

    text = (
        f"👤 الاسم الجامعي: "
        f"{short(ticket.get('student_name'), 150) or 'غير مرتبط'}\n"

        f"🎓 الرقم الجامعي: "
        f"{short(ticket.get('university_number'), 50) or 'غير متوفر'}\n"

        f"اسم تيليجرام: "
        f"{short(ticket.get('telegram_name'), 150) or 'غير متوفر'}\n"

        f"Telegram ID: {ticket['telegram_id']}\n"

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


def contact_button(ticket):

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

        return [
            B(
                "💬 التواصل عبر تيليجرام",
                url=f"https://t.me/{username}"
            )
        ]

    return None


# ==========================================
# ADMIN NOTIFICATIONS
# ==========================================

async def notify_admins(
    context,
    ticket,
    content,
    new=True
):

    ticket_id = ticket["id"]

    title = (
        "📩 طلب دعم جديد"
        if new
        else "💬 رد جديد من الطالب"
    )

    text = (
        f"{title} — #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"النوع: {CATEGORIES[ticket['category']]}\n\n"

        f"{identity_text(ticket)}\n"

        f"التاريخ: {format_date(ticket['created_at'])}\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{short(content.get('body'), 1000)}"
    )

    if content.get("kind") != "text":

        text += "\n\n📎 يوجد مرفق."

    rows = [
        [
            B(
                "📂 فتح الطلب",
                callback_data=f"asup_open_{ticket_id}"
            )
        ]
    ]

    contact = contact_button(ticket)

    if contact:
        rows.append(contact)

    for admin_id in Config.ADMIN_IDS:

        try:

            await send_independent_message(
                context,
                int(admin_id),
                text,
                keyboard=K(rows)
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
                callback_data=f"sup_new_{key}"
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

            "كيف يمكننا مساعدتك؟\n\n"

            "اختر نوع المشكلة أو تابع طلباتك السابقة."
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

                "أدخل الرقم الجامعي المتعلق بالمشكلة.\n\n"

                "لا ترسل كلمة المرور."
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

        f"النوع: {CATEGORIES[draft['category']]}\n\n"

        "اشرح المشكلة، ويمكنك إضافة صور أو ملفات.\n\n"

        "سيصل طلبك وبيانات حسابك المتاحة "
        "إلى فريق الدعم.\n\n"

        "لا ترسل كلمات مرور أو رموز تحقق."
    )

    if messages:

        text += (
            f"\n\n📎 عدد الرسائل: {len(messages)}"
        )

        latest = messages[-1]

        body = (
            short(latest["body"], 400)
            or MEDIA_LABELS[latest["kind"]]
        )

        text += (
            f"\n\nآخر محتوى:\n{body}"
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
                    callback_data=f"sup_open_{ticket_id}"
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

    total = sum(
        stats.values()
    )

    text = (
        "🎧 AZHAR SUPPORT\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📂 إجمالي الطلبات: {total}\n\n"

        f"🟡 طلبات جديدة: {stats['open']}\n\n"

        f"🔵 قيد المعالجة: {stats['processing']}\n\n"

        f"🟠 بانتظار الطالب: {stats['waiting_student']}\n\n"

        f"✅ الطلبات المغلقة: {stats['closed']}\n\n"

        "🔒 الحالات داخلية ما لم تنشرها للطالب."
    )

    rows = []

    for status, label in STATUSES.items():

        rows.append([
            B(
                f"{label} ({stats[status]})",
                callback_data=f"asup_list_{status}_0"
            )
        ])

    rows.extend([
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

    await render(
        context,
        admin_id,
        text,
        K(rows)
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

    if not admin_mode:

        mode = "all"

    elif mode == "search":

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

        category = CATEGORIES.get(
            ticket["category"],
            "طلب دعم"
        )

        text += (
            f"#{tid} — {category}\n"
        )

        if admin_mode:

            text += (
                f"{status_label(ticket['status'])}\n"
            )

            name = (
                ticket.get("student_name")
                or ticket.get("telegram_name")
                or "طالب"
            )

            text += (
                f"👤 {short(name, 60)}\n"
            )

            if ticket.get("public_status"):

                text += "👁 الحالة منشورة\n"

            else:

                text += "🔒 الحالة مخفية\n"

        elif ticket.get("public_status"):

            text += (
                f"{status_label(ticket['public_status'])}\n"
            )

        text += "\n"

        rows.append([
            B(
                f"#{tid} | {category}",
                callback_data=f"{prefix}_open_{tid}"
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
    admin_mode=False,
    notice=None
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

        f"النوع: {CATEGORIES[ticket['category']]}\n\n"
    )

    if admin_mode:

        text += (
            f"الحالة الداخلية: "
            f"{status_label(ticket['status'])}\n\n"
        )

        if ticket.get("public_status"):

            text += (
                "👁 الحالة التي يراها الطالب:\n"

                f"{status_label(ticket['public_status'])}\n\n"
            )

        else:

            text += (
                "🔒 الحالة مخفية عن الطالب\n\n"
            )

    elif ticket.get("public_status"):

        text += (
            f"الحالة: "
            f"{status_label(ticket['public_status'])}\n\n"
        )

    text += (
        f"التاريخ: {format_date(ticket['created_at'])}\n\n"
    )

    if notice and admin_mode:

        text += f"{notice}\n\n"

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
            220
        )

        text += (
            f"👤 {role}\n"

            f"{format_date(item['created_at'])}\n"

            f"{body or MEDIA_LABELS.get(item['message_type'], 'مرفق')}\n"
        )

        if item["file_id"]:

            text += "📎 يوجد مرفق\n"

        text += "\n"

        if (
            item["file_id"]
            or len(item["body"] or "") > 220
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

    if can_reply(
        ticket,
        admin_mode
    ):

        rows.append([
            B(
                "💬 الرد على الطلب",
                callback_data=(
                    f"{prefix}_reply_{ticket_id}"
                )
            )
        ])

    if admin_mode:

        rows.extend([
            [
                B(
                    "⚙️ تغيير حالة الطلب",
                    callback_data=f"asup_states_{ticket_id}"
                )
            ],
            [
                B(
                    "🔒 خصوصية الحالة",
                    callback_data=f"asup_privacy_{ticket_id}"
                )
            ],
            [
                B(
                    "📋 سجل تغييرات الحالة",
                    callback_data=f"asup_history_{ticket_id}_0"
                )
            ]
        ])

        if ticket.get("moodle_id"):

            rows.append([
                B(
                    "👤 حساب الطالب",
                    callback_data=(
                        f"admin_info_{ticket['telegram_id']}"
                    )
                )
            ])

        contact = contact_button(ticket)

        if contact:

            rows.append(contact)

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
# CHOOSE TICKET STATUS
# ==========================================

async def show_status_menu(
    context,
    admin_id,
    ticket_id
):

    require_admin(admin_id)

    ticket = await bg(
        get_ticket,
        admin_id,
        ticket_id,
        True
    )

    if not ticket:

        raise ValueError(
            "الطلب غير موجود."
        )

    text = (
        f"⚙️ إدارة الطلب #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الحالة الحالية:\n"
        f"{status_label(ticket['status'])}\n\n"

        "اختر الحالة الجديدة."
    )

    rows = []

    for status, label in STATUSES.items():

        rows.append([
            B(
                label,
                callback_data=(
                    f"asup_status_{ticket_id}_{status}"
                )
            )
        ])

    rows.extend(
        ticket_back(
            ticket_id,
            True
        )
    )

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


# ==========================================
# STATUS PRIVACY MENU
# ==========================================

async def show_status_privacy(
    context,
    admin_id,
    ticket_id,
    status
):

    require_admin(admin_id)

    if status not in STATUSES:

        raise ValueError(
            "حالة الطلب غير صالحة."
        )

    ticket = await bg(
        get_ticket,
        admin_id,
        ticket_id,
        True
    )

    if not ticket:

        raise ValueError(
            "الطلب غير موجود."
        )

    text = (
        f"🔒 خصوصية الطلب #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الحالة المختارة:\n"
        f"{status_label(status)}\n\n"

        "هل تريد إظهار الحالة للطالب؟\n\n"

        "لن تتغير الحالة قبل تأكيد أحد الخيارات."
    )

    rows = [
        [
            B(
                "🔔 إظهار وإرسال إشعار",
                callback_data=(
                    f"asup_apply_{ticket_id}_notify_{status}"
                )
            )
        ],
        [
            B(
                "👁 إظهار دون إشعار",
                callback_data=(
                    f"asup_apply_{ticket_id}_silent_{status}"
                )
            )
        ],
        [
            B(
                "🔒 إخفاء الحالة",
                callback_data=(
                    f"asup_apply_{ticket_id}_hidden_{status}"
                )
            )
        ],
        [
            B(
                "❌ إلغاء",
                callback_data=f"asup_open_{ticket_id}"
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
# APPLY STATUS CHANGE
# ==========================================

async def apply_status(
    context,
    admin_id,
    ticket_id,
    status,
    visibility
):

    require_admin(admin_id)

    ticket = await bg(
        change_status,
        admin_id,
        ticket_id,
        status,
        visibility
    )

    if not ticket:

        raise ValueError(
            "الطلب غير موجود."
        )

    notice = ""

    if visibility == "notify":

        try:

            await send_independent_message(
                context,
                ticket["telegram_id"],
                (
                    f"🎧 تحديث طلب الدعم #{ticket_id}\n\n"

                    f"الحالة: {status_label(status)}"
                ),
                keyboard=K([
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

            notice = (
                "✅ تم نشر الحالة وإرسال الإشعار."
            )

        except TelegramError:

            notice = (
                "⚠️ تم نشر الحالة داخل الطلب، "
                "لكن تعذر إرسال الإشعار."
            )

    elif visibility == "silent":

        notice = (
            "✅ الحالة منشورة دون إرسال إشعار."
        )

    else:

        notice = (
            "✅ تم حفظ الحالة داخلياً دون إبلاغ الطالب."
        )

    await show_ticket(
        context,
        admin_id,
        ticket_id,
        0,
        True,
        notice
    )


# ==========================================
# ADMIN STATUS HISTORY SCREEN
# ==========================================

async def show_status_history(
    context,
    admin_id,
    ticket_id,
    page=0
):

    require_admin(admin_id)

    ticket = await bg(
        get_ticket,
        admin_id,
        ticket_id,
        True
    )

    if not ticket:

        raise ValueError(
            "الطلب غير موجود."
        )

    history, page, maximum = await bg(
        get_status_history,
        admin_id,
        ticket_id,
        page
    )

    labels = {
        "created": "إنشاء الطلب",
        "hidden": "تغيير داخلي وإخفاء",
        "silent": "نشر دون إشعار",
        "notify": "نشر مع طلب إرسال إشعار",
        "admin_reply": "رد من الإدارة",
        "student_reply": "رد من الطالب"
    }

    text = (
        f"📋 سجل الحالة — #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الصفحة: {page + 1}/{maximum + 1}\n\n"
    )

    for item in history:

        old = (
            status_label(item["old_status"])
            if item["old_status"]
            else "—"
        )

        new = status_label(
            item["new_status"]
        )

        public = (
            status_label(item["new_public_status"])
            if item["new_public_status"]
            else "🔒 مخفية"
        )

        action = labels.get(
            item["action"],
            item["action"]
        )

        text += (
            f"📌 {action}\n"

            f"{old} ← {new}\n"

            f"الحالة المنشورة: {public}\n"

            f"المستخدم: {item['actor_id']}\n"

            f"{format_date(item['created_at'])}\n\n"
        )

    if not history:

        text += (
            "لا توجد تغييرات مسجلة منذ التحديث."
        )

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",
                callback_data=(
                    f"asup_history_{ticket_id}_{page - 1}"
                )
            )
        )

    if page < maximum:

        nav.append(
            B(
                "التالي ▶",
                callback_data=(
                    f"asup_history_{ticket_id}_{page + 1}"
                )
            )
        )

    rows = []

    if nav:
        rows.append(nav)

    rows.extend(
        ticket_back(
            ticket_id,
            True
        )
    )

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


# ==========================================
# VIEW FULL MESSAGE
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

    if not can_reply(
        ticket,
        admin_mode
    ):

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
        "asup"
        if admin_mode
        else "sup"
    )

    text = (
        f"💬 الرد على الطلب #{ticket_id}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "اكتب ردك أو أرسل صورة أو فيديو أو ملفاً.\n\n"

        "لا ترسل كلمات مرور أو رموز تحقق."
    )

    if admin_mode:

        text += (
            "\n\n🔒 الرد لا ينشر حالة الطلب تلقائياً."
        )

    await render(
        context,
        actor_id,
        text,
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
        "sup_",
        "asup_"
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

    try:

        await query.answer()

    except TelegramError:
        pass

    prefix = (
        "asup"
        if admin_mode
        else "sup"
    )

    action = data.removeprefix(
        prefix + "_"
    )

    try:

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

            if not admin_mode:

                await start_ticket(
                    context,
                    actor_id,
                    action[4:]
                )

        elif action in (
            "skip",
            "compose"
        ):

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
                "_",
                1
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
                "_",
                1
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
                    context,
                    actor_id,
                    item
                )

                await show_ticket(
                    context,
                    actor_id,
                    int(ticket_id),
                    0,
                    admin_mode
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
            action.startswith("states_")
            and admin_mode
        ):

            clear_support_flow(context)

            await show_status_menu(
                context,
                actor_id,
                int(action[7:])
            )

        elif (
            action.startswith("privacy_")
            and admin_mode
        ):

            clear_support_flow(context)

            ticket_id = int(
                action[8:]
            )

            ticket = await bg(
                get_ticket,
                actor_id,
                ticket_id,
                True
            )

            if ticket:

                await show_status_privacy(
                    context,
                    actor_id,
                    ticket_id,
                    ticket["status"]
                )

        elif (
            action.startswith("status_")
            and admin_mode
        ):

            clear_support_flow(context)

            ticket_id, status = (
                action[7:].split("_", 1)
            )

            await show_status_privacy(
                context,
                actor_id,
                int(ticket_id),
                status
            )

        elif (
            action.startswith("apply_")
            and admin_mode
        ):

            ticket_id, visibility, status = (
                action[6:].split("_", 2)
            )

            await apply_status(
                context,
                actor_id,
                int(ticket_id),
                status,
                visibility
            )

        elif (
            action.startswith("history_")
            and admin_mode
        ):

            ticket_id, page = (
                action[8:].split("_", 1)
            )

            await show_status_history(
                context,
                actor_id,
                int(ticket_id),
                int(page)
            )

    except PermissionError:

        clear_support_flow(context)

        await render(
            context,
            actor_id,
            "⛔ لا تملك صلاحية الوصول.",
            K(student_back())
        )

    except ValueError:

        await render(
            context,
            actor_id,
            "⚠️ تعذر تنفيذ العملية المطلوبة.",
            K(
                admin_back()
                if admin_mode
                else student_back()
            )
        )

    return True


# ==========================================
# SUPPORT MESSAGE ROUTER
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

        # CREATE SUPPORT REQUEST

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
                    "وصلت إلى الحد الأقصى للرسائل والمرفقات."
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

            messages.append(
                content
            )

            await remove_input(
                update,
                context
            )

            await show_compose(
                context,
                actor_id
            )

        # ADMIN SEARCH

        elif step == "admin_search":

            require_admin(actor_id)

            if not message.text:

                raise ValueError(
                    "أدخل بيانات البحث كنص."
                )

            context.user_data[
                "support_search"
            ] = short(
                message.text,
                100
            )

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

        # SUPPORT REPLY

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

                clear_support_flow(context)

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

            notice = None

            if admin_mode:

                try:

                    await send_independent_message(
                        context,
                        ticket["telegram_id"],
                        (
                            "🎧 لديك رد جديد من الدعم\n\n"

                            f"رقم الطلب: #{ticket_id}"
                        )
                    )

                    await send_content(
                        context,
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

                    notice = (
                        "✅ تم حفظ الرد وإرساله."
                    )

                except TelegramError:

                    notice = (
                        "⚠️ تم حفظ الرد، لكن تعذر "
                        "إرساله مباشرة للطالب."
                    )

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
                admin_mode,
                notice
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

        elif step in (
            "admin_reply",
            "student_reply"
        ):

            target = context.user_data.get(
                "support_target"
            )

            if target:

                prefix = (
                    "asup"
                    if step == "admin_reply"
                    else "sup"
                )

                rows.append([
                    B(
                        "↩ العودة للطلب",
                        callback_data=(
                            f"{prefix}_open_{target}"
                        )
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
            "⛔ لا تملك صلاحية الوصول.",
            K(student_back())
        )

        return True


# ==========================================
# AZHAR PLUS 2.1
# END OF SUPPORT ENGINE
# ==========================================
