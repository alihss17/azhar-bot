import time
import asyncio
import logging

from datetime import datetime

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import Forbidden, RetryAfter

from config import Config

from database import (
    database,
    get_user,
    get_subscribers,
    save_notification,
    reminder_sent,
    save_reminder
)

from moodle import (
    Moodle,
    MoodleError,
    SessionExpiredError
)

from keyboards import (
    back_button,
    session_expired_kb
)


# ==========================================
# AZHAR PLUS 2.0
# AZHAR RADAR ENGINE
# ==========================================

logger = logging.getLogger(__name__)

_scan_lock = asyncio.Lock()

MAX_ALERTS_PER_SCAN = 8


# ==========================================
# DATABASE INITIALIZATION
# ==========================================

def init_notifications():

    with database() as cur:

        cur.execute("""
            CREATE TABLE IF NOT EXISTS radar_state (
                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,

                scope TEXT NOT NULL,

                created_at BIGINT NOT NULL,

                PRIMARY KEY (
                    telegram_id,
                    scope
                )
            );
        """)

    print(
        "Azhar Radar initialized!",
        flush=True
    )


# ==========================================
# HELPERS
# ==========================================

def format_date(timestamp):

    if not timestamp:
        return "غير معروف"

    try:

        return datetime.fromtimestamp(
            int(timestamp),
            Config.TIMEZONE
        ).strftime(
            "%d/%m/%Y - %I:%M %p"
        ).replace(
            "AM", "ص"
        ).replace(
            "PM", "م"
        )

    except (ValueError, TypeError, OSError):

        return "غير معروف"


def current_time():

    return datetime.now(
        Config.TIMEZONE
    ).strftime(
        "%d/%m/%Y - %I:%M %p"
    ).replace(
        "AM", "ص"
    ).replace(
        "PM", "م"
    )


def remaining_time(deadline):

    seconds = max(
        0,
        int(deadline - time.time())
    )

    days, seconds = divmod(
        seconds, 86400
    )

    hours, seconds = divmod(
        seconds, 3600
    )

    minutes = seconds // 60

    parts = []

    if days:
        parts.append(f"{days} يوم")

    if hours:
        parts.append(f"{hours} ساعة")

    if minutes:
        parts.append(f"{minutes} دقيقة")

    return " و ".join(parts) or "أقل من دقيقة"


def short_text(value, limit=180):

    return str(
        value or ""
    ).strip()[:limit]


def module_key(module):

    url = module.get("url")

    if url:
        return str(url)

    mid = module.get("id")

    if mid:
        return f"module:{mid}"

    return ""


# ==========================================
# MODULE CLASSIFICATION
# ==========================================

def classify_module(module):

    modname = str(
        module.get("modname") or ""
    ).lower()

    filename = str(
        module.get("filename") or ""
    ).lower()

    mimetype = str(
        module.get("mimetype") or ""
    ).lower()

    name = str(
        module.get("name") or ""
    ).lower()

    url = str(
        module.get("url") or ""
    ).lower()

    if modname == "assign":

        return "assign", "📝", "واجب"

    if modname == "quiz":

        return "quiz", "⏱", "اختبار"

    if modname == "forum":

        if any(
            word in name
            for word in (
                "announcement",
                "news",
                "إعلان",
                "إعلانات",
                "أخبار"
            )
        ):

            return (
                "announcement",
                "📢",
                "قسم إعلانات"
            )

        return "forum", "💬", "منتدى"

    if modname == "label":

        return "post", "📌", "منشور"

    if (
        "video" in mimetype
        or filename.endswith((
            ".mp4",
            ".mov",
            ".webm",
            ".mkv",
            ".avi"
        ))
        or any(
            x in url
            for x in (
                "youtube.com",
                "youtu.be",
                "vimeo.com"
            )
        )
    ):

        return "video", "🎥", "فيديو"

    if (
        "pdf" in mimetype
        or filename.endswith(".pdf")
        or name.endswith(".pdf")
    ):

        return "pdf", "📄", "ملف PDF"

    if modname in (
        "resource",
        "folder"
    ):

        return "file", "📎", "ملف"

    if modname in (
        "page",
        "book"
    ):

        return "lecture", "📖", "محاضرة"

    if modname == "url":

        return "link", "🔗", "رابط"

    return "other", "📚", "محتوى"


# ==========================================
# ACCOUNT VALIDATION
# ==========================================

def is_current_user(tg_id, moodle_id):
    with database() as cur:
        cur.execute("""
            SELECT 1
            FROM users u
            WHERE u.telegram_id = %s
            AND u.moodle_id = %s
            AND u.notifications = 1
            AND NOT EXISTS (
                SELECT 1
                FROM active_admin_blocks b
                WHERE b.telegram_id = u.telegram_id
            )
        """, (tg_id, moodle_id))

        return cur.fetchone() is not None 


