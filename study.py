import time
import asyncio
import logging

from datetime import datetime

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database, get_student_stats

from moodle import (
    Moodle,
    MoodleError,
    SessionExpiredError
)

from notifications import classify_module

from interface import (
    render,
    loading,
    delete_input
)

from keyboards import back_button


# ==========================================
# AZHAR PLUS 2.0
# STUDY & FOCUS ENGINE
# ==========================================

logger = logging.getLogger(__name__)

PAGE_SIZE = 6
MAX_FOCUS_MINUTES = 180

_focus_worker_lock = asyncio.Lock()


# ==========================================
# INITIALIZATION
# ==========================================

def init_study():

    with database() as cur:

        cur.execute("""
            CREATE TABLE IF NOT EXISTS focus_timers (

                telegram_id BIGINT PRIMARY KEY
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,

                moodle_id BIGINT NOT NULL,

                course_id BIGINT,

                started_at BIGINT NOT NULL,

                ends_at BIGINT NOT NULL,

                duration_minutes INTEGER NOT NULL
                    CHECK (duration_minutes > 0)
            );

            CREATE INDEX IF NOT EXISTS
                idx_focus_timers_end

            ON focus_timers (ends_at);
        """)

    print(
        "Azhar Study initialized!",
        flush=True
    )


# ==========================================
# HELPERS
# ==========================================

def progress_bar(done, total):

    percent = (
        round(done / total * 100)
        if total else 0
    )

    percent = max(0, min(percent, 100))

    filled = percent // 10

    return (
        "█" * filled
        + "░" * (10 - filled)
        + f" {percent}%"
    )


def format_minutes(minutes):

    hours, minutes = divmod(
        int(minutes), 60
    )

    parts = []

    if hours:
        parts.append(f"{hours} ساعة")

    if minutes:
        parts.append(f"{minutes} دقيقة")

    return " و ".join(parts) or "0 دقيقة"


def format_remaining(seconds):

    seconds = max(0, int(seconds))

    hours, seconds = divmod(
        seconds, 3600
    )

    minutes, seconds = divmod(
        seconds, 60
    )

    return (
        f"{hours:02d}:"
        f"{minutes:02d}:"
        f"{seconds:02d}"
    )


def check_owner(cur, tg_id, moodle_id):

    cur.execute("""
        SELECT telegram_id
        FROM users

        WHERE telegram_id = %s

        AND moodle_id = %s

        FOR UPDATE
    """, (
        tg_id,
        moodle_id
    ))

    if not cur.fetchone():

        raise MoodleError(
            "تغير الحساب الجامعي. أعد فتح القائمة."
        )


# ==========================================
# MOODLE STUDY CONTENT
# ==========================================

def is_study_module(module):

    kind, _, _ = classify_module(
        module
    )

    return kind in (
        "lecture",
        "video",
        "pdf",
        "file",
        "link"
    )


def get_module_key(module):

    return str(
        module.get("module_key")
        or module["id"]
    )


def load_courses(user):

    with Moodle(user["token"]) as api:

        return api.courses(
            user["moodle_id"]
        )


def load_course(user, course_id):

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

        course = next(
            (
                item
                for item in courses
                if int(item["id"]) == course_id
            ),
            None
        )

        if not course:

            raise MoodleError(
                "هذه المادة غير متاحة لحسابك."
            )

        modules = api.get_modules(
            course_id
        )

        modules = [
            module
            for module in modules
            if is_study_module(module)
        ]

        unique = {}

        for module in modules:

            unique.setdefault(
                get_module_key(module),
                module
            )

        return course, list(unique.values())


# ==========================================
# PROGRESS DATABASE
# ==========================================

def get_progress(tg_id, course_id):

    with database() as cur:

        cur.execute("""
            SELECT module_key

            FROM study_progress

            WHERE telegram_id = %s

            AND course_id = %s

            AND completed = TRUE
        """, (
            tg_id,
            course_id
        ))

        return {
            row["module_key"]
            for row in cur.fetchall()
        }


