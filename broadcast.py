import time
import uuid
import asyncio
import logging

from psycopg2.extras import Json

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K

from telegram.error import (
    TelegramError,
    BadRequest,
    Forbidden,
    RetryAfter
)

from database import database

from keyboards import (
    is_admin,
    admin_menu
)

from interface import (
    render,
    delete_input,
    safe_delete
)

from admin import (
    extract_message,
    parse_button
)


# ==========================================
# AZHAR PLUS 2.0
# ADVANCED BROADCAST ENGINE
# ==========================================

logger = logging.getLogger(__name__)

PAGE_SIZE = 8
MAX_SELECTED = 500
COURSE_CACHE_TTL = 86400
BATCH_SIZE = 15

_worker_lock = asyncio.Lock()


# ==========================================
# SECURITY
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
        and is_admin(update.effective_user.id)
    )


# ==========================================
# DATABASE INITIALIZATION
# ==========================================

def init_broadcast():

    with database() as cur:

        cur.execute("""
            ALTER TABLE admin_broadcasts

            ADD COLUMN IF NOT EXISTS
                payload JSONB,

            ADD COLUMN IF NOT EXISTS
                next_attempt BIGINT DEFAULT 0;
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_targets (

                broadcast_id BIGINT NOT NULL
                    REFERENCES admin_broadcasts(id)
                    ON DELETE CASCADE,

                telegram_id BIGINT NOT NULL,

                moodle_id BIGINT NOT NULL,

                state TEXT NOT NULL DEFAULT 'pending',

                updated_at BIGINT NOT NULL,

                PRIMARY KEY (
                    broadcast_id,
                    telegram_id
                ),

                CHECK (
                    state IN (
                        'pending',
                        'sending',
                        'sent',
                        'failed',
                        'skipped',
                        'unknown'
                    )
                )
            );

            CREATE TABLE IF NOT EXISTS student_courses (

                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,

                moodle_id BIGINT NOT NULL,

                course_id BIGINT NOT NULL,

                course_name TEXT NOT NULL,

                synced_at BIGINT NOT NULL,

                PRIMARY KEY (
                    telegram_id,
                    course_id
                )
            );

            CREATE INDEX IF NOT EXISTS
                idx_broadcast_pending

            ON broadcast_targets (
                state,
                broadcast_id
            );

            CREATE INDEX IF NOT EXISTS
                idx_student_courses

            ON student_courses (
                course_id,
                synced_at
            );
        """)

        # Recover interrupted campaigns.
        # Never automatically retry uncertain sends.

        cur.execute("""
            UPDATE broadcast_targets

            SET
                state = 'unknown',
                updated_at = %s

            WHERE state = 'sending'
        """, (int(time.time()),))

        cur.execute("""
            UPDATE admin_broadcasts

            SET status = 'running'

            WHERE status = 'interrupted'

            AND payload IS NOT NULL
        """)

        cur.execute("""
            SELECT id
            FROM admin_broadcasts
            WHERE payload IS NOT NULL
        """)

        campaign_ids = [
            row["id"]
            for row in cur.fetchall()
        ]

        for campaign_id in campaign_ids:

            refresh_campaign(
                cur,
                campaign_id
            )

    print(
        "Azhar Broadcast initialized!",
        flush=True
    )


# ==========================================
# COURSE MEMBERSHIP CACHE
# ==========================================

def sync_student_courses(
    tg_id,
    moodle_id,
    courses
):

    now = int(time.time())

    with database() as cur:

        cur.execute("""
            SELECT moodle_id
            FROM users
            WHERE telegram_id = %s
            FOR UPDATE
        """, (tg_id,))

        user = cur.fetchone()

        if (
            not user
            or user["moodle_id"] != moodle_id
        ):
            return False

        cur.execute("""
            DELETE FROM student_courses

            WHERE telegram_id = %s
        """, (tg_id,))

        rows = []

        seen = set()

        for course in courses:

            cid = int(
                course.get("id", 0)
            )

            if cid <= 1 or cid in seen:
                continue

            seen.add(cid)

            rows.append((
                tg_id,
                moodle_id,
                cid,
                str(
                    course.get(
                        "fullname",
                        "مادة"
                    )
                )[:200],
                now
            ))

        if rows:

            cur.executemany("""
                INSERT INTO student_courses (

                    telegram_id,
                    moodle_id,
                    course_id,
                    course_name,
                    synced_at

                )

                VALUES (%s, %s, %s, %s, %s)
            """, rows)

    return True


def list_courses(admin_id, page=0):

    require_admin(admin_id)

    cutoff = (
        int(time.time())
        - COURSE_CACHE_TTL
    )

    with database() as cur:

        cur.execute("""
            SELECT COUNT(
                DISTINCT course_id
            ) AS total

            FROM student_courses

            WHERE synced_at >= %s
        """, (cutoff,))

        total = cur.fetchone()["total"]

        max_page = max(
            0,
            (total - 1) // PAGE_SIZE
        )

        page = min(
            max(0, int(page)),
            max_page
        )

        cur.execute("""
            SELECT

                course_id,

                MAX(course_name) AS course_name,

                COUNT(*) AS students

            FROM student_courses

            WHERE synced_at >= %s

            GROUP BY course_id

            ORDER BY course_name, course_id

            LIMIT %s
            OFFSET %s
        """, (
            cutoff,
            PAGE_SIZE,
            page * PAGE_SIZE
        ))

        courses = [
            dict(row)
            for row in cur.fetchall()
        ]

    return courses, page, max_page


# ==========================================
# STUDENT SELECTION
# ==========================================

def list_students(
    admin_id,
    search="",
    page=0
):

    require_admin(admin_id)

    search = str(search or "")[:100]

    pattern = f"%{search}%"

    condition = """
        FROM users u

        WHERE (
            u.fullname ILIKE %s

            OR CAST(
                u.telegram_id AS TEXT
            ) = %s
        )

        AND NOT EXISTS (

            SELECT 1

            FROM active_admin_blocks b

            WHERE b.telegram_id =
                u.telegram_id
        )
    """

    with database() as cur:

        cur.execute(
            "SELECT COUNT(*) AS total "
            + condition,
            (pattern, search)
        )

        total = cur.fetchone()["total"]

        max_page = max(
            0,
            (total - 1) // PAGE_SIZE
        )

        page = min(
            max(0, int(page)),
            max_page
        )

        cur.execute(
            """
                SELECT
                    u.telegram_id,
                    u.fullname
            """
            + condition
            + """
                ORDER BY
                    u.fullname,
                    u.telegram_id

                LIMIT %s
                OFFSET %s
            """,
            (
                pattern,
                search,
                PAGE_SIZE,
                page * PAGE_SIZE
            )
        )

        users = [
            dict(row)
            for row in cur.fetchall()
        ]

    return users, total, page, max_page


# ==========================================
# ELIGIBLE RECIPIENTS
# ==========================================