# ==========================================
# RADAR STATE
# ==========================================

def has_state(tg_id, scope):

    with database() as cur:

        cur.execute("""
            SELECT 1
            FROM radar_state

            WHERE telegram_id = %s
            AND scope = %s
        """, (
            tg_id,
            scope
        ))

        return cur.fetchone() is not None


def set_state(tg_id, scope):

    with database() as cur:

        cur.execute("""
            INSERT INTO radar_state (
                telegram_id,
                scope,
                created_at
            )

            SELECT telegram_id, %s, %s
            FROM users
            WHERE telegram_id = %s

            ON CONFLICT DO NOTHING
        """, (
            scope,
            int(time.time()),
            tg_id
        ))


def clear_state(tg_id, scope):

    with database() as cur:

        cur.execute("""
            DELETE FROM radar_state

            WHERE telegram_id = %s
            AND scope = %s
        """, (
            tg_id,
            scope
        ))


# ==========================================
# COURSE TRACKING
# ==========================================

def get_seen_modules(tg_id, course_id):

    with database() as cur:

        cur.execute("""
            SELECT module_url
            FROM seen_lectures

            WHERE telegram_id = %s
            AND course_id = %s
        """, (
            tg_id,
            course_id
        ))

        return {
            row["module_url"]
            for row in cur.fetchall()
        }


def mark_module_seen(
    tg_id,
    moodle_id,
    course_id,
    key
):

    with database() as cur:

        cur.execute("""
            SELECT 1 FROM users
            WHERE telegram_id = %s
            AND moodle_id = %s
            FOR UPDATE
        """, (
            tg_id,
            moodle_id
        ))

        if not cur.fetchone():
            return

        cur.execute("""
            INSERT INTO seen_lectures (
                telegram_id,
                course_id,
                module_url
            )

            VALUES (%s, %s, %s)

            ON CONFLICT DO NOTHING
        """, (
            tg_id,
            course_id,
            key
        ))


def initialize_course(
    tg_id,
    moodle_id,
    course_id,
    modules
):

    with database() as cur:

        cur.execute("""
            SELECT 1 FROM users
            WHERE telegram_id = %s
            AND moodle_id = %s
            FOR UPDATE
        """, (
            tg_id,
            moodle_id
        ))

        if not cur.fetchone():
            return

        rows = []

        for module in modules:

            key = module_key(module)

            if key:

                rows.append((
                    tg_id,
                    course_id,
                    key
                ))

        if rows:

            cur.executemany("""
                INSERT INTO seen_lectures (
                    telegram_id,
                    course_id,
                    module_url
                )

                VALUES (%s, %s, %s)

                ON CONFLICT DO NOTHING
            """, rows)

        cur.execute("""
            INSERT INTO radar_state (
                telegram_id,
                scope,
                created_at
            )

            VALUES (%s, %s, %s)

            ON CONFLICT DO NOTHING
        """, (
            tg_id,
            f"course:{course_id}",
            int(time.time())
        ))


# ==========================================
# SEND NOTIFICATION
# ==========================================

async def send_alert(
    context,
    tg_id,
    moodle_id,
    text,
    keyboard=None
):

    allowed = await asyncio.to_thread(
        is_current_user,
        tg_id,
        moodle_id
    )

    if not allowed:
        return False

    await context.bot.send_message(
        chat_id=tg_id,
        text=text,
        reply_markup=keyboard
    )

    return True


async def record_history(
    tg_id,
    title,
    body
):

    try:

        await asyncio.to_thread(
            save_notification,
            tg_id,
            title,
            body
        )

    except Exception as error:

        logger.warning(
            "Radar history error: %s",
            type(error).__name__
        )


# ==========================================
# SESSION EXPIRATION ALERT
# ==========================================

async def notify_expired(
    context,
    tg_id,
    moodle_id
):

    already = await asyncio.to_thread(
        has_state,
        tg_id,
        "session_expired"
    )

    if already:
        return

    text = (
        "⚠️ AZHAR RADAR\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "انتهت جلسة حسابك الجامعي.\n\n"
        "🔒 تعذر الوصول إلى مودل "
        "باستخدام الجلسة الحالية.\n\n"
        "أعد ربط حسابك حتى تستمر "
        "متابعة المحاضرات والواجبات "
        "والإشعارات.\n\n"
        "بيانات تقدمك الدراسي "
        "ستبقى محفوظة عند ربط نفس الحساب."
    )

    sent = await send_alert(
        context,
        tg_id,
        moodle_id,
        text,
        session_expired_kb()
    )

    if sent:

        await asyncio.to_thread(
            set_state,
            tg_id,
            "session_expired"
        )

        await record_history(
            tg_id,
            "انتهت جلسة مودل",
            "يجب إعادة ربط الحساب."
        )