def toggle_progress(
    tg_id,
    moodle_id,
    course_id,
    module_key
):

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            INSERT INTO study_progress (

                telegram_id,
                course_id,
                module_key,
                completed,
                updated_at

            )

            VALUES (%s, %s, %s, TRUE, %s)

            ON CONFLICT (
                telegram_id,
                course_id,
                module_key
            )

            DO UPDATE SET

                completed =
                    NOT study_progress.completed,

                updated_at =
                    EXCLUDED.updated_at

            RETURNING completed
        """, (
            tg_id,
            course_id,
            str(module_key),
            int(time.time())
        ))

        return cur.fetchone()["completed"]


# ==========================================
# STUDY MAIN MENU
# ==========================================

async def show_study_menu(
    context,
    tg_id
):

    await render(
        context,
        tg_id,
        (
            "📚 AZHAR STUDY\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "مرحباً بك في مركز الدراسة.\n\n"

            "تابع محاضراتك وإنجازك، "
            "ونظم وقتك الدراسي.\n\n"

            "كل خطوة صغيرة تقربك من هدفك."
        ),
        K([

            [
                B(
                    "📚 متابعة المحاضرات",
                    callback_data="st_courses"
                )
            ],

            [
                B(
                    "📋 المحتوى المتراكم",
                    callback_data="st_backlog"
                )
            ],

            [
                B(
                    "📊 إحصائياتي",
                    callback_data="analytics"
                ),

                B(
                    "🎯 وضع التركيز",
                    callback_data="focus"
                )
            ],

            back_button()
        ])
    )


# ==========================================
# COURSE SELECTION
# ==========================================

async def show_study_courses(
    context,
    tg_id,
    user,
    page=0
):

    await loading(
        context,
        tg_id,
        "جاري تحميل موادك"
    )

    courses = await asyncio.to_thread(
        load_courses,
        user
    )

    max_page = max(
        0,
        (len(courses) - 1) // PAGE_SIZE
    )

    page = min(
        max(0, page),
        max_page
    )

    start = page * PAGE_SIZE

    items = courses[
        start:start + PAGE_SIZE
    ]

    text = (
        "📚 متابعة المحاضرات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد المواد: {len(courses)}\n\n"

        "اختر المادة التي تريد "
        "متابعة تقدمك فيها.\n\n"

        f"الصفحة: {page + 1}/{max_page + 1}"
    )

    rows = []

    for course in items:

        rows.append([
            B(
                course["fullname"][:55],

                callback_data=(
                    f"progress_{course['id']}"
                )
            )
        ])

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",
                callback_data=(
                    f"st_courses_{page - 1}"
                )
            )
        )

    if page < max_page:

        nav.append(
            B(
                "التالي ▶",
                callback_data=(
                    f"st_courses_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend([
        [
            B(
                "↩ مركز الدراسة",
                callback_data="study"
            )
        ],

        back_button()
    ])

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# COURSE PROGRESS SCREEN
# ==========================================

async def show_course_progress(
    context,
    tg_id,
    user,
    course_id,
    page=0,
    loaded=None
):

    if loaded is None:

        await loading(
            context,
            tg_id,
            "جاري تحميل محتوى المادة"
        )

        loaded = await asyncio.to_thread(
            load_course,
            user,
            course_id
        )

    course, modules = loaded

    completed = await asyncio.to_thread(
        get_progress,
        tg_id,
        course_id
    )

    keys = {
        get_module_key(module)
        for module in modules
    }

    done = len(
        keys.intersection(completed)
    )

    total = len(modules)

    pending = total - done

    max_page = max(
        0,
        (total - 1) // PAGE_SIZE
    )

    page = min(
        max(0, page),
        max_page
    )

    start = page * PAGE_SIZE

    items = modules[
        start:start + PAGE_SIZE
    ]

    text = (
        "📊 تقدمك الدراسي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📚 {course['fullname'][:150]}\n\n"

        f"{progress_bar(done, total)}\n\n"

        f"📖 إجمالي المحتوى: {total}\n"

        f"✅ أنجزت: {done}\n"

        f"⏳ المتبقي: {pending}\n\n"

        "اضغط على حالة المحتوى "
        "لتحديده كمنجز أو غير منجز.\n\n"

        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    rows = []

    for index, module in enumerate(
        items,
        start=start + 1
    ):

        mid = int(module["id"])

        key = get_module_key(module)

        finished = key in completed

        _, icon, _ = classify_module(
            module
        )

        status = "✅" if finished else "⬜"

        name = str(
            module.get("name", "محتوى")
        )

        text += (
            f"{index}. {status} {icon} "
            f"{name[:100]}\n\n"
        )

        rows.append([

            B(
                f"{status} {name[:32]}",

                callback_data=(
                    f"st_toggle_{course_id}_"
                    f"{mid}_{page}"
                )
            ),

            B(
                "📂 فتح",

                callback_data=(
                    f"file_{course_id}_{mid}"
                )
            )
        ])

    if not items:

        text += (
            "لا يوجد محتوى دراسي متاح."
        )

    text += (
        f"\nالصفحة: {page + 1}/{max_page + 1}"
    )

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",

                callback_data=(
                    f"st_page_{course_id}_{page - 1}"
                )
            )
        )

    if page < max_page:

        nav.append(
            B(
                "التالي ▶",

                callback_data=(
                    f"st_page_{course_id}_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend([

        [
            B(
                "🔄 تحديث",
                callback_data=(
                    f"st_page_{course_id}_{page}"
                )
            )
        ],

        [
            B(
                "↩ المواد",
                callback_data="st_courses"
            )
        ],

        [
            B(
                "↩ تفاصيل المادة",
                callback_data=f"c_{course_id}"
            )
        ],

        back_button()
    ])

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# BACKLOG ANALYSIS
# ==========================================

def calculate_backlog(tg_id, user):

    results = []
    errors = 0

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

        for course in courses:

            cid = int(course["id"])

            try:

                modules = api.get_modules(cid)

                keys = {

                    get_module_key(module)

                    for module in modules

                    if is_study_module(module)
                }

                completed = get_progress(
                    tg_id,
                    cid
                )

                done = len(
                    keys.intersection(completed)
                )

                results.append({

                    "id": cid,

                    "name": course["fullname"],

                    "total": len(keys),

                    "completed": done,

                    "pending": len(keys) - done
                })

            except SessionExpiredError:
                raise

            except MoodleError:

                errors += 1

    results.sort(
        key=lambda item: item["pending"],
        reverse=True
    )

    return results, errors


async def show_backlog(
    context,
    tg_id,
    user,
    page=0
):

    await loading(
        context,
        tg_id,
        "جاري حساب المحتوى المتراكم"
    )

    results, errors = (
        await asyncio.to_thread(
            calculate_backlog,
            tg_id,
            user
        )
    )

    total = sum(
        item["total"]
        for item in results
    )

    done = sum(
        item["completed"]
        for item in results
    )

    max_page = max(
        0,
        (len(results) - 1) // PAGE_SIZE
    )

    page = min(
        max(page, 0),
        max_page
    )

    start = page * PAGE_SIZE

    text = (
        "📋 المحتوى المتراكم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{progress_bar(done, total)}\n\n"

        f"📚 إجمالي المحتوى: {total}\n"

        f"✅ المنجز: {done}\n"

        f"⏳ المتبقي: {total - done}\n\n"
    )

    rows = []

    for item in results[
        start:start + PAGE_SIZE
    ]:

        text += (
            f"📚 {item['name'][:100]}\n"

            f"{progress_bar(item['completed'], item['total'])}\n"

            f"المتبقي: {item['pending']}\n\n"
        )

        rows.append([
            B(
                item["name"][:40],

                callback_data=(
                    f"progress_{item['id']}"
                )
            )
        ])

    if errors:

        text += (
            f"⚠️ تعذر جلب {errors} مادة.\n"

            "الأرقام تشمل المواد "
            "التي تم تحميلها بنجاح فقط.\n\n"
        )

    nav = []

    if page > 0:

        nav.append(
            B(
                "◀ السابق",

                callback_data=(
                    f"st_backlog_{page - 1}"
                )
            )
        )

    if page < max_page:

        nav.append(
            B(
                "التالي ▶",

                callback_data=(
                    f"st_backlog_{page + 1}"
                )
            )
        )

    if nav:
        rows.append(nav)

    rows.extend([

        [
            B(
                "↩ مركز الدراسة",
                callback_data="study"
            )
        ],

        back_button()
    ])

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# PERSONAL ANALYTICS
# ==========================================

async def show_analytics(
    context,
    tg_id
):

    stats = await asyncio.to_thread(
        get_student_stats,
        tg_id
    )

    accuracy = stats["quiz_accuracy"]

    accuracy_text = (
        f"{accuracy}%"
        if accuracy is not None
        else "لا توجد اختبارات بعد"
    )

    text = (
        "📊 AZHAR ANALYTICS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "تقرير إنجازك الدراسي\n\n"

        f"✅ المحتوى المنجز:\n"
        f"{stats['completed_lectures']}\n\n"

        f"⏱ وقت الدراسة المسجل:\n"
        f"{format_minutes(stats['study_minutes'])}\n\n"

        f"🧠 الاختبارات التدريبية:\n"
        f"{stats['quiz_count']}\n\n"

        f"🎯 دقة إجاباتك:\n"
        f"{accuracy_text}\n\n"

        f"📋 المهام المتبقية:\n"
        f"{stats['pending_tasks']}\n\n"

        "━━━━━━━━━━━━━━━━━━\n"

        "استمر في الدراسة، "
        "كل إنجاز له قيمة."
    )

    await render(
        context,
        tg_id,
        text,
        K([

            [
                B(
                    "📚 تقدمي في المواد",
                    callback_data="st_courses"
                )
            ],

            [
                B(
                    "📋 المحتوى المتراكم",
                    callback_data="st_backlog"
                )
            ],

            [
                B(
                    "⏱ سجل الدراسة",
                    callback_data="focus_history"
                )
            ],

            [
                B(
                    "↩ مركز الدراسة",
                    callback_data="study"
                )
            ],

            back_button()
        ])
    )


# ==========================================
# FOCUS TIMER DATABASE
# ==========================================

def settle_locked(
    cur,
    tg_id,
    action="auto"
):

    cur.execute("""
        SELECT *
        FROM focus_timers

        WHERE telegram_id = %s

        FOR UPDATE
    """, (tg_id,))

    timer = cur.fetchone()

    if not timer:
        return None

    now = int(time.time())

    expired = (
        now >= timer["ends_at"]
    )

    if action == "auto" and not expired:
        return None

    if expired:

        minutes = timer[
            "duration_minutes"
        ]

        status = "completed"

    elif action == "finish":

        minutes = max(
            0,
            (now - timer["started_at"]) // 60
        )

        status = "finished"

    elif action == "cancel":

        minutes = 0

        status = "cancelled"

    else:
        return None

    if minutes > 0:

        cur.execute("""
            INSERT INTO study_sessions (

                telegram_id,
                course_id,
                duration_minutes,
                created_at

            )

            VALUES (%s, %s, %s, %s)
        """, (
            tg_id,
            timer["course_id"],
            minutes,
            min(now, timer["ends_at"])
        ))

    cur.execute("""
        DELETE FROM focus_timers

        WHERE telegram_id = %s
    """, (tg_id,))

    return {

        "minutes": minutes,

        "status": status
    }


def settle_focus(
    tg_id,
    moodle_id,
    action="auto"
):

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        return settle_locked(
            cur,
            tg_id,
            action
        )


def get_focus_timer(
    tg_id,
    moodle_id
):

    with database() as cur:

        cur.execute("""
            SELECT *
            FROM focus_timers

            WHERE telegram_id = %s

            AND moodle_id = %s
        """, (
            tg_id,
            moodle_id
        ))

        timer = cur.fetchone()

        return dict(timer) if timer else None


def start_focus(
    tg_id,
    moodle_id,
    minutes
):

    minutes = int(minutes)

    if not 1 <= minutes <= MAX_FOCUS_MINUTES:

        raise ValueError(
            "مدة جلسة التركيز غير صالحة."
        )

    now = int(time.time())

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        settle_locked(
            cur,
            tg_id,
            "auto"
        )

        cur.execute("""
            INSERT INTO focus_timers (

                telegram_id,
                moodle_id,
                started_at,
                ends_at,
                duration_minutes

            )

            VALUES (%s, %s, %s, %s, %s)

            ON CONFLICT (telegram_id)
            DO NOTHING

            RETURNING telegram_id
        """, (
            tg_id,
            moodle_id,
            now,
            now + minutes * 60,
            minutes
        ))

        return cur.fetchone() is not None


# ==========================================
# FOCUS INTERFACE
# ==========================================

async def show_focus(
    context,
    tg_id,
    user
):

    uid = user["moodle_id"]

    result = await asyncio.to_thread(
        settle_focus,
        tg_id,
        uid,
        "auto"
    )

    timer = await asyncio.to_thread(
        get_focus_timer,
        tg_id,
        uid
    )

    if timer:

        remaining = max(
            0,
            timer["ends_at"] - time.time()
        )

        text = (
            "🎯 AZHAR FOCUS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "🟢 جلسة تركيز نشطة\n\n"

            f"⏱ الوقت المتبقي:\n"
            f"{format_remaining(remaining)}\n\n"

            f"📚 مدة الجلسة:\n"
            f"{timer['duration_minutes']} دقيقة\n\n"

            "ركز في دراستك، "
            "ولا تشتت انتباهك."
        )

        keyboard = K([

            [
                B(
                    "🔄 تحديث الوقت",
                    callback_data="focus"
                )
            ],

            [
                B(
                    "✅ إنهاء وحفظ الوقت",
                    callback_data="focus_finish"
                )
            ],

            [
                B(
                    "❌ إلغاء الجلسة",
                    callback_data="focus_cancel_ask"
                )
            ],

            back_button()
        ])

    else:

        text = (
            "🎯 AZHAR FOCUS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "وقت التركيز والدراسة.\n\n"

            "اختر مدة الجلسة التي تناسبك.\n\n"

            "يمكنك مغادرة البوت، "
            "وسيظل موعد انتهاء الجلسة محفوظاً."
        )

        if result:

            text += (
                "\n\n✅ انتهت جلستك السابقة "
                "وتم تسجيل وقتها."
            )

        keyboard = K([

            [
                B(
                    "⏱ 25 دقيقة",
                    callback_data="focus_25"
                ),

                B(
                    "⏱ 50 دقيقة",
                    callback_data="focus_50"
                )
            ],

            [
                B(
                    "⏱ 90 دقيقة",
                    callback_data="focus_90"
                ),

                B(
                    "⚙️ مدة مخصصة",
                    callback_data="focus_custom"
                )
            ],

            [
                B(
                    "📊 سجل جلساتي",
                    callback_data="focus_history"
                )
            ],

            [
                B(
                    "↩ مركز الدراسة",
                    callback_data="study"
                )
            ],

            back_button()
        ])

    await render(
        context,
        tg_id,
        text,
        keyboard
    )


# ==========================================
# FINISH OR CANCEL FOCUS
# ==========================================

async def finish_focus(
    context,
    tg_id,
    user,
    action
):

    result = await asyncio.to_thread(

        settle_focus,

        tg_id,

        user["moodle_id"],

        action
    )

    if not result:

        text = (
            "لا توجد جلسة تركيز نشطة."
        )

    elif result["status"] == "cancelled":

        text = (
            "❌ تم إلغاء جلسة التركيز.\n\n"

            "لم يتم احتساب وقتها."
        )

    else:

        text = (
            "🎉 أحسنت!\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "تم إنهاء جلسة التركيز.\n\n"

            f"⏱ الوقت المسجل: "
            f"{format_minutes(result['minutes'])}\n\n"

            "خذ استراحة قصيرة، "
            "ثم أكمل دراستك."
        )

    await render(
        context,
        tg_id,
        text,
        K([

            [
                B(
                    "🎯 جلسة جديدة",
                    callback_data="focus"
                )
            ],

            [
                B(
                    "📊 إحصائياتي",
                    callback_data="analytics"
                )
            ],

            back_button()
        ])
    )


# ==========================================
# FOCUS HISTORY
# ==========================================

def get_focus_history(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT
                duration_minutes,
                created_at

            FROM study_sessions

            WHERE telegram_id = %s

            ORDER BY created_at DESC, id DESC

            LIMIT 10
        """, (tg_id,))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