def get_recipients(
    admin_id,
    scope,
    selected=None,
    course_id=None,
    expected_moodle_id=None
):

    require_admin(admin_id)

    if scope not in (
        "all",
        "one",
        "selected",
        "course"
    ):

        raise ValueError(
            "Invalid recipient scope"
        )

    selected = list(
        set(selected or [])
    )

    if (
        scope == "one"
        and len(selected) != 1
    ):
        return []

    if (
        scope == "selected"
        and not selected
    ):
        return []

    if scope == "course" and not course_id:
        return []

    sql = """
        SELECT

            u.telegram_id,

            u.moodle_id

        FROM users u

        WHERE NOT EXISTS (

            SELECT 1

            FROM active_admin_blocks b

            WHERE b.telegram_id =
                u.telegram_id
        )
    """

    params = []

    if scope != "one":

        sql += """
            AND NOT EXISTS (

                SELECT 1

                FROM admin_opt_out o

                WHERE o.telegram_id =
                    u.telegram_id
            )
        """

    if scope in ("one", "selected"):

        sql += """
            AND u.telegram_id = ANY(%s)
        """

        params.append(selected)

    if scope == "course":

        sql += """
            AND EXISTS (

                SELECT 1

                FROM student_courses c

                WHERE c.telegram_id =
                    u.telegram_id

                AND c.moodle_id =
                    u.moodle_id

                AND c.course_id = %s

                AND c.synced_at >= %s
            )
        """

        params.extend([
            course_id,
            int(time.time()) - COURSE_CACHE_TTL
        ])

    if expected_moodle_id is not None:

        sql += """
            AND u.moodle_id = %s
        """

        params.append(expected_moodle_id)

    sql += " ORDER BY u.telegram_id"

    with database() as cur:

        cur.execute(
            sql,
            tuple(params)
        )

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def recipient_allowed(job):

    admin_id = job["admin_id"]

    if not is_admin(admin_id):
        return False

    scope = job["scope"]

    target_id = job["telegram_id"]

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM users u

            WHERE u.telegram_id = %s

            AND u.moodle_id = %s

            AND NOT EXISTS (

                SELECT 1

                FROM active_admin_blocks b

                WHERE b.telegram_id =
                    u.telegram_id
            )

            AND (

                %s = 'one'

                OR NOT EXISTS (

                    SELECT 1

                    FROM admin_opt_out o

                    WHERE o.telegram_id =
                        u.telegram_id
                )
            )
        """, (
            target_id,
            job["moodle_id"],
            scope
        ))

        if not cur.fetchone():
            return False

        if scope == "course":

            cur.execute("""
                SELECT 1

                FROM student_courses

                WHERE telegram_id = %s

                AND moodle_id = %s

                AND course_id = %s

                AND synced_at >= %s
            """, (
                target_id,
                job["moodle_id"],
                job["payload"]["course_id"],
                int(time.time()) - COURSE_CACHE_TTL
            ))

            return cur.fetchone() is not None

    return True


# ==========================================
# DRAFTS
# ==========================================

def new_draft(scope):

    return {

        "id": uuid.uuid4().hex[:16],

        "scope": scope,

        "selected": [],

        "search": "",

        "page": 0,

        "course_id": None,

        "course_name": "",

        "kind": None,

        "text": "",

        "file_id": None,

        "button": None,

        "recipients": [],

        "preview_id": None,

        "preview_ready": False,

        "created_at": time.time()
    }


def get_draft(context):

    return context.user_data.get(
        "bc_draft"
    )


def set_step(context, step):

    context.user_data[
        "bc_step"
    ] = step


async def delete_preview(
    context,
    admin_id,
    draft
):

    message_id = draft.get(
        "preview_id"
    )

    if not message_id:
        return

    try:

        await safe_delete(
            context,
            admin_id,
            message_id
        )

    except TelegramError:
        pass

    draft["preview_id"] = None


async def clear_broadcast_draft(
    context,
    admin_id
):

    draft = get_draft(context)

    if draft:

        await delete_preview(
            context,
            admin_id,
            draft
        )

    context.user_data.pop(
        "bc_draft",
        None
    )

    context.user_data.pop(
        "bc_step",
        None
    )


def back_keyboard():

    return K([
        [
            B(
                "↩ مركز الإرسال",
                callback_data="bc_menu"
            )
        ],
        [
            B(
                "🛡 لوحة التحكم",
                callback_data="bc_admin"
            )
        ]
    ])


# ==========================================
# BROADCAST MAIN MENU
# ==========================================

async def show_broadcast_menu(
    context,
    admin_id
):

    require_admin(admin_id)

    await clear_broadcast_draft(
        context,
        admin_id
    )

    context.user_data.pop(
        "admin_step",
        None
    )

    context.user_data.pop(
        "admin_draft",
        None
    )

    await render(
        context,
        admin_id,
        (
            "📢 AZHAR BROADCAST\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "مركز إرسال الرسائل والإعلانات.\n\n"

            "اختر المستلمين أو تابع "
            "حالة حملات الإرسال."
        ),

        K([

            [
                B(
                    "👥 جميع الطلاب",
                    callback_data="bc_all"
                )
            ],

            [
                B(
                    "👤 طالب محدد",
                    callback_data="bc_one"
                ),

                B(
                    "🎯 مجموعة طلاب",
                    callback_data="bc_selected"
                )
            ],

            [
                B(
                    "📚 طلاب مادة محددة",
                    callback_data="bc_courses"
                )
            ],

            [
                B(
                    "📋 سجل الحملات",
                    callback_data="bc_history"
                )
            ],

            [
                B(
                    "↩ لوحة التحكم",
                    callback_data="bc_admin"
                )
            ]

        ])
    )


# ==========================================
# SELECT STUDENTS WITH BUTTONS
# ==========================================

async def show_student_picker(
    context,
    admin_id,
    page=0
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft:
        return

    users, total, page, max_page = (
        await asyncio.to_thread(

            list_students,

            admin_id,

            draft["search"],

            page
        )
    )

    draft["page"] = page

    set_step(context, "picker")

    selected = draft["selected"]

    text = (
        "👥 تحديد المستلمين\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد النتائج: {total}\n"

        f"تم اختيار: {len(selected)}\n"

        f"الصفحة: {page + 1}/{max_page + 1}\n\n"

        "اضغط على اسم الطالب لاختياره."
    )

    rows = []

    for user in users:

        tg_id = user["telegram_id"]

        checked = (
            "✅"
            if tg_id in selected
            else "⬜"
        )

        rows.append([
            B(
                f"{checked} {user['fullname'][:42]}",
                callback_data=f"bc_pick_{tg_id}"
            )
        ])

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",
                callback_data=f"bc_page_{page - 1}"
            )
        )

    if page < max_page:

        nav.append(
            B(
                "التالي ▶",
                callback_data=f"bc_page_{page + 1}"
            )
        )

    if nav:
        rows.append(nav)

    rows.append([
        B(
            "🔎 البحث عن طالب",
            callback_data="bc_search"
        )
    ])

    if draft["scope"] == "selected":

        rows.append([

            B(
                "✅ تحديد الصفحة",
                callback_data="bc_pick_page"
            ),

            B(
                "❌ إلغاء التحديد",
                callback_data="bc_clear"
            )

        ])

        if selected:

            rows.append([
                B(
                    f"متابعة ({len(selected)})",
                    callback_data="bc_compose"
                )
            ])

    rows.append([
        B(
            "↩ العودة",
            callback_data="bc_menu"
        )
    ])

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


# ==========================================
# COURSE PICKER
# ==========================================

async def show_course_picker(
    context,
    admin_id,
    page=0
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft:
        return

    courses, page, max_page = (
        await asyncio.to_thread(
            list_courses,
            admin_id,
            page
        )
    )

    draft["course_page"] = page

    draft["course_options"] = {
        course["course_id"]: course["course_name"]
        for course in courses
    }

    set_step(context, "course_picker")

    text = (
        "📚 اختر المادة الدراسية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "سيتم إرسال الإعلان للطلاب "
        "المرتبطين بهذه المادة حسب "
        "آخر مزامنة خلال 24 ساعة.\n\n"

        f"الصفحة: {page + 1}/{max_page + 1}"
    )

    rows = []

    for course in courses:

        cid = course["course_id"]

        name = course["course_name"][:40]

        rows.append([
            B(
                f"{name} ({course['students']})",
                callback_data=f"bc_course_{cid}"
            )
        ])

    if not courses:

        text += (
            "\n\nلا توجد مواد تمت "
            "مزامنتها حديثاً."
        )

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",
                callback_data=f"bc_cp_{page - 1}"
            )
        )

    if page < max_page:

        nav.append(
            B(
                "التالي ▶",
                callback_data=f"bc_cp_{page + 1}"
            )
        )

    if nav:
        rows.append(nav)

    rows.append([
        B(
            "↩ العودة",
            callback_data="bc_menu"
        )
    ])

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


# ==========================================
# COMPOSE MESSAGE
# ==========================================

async def show_compose(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft:
        return

    await delete_preview(
        context,
        admin_id,
        draft
    )

    draft["preview_ready"] = False

    set_step(context, "compose")

    await render(
        context,
        admin_id,
        (
            "✍️ إنشاء رسالة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل المحتوى الذي تريد نشره.\n\n"

            "📝 نص\n"
            "🖼 صورة\n"
            "🎥 فيديو\n"
            "📎 ملف\n\n"

            "يمكنك إضافة وصف للمرفق "
            "وزر برابط.\n\n"

            "لن يتم الإرسال قبل تأكيدك."
        ),
        back_keyboard()
    )


# ==========================================
# ACTUAL MESSAGE PAYLOAD
# ==========================================

async def send_payload(
    bot,
    target_id,
    payload
):

    keyboard = None

    button = payload.get("button")

    if button:

        keyboard = K([[
            B(
                button["label"],
                url=button["url"]
            )
        ]])

    kind = payload["kind"]

    text = payload.get("text", "")

    if kind == "text":

        return await bot.send_message(

            chat_id=target_id,

            text=text,

            reply_markup=keyboard,

            disable_web_page_preview=True
        )

    if kind == "photo":

        return await bot.send_photo(

            chat_id=target_id,

            photo=payload["file_id"],

            caption=text,

            reply_markup=keyboard
        )

    if kind == "video":

        return await bot.send_video(

            chat_id=target_id,

            video=payload["file_id"],

            caption=text,

            reply_markup=keyboard
        )

    if kind == "document":

        return await bot.send_document(

            chat_id=target_id,

            document=payload["file_id"],

            caption=text,

            reply_markup=keyboard
        )

    raise ValueError(
        "Invalid message type"
    )


# ==========================================
# REAL MESSAGE PREVIEW
# ==========================================

async def show_preview(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft or not draft["kind"]:
        return

    await delete_preview(
        context,
        admin_id,
        draft
    )

    draft["recipients"] = (
        await asyncio.to_thread(

            get_recipients,

            admin_id,

            draft["scope"],

            draft["selected"],

            draft["course_id"]
        )
    )

    draft["id"] = uuid.uuid4().hex[:16]

    draft["preview_ready"] = False

    set_step(context, "preview")

    count = len(
        draft["recipients"]
    )

    scope_names = {

        "all": "جميع الطلاب المؤهلين",

        "one": "طالب محدد",

        "selected": "طلاب مختارون",

        "course": (
            draft["course_name"]
        )
    }

    text = (
        "👁 معاينة الرسالة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🎯 المستلمون: "
        f"{scope_names[draft['scope']]}\n\n"

        f"👥 العدد: {count}\n\n"
    )

    message_text = draft["text"]

    if (
        draft["kind"] == "text"

        and len(message_text) <= 1500
    ):

        text += (
            "━━━━━━━━━━━━━━━━━━\n\n"

            + message_text

            + "\n\n━━━━━━━━━━━━━━━━━━"
        )

        draft["preview_ready"] = True

    else:

        # Actual attachment or long-text preview.
        # This temporary message is separate
        # from the main navigation message.

        try:

            preview = await send_payload(

                context.bot,

                admin_id,

                draft
            )

            draft["preview_id"] = (
                preview.message_id
            )

            draft["preview_ready"] = True

            text += (
                "✅ تم عرض معاينة الرسالة "
                "الكاملة في المحادثة."
            )

        except TelegramError:

            text += (
                "⚠️ تعذر عرض المعاينة.\n"
                "أعد إرسال المحتوى أو حاول مجدداً."
            )

    if draft.get("button"):

        button = draft["button"]

        text += (
            "\n\n🔗 الزر المرفق:\n"

            f"{button['label']}\n"

            f"{button['url'][:200]}"
        )

    rows = []

    if (
        count
        and draft["preview_ready"]
    ):

        rows.append([
            B(
                f"✅ تأكيد الإرسال ({count})",
                callback_data=(
                    f"bc_confirm_{draft['id']}"
                )
            )
        ])

    if not count:

        text += (
            "\n\n⚠️ لا يوجد مستلمون مؤهلون."
        )

    rows.extend([

        [
            B(
                "🔗 إضافة أو تعديل زر",
                callback_data="bc_button"
            )
        ],

        [
            B(
                "✏️ تعديل الرسالة",
                callback_data="bc_edit"
            ),

            B(
                "🔄 تحديث المعاينة",
                callback_data="bc_preview"
            )
        ],

        [
            B(
                "❌ إلغاء الإرسال",
                callback_data="bc_menu"
            )
        ]
    ])

    if draft.get("button"):

        rows.insert(
            -1,
            [
                B(
                    "🗑 إزالة الزر المرفق",
                    callback_data="bc_remove_button"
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
# CREATE PERSISTENT CAMPAIGN
# ==========================================

def queue_campaign(admin_id, draft):

    require_admin(admin_id)

    recipients = draft["recipients"]

    if not recipients:

        raise ValueError(
            "No recipients selected"
        )

    payload = {

        "kind": draft["kind"],

        "text": draft["text"],

        "file_id": draft["file_id"],

        "button": draft["button"],

        "course_id": draft["course_id"]
    }

    now = int(time.time())

    with database() as cur:

        cur.execute("""
            INSERT INTO admin_broadcasts (

                request_id,

                admin_id,

                scope,

                message_type,

                recipients,

                status,

                created_at,

                payload

            )

            VALUES (

                %s, %s, %s, %s,

                %s, 'running', %s, %s

            )

            ON CONFLICT (request_id)
            DO NOTHING

            RETURNING id
        """, (
            draft["id"],
            admin_id,
            draft["scope"],
            draft["kind"],
            len(recipients),
            now,
            Json(payload)
        ))

        row = cur.fetchone()

        if not row:

            cur.execute("""
                SELECT id

                FROM admin_broadcasts

                WHERE request_id = %s

                AND admin_id = %s
            """, (
                draft["id"],
                admin_id
            ))

            existing = cur.fetchone()

            return (
                existing["id"]
                if existing else None
            )

        campaign_id = row["id"]

        rows = [

            (
                campaign_id,
                user["telegram_id"],
                user["moodle_id"],
                now
            )

            for user in recipients
        ]

        cur.executemany("""
            INSERT INTO broadcast_targets (

                broadcast_id,

                telegram_id,

                moodle_id,

                updated_at

            )

            VALUES (%s, %s, %s, %s)
        """, rows)

    return campaign_id


# ==========================================
# UPDATE CAMPAIGN TOTALS
# ==========================================

def refresh_campaign(cur, campaign_id):

    cur.execute("""
        SELECT

            COUNT(*) FILTER (
                WHERE state = 'sent'
            ) AS sent,

            COUNT(*) FILTER (
                WHERE state IN (
                    'failed',
                    'skipped',
                    'unknown'
                )
            ) AS failed,

            COUNT(*) FILTER (
                WHERE state IN (
                    'pending',
                    'sending'
                )
            ) AS remaining

        FROM broadcast_targets

        WHERE broadcast_id = %s
    """, (campaign_id,))

    stats = cur.fetchone()

    completed = (
        stats["remaining"] == 0
    )

    cur.execute("""
        UPDATE admin_broadcasts

        SET

            success_count = %s,

            failed_count = %s,

            status = CASE

                WHEN %s
                THEN 'completed'

                ELSE status

            END,

            payload = CASE

                WHEN %s
                THEN NULL

                ELSE payload

            END

        WHERE id = %s
    """, (
        stats["sent"],
        stats["failed"],
        completed,
        completed,
        campaign_id
    ))


# ==========================================
# CLAIM NEXT RECIPIENT
# ==========================================

def claim_next():

    now = int(time.time())

    with database() as cur:

        cur.execute("""
            SELECT

                t.broadcast_id,

                t.telegram_id,

                t.moodle_id,

                c.admin_id,

                c.scope,

                c.payload

            FROM broadcast_targets t

            JOIN admin_broadcasts c

                ON c.id = t.broadcast_id

            WHERE t.state = 'pending'

            AND c.status = 'running'

            AND c.payload IS NOT NULL

            AND c.next_attempt <= %s

            ORDER BY
                c.id,
                t.telegram_id

            LIMIT 1

            FOR UPDATE OF c, t
            SKIP LOCKED
        """, (now,))

        row = cur.fetchone()

        if not row:
            return None

        job = dict(row)

        cur.execute("""
            UPDATE broadcast_targets

            SET

                state = 'sending',

                updated_at = %s

            WHERE broadcast_id = %s

            AND telegram_id = %s
        """, (
            now,
            job["broadcast_id"],
            job["telegram_id"]
        ))

    return job


# ==========================================
# SAVE DELIVERY RESULT
# ==========================================

def finish_target(
    job,
    state,
    retry_delay=0
):

    allowed = {

        "pending",

        "sent",

        "failed",

        "skipped",

        "unknown"
    }

    if state not in allowed:

        raise ValueError(
            "Invalid delivery state"
        )

    now = int(time.time())

    with database() as cur:

        cur.execute("""
            SELECT id

            FROM admin_broadcasts

            WHERE id = %s

            FOR UPDATE
        """, (
            job["broadcast_id"],
        ))

        cur.execute("""
            UPDATE broadcast_targets

            SET

                state = %s,

                updated_at = %s

            WHERE broadcast_id = %s

            AND telegram_id = %s

            AND state = 'sending'
        """, (
            state,
            now,
            job["broadcast_id"],
            job["telegram_id"]
        ))

        if retry_delay:

            cur.execute("""
                UPDATE admin_broadcasts

                SET next_attempt = %s

                WHERE id = %s
            """, (
                now + int(retry_delay),
                job["broadcast_id"]
            ))

        refresh_campaign(
            cur,
            job["broadcast_id"]
        )


# ==========================================
# BACKGROUND BROADCAST WORKER
# ==========================================

async def broadcast_worker(context):

    if _worker_lock.locked():
        return

    async with _worker_lock:

        for _ in range(BATCH_SIZE):

            job = await asyncio.to_thread(
                claim_next
            )

            if not job:
                return

            try:

                allowed = (
                    await asyncio.to_thread(
                        recipient_allowed,
                        job
                    )
                )

            except Exception:

                await asyncio.to_thread(
                    finish_target,
                    job,
                    "pending",
                    30
                )

                return

            if not allowed:

                await asyncio.to_thread(
                    finish_target,
                    job,
                    "skipped"
                )

                continue

            state = "unknown"

            try:

                await send_payload(

                    context.bot,

                    job["telegram_id"],

                    job["payload"]
                )

                state = "sent"

            except RetryAfter as error:

                delay = error.retry_after

                if hasattr(
                    delay,
                    "total_seconds"
                ):

                    delay = delay.total_seconds()

                await asyncio.to_thread(

                    finish_target,

                    job,

                    "pending",

                    int(delay) + 1
                )

                return

            except (
                Forbidden,
                BadRequest
            ):

                state = "failed"

            except TelegramError:

                # The delivery result may be
                # uncertain after network errors.

                state = "unknown"

            except Exception:

                state = "unknown"

            await asyncio.to_thread(

                finish_target,

                job,

                state
            )

            await asyncio.sleep(0.15)


# ==========================================
# CAMPAIGN HISTORY
# ==========================================

def get_campaigns(admin_id):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT

                id,

                scope,

                recipients,

                success_count,

                failed_count,

                status

            FROM admin_broadcasts

            ORDER BY id DESC

            LIMIT 10
        """)

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def get_campaign_status(
    admin_id,
    campaign_id
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT

                id,

                status,

                recipients,

                success_count,

                failed_count

            FROM admin_broadcasts

            WHERE id = %s
        """, (campaign_id,))

        campaign = cur.fetchone()

        if not campaign:
            return None

        result = dict(campaign)

        cur.execute("""
            SELECT

                state,

                COUNT(*) AS total

            FROM broadcast_targets

            WHERE broadcast_id = %s

            GROUP BY state
        """, (campaign_id,))

        result["states"] = {

            row["state"]: row["total"]

            for row in cur.fetchall()
        }

    return result


async def show_history(
    context,
    admin_id
):

    campaigns = await asyncio.to_thread(
        get_campaigns,
        admin_id
    )

    text = (
        "📋 سجل حملات الإرسال\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    rows = []

    labels = {

        "running": "جاري الإرسال",

        "completed": "مكتملة",

        "interrupted": "متوقفة"
    }

    for campaign in campaigns:

        cid = campaign["id"]

        status = labels.get(
            campaign["status"],
            campaign["status"]
        )

        text += (
            f"📢 الحملة #{cid}\n"

            f"المستلمون: "
            f"{campaign['recipients']}\n"

            f"✅ {campaign['success_count']} | "

            f"⚠️ {campaign['failed_count']}\n"

            f"الحالة: {status}\n\n"
        )

        rows.append([
            B(
                f"📊 تفاصيل الحملة #{cid}",
                callback_data=f"bc_status_{cid}"
            )
        ])

    if not campaigns:

        text += "لا توجد حملات إرسال."

    rows.extend([

        [
            B(
                "🔄 تحديث السجل",
                callback_data="bc_history"
            )
        ],

        [
            B(
                "↩ مركز الإرسال",
                callback_data="bc_menu"
            )
        ]

    ])

    await render(
        context,
        admin_id,
        text,
        K(rows)
    )


async def show_campaign_status(
    context,
    admin_id,
    campaign_id
):

    campaign = await asyncio.to_thread(

        get_campaign_status,

        admin_id,

        campaign_id
    )

    if not campaign:

        await show_history(
            context,
            admin_id
        )

        return

    states = campaign["states"]

    total = campaign["recipients"]

    if states:

        sent = states.get("sent", 0)

        failed = states.get("failed", 0)

        skipped = states.get("skipped", 0)

        unknown = states.get("unknown", 0)

        pending = states.get("pending", 0)

        sending = states.get("sending", 0)

        processed = (
            sent
            + failed
            + skipped
            + unknown
        )

        percent = int(
            processed / total * 100
        ) if total else 100

        bar = (

            "█" * (percent // 10)

            + "░" * (10 - percent // 10)
        )

        details = (
            f"{bar} {percent}%\n\n"

            f"✅ نجح الإرسال: {sent}\n\n"

            f"❌ فشل الإرسال: {failed}\n\n"

            f"⏭ تم التخطي: {skipped}\n\n"

            f"❔ غير مؤكد: {unknown}\n\n"

            f"📤 جاري الإرسال: {sending}\n\n"

            f"⏳ بانتظار الإرسال: {pending}"
        )

    else:

        details = (
            "حملة من النظام السابق.\n\n"

            f"✅ نجح: {campaign['success_count']}\n"

            f"⚠️ فشل أو تخطي: "
            f"{campaign['failed_count']}"
        )

    await render(
        context,
        admin_id,
        (
            f"📊 الحملة #{campaign_id}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"👥 المستلمون: {total}\n\n"

            + details
        ),

        K([

            [
                B(
                    "🔄 تحديث التقدم",
                    callback_data=(
                        f"bc_status_{campaign_id}"
                    )
                )
            ],

            [
                B(
                    "📋 سجل الحملات",
                    callback_data="bc_history"
                )
            ],

            [
                B(
                    "↩ لوحة التحكم",
                    callback_data="bc_admin"
                )
            ]

        ])
    )


# ==========================================
# CONFIRM SEND
# ==========================================

async def confirm_send(
    context,
    admin_id,
    nonce
):

    require_admin(admin_id)

    draft = get_draft(context)

    if (

        not draft

        or context.user_data.get("bc_step")
            != "preview"

        or draft["id"] != nonce

        or not draft["preview_ready"]
    ):

        return

    if time.time() - draft["created_at"] > 1800:

        await clear_broadcast_draft(
            context,
            admin_id
        )

        await render(
            context,
            admin_id,
            "انتهت صلاحية المسودة.",
            back_keyboard()
        )

        return

    set_step(context, "queuing")

    try:

        campaign_id = (
            await asyncio.to_thread(

                queue_campaign,

                admin_id,

                draft
            )
        )

    except Exception:

        set_step(context, "preview")

        raise

    if not campaign_id:

        set_step(context, "preview")

        await render(
            context,
            admin_id,
            "تعذر إنشاء حملة الإرسال.",
            back_keyboard()
        )

        return

    await clear_broadcast_draft(
        context,
        admin_id
    )

    await show_campaign_status(
        context,
        admin_id,
        campaign_id
    )


# ==========================================
# CALLBACK HANDLER
# ==========================================

async def handle_broadcast_callback(
    update,
    context
):

    query = update.callback_query

    if not query:
        return False

    data = query.data or ""

    legacy_routes = {

        "admin_broadcast": "bc_menu",

        "admin_message": "bc_one",

        "admin_group": "bc_selected",

        "admin_send_all": "bc_all",

        "admin_send_one": "bc_one",

        "admin_send_selected": "bc_selected",

        "admin_send_course": "bc_courses",

        "admin_history": "bc_history"
    }

    data = legacy_routes.get(
        data,
        data
    )

    direct_target = None

    if data.startswith("admin_msg_"):

        direct_target = int(
            data.removeprefix("admin_msg_")
        )

        data = "bc_one"

    if not data.startswith("bc_"):
        return False

    if not authorized(update):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return True

    admin_id = update.effective_user.id

    await query.answer()

    if context.user_data.get(
        "bc_step"
    ) == "queuing":

        return True

    if data == "bc_admin":

        await clear_broadcast_draft(
            context,
            admin_id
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

        return True

    if data == "bc_menu":

        await show_broadcast_menu(
            context,
            admin_id
        )

        return True

    if data == "bc_history":

        await clear_broadcast_draft(
            context,
            admin_id
        )

        await show_history(
            context,
            admin_id
        )

        return True

    if data.startswith("bc_status_"):

        campaign_id = int(
            data.removeprefix("bc_status_")
        )

        await show_campaign_status(
            context,
            admin_id,
            campaign_id
        )

        return True

    if data in (

        "bc_all",

        "bc_one",

        "bc_selected",

        "bc_courses"
    ):

        await clear_broadcast_draft(
            context,
            admin_id
        )

        context.user_data.pop(
            "admin_step",
            None
        )

        context.user_data.pop(
            "admin_draft",
            None
        )

        scope = data.removeprefix("bc_")

        if scope == "courses":

            scope = "course"

        draft = new_draft(scope)

        context.user_data["bc_draft"] = draft

        if direct_target:

            draft["selected"] = [
                direct_target
            ]

            await show_compose(
                context,
                admin_id
            )

        elif scope == "all":

            await show_compose(
                context,
                admin_id
            )

        elif scope == "course":

            await show_course_picker(
                context,
                admin_id
            )

        else:

            await show_student_picker(
                context,
                admin_id
            )

        return True

    draft = get_draft(context)

    if not draft:

        await show_broadcast_menu(
            context,
            admin_id
        )

        return True

    step = context.user_data.get(
        "bc_step"
    )

    if data == "bc_pick_page":

        if (

            step != "picker"

            or draft["scope"] != "selected"
        ):

            return True

        users, _, _, _ = (
            await asyncio.to_thread(

                list_students,

                admin_id,

                draft["search"],

                draft["page"]
            )
        )

        ids = set(
            draft["selected"]
        )

        ids.update(
            user["telegram_id"]
            for user in users
        )

        if len(ids) <= MAX_SELECTED:

            draft["selected"] = list(ids)

        await show_student_picker(
            context,
            admin_id,
            draft["page"]
        )

    elif data.startswith("bc_pick_"):

        if step != "picker":
            return True

        target_id = int(
            data.removeprefix("bc_pick_")
        )

        if draft["scope"] == "one":

            draft["selected"] = [
                target_id
            ]

            await show_compose(
                context,
                admin_id
            )

            return True

        if target_id in draft["selected"]:

            draft["selected"].remove(
                target_id
            )

        elif len(
            draft["selected"]
        ) < MAX_SELECTED:

            draft["selected"].append(
                target_id
            )

        await show_student_picker(
            context,
            admin_id,
            draft["page"]
        )

    elif data == "bc_clear":

        draft["selected"] = []

        await show_student_picker(
            context,
            admin_id,
            draft["page"]
        )

    elif data.startswith("bc_page_"):

        page = int(
            data.removeprefix("bc_page_")
        )

        await show_student_picker(
            context,
            admin_id,
            page
        )

    elif data == "bc_search":

        set_step(context, "search")

        await render(
            context,
            admin_id,
            "🔎 أرسل اسم الطالب أو Telegram ID.",
            K([[
                B(
                    "↩ العودة للطلاب",
                    callback_data="bc_page_0"
                )
            ]])
        )

    elif data == "bc_compose":

        if draft["selected"]:

            await show_compose(
                context,
                admin_id
            )

    elif data.startswith("bc_cp_"):

        page = int(
            data.removeprefix("bc_cp_")
        )

        await show_course_picker(
            context,
            admin_id,
            page
        )

    elif data.startswith("bc_course_"):

        if step != "course_picker":
            return True

        cid = int(
            data.removeprefix("bc_course_")
        )

        options = draft.get(
            "course_options",
            {}
        )

        if cid not in options:
            return True

        draft["course_id"] = cid

        draft["course_name"] = options[cid]

        await show_compose(
            context,
            admin_id
        )

    elif data == "bc_edit":

        await show_compose(
            context,
            admin_id
        )

    elif data == "bc_button":

        set_step(context, "button")

        await render(
            context,
            admin_id,
            (
                "🔗 إضافة زر للرسالة\n\n"

                "أرسل اسم الزر والرابط "
                "بهذا الشكل:\n\n"

                "فتح الموقع | "
                "https://moodle.alazhar.edu.ps"
            ),

            K([[
                B(
                    "↩ العودة للمعاينة",
                    callback_data="bc_preview"
                )
            ]])
        )

    elif data == "bc_remove_button":

        draft["button"] = None

        await show_preview(
            context,
            admin_id
        )

    elif data == "bc_preview":

        await show_preview(
            context,
            admin_id
        )

    elif data.startswith("bc_confirm_"):

        await confirm_send(

            context,

            admin_id,

            data.removeprefix(
                "bc_confirm_"
            )
        )

    return True


# ==========================================
# ADMIN MESSAGE INPUT
# ==========================================

async def handle_broadcast_message(
    update,
    context
):

    if not authorized(update):
        return False

    admin_id = update.effective_user.id

    draft = get_draft(context)

    step = context.user_data.get(
        "bc_step"
    )

    message = update.message

    if not draft or not message:
        return False

    if step not in (
        "search",
        "compose",
        "button"
    ):

        return False

    try:

        if step == "search":

            if not message.text:

                raise ValueError(
                    "أرسل اسم الطالب كنص."
                )

            draft["search"] = (
                message.text.strip()[:100]
            )

            await delete_input(
                update,
                context
            )

            await show_student_picker(
                context,
                admin_id,
                0
            )

        elif step == "compose":

            payload = extract_message(
                message
            )

            text = payload.get("text", "")

            size = (
                len(text.encode("utf-16-le"))
                // 2
            )

            limit = (

                4096

                if payload["kind"] == "text"

                else 1024
            )

            if size > limit:

                raise ValueError(
                    "النص أكبر من الحد المسموح."
                )

            draft.update(payload)

            await delete_input(
                update,
                context
            )

            await show_preview(
                context,
                admin_id
            )

        elif step == "button":

            draft["button"] = parse_button(
                message.text or ""
            )

            await delete_input(
                update,
                context
            )

            await show_preview(
                context,
                admin_id
            )

        return True

    except ValueError as error:

        await render(
            context,
            admin_id,
            f"⚠️ {error}\n\nحاول مرة أخرى.",
            back_keyboard()
        )

        return True
        # ==========================================
# AZHAR BROADCAST PLUS
# LONG MESSAGES & MULTIPLE BUTTONS
# ==========================================

MAX_LONG_TEXT = 24000
MAX_LINK_BUTTONS = 12

ACTIVE_SCOPES = {
    "active5": 300,
    "active24": 86400
}

SCOPE_LABELS = {
    "all": "جميع الطلاب المرتبطين",
    "one": "طالب محدد",
    "selected": "مجموعة مختارة",
    "course": "طلاب مادة محددة",
    "active5": "النشطون آخر 5 دقائق",
    "active24": "النشطون آخر 24 ساعة"
}


# Preserve existing functions

_original_recipients = get_recipients
_original_allowed = recipient_allowed
_original_callback = handle_broadcast_callback
_original_message = handle_broadcast_message


def text_size(text):
    return len(text.encode("utf-16-le")) // 2


# ==========================================
# ACTIVE STUDENTS
# ==========================================

def get_recipients(
    admin_id,
    scope,
    selected=None,
    course_id=None,
    expected_moodle_id=None
):

    require_admin(admin_id)

    if scope not in ACTIVE_SCOPES:

        return _original_recipients(
            admin_id,
            scope,
            selected,
            course_id,
            expected_moodle_id
        )

    recipients = _original_recipients(
        admin_id,
        "all",
        expected_moodle_id=expected_moodle_id
    )

    cutoff = (
        int(time.time())
        - ACTIVE_SCOPES[scope]
    )

    with database() as cur:

        cur.execute("""
            SELECT telegram_id
            FROM user_activity
            WHERE last_active >= %s
        """, (cutoff,))

        active = {
            row["telegram_id"]
            for row in cur.fetchall()
        }

    return [
        user for user in recipients
        if user["telegram_id"] in active
    ]


def recipient_allowed(job):

    if not _original_allowed(job):
        return False

    scope = job["scope"]

    if scope not in ACTIVE_SCOPES:
        return True

    cutoff = (
        int(time.time())
        - ACTIVE_SCOPES[scope]
    )

    with database() as cur:

        cur.execute("""
            SELECT 1
            FROM user_activity
            WHERE telegram_id = %s
            AND last_active >= %s
        """, (
            job["telegram_id"],
            cutoff
        ))

        return cur.fetchone() is not None


# ==========================================
# MULTIPLE URL BUTTONS
# ==========================================

def get_buttons(payload):

    buttons = payload.get("button")

    if not buttons:
        return []

    if isinstance(buttons, dict):
        return [buttons]

    return list(buttons)


def build_message_keyboard(payload):

    buttons = get_buttons(payload)

    if not buttons:
        return None

    return K([
        [
            B(
                item["label"],
                url=item["url"]
            )
        ]
        for item in buttons
    ])


# ==========================================
# SPLIT LONG MESSAGES
# ==========================================

def split_long_text(text, limit=3800):

    result = []

    remaining = str(text or "")

    while remaining:

        size = 0
        cut = 0

        for index, char in enumerate(remaining):

            size += 2 if ord(char) > 65535 else 1

            if size > limit:
                break

            cut = index + 1

        if cut == 0:
            break

        if cut < len(remaining):

            boundary = max(
                remaining.rfind("\n", 0, cut),
                remaining.rfind(" ", 0, cut)
            )

            if boundary >= cut // 2:
                cut = boundary + 1

        part = remaining[:cut].strip()

        if part:
            result.append(part)

        remaining = remaining[cut:]

    return result


# ==========================================
# SEND LONG CONTENT
# ==========================================

async def deliver_parts(
    bot,
    target_id,
    payload,
    receipts
):

    keyboard = build_message_keyboard(
        payload
    )

    text = payload.get("text", "")
    kind = payload["kind"]

    async def emit(method, **kwargs):

        if receipts:
            await asyncio.sleep(1.1)

        message = await method(
            chat_id=target_id,
            **kwargs
        )

        receipts.append(message)

    if kind != "text":

        media_methods = {
            "photo": bot.send_photo,
            "video": bot.send_video,
            "document": bot.send_document
        }

        method = media_methods[kind]

        caption = (
            text
            if text_size(text) <= 1024
            else ""
        )

        await emit(
            method,
            **{
                kind: payload["file_id"],
                "caption": caption,
                "reply_markup": (
                    keyboard
                    if caption == text
                    else None
                )
            }
        )

        if caption == text:
            return

    parts = split_long_text(text)

    for index, part in enumerate(parts):

        last = index == len(parts) - 1

        await emit(
            bot.send_message,
            text=part,
            reply_markup=(
                keyboard if last else None
            ),
            disable_web_page_preview=True
        )


async def send_payload(
    bot,
    target_id,
    payload
):

    receipts = []

    try:

        await deliver_parts(
            bot,
            target_id,
            payload,
            receipts
        )

        return receipts

    except Exception:

        # Do not retry an entire announcement
        # after some parts were already sent.

        if receipts:

            raise TelegramError(
                "Partial delivery; do not retry"
            ) from None

        raise


# ==========================================
# REMOVE TEMPORARY PREVIEWS
# ==========================================

async def delete_preview(
    context,
    admin_id,
    draft
):

    ids = list(
        draft.get("preview_ids", [])
    )

    old_id = draft.get("preview_id")

    if old_id:
        ids.append(old_id)

    for message_id in set(ids):

        try:

            await safe_delete(
                context,
                admin_id,
                message_id
            )

        except TelegramError:
            pass

    draft["preview_ids"] = []
    draft["preview_id"] = None
    draft["preview_ready"] = False


# ==========================================
# NEW BROADCAST MENU
# ==========================================

async def show_broadcast_menu(
    context,
    admin_id
):

    require_admin(admin_id)

    await clear_broadcast_draft(
        context,
        admin_id
    )

    context.user_data.pop(
        "admin_step", None
    )

    context.user_data.pop(
        "admin_draft", None
    )

    await render(
        context,
        admin_id,
        (
            "📢 AZHAR BROADCAST PLUS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "مركز إدارة الرسائل والإعلانات\n\n"
            "اختر جمهور الرسالة 👇"
        ),
        K([
            [
                B(
                    "👥 جميع الطلاب المرتبطين",
                    callback_data="bc_all"
                )
            ],
            [
                B(
                    "🟢 النشطون آخر 5 دقائق",
                    callback_data="bc_active5"
                )
            ],
            [
                B(
                    "🕐 النشطون آخر 24 ساعة",
                    callback_data="bc_active24"
                )
            ],
            [
                B(
                    "👤 طالب محدد",
                    callback_data="bc_one"
                ),
                B(
                    "👥 مجموعة طلاب",
                    callback_data="bc_selected"
                )
            ],
            [
                B(
                    "📚 طلاب مادة محددة",
                    callback_data="bc_courses"
                )
            ],
            [
                B(
                    "📋 سجل حملات الإرسال",
                    callback_data="bc_history"
                )
            ],
            [
                B(
                    "↩ لوحة التحكم",
                    callback_data="bc_admin"
                )
            ]
        ])
    )


# ==========================================
# LONG MESSAGE EDITOR
# ==========================================

async def show_compose(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft:
        return

    await delete_preview(
        context,
        admin_id,
        draft
    )

    set_step(context, "compose")

    content = draft.get("text", "")

    size = text_size(content)

    text = (
        "✍️ إنشاء إعلان جديد\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🎯 الجمهور: "
        f"{SCOPE_LABELS[draft['scope']]}\n\n"

        f"📝 طول النص: "
        f"{size}/{MAX_LONG_TEXT}\n\n"

        f"📎 المرفق: "
        f"{'موجود' if draft.get('file_id') else 'لا يوجد'}\n\n"

        "أرسل النص على دفعة واحدة "
        "أو عدة دفعات.\n\n"

        "يمكنك إضافة صورة أو فيديو أو ملف.\n\n"

        "اضغط معاينة عند الانتهاء."
    )

    if content:

        text += (
            "\n\nآخر جزء من النص:\n\n"
            + content[-500:]
        )

    rows = []

    if draft.get("kind"):

        rows.append([
            B(
                "👁 معاينة الرسالة",
                callback_data="bc_finish"
            )
        ])

    rows.extend([
        [
            B(
                "🗑 مسح المحتوى",
                callback_data="bc_reset_content"
            )
        ],
        [
            B(
                "❌ إلغاء",
                callback_data="bc_menu"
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
# FULL ANNOUNCEMENT PREVIEW
# ==========================================

async def show_preview(
    context,
    admin_id
):

    require_admin(admin_id)

    draft = get_draft(context)

    if not draft or not draft.get("kind"):
        return

    await delete_preview(
        context,
        admin_id,
        draft
    )

    draft["recipients"] = (
        await asyncio.to_thread(
            get_recipients,
            admin_id,
            draft["scope"],
            draft["selected"],
            draft["course_id"]
        )
    )

    draft["id"] = uuid.uuid4().hex[:16]

    set_step(context, "preview")

    receipts = []
    ready = False

    try:

        await deliver_parts(
            context.bot,
            admin_id,
            draft,
            receipts
        )

        ready = bool(receipts)

    except TelegramError:
        ready = False

    draft["preview_ids"] = [
        message.message_id
        for message in receipts
    ]

    draft["preview_ready"] = ready

    count = len(draft["recipients"])

    buttons = get_buttons(draft)

    text = (
        "👁 معاينة الإعلان\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🎯 الجمهور: "
        f"{SCOPE_LABELS[draft['scope']]}\n\n"

        f"👥 المستلمون: {count}\n\n"

        f"📝 طول النص: "
        f"{text_size(draft['text'])}\n\n"

        f"🔗 الأزرار: "
        f"{len(buttons)}/{MAX_LINK_BUTTONS}\n\n"

        f"📨 عدد أجزاء المعاينة: "
        f"{len(receipts)}\n\n"
    )

    if draft.get("course_name"):

        text += (
            f"📚 المادة: "
            f"{draft['course_name'][:150]}\n\n"
        )

    if ready:

        text += (
            "✅ تم عرض المعاينة "
            "الفعلية في المحادثة."
        )

    else:

        text += (
            "⚠️ تعذرت المعاينة.\n"
            "أعد المحاولة قبل الإرسال."
        )

    rows = []

    if count and ready:

        rows.append([
            B(
                f"✅ تأكيد الإرسال ({count})",
                callback_data=(
                    f"bc_confirm_{draft['id']}"
                )
            )
        ])

    if not count:
        text += "\n\nلا يوجد مستلمون مؤهلون."

    if len(buttons) < MAX_LINK_BUTTONS:

        rows.append([
            B(
                "➕ إضافة أزرار وروابط",
                callback_data="bc_button"
            )
        ])

    if buttons:

        rows.extend([
            [
                B(
                    "🗑 حذف آخر زر",
                    callback_data="bc_remove_button"
                )
            ],
            [
                B(
                    "🗑 حذف جميع الأزرار",
                    callback_data="bc_clear_buttons"
                )
            ]
        ])

    rows.extend([
        [
            B(
                "➕ إضافة نص",
                callback_data="bc_append"
            ),
            B(
                "✏️ إعادة كتابة",
                callback_data="bc_edit"
            )
        ],
        [
            B(
                "🔄 تحديث المعاينة",
                callback_data="bc_preview"
            )
        ],
        [
            B(
                "❌ إلغاء الإرسال",
                callback_data="bc_menu"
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
# ADVANCED CALLBACK ROUTER
# ==========================================

async def handle_broadcast_callback(
    update,
    context
):

    query = update.callback_query

    if not query:
        return False

    data = query.data or ""

    new_routes = {
        "bc_active5",
        "bc_active24",
        "bc_finish",
        "bc_append",
        "bc_edit",
        "bc_button",
        "bc_remove_button",
        "bc_clear_buttons",
        "bc_reset_content"
    }

    if data not in new_routes:

        return await _original_callback(
            update,
            context
        )

    if not authorized(update):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return True

    admin_id = update.effective_user.id

    await query.answer()

    if context.user_data.get("bc_step") == "queuing":
        return True

    if data in ("bc_active5", "bc_active24"):

        await clear_broadcast_draft(
            context,
            admin_id
        )

        scope = data.removeprefix("bc_")

        context.user_data["bc_draft"] = (
            new_draft(scope)
        )

        await show_compose(
            context,
            admin_id
        )

        return True

    draft = get_draft(context)

    if not draft:

        await show_broadcast_menu(
            context,
            admin_id
        )

        return True

    if data == "bc_finish":

        await show_preview(
            context,
            admin_id
        )

    elif data == "bc_append":

        await show_compose(
            context,
            admin_id
        )

    elif data in (
        "bc_edit",
        "bc_reset_content"
    ):

        draft["text"] = ""
        draft["kind"] = None
        draft["file_id"] = None

        await show_compose(
            context,
            admin_id
        )

    elif data == "bc_button":

        if not draft.get("kind"):
            return True

        set_step(context, "plus_buttons")

        await render(
            context,
            admin_id,
            (
                "🔗 إضافة أزرار للإعلان\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "اكتب كل زر في سطر منفصل "
                "بهذا الشكل:\n\n"

                "فتح المودل | "
                "https://moodle.alazhar.edu.ps\n\n"

                "مثال الصيغة:\n"
                "اسم الزر | الرابط\n\n"

                f"الحد الأقصى: "
                f"{MAX_LINK_BUTTONS} زر."
            ),
            K([
                [
                    B(
                        "↩ العودة للمعاينة",
                        callback_data="bc_preview"
                    )
                ],
                [
                    B(
                        "❌ إلغاء",
                        callback_data="bc_menu"
                    )
                ]
            ])
        )

    elif data == "bc_remove_button":

        buttons = get_buttons(draft)

        draft["button"] = buttons[:-1]

        await show_preview(
            context,
            admin_id
        )

    elif data == "bc_clear_buttons":

        draft["button"] = []

        await show_preview(
            context,
            admin_id
        )

    return True


# ==========================================
# MULTI-PART MESSAGE INPUT
# ==========================================

async def handle_broadcast_message(
    update,
    context
):

    if not authorized(update):
        return False

    draft = get_draft(context)

    step = context.user_data.get("bc_step")

    if not draft or not update.message:

        return await _original_message(
            update,
            context
        )

    if step not in (
        "compose",
        "plus_buttons"
    ):

        return await _original_message(
            update,
            context
        )

    admin_id = update.effective_user.id

    message = update.message

    try:

        if step == "compose":

            payload = extract_message(
                message
            )

            old_text = draft.get("text", "")

            new_text = payload.get("text", "")

            combined = "\n\n".join(
                part
                for part in (old_text, new_text)
                if part
            )

            if text_size(combined) > MAX_LONG_TEXT:

                raise ValueError(
                    "وصلت إلى الحد الأقصى للنص."
                )

            if payload["kind"] != "text":

                if draft.get("file_id"):

                    raise ValueError(
                        "الإعلان يدعم مرفقاً واحداً. "
                        "امسح المحتوى لتغييره."
                    )

                draft["kind"] = payload["kind"]

                draft["file_id"] = (
                    payload["file_id"]
                )

            elif not draft.get("kind"):

                draft["kind"] = "text"

            draft["text"] = combined

            await delete_input(
                update,
                context
            )

            await show_compose(
                context,
                admin_id
            )

        elif step == "plus_buttons":

            if not message.text:

                raise ValueError(
                    "أرسل أسماء الأزرار والروابط كنص."
                )

            lines = [
                line.strip()
                for line in message.text.splitlines()
                if line.strip()
            ]

            buttons = get_buttons(draft)

            if not lines:

                raise ValueError(
                    "أدخل زراً واحداً على الأقل."
                )

            if len(buttons) + len(lines) > MAX_LINK_BUTTONS:

                raise ValueError(
                    f"الحد الأقصى "
                    f"{MAX_LINK_BUTTONS} زر."
                )

            new_buttons = [
                parse_button(line)
                for line in lines
            ]

            buttons.extend(new_buttons)

            draft["button"] = buttons

            await delete_input(
                update,
                context
            )

            await show_preview(
                context,
                admin_id
            )

        return True

    except ValueError as error:

        rows = []

        if step == "compose":

            rows.append([
                B(
                    "↩ العودة للمحتوى",
                    callback_data="bc_append"
                )
            ])

        else:

            rows.append([
                B(
                    "↩ العودة للمعاينة",
                    callback_data="bc_preview"
                )
            ])

        rows.append([
            B(
                "❌ إلغاء",
                callback_data="bc_menu"
            )
        ])

        await render(
            context,
            admin_id,
            f"⚠️ {error}\n\nحاول مرة أخرى.",
            K(rows)
        )

        return True
        # ==========================================
# ADVANCED BROADCAST ACCESS CONTROL
# ==========================================

from database import database

_account_original_recipients = get_recipients
_account_original_allowed = recipient_allowed


def filter_allowed_accounts(recipients):

    if not recipients:
        return []

    telegram_ids = list({
        int(item["telegram_id"])
        for item in recipients
    })

    with database() as cur:

        cur.execute("""
            SELECT
                u.telegram_id,
                u.moodle_id

            FROM users u

            WHERE u.telegram_id = ANY(%s::BIGINT[])

            AND NOT EXISTS (

                SELECT 1

                FROM active_admin_blocks b

                WHERE b.telegram_id = u.telegram_id
            )

            AND NOT EXISTS (

                SELECT 1

                FROM active_account_restrictions r

                WHERE r.moodle_id = u.moodle_id

                AND (

                    r.scope = 'moodle'

                    OR (

                        r.scope = 'pair'

                        AND r.telegram_id = u.telegram_id
                    )
                )
            )
        """, (telegram_ids,))

        allowed = {
            row["telegram_id"]: row["moodle_id"]
            for row in cur.fetchall()
        }

    return [
        item for item in recipients

        if item["telegram_id"] in allowed

        and (
            item.get("moodle_id") is None

            or item["moodle_id"]
                == allowed[item["telegram_id"]]
        )
    ]


# ==========================================
# FILTER BROADCAST RECIPIENTS
# ==========================================

def get_recipients(*args, **kwargs):

    recipients = _account_original_recipients(
        *args,
        **kwargs
    )

    return filter_allowed_accounts(
        recipients
    )


# ==========================================
# VERIFY BEFORE DELIVERY
# ==========================================

def recipient_allowed(job):

    if not _account_original_allowed(job):
        return False

    telegram_id = job["telegram_id"]

    moodle_id = job.get("moodle_id")

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM users u

            WHERE u.telegram_id = %s

            AND (
                %s::BIGINT IS NULL
                OR u.moodle_id = %s
            )

            AND NOT EXISTS (

                SELECT 1

                FROM active_admin_blocks b

                WHERE b.telegram_id = u.telegram_id
            )

            AND NOT EXISTS (

                SELECT 1

                FROM active_account_restrictions r

                WHERE r.moodle_id = u.moodle_id

                AND (

                    r.scope = 'moodle'

                    OR (

                        r.scope = 'pair'

                        AND r.telegram_id = u.telegram_id
                    )
                )
            )
        """, (
            telegram_id,
            moodle_id,
            moodle_id
        ))

        return cur.fetchone() is not None