# ==========================================
# SMART DEADLINE WINDOWS
# ==========================================

def deadline_window(deadline):

    remaining = deadline - time.time()

    if remaining <= 0:
        return None

    if remaining <= 3600:
        return 1

    if remaining <= 21600:
        return 6

    if remaining <= 86400:
        return 24

    return None


def deadline_priority(window):

    if window == 1:
        return "🚨 تذكير عاجل"

    if window == 6:
        return "⚠️ الموعد يقترب"

    return "🔔 تذكير بالمواعيد"


# ==========================================
# DEADLINE NOTIFICATIONS
# ==========================================

async def scan_deadlines(
    context,
    tg_id,
    moodle_id,
    api,
    budget
):

    events = await asyncio.to_thread(
        api.events,
        moodle_id
    )

    sent_count = 0

    events = sorted(
        events,
        key=lambda event: event["deadline"]
    )

    for event in events:

        if sent_count >= budget:
            break

        deadline = int(
            event["deadline"]
        )

        window = deadline_window(
            deadline
        )

        if window is None:
            continue

        reminder_id = (
            f"{event['id']}:v2:{window}h"
        )

        already = await asyncio.to_thread(
            reminder_sent,
            tg_id,
            reminder_id,
            deadline
        )

        if already:
            continue

        # Respect previous V1 24-hour reminders

        if window == 24:

            old_sent = await asyncio.to_thread(
                reminder_sent,
                tg_id,
                event["id"],
                deadline
            )

            if old_sent:
                continue

        if event.get("assign_id"):

            try:

                status = await asyncio.to_thread(
                    api.submission,
                    event["assign_id"],
                    moodle_id
                )

                if status == "submitted":
                    continue

            except SessionExpiredError:
                raise

            except MoodleError:
                pass

        title = deadline_priority(
            window
        )

        name = short_text(
            event.get("name")
        )

        course = short_text(
            event.get("course")
        )

        event_type = short_text(
            event.get("type")
        )

        text = (
            f"{title} | AZHAR RADAR\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"📌 {event_type}\n\n"
            f"📝 {name}\n\n"
            f"📚 المادة: {course}\n\n"
            f"📅 الموعد:\n"
            f"{format_date(deadline)}\n\n"
            f"⏳ المتبقي:\n"
            f"{remaining_time(deadline)}\n\n"
            f"🕐 وقت الإشعار:\n"
            f"{current_time()}"
        )

        rows = []

        if event.get("assign_id"):

            rows.append([
                B(
                    "📝 فتح الواجب",
                    callback_data=(
                        f"a_{event['assign_id']}"
                    )
                )
            ])

        if event.get("course_id"):

            rows.append([
                B(
                    "📚 فتح المادة",
                    callback_data=(
                        f"c_{event['course_id']}"
                    )
                )
            ])

        rows.append(back_button())

        sent = await send_alert(
            context,
            tg_id,
            moodle_id,
            text,
            K(rows)
        )

        if not sent:
            break

        await asyncio.to_thread(
            save_reminder,
            tg_id,
            reminder_id,
            deadline
        )

        await record_history(
            tg_id,
            title,
            f"{name} - {course}"
        )

        sent_count += 1

        await asyncio.sleep(1.1)

    return sent_count


# ==========================================
# NEW CONTENT DETECTION
# ==========================================