async def show_focus_history(
    context,
    tg_id
):

    history = await asyncio.to_thread(
        get_focus_history,
        tg_id
    )

    text = (
        "⏱ سجل جلسات الدراسة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    if not history:

        text += (
            "لا توجد جلسات مسجلة بعد."
        )

    for index, session in enumerate(
        history,
        1
    ):

        date = datetime.fromtimestamp(
            session["created_at"],
            Config.TIMEZONE
        )

        text += (
            f"{index}. 🎯 جلسة دراسة\n"

            f"⏱ {format_minutes(session['duration_minutes'])}\n"

            f"📅 {date:%d/%m/%Y - %H:%M}\n\n"
        )

    await render(
        context,
        tg_id,
        text,
        K([

            [
                B(
                    "🎯 وضع التركيز",
                    callback_data="focus"
                )
            ],

            back_button()
        ])
    )


# ==========================================
# AUTOMATIC TIMER COMPLETION
# ==========================================

def get_due_timers():

    with database() as cur:

        cur.execute("""
            SELECT
                telegram_id,
                moodle_id

            FROM focus_timers

            WHERE ends_at <= %s

            ORDER BY ends_at

            LIMIT 100
        """, (int(time.time()),))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def can_notify_focus(tg_id, moodle_id):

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

                WHERE b.telegram_id =
                    u.telegram_id
            )
        """, (
            tg_id,
            moodle_id
        ))

        return cur.fetchone() is not None


async def focus_worker(context):

    if _focus_worker_lock.locked():
        return

    async with _focus_worker_lock:

        timers = await asyncio.to_thread(
            get_due_timers
        )

        for timer in timers:

            tg_id = timer["telegram_id"]

            uid = timer["moodle_id"]

            try:

                result = await asyncio.to_thread(

                    settle_focus,

                    tg_id,

                    uid,

                    "auto"
                )

                if not result:
                    continue

                allowed = await asyncio.to_thread(

                    can_notify_focus,

                    tg_id,

                    uid
                )

                if not allowed:
                    continue

                await context.bot.send_message(

                    chat_id=tg_id,

                    text=(

                        "🎉 AZHAR FOCUS\n"
                        "━━━━━━━━━━━━━━━━━━\n\n"

                        "أحسنت! انتهت جلسة التركيز.\n\n"

                        f"⏱ تم تسجيل "
                        f"{result['minutes']} دقيقة "
                        "في إحصائياتك.\n\n"

                        "حان وقت الاستراحة."
                    ),

                    reply_markup=K([

                        [
                            B(
                                "📊 إحصائياتي",
                                callback_data="analytics"
                            )
                        ],

                        [
                            B(
                                "🎯 جلسة جديدة",
                                callback_data="focus"
                            )
                        ]
                    ])
                )

            except TelegramError:

                logger.warning(
                    "Focus notification failed"
                )

            except Exception as error:

                logger.warning(
                    "Focus worker: %s",
                    type(error).__name__
                )


# ==========================================
# STUDY CALLBACK HANDLER
# ==========================================

async def handle_study_callback(
    update,
    context,
    user
):

    query = update.callback_query

    if not query:
        return False

    data = query.data or ""

    recognized = (

        data in (
            "study",
            "analytics",
            "focus"
        )

        or data.startswith((
            "st_",
            "progress_",
            "focus_"
        ))
    )

    if not recognized:
        return False

    if (
        not update.effective_chat

        or update.effective_chat.type
            != "private"
    ):

        await query.answer(
            "استخدم المحادثة الخاصة.",
            show_alert=True
        )

        return True

    await query.answer()

    tg_id = update.effective_user.id

    if not user:

        await render(
            context,
            tg_id,
            "🔗 اربط حسابك الجامعي أولاً.",
            K([back_button()])
        )

        return True

    context.user_data.pop(
        "study_step",
        None
    )

    if data == "study":

        await show_study_menu(
            context,
            tg_id
        )

    elif data == "analytics":

        await show_analytics(
            context,
            tg_id
        )

    elif data == "st_courses":

        await show_study_courses(
            context,
            tg_id,
            user
        )

    elif data.startswith("st_courses_"):

        page = int(
            data.removeprefix("st_courses_")
        )

        await show_study_courses(
            context,
            tg_id,
            user,
            page
        )

    elif data.startswith("progress_"):

        cid = int(
            data.removeprefix("progress_")
        )

        await show_course_progress(
            context,
            tg_id,
            user,
            cid
        )

    elif data.startswith("st_page_"):

        cid, page = map(

            int,

            data.removeprefix(
                "st_page_"
            ).split("_")
        )

        await show_course_progress(
            context,
            tg_id,
            user,
            cid,
            page
        )

    elif data.startswith("st_toggle_"):

        cid, mid, page = map(

            int,

            data.removeprefix(
                "st_toggle_"
            ).split("_")
        )

        loaded = await asyncio.to_thread(
            load_course,
            user,
            cid
        )

        _, modules = loaded

        module = next(
            (
                item
                for item in modules
                if int(item["id"]) == mid
            ),
            None
        )

        if not module:

            raise MoodleError(
                "هذا المحتوى غير متاح."
            )

        await asyncio.to_thread(

            toggle_progress,

            tg_id,

            user["moodle_id"],

            cid,

            get_module_key(module)
        )

        await show_course_progress(
            context,
            tg_id,
            user,
            cid,
            page,
            loaded
        )

    elif data == "st_backlog":

        await show_backlog(
            context,
            tg_id,
            user
        )

    elif data.startswith("st_backlog_"):

        page = int(
            data.removeprefix("st_backlog_")
        )

        await show_backlog(
            context,
            tg_id,
            user,
            page
        )

    elif data == "focus":

        await show_focus(
            context,
            tg_id,
            user
        )

    elif data == "focus_custom":

        context.user_data[
            "study_step"
        ] = "focus_duration"

        await render(
            context,
            tg_id,
            (
                "⏱ مدة جلسة التركيز\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أرسل عدد الدقائق المطلوبة.\n\n"

                "من 1 إلى 180 دقيقة.\n\n"

                "مثال: 45"
            ),
            K([[
                B(
                    "↩ العودة",
                    callback_data="focus"
                )
            ]])
        )

    elif data == "focus_history":

        await show_focus_history(
            context,
            tg_id
        )

    elif data == "focus_finish":

        await finish_focus(
            context,
            tg_id,
            user,
            "finish"
        )

    elif data == "focus_cancel_ask":

        await render(
            context,
            tg_id,
            (
                "⚠️ إلغاء جلسة التركيز\n\n"

                "هل تريد إلغاء الجلسة "
                "دون تسجيل الوقت الحالي؟"
            ),
            K([

                [
                    B(
                        "❌ تأكيد الإلغاء",
                        callback_data="focus_cancel"
                    )
                ],

                [
                    B(
                        "↩ العودة للجلسة",
                        callback_data="focus"
                    )
                ]
            ])
        )

    elif data == "focus_cancel":

        await finish_focus(
            context,
            tg_id,
            user,
            "cancel"
        )

    elif data in (
        "focus_25",
        "focus_50",
        "focus_90"
    ):

        minutes = int(
            data.removeprefix("focus_")
        )

        await asyncio.to_thread(

            start_focus,

            tg_id,

            user["moodle_id"],

            minutes
        )

        await show_focus(
            context,
            tg_id,
            user
        )

    else:

        await show_study_menu(
            context,
            tg_id
        )

    return True


# ==========================================
# CUSTOM FOCUS DURATION
# ==========================================

async def handle_study_message(
    update,
    context,
    user
):

    if context.user_data.get(
        "study_step"
    ) != "focus_duration":

        return False

    if (

        not user

        or not update.message

        or not update.effective_chat

        or update.effective_chat.type
            != "private"
    ):

        return False

    tg_id = update.effective_user.id

    text = (
        update.message.text or ""
    ).strip()

    valid = (

        text.isdecimal()

        and len(text) <= 3

        and 1 <= int(text)
            <= MAX_FOCUS_MINUTES
    )

    if not valid:

        await render(
            context,
            tg_id,
            (
                "⚠️ مدة غير صالحة.\n\n"

                "أرسل عدداً من "
                "1 إلى 180 دقيقة."
            ),
            K([[
                B(
                    "↩ العودة",
                    callback_data="focus"
                )
            ]])
        )

        return True

    minutes = int(text)

    await delete_input(
        update,
        context
    )

    await asyncio.to_thread(

        start_focus,

        tg_id,

        user["moodle_id"],

        minutes
    )

    context.user_data.pop(
        "study_step",
        None
    )

    await show_focus(
        context,
        tg_id,
        user
    )

    return True