async def scan_course(
    context,
    tg_id,
    moodle_id,
    api,
    course,
    budget
):

    cid = int(course["id"])

    cname = short_text(
        course.get("fullname")
    )

    modules = await asyncio.to_thread(
        api.get_modules,
        cid
    )

    initialized = await asyncio.to_thread(
        has_state,
        tg_id,
        f"course:{cid}"
    )

    # First synchronization:
    # Do not send alerts for old content.

    if not initialized:

        await asyncio.to_thread(
            initialize_course,
            tg_id,
            moodle_id,
            cid,
            modules
        )

        return 0

    seen = await asyncio.to_thread(
        get_seen_modules,
        tg_id,
        cid
    )

    sent_count = 0

    for module in modules:

        key = module_key(module)

        if not key or key in seen:
            continue

        mod_type, icon, label = (
            classify_module(module)
        )

        # Preserve the original preference:
        # No ordinary file or PDF notifications.

        if mod_type in (
            "pdf",
            "file",
            "other"
        ):

            await asyncio.to_thread(
                mark_module_seen,
                tg_id,
                moodle_id,
                cid,
                key
            )

            seen.add(key)
            continue

        if sent_count >= budget:
            break

        name = short_text(
            module.get("name")
        ) or "بدون اسم"

        section = short_text(
            module.get("section")
        )

        text = (
            "🔔 AZHAR RADAR\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"{icon} محتوى جديد: {label}\n\n"
            f"📚 المادة:\n{cname}\n\n"
            f"📌 الاسم:\n{name}\n\n"
        )

        if section:

            text += (
                f"📁 القسم:\n"
                f"{section}\n\n"
            )

        text += (
            "🕐 وقت اكتشاف المحتوى:\n"
            f"{current_time()}\n\n"
            "✨ تابع المحتوى من الأزرار التالية."
        )

        rows = []

        if module.get("id"):

            rows.append([
                B(
                    f"{icon} فتح المحتوى",
                    callback_data=(
                        f"file_{cid}_{module['id']}"
                    )
                )
            ])

        rows.append([
            B(
                "📚 فتح المادة",
                callback_data=f"c_{cid}"
            )
        ])

        rows.append(back_button())

        sent = await send_alert(
            context,
            tg_id,
            moodle_id,
            text,
            K(rows)
        )

        if not sent:
            break

        await asyncio.to_thread(
            mark_module_seen,
            tg_id,
            moodle_id,
            cid,
            key
        )

        seen.add(key)

        await record_history(
            tg_id,
            f"محتوى جديد: {label}",
            f"{cname} - {name}"
        )

        sent_count += 1

        await asyncio.sleep(1.1)

    return sent_count


# ==========================================
# STUDENT SYNCHRONIZATION
# ==========================================

async def scan_student(context, tg_id):

    user = await asyncio.to_thread(
        get_user,
        tg_id
    )

    if not user:
        return

    if not user.get("notifications"):
        return

    moodle_id = user["moodle_id"]

    api = Moodle(
        user["token"]
    )

    try:

        courses = await asyncio.to_thread(
            api.courses,
            moodle_id
        )

        remaining_budget = (
            MAX_ALERTS_PER_SCAN
        )

        sync_success = True

        # Deadlines have higher priority.

        try:

            count = await scan_deadlines(
                context,
                tg_id,
                moodle_id,
                api,
                remaining_budget
            )

            remaining_budget -= count

        except SessionExpiredError:
            raise

        except MoodleError:

            sync_success = False

        # Detect new content.

        for course in courses:

            if remaining_budget <= 0:
                break

            try:

                count = await scan_course(
                    context,
                    tg_id,
                    moodle_id,
                    api,
                    course,
                    remaining_budget
                )

                remaining_budget -= count

            except SessionExpiredError:
                raise

            except MoodleError:

                sync_success = False

                logger.warning(
                    "Radar course sync failed"
                )

        # Reset the expired-session alert
        # only after a successful sync.

        if sync_success:

            await asyncio.to_thread(
                clear_state,
                tg_id,
                "session_expired"
            )

    except SessionExpiredError:

        await notify_expired(
            context,
            tg_id,
            moodle_id
        )

    finally:

        await asyncio.to_thread(
            api.close
        )


# ==========================================
# MAIN RADAR JOB
# ==========================================

async def check_reminders(context):

    # Prevent overlapping scans.

    if _scan_lock.locked():
        return

    async with _scan_lock:

        started = time.monotonic()

        try:

            subscribers = (
                await asyncio.to_thread(
                    get_subscribers
                )
            )

        except Exception as error:

            logger.warning(
                "Radar subscriber error: %s",
                type(error).__name__
            )

            return

        checked = 0
        failed = 0

        for tg_id in subscribers:

            try:

                await scan_student(
                    context,
                    tg_id
                )

                checked += 1

            except Forbidden:

                # Student blocked the bot.

                failed += 1

            except RetryAfter:

                # Stop the current scan when
                # Telegram requests rate limiting.

                logger.warning(
                    "Radar rate limit reached"
                )

                break

            except Exception as error:

                failed += 1

                logger.warning(
                    "Radar student error: %s",
                    type(error).__name__
                )

            await asyncio.sleep(0.3)

        elapsed = round(
            time.monotonic() - started,
            2
        )

        print(
            "Azhar Radar | "
            f"Checked: {checked} | "
            f"Failed: {failed} | "
            f"Time: {elapsed}s",
            flush=True
  )
        # ==========================================
# ADVANCED NOTIFICATION SECURITY
# ==========================================

def is_current_user(tg_id, moodle_id):

    with database() as cur:

        cur.execute("""
            SELECT 1
            FROM users u

            WHERE u.telegram_id = %s

            AND u.moodle_id = %s

            AND u.notifications = 1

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
            tg_id,
            moodle_id
        ))

        return cur.fetchone() is not None
