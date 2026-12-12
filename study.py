import time
import asyncio
import logging

from datetime import datetime, timedelta, time as dt_time

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import TelegramError

from config import Config
from database import database, get_student_stats
from moodle import Moodle, MoodleError, SessionExpiredError
from notifications import classify_module

from interface import (
    render,
    loading,
    delete_input,
    send_independent_message
)

from keyboards import back_button


# ==========================================
# AZHAR PLUS 2.1
# STUDY ENGINE
# ==========================================

logger = logging.getLogger(__name__)

PAGE_SIZE = 6
MAX_FOCUS_MINUTES = 180
MAX_TASKS = 1000
MAX_CARDS = 2000
AUTO_PREFIX = "azhar:auto:"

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
        "Azhar Plus 2.1 Study initialized!",
        flush=True
    )


# ==========================================
# HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function, *args
    )


def btn(label, data):

    return B(
        label,
        callback_data=data
    )


def short(value, limit=120):

    return str(value or "").strip()[:limit]


def now_ts():

    return int(time.time())


def local_now():

    return datetime.now(Config.TIMEZONE)


def format_date(timestamp):

    if not timestamp:
        return "غير مجدولة"

    return datetime.fromtimestamp(
        int(timestamp),
        Config.TIMEZONE
    ).strftime("%d/%m/%Y - %H:%M")


def progress_bar(done, total):

    percent = round(
        done / total * 100
    ) if total else 0

    percent = max(
        0, min(100, percent)
    )

    filled = percent // 10

    return (
        "█" * filled
        + "░" * (10 - filled)
        + f" {percent}%"
    )


def format_minutes(minutes):

    hours, minutes = divmod(
        int(minutes or 0), 60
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

    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def study_back():

    return [
        [
            btn(
                "↩ مركز الدراسة",
                "study"
            )
        ],
        back_button()
    ]


def planner_back():

    return [
        [
            btn(
                "↩ المخطط الدراسي",
                "st_planner"
            )
        ],
        *study_back()
    ]


def cards_back():

    return [
        [
            btn(
                "↩ البطاقات التعليمية",
                "st_cards"
            )
        ],
        *study_back()
    ]


def paginate(items, page):

    maximum = max(
        0,
        (len(items) - 1) // PAGE_SIZE
    )

    page = min(
        max(0, int(page)),
        maximum
    )

    start = page * PAGE_SIZE

    return (
        items[start:start + PAGE_SIZE],
        page,
        maximum
    )


def navigation(page, maximum, prefix):

    row = []

    if page > 0:

        row.append(
            btn(
                "◀ السابق",
                f"{prefix}{page - 1}"
            )
        )

    if page < maximum:

        row.append(
            btn(
                "التالي ▶",
                f"{prefix}{page + 1}"
            )
        )

    return [row] if row else []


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


def set_step(context, user, mode, **kwargs):

    context.user_data["study_step"] = {
        "mode": mode,
        "moodle_id": user["moodle_id"],
        **kwargs
    }


def clear_step(context):

    context.user_data.pop(
        "study_step",
        None
    )


# ==========================================
# MOODLE STUDY CONTENT
# ==========================================

def is_study_module(module):

    kind, _, _ = classify_module(module)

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

    course_id = int(course_id)

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

        course = next(
            (
                item for item in courses
                if int(item["id"]) == course_id
            ),
            None
        )

        if not course:

            raise MoodleError(
                "هذه المادة غير متاحة لحسابك."
            )

        unique = {}

        for module in api.get_modules(course_id):

            if is_study_module(module):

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
                    NOT COALESCE(study_progress.completed, FALSE),

                updated_at =
                    EXCLUDED.updated_at

            RETURNING completed
        """, (
            tg_id,
            course_id,
            str(module_key),
            now_ts()
        ))

        return cur.fetchone()["completed"]


# ==========================================
# STUDY MAIN MENU
# ==========================================

async def show_study_menu(context, tg_id):

    stats = await bg(
        get_student_stats,
        tg_id
    )

    text = (
        "📚 AZHAR STUDY\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "مركز الدراسة وتنظيم الوقت\n\n"

        f"✅ المحتوى المنجز: "
        f"{stats['completed_lectures']}\n"

        f"📋 المهام المتبقية: "
        f"{stats['pending_tasks']}\n"

        f"⏱ وقت الدراسة: "
        f"{format_minutes(stats['study_minutes'])}\n\n"

        "اختر الخدمة المطلوبة."
    )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "📚 متابعة المحاضرات",
                    "st_courses"
                )
            ],
            [
                btn(
                    "📋 المحتوى المتراكم",
                    "st_backlog"
                )
            ],
            [
                btn(
                    "🗓 المخطط الدراسي",
                    "st_planner"
                ),
                btn(
                    "🧠 بطاقات المراجعة",
                    "st_cards"
                )
            ],
            [
                btn(
                    "📊 إحصائياتي",
                    "analytics"
                ),
                btn(
                    "🎯 وضع التركيز",
                    "focus"
                )
            ],
            [
                btn(
                    "📝 نتائج اختباراتي",
                    "st_results_0"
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

    courses = await bg(
        load_courses,
        user
    )

    items, page, maximum = paginate(
        courses,
        page
    )

    text = (
        "📚 متابعة المحاضرات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد المواد: {len(courses)}\n\n"

        "اختر المادة لمتابعة تقدمك.\n\n"

        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    rows = []

    for course in items:

        rows.append([
            btn(
                short(course["fullname"], 55),
                f"progress_{course['id']}"
            )
        ])

    if not courses:
        text += "\n\nلا توجد مواد متاحة."

    rows.extend(
        navigation(
            page,
            maximum,
            "st_courses_"
        )
    )

    rows.extend(study_back())

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# COURSE PROGRESS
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

        loaded = await bg(
            load_course,
            user,
            course_id
        )

    course, modules = loaded

    completed = await bg(
        get_progress,
        tg_id,
        course_id
    )

    keys = {
        get_module_key(m)
        for m in modules
    }

    done = len(
        keys.intersection(completed)
    )

    items, page, maximum = paginate(
        modules,
        page
    )

    total = len(modules)

    text = (
        "📊 تقدمك الدراسي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📚 {short(course['fullname'], 150)}\n\n"

        f"{progress_bar(done, total)}\n\n"

        f"📖 المحتوى: {total}\n"
        f"✅ المنجز: {done}\n"
        f"⏳ المتبقي: {total - done}\n\n"

        "اضغط على المحتوى لتغيير حالة إنجازه.\n\n"
    )

    rows = []

    for index, module in enumerate(
        items,
        page * PAGE_SIZE + 1
    ):

        mid = int(module["id"])

        status = (
            "✅"
            if get_module_key(module) in completed
            else "⬜"
        )

        _, icon, _ = classify_module(module)

        name = short(
            module.get("name") or "محتوى",
            100
        )

        text += (
            f"{index}. {status} {icon} {name}\n\n"
        )

        rows.append([
            btn(
                f"{status} {name[:32]}",
                f"st_toggle_{course_id}_{mid}_{page}"
            ),
            btn(
                "📂 فتح",
                f"file_{course_id}_{mid}"
            )
        ])

    if not items:

        text += "لا يوجد محتوى دراسي متاح.\n"

    text += (
        f"\nالصفحة: {page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(
            page,
            maximum,
            f"st_page_{course_id}_"
        )
    )

    rows.extend([
        [
            btn(
                "🔄 تحديث",
                f"st_page_{course_id}_{page}"
            )
        ],
        [
            btn(
                "↩ المواد",
                "st_courses"
            ),
            btn(
                "↩ تفاصيل المادة",
                f"c_{course_id}"
            )
        ],
        *study_back()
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

                keys = {
                    get_module_key(module)

                    for module in api.get_modules(cid)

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

    results, errors = await bg(
        calculate_backlog,
        tg_id,
        user
    )

    total = sum(
        item["total"] for item in results
    )

    done = sum(
        item["completed"] for item in results
    )

    items, page, maximum = paginate(
        results,
        page
    )

    text = (
        "📋 المحتوى المتراكم\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{progress_bar(done, total)}\n\n"

        f"📚 إجمالي المحتوى: {total}\n"
        f"✅ المنجز: {done}\n"
        f"⏳ المتبقي: {total - done}\n\n"
    )

    rows = []

    for item in items:

        text += (
            f"📚 {short(item['name'], 100)}\n"

            f"{progress_bar(item['completed'], item['total'])}\n"

            f"المتبقي: {item['pending']}\n\n"
        )

        rows.append([
            btn(
                short(item["name"], 40),
                f"progress_{item['id']}"
            )
        ])

    if errors:

        text += (
            f"⚠️ تعذر جلب {errors} مادة.\n"

            "الأرقام تشمل المواد التي تم تحميلها فقط.\n\n"
        )

    rows.extend(
        navigation(
            page,
            maximum,
            "st_backlog_"
        )
    )

    rows.append([
        btn(
            "🗓 تنظيم المحتوى المتراكم",
            "st_plan_create"
        )
    ])

    rows.extend(study_back())

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# PERSONAL ANALYTICS
# ==========================================

def extra_stats(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT

                COUNT(*) AS total,

                COUNT(*) FILTER (
                    WHERE next_review <= %s
                ) AS due

            FROM flashcards

            WHERE telegram_id = %s
        """, (
            now_ts(),
            tg_id
        ))

        cards = dict(cur.fetchone())

        cur.execute("""
            SELECT

                COUNT(*) AS total,

                COUNT(*) FILTER (
                    WHERE completed = TRUE
                ) AS completed

            FROM study_tasks

            WHERE telegram_id = %s
        """, (tg_id,))

        tasks = dict(cur.fetchone())

    return {
        "cards": cards,
        "tasks": tasks
    }


async def show_analytics(context, tg_id):

    stats = await bg(
        get_student_stats,
        tg_id
    )

    extra = await bg(
        extra_stats,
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

        f"✅ المحتوى المنجز: "
        f"{stats['completed_lectures']}\n\n"

        f"⏱ وقت الدراسة: "
        f"{format_minutes(stats['study_minutes'])}\n\n"

        f"🧠 الاختبارات التدريبية: "
        f"{stats['quiz_count']}\n\n"

        f"🎯 دقة الإجابات: "
        f"{accuracy_text}\n\n"

        f"📋 المهام المكتملة: "
        f"{extra['tasks']['completed']}\n"

        f"📌 المهام المتبقية: "
        f"{stats['pending_tasks']}\n\n"

        f"🗂 البطاقات التعليمية: "
        f"{extra['cards']['total']}\n"

        f"🔁 بطاقات مستحقة للمراجعة: "
        f"{extra['cards']['due']}"
    )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "📚 تقدمي في المواد",
                    "st_courses"
                )
            ],
            [
                btn(
                    "📋 المحتوى المتراكم",
                    "st_backlog"
                )
            ],
            [
                btn(
                    "⏱ سجل الدراسة",
                    "focus_history"
                )
            ],
            [
                btn(
                    "📝 نتائج الاختبارات",
                    "st_results_0"
                )
            ],
            *study_back()
        ])
    )


# ==========================================
# STUDY SETTINGS
# ==========================================

def get_daily_minutes(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT daily_study_minutes

            FROM student_settings

            WHERE telegram_id = %s
        """, (tg_id,))

        row = cur.fetchone()

    value = (
        row["daily_study_minutes"]
        if row else 120
    )

    return max(
        30,
        min(720, int(value or 120))
    )


def save_daily_minutes(
    tg_id,
    moodle_id,
    minutes
):

    minutes = int(minutes)

    if not 30 <= minutes <= 720:

        raise ValueError(
            "اختر مدة بين 30 و720 دقيقة."
        )

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            INSERT INTO student_settings (
                telegram_id,
                daily_study_minutes
            )

            VALUES (%s, %s)

            ON CONFLICT (telegram_id)

            DO UPDATE SET

                daily_study_minutes =
                    EXCLUDED.daily_study_minutes
        """, (
            tg_id,
            minutes
        ))


async def show_planner_settings(
    context,
    tg_id
):

    minutes = await bg(
        get_daily_minutes,
        tg_id
    )

    await render(
        context,
        tg_id,
        (
            "⚙️ إعدادات الدراسة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"هدفك اليومي: {format_minutes(minutes)}\n\n"

            "اختر وقت الدراسة الذي يناسبك."
        ),
        K([
            [
                btn("ساعة", "st_daily_60"),
                btn("ساعتان", "st_daily_120")
            ],
            [
                btn("3 ساعات", "st_daily_180"),
                btn("4 ساعات", "st_daily_240")
            ],
            [
                btn("مدة مخصصة", "st_daily_custom")
            ],
            *planner_back()
        ])
    )


# ==========================================
# STUDY TASKS DATABASE
# ==========================================

def create_task(
    tg_id,
    moodle_id,
    title,
    scheduled_at,
    minutes,
    priority=2
):

    title = str(title or "").strip()
    minutes = int(minutes)
    priority = int(priority)

    if not title or len(title) > 180:

        raise ValueError(
            "عنوان المهمة يجب أن يكون بين 1 و180 حرفاً."
        )

    if not 5 <= minutes <= 720:

        raise ValueError(
            "مدة المهمة غير صالحة."
        )

    if priority not in (1, 2, 3):

        raise ValueError(
            "الأولوية غير صالحة."
        )

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM study_tasks

            WHERE telegram_id = %s
        """, (tg_id,))

        if cur.fetchone()["total"] >= MAX_TASKS:

            raise ValueError(
                "وصلت إلى الحد الأقصى للمهام."
            )

        cur.execute("""
            INSERT INTO study_tasks (

                telegram_id,
                title,
                scheduled_at,
                duration_minutes,
                priority,
                completed,
                created_at

            )

            VALUES (
                %s, %s, %s, %s,
                %s, FALSE, %s
            )

            RETURNING id
        """, (
            tg_id,
            title,
            scheduled_at,
            minutes,
            priority,
            now_ts()
        ))

        return cur.fetchone()["id"]


def get_tasks(tg_id, mode="all"):

    conditions = [
        "telegram_id = %s"
    ]

    params = [tg_id]

    today = local_now().date()

    start = datetime.combine(
        today,
        dt_time.min,
        tzinfo=Config.TIMEZONE
    )

    if mode in ("today", "week"):

        days = (
            1 if mode == "today" else 7
        )

        end = start + timedelta(days=days)

        conditions.extend([
            "scheduled_at >= %s",
            "scheduled_at < %s"
        ])

        params.extend([
            int(start.timestamp()),
            int(end.timestamp())
        ])

    elif mode == "pending":

        conditions.append(
            "completed = FALSE"
        )

    elif mode == "completed":

        conditions.append(
            "completed = TRUE"
        )

    elif mode == "overdue":

        conditions.extend([
            "completed = FALSE",
            "scheduled_at < %s"
        ])

        params.append(now_ts())

    with database() as cur:

        cur.execute(
            """
            SELECT *
            FROM study_tasks
            WHERE
            """
            + " AND ".join(conditions)
            + """
                ORDER BY
                    completed ASC,
                    scheduled_at ASC NULLS LAST,
                    priority ASC,
                    id ASC

                LIMIT %s
            """,
            tuple(params) + (MAX_TASKS,)
        )

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def get_task(tg_id, task_id):

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM study_tasks

            WHERE telegram_id = %s
            AND id = %s
        """, (
            tg_id,
            task_id
        ))

        row = cur.fetchone()

    return dict(row) if row else None


def toggle_task(
    tg_id,
    moodle_id,
    task_id
):

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            UPDATE study_tasks

            SET completed =
                NOT COALESCE(completed, FALSE)

            WHERE telegram_id = %s
            AND id = %s

            RETURNING completed
        """, (
            tg_id,
            task_id
        ))

        row = cur.fetchone()

        if not row:

            raise ValueError(
                "المهمة غير موجودة."
            )

        return row["completed"]


def delete_task(
    tg_id,
    moodle_id,
    task_id
):

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            DELETE FROM study_tasks

            WHERE telegram_id = %s
            AND id = %s

            RETURNING id
        """, (
            tg_id,
            task_id
        ))

        return cur.fetchone() is not None


# ==========================================
# PLANNER MAIN MENU
# ==========================================

async def show_planner(context, tg_id):

    tasks = await bg(
        get_tasks,
        tg_id,
        "today"
    )

    target = await bg(
        get_daily_minutes,
        tg_id
    )

    completed = sum(
        1 for task in tasks
        if task["completed"]
    )

    planned_minutes = sum(
        int(task["duration_minutes"] or 0)
        for task in tasks
    )

    text = (
        "🗓 AZHAR PLANNER\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📅 مهام اليوم: {len(tasks)}\n"

        f"✅ المكتملة: {completed}\n"

        f"⏱ الوقت المجدول: "
        f"{format_minutes(planned_minutes)}\n"

        f"🎯 الهدف اليومي: "
        f"{format_minutes(target)}\n\n"

        f"{progress_bar(completed, len(tasks))}\n\n"

        "نظم وقتك وتابع مهامك الدراسية."
    )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn("📅 اليوم", "st_tasks_today_0"),
                btn("🗓 الأسبوع", "st_tasks_week_0")
            ],
            [
                btn("📋 جميع المهام", "st_tasks_all_0")
            ],
            [
                btn("⏳ المتبقية", "st_tasks_pending_0"),
                btn("✅ المكتملة", "st_tasks_completed_0")
            ],
            [
                btn("⚠️ المتأخرة", "st_tasks_overdue_0")
            ],
            [
                btn("➕ إضافة مهمة", "st_task_add")
            ],
            [
                btn("✨ إنشاء جدول تلقائي", "st_plan_create")
            ],
            [
                btn("🔄 إعادة تنظيم الجدول", "st_plan_rebuild")
            ],
            [
                btn("⚙️ إعدادات الدراسة", "st_plan_settings")
            ],
            *study_back()
        ])
    )


# ==========================================
# DISPLAY TASKS
# ==========================================

async def show_tasks(
    context,
    tg_id,
    mode="all",
    page=0
):

    labels = {
        "all": "جميع المهام",
        "today": "مهام اليوم",
        "week": "خطة الأيام السبعة القادمة",
        "pending": "المهام المتبقية",
        "completed": "المهام المكتملة",
        "overdue": "المهام المتأخرة"
    }

    if mode not in labels:
        mode = "all"

    tasks = await bg(
        get_tasks,
        tg_id,
        mode
    )

    items, page, maximum = paginate(
        tasks,
        page
    )

    text = (
        f"📋 {labels[mode]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد المهام: {len(tasks)}\n\n"
    )

    rows = []

    for task in items:

        status = (
            "✅" if task["completed"]
            else "⬜"
        )

        tid = task["id"]

        title = short(
            task["title"],
            100
        )

        text += (
            f"{status} {title}\n"

            f"📅 {format_date(task['scheduled_at'])}\n"

            f"⏱ {task['duration_minutes']} دقيقة\n\n"
        )

        rows.append([
            btn(
                f"{status} {title[:32]}",
                f"st_task_{tid}"
            )
        ])

    if not items:
        text += "لا توجد مهام.\n"

    text += (
        f"\nالصفحة: {page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(
            page,
            maximum,
            f"st_tasks_{mode}_"
        )
    )

    rows.extend([
        [
            btn(
                "➕ إضافة مهمة",
                "st_task_add"
            )
        ],
        *planner_back()
    ])

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


async def show_task(
    context,
    tg_id,
    task_id
):

    task = await bg(
        get_task,
        tg_id,
        task_id
    )

    if not task:

        await show_planner(
            context,
            tg_id
        )

        return

    priorities = {
        1: "عالية",
        2: "متوسطة",
        3: "منخفضة"
    }

    status = (
        "✅ مكتملة"
        if task["completed"]
        else "⏳ غير مكتملة"
    )

    text = (
        "📋 تفاصيل المهمة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📌 {task['title']}\n\n"

        f"📅 {format_date(task['scheduled_at'])}\n\n"

        f"⏱ المدة: {task['duration_minutes']} دقيقة\n\n"

        f"🎯 الأولوية: "
        f"{priorities.get(task['priority'], 'متوسطة')}\n\n"

        f"الحالة: {status}"
    )

    rows = [
        [
            btn(
                "↩ تحديد كغير مكتملة"
                if task["completed"]
                else "✅ إكمال المهمة",

                f"st_task_toggle_{task_id}"
            )
        ],
        [
            btn(
                "🗑 حذف المهمة",
                f"st_task_deleteask_{task_id}"
            )
        ]
    ]

    if task.get("course_id"):

        rows.append([
            btn(
                "📚 فتح المادة",
                f"c_{task['course_id']}"
            )
        ])

    rows.extend([
        [
            btn(
                "↩ جميع المهام",
                "st_tasks_all_0"
            )
        ],
        *planner_back()
    ])

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


# ==========================================
# MANUAL TASK CREATION
# ==========================================

async def ask_task_title(
    context,
    tg_id,
    user
):

    set_step(
        context,
        user,
        "task_title"
    )

    await render(
        context,
        tg_id,
        (
            "➕ إضافة مهمة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل اسم المهمة الدراسية.\n\n"

            "مثال: مراجعة محاضرة الكيمياء."
        ),
        K(planner_back())
    )


async def ask_task_date(
    context,
    tg_id,
    user,
    title
):

    set_step(
        context,
        user,
        "task_date",
        title=title
    )

    example = (
        local_now() + timedelta(days=1)
    ).strftime("%Y-%m-%d 16:00")

    await render(
        context,
        tg_id,
        (
            "📅 موعد المهمة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"المهمة: {title}\n\n"

            "أرسل التاريخ والوقت بالصيغة التالية:\n\n"

            f"{example}\n\n"

            "أو أرسل كلمة: بدون"
        ),
        K(planner_back())
    )


async def ask_task_duration(
    context,
    tg_id,
    user,
    title,
    scheduled_at
):

    set_step(
        context,
        user,
        "task_duration",
        title=title,
        scheduled_at=scheduled_at
    )

    await render(
        context,
        tg_id,
        (
            "⏱ مدة المهمة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل عدد دقائق الدراسة المطلوبة.\n\n"

            "مثال: 30"
        ),
        K(planner_back())
    )


# ==========================================
# AUTOMATIC STUDY PLAN
# ==========================================

def collect_pending_modules(tg_id, user):

    pending = []
    errors = 0
    seen = set()

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

        for course in courses:

            cid = int(course["id"])

            completed = get_progress(
                tg_id,
                cid
            )

            try:

                modules = api.get_modules(cid)

            except SessionExpiredError:
                raise

            except MoodleError:

                errors += 1
                continue

            for module in modules:

                if not is_study_module(module):
                    continue

                key = get_module_key(module)

                identity = (cid, key)

                if identity in seen:
                    continue

                seen.add(identity)

                if key in completed:
                    continue

                pending.append({
                    "course_id": cid,
                    "course_name": course["fullname"],
                    "module_key": key,
                    "name": (
                        module.get("name")
                        or "محتوى دراسي"
                    )
                })

    return pending, errors


def generate_study_plan(
    tg_id,
    user,
    rebuild=False
):

    pending, errors = collect_pending_modules(
        tg_id,
        user
    )

    daily_limit = get_daily_minutes(tg_id)

    current = local_now()

    today = current.date()

    created = 0
    moved = 0

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            user["moodle_id"]
        )

        cur.execute("""
            SELECT *

            FROM study_tasks

            WHERE telegram_id = %s

            ORDER BY scheduled_at NULLS LAST, id

            FOR UPDATE
        """, (tg_id,))

        existing = [
            dict(row)
            for row in cur.fetchall()
        ]

        existing_auto = {}

        occupied = {}

        for task in existing:

            description = (
                task.get("description") or ""
            )

            automatic = description.startswith(
                AUTO_PREFIX
            )

            if automatic:

                existing_auto.setdefault(
                    description,
                    task
                )

            if (
                automatic
                and rebuild
                and not task["completed"]
                and task.get("scheduled_at")
            ):

                continue

            if not task.get("scheduled_at"):
                continue

            start = datetime.fromtimestamp(
                task["scheduled_at"],
                Config.TIMEZONE
            )

            duration = int(
                task["duration_minutes"] or 30
            )

            end = start + timedelta(
                minutes=duration
            )

            # Include tasks crossing midnight.

            day = start.date()

            while day <= end.date():

                day_start = datetime.combine(
                    day,
                    dt_time.min,
                    tzinfo=Config.TIMEZONE
                )

                day_end = day_start + timedelta(days=1)

                a = max(start, day_start)
                b = min(end, day_end)

                if b > a:

                    occupied.setdefault(
                        day,
                        []
                    ).append((a, b))

                day += timedelta(days=1)

        # Preserve every task. Rebuild only
        # automatically generated unfinished tasks.

        queue = []

        if rebuild:

            for task in existing:

                description = (
                    task.get("description") or ""
                )

                if (
                    description.startswith(AUTO_PREFIX)
                    and not task["completed"]
                ):

                    queue.append({
                        "existing_id": task["id"],
                        "course_id": task["course_id"],
                        "title": task["title"],
                        "description": description,
                        "duration": int(
                            task["duration_minutes"] or 30
                        )
                    })

        for item in pending:

            marker = (
                f"{AUTO_PREFIX}"
                f"{item['course_id']}:"
                f"{item['module_key']}"
            )

            if marker in existing_auto:
                continue

            queue.append({
                "existing_id": None,
                "course_id": item["course_id"],
                "title": short(
                    f"{item['course_name']} — {item['name']}",
                    180
                ),
                "description": marker,
                "duration": 30
            })

        unscheduled = 0

        for item in queue:

            duration = max(
                5,
                int(item["duration"])
            )

            selected = None

            for offset in range(7):

                day = today + timedelta(
                    days=offset
                )

                periods = sorted(
                    occupied.get(day, [])
                )

                used = sum(
                    max(
                        0,
                        int((end - start).total_seconds() // 60)
                    )

                    for start, end in periods
                )

                if used + duration > daily_limit:
                    continue

                cursor = datetime.combine(
                    day,
                    dt_time(8, 0),
                    tzinfo=Config.TIMEZONE
                )

                if offset == 0:

                    cursor = max(
                        cursor,
                        current.replace(
                            second=0,
                            microsecond=0
                        ) + timedelta(minutes=1)
                    )

                latest = datetime.combine(
                    day,
                    dt_time(23, 59),
                    tzinfo=Config.TIMEZONE
                )

                length = timedelta(
                    minutes=duration
                )

                for start, end in periods:

                    if cursor + length <= start:
                        break

                    if cursor < end:

                        cursor = end

                if cursor + length > latest:
                    continue

                selected = cursor
                break

            if selected is None:

                unscheduled += 1

                if item["existing_id"]:

                    cur.execute("""
                        UPDATE study_tasks

                        SET scheduled_at = NULL

                        WHERE id = %s
                        AND telegram_id = %s
                    """, (
                        item["existing_id"],
                        tg_id
                    ))

                continue

            end = selected + timedelta(
                minutes=duration
            )

            if item["existing_id"]:

                cur.execute("""
                    UPDATE study_tasks

                    SET scheduled_at = %s

                    WHERE id = %s
                    AND telegram_id = %s
                """, (
                    int(selected.timestamp()),
                    item["existing_id"],
                    tg_id
                ))

                moved += 1

            else:

                if len(existing) + created >= MAX_TASKS:

                    unscheduled += 1
                    continue

                cur.execute("""
                    INSERT INTO study_tasks (

                        telegram_id,
                        course_id,
                        title,
                        description,
                        scheduled_at,
                        duration_minutes,
                        priority,
                        completed,
                        created_at

                    )

                    VALUES (
                        %s, %s, %s, %s,
                        %s, %s, 2, FALSE, %s
                    )
                """, (
                    tg_id,
                    item["course_id"],
                    item["title"],
                    item["description"],
                    int(selected.timestamp()),
                    duration,
                    now_ts()
                ))

                created += 1

            occupied.setdefault(
                selected.date(),
                []
            ).append((selected, end))

    return {
        "created": created,
        "moved": moved,
        "unscheduled": unscheduled,
        "errors": errors,
        "daily_minutes": daily_limit
    }


async def show_plan_confirmation(
    context,
    tg_id,
    rebuild=False
):

    title = (
        "🔄 إعادة تنظيم الجدول"
        if rebuild
        else "✨ إنشاء جدول تلقائي"
    )

    text = (
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "سيتم تنظيم المحتوى الدراسي المتبقي "
        "حسب وقت الدراسة اليومي.\n\n"

        "📅 المدة: الأيام السبعة القادمة.\n"

        "⏱ الوقت الافتراضي لكل محتوى: 30 دقيقة.\n\n"

        "لن يتم حذف مهامك اليدوية."
    )

    if rebuild:

        text += (
            "\n\nسيتم إعادة جدولة المهام "
            "التلقائية غير المكتملة فقط."
        )

    action = (
        "st_plan_run_rebuild"
        if rebuild
        else "st_plan_run_create"
    )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "✅ تأكيد",
                    action
                )
            ],
            *planner_back()
        ])
    )


async def run_plan(
    context,
    tg_id,
    user,
    rebuild=False
):

    await loading(
        context,
        tg_id,
        "جاري تنظيم جدولك الدراسي"
    )

    result = await bg(
        generate_study_plan,
        tg_id,
        user,
        rebuild
    )

    text = (
        "✅ المخطط الدراسي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📋 المهام الجديدة: "
        f"{result['created']}\n\n"

        f"🔄 المهام المعاد تنظيمها: "
        f"{result['moved']}\n\n"

        f"⏳ المحتوى الذي لم يجد وقتاً: "
        f"{result['unscheduled']}\n\n"

        f"🎯 الهدف اليومي: "
        f"{format_minutes(result['daily_minutes'])}"
    )

    if result["errors"]:

        text += (
            f"\n\n⚠️ تعذر جلب "
            f"{result['errors']} مادة."
        )

    if result["unscheduled"]:

        text += (
            "\n\nيمكنك زيادة وقت الدراسة "
            "أو إنشاء خطة جديدة لاحقاً."
        )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "📅 خطة اليوم",
                    "st_tasks_today_0"
                )
            ],
            [
                btn(
                    "🗓 خطة الأسبوع",
                    "st_tasks_week_0"
                )
            ],
            *planner_back()
        ])
    )


# ==========================================
# FLASHCARDS DATABASE
# ==========================================

def create_flashcard(
    tg_id,
    moodle_id,
    question,
    answer,
    course_id=None
):

    question = str(question or "").strip()
    answer = str(answer or "").strip()

    if not question or len(question) > 600:

        raise ValueError(
            "السؤال يجب ألا يتجاوز 600 حرف."
        )

    if not answer or len(answer) > 1400:

        raise ValueError(
            "الإجابة يجب ألا تتجاوز 1400 حرف."
        )

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM flashcards

            WHERE telegram_id = %s
        """, (tg_id,))

        if cur.fetchone()["total"] >= MAX_CARDS:

            raise ValueError(
                "وصلت إلى الحد الأقصى للبطاقات."
            )

        cur.execute("""
            INSERT INTO flashcards (

                telegram_id,
                course_id,
                question,
                answer,
                review_count,
                interval_days,
                next_review,
                created_at

            )

            VALUES (
                %s, %s, %s, %s,
                0, 1, %s, %s
            )

            RETURNING id
        """, (
            tg_id,
            course_id,
            question,
            answer,
            now_ts(),
            now_ts()
        ))

        return cur.fetchone()["id"]


def get_cards(tg_id, due_only=False):

    with database() as cur:

        if due_only:

            cur.execute("""
                SELECT *

                FROM flashcards

                WHERE telegram_id = %s
                AND next_review <= %s

                ORDER BY next_review, id

                LIMIT %s
            """, (
                tg_id,
                now_ts(),
                MAX_CARDS
            ))

        else:

            cur.execute("""
                SELECT *

                FROM flashcards

                WHERE telegram_id = %s

                ORDER BY next_review, id

                LIMIT %s
            """, (
                tg_id,
                MAX_CARDS
            ))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def get_card(tg_id, card_id):

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM flashcards

            WHERE telegram_id = %s
            AND id = %s
        """, (
            tg_id,
            card_id
        ))

        row = cur.fetchone()

    return dict(row) if row else None


def review_card(
    tg_id,
    moodle_id,
    card_id,
    rating,
    expected_review
):

    if rating not in (
        "again",
        "hard",
        "good",
        "easy"
    ):

        raise ValueError(
            "تقييم المراجعة غير صالح."
        )

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            SELECT *

            FROM flashcards

            WHERE telegram_id = %s
            AND id = %s

            FOR UPDATE
        """, (
            tg_id,
            card_id
        ))

        card = cur.fetchone()

        if not card:

            raise ValueError(
                "البطاقة غير موجودة."
            )

        if int(card["next_review"]) != int(expected_review):

            raise ValueError(
                "تم تقييم هذه المراجعة سابقاً."
            )

        if card["next_review"] > now_ts():

            raise ValueError(
                "لم يحل موعد مراجعة البطاقة بعد."
            )

        interval = max(
            1,
            int(card["interval_days"] or 1)
        )

        if rating == "again":

            interval = 1

            next_review = (
                now_ts() + 600
            )

        elif rating == "hard":

            interval = 1

            next_review = (
                now_ts() + 86400
            )

        elif rating == "good":

            interval = min(
                180,
                interval * 2
            )

            next_review = (
                now_ts() + interval * 86400
            )

        else:

            interval = min(
                365,
                max(3, interval * 3)
            )

            next_review = (
                now_ts() + interval * 86400
            )

        cur.execute("""
            UPDATE flashcards

            SET

                review_count =
                    COALESCE(review_count, 0) + 1,

                interval_days = %s,

                next_review = %s

            WHERE telegram_id = %s
            AND id = %s
        """, (
            interval,
            next_review,
            tg_id,
            card_id
        ))

    return next_review


def delete_card(
    tg_id,
    moodle_id,
    card_id
):

    with database() as cur:

        check_owner(
            cur,
            tg_id,
            moodle_id
        )

        cur.execute("""
            DELETE FROM flashcards

            WHERE telegram_id = %s
            AND id = %s

            RETURNING id
        """, (
            tg_id,
            card_id
        ))

        return cur.fetchone() is not None


# ==========================================
# FLASHCARDS MAIN MENU
# ==========================================

async def show_flashcards(context, tg_id):

    extra = await bg(
        extra_stats,
        tg_id
    )

    cards = extra["cards"]

    text = (
        "🧠 AZHAR FLASHCARDS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"🗂 إجمالي البطاقات: {cards['total']}\n\n"

        f"🔁 المستحقة للمراجعة: {cards['due']}\n\n"

        "راجع المعلومات باستخدام السؤال والإجابة.\n\n"

        "يتم تحديد موعد المراجعة التالية "
        "حسب درجة تذكرك للمعلومة."
    )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "🚀 ابدأ المراجعة",
                    "st_cards_review"
                )
            ],
            [
                btn(
                    "➕ إنشاء بطاقة",
                    "st_card_add"
                )
            ],
            [
                btn(
                    "📚 جميع البطاقات",
                    "st_cards_all_0"
                )
            ],
            *study_back()
        ])
    )


async def show_card_list(
    context,
    tg_id,
    page=0
):

    cards = await bg(
        get_cards,
        tg_id,
        False
    )

    items, page, maximum = paginate(
        cards,
        page
    )

    text = (
        "📚 بطاقاتي التعليمية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد البطاقات: {len(cards)}\n\n"
    )

    rows = []

    for card in items:

        cid = card["id"]

        question = short(
            card["question"],
            75
        )

        text += (
            f"🧠 {question}\n"

            f"🔁 عدد المراجعات: {card['review_count'] or 0}\n\n"
        )

        rows.append([
            btn(
                question[:40],
                f"st_card_open_{cid}"
            )
        ])

    if not cards:

        text += "لا توجد بطاقات بعد."

    rows.extend(
        navigation(
            page,
            maximum,
            "st_cards_all_"
        )
    )

    rows.extend(cards_back())

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


async def show_card(
    context,
    tg_id,
    card_id,
    reveal=False,
    reviewing=False
):

    card = await bg(
        get_card,
        tg_id,
        card_id
    )

    if not card:

        await show_flashcards(
            context,
            tg_id
        )

        return

    text = (
        "🧠 بطاقة تعليمية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"❓ السؤال:\n{card['question']}\n\n"
    )

    rows = []

    if reveal:

        text += (
            f"💡 الإجابة:\n{card['answer']}\n\n"
        )

        if (
            reviewing
            and card["next_review"] <= now_ts()
        ):

            stamp = int(
                card["next_review"]
            )

            rows.extend([
                [
                    btn(
                        "🔴 لم أتذكر",
                        f"st_rate_{card_id}_again_{stamp}"
                    ),
                    btn(
                        "🟠 صعبة",
                        f"st_rate_{card_id}_hard_{stamp}"
                    )
                ],
                [
                    btn(
                        "🟢 جيدة",
                        f"st_rate_{card_id}_good_{stamp}"
                    ),
                    btn(
                        "🔵 سهلة",
                        f"st_rate_{card_id}_easy_{stamp}"
                    )
                ]
            ])

    else:

        text += (
            "حاول تذكر الإجابة قبل عرضها."
        )

        reveal_action = (
            "st_card_revealreview_"
            if reviewing
            else "st_card_reveal_"
        )

        rows.append([
            btn(
                "👁 عرض الإجابة",
                f"{reveal_action}{card_id}"
            )
        ])

    if not reviewing:

        text += (
            f"\n\n📅 المراجعة التالية:\n"
            f"{format_date(card['next_review'])}"
        )

        rows.append([
            btn(
                "🗑 حذف البطاقة",
                f"st_card_deleteask_{card_id}"
            )
        ])

    rows.extend(
        cards_back()
    )

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


async def start_card_review(
    context,
    tg_id,
    notice=""
):

    cards = await bg(
        get_cards,
        tg_id,
        True
    )

    if not cards:

        text = (
            "🎉 انتهت المراجعة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "لا توجد بطاقات مستحقة حالياً."
        )

        if notice:
            text += f"\n\n{notice}"

        await render(
            context,
            tg_id,
            text,
            K(cards_back())
        )

        return

    await show_card(
        context,
        tg_id,
        cards[0]["id"],
        False,
        True
    )


async def ask_card_question(
    context,
    tg_id,
    user
):

    set_step(
        context,
        user,
        "card_question"
    )

    await render(
        context,
        tg_id,
        (
            "➕ إنشاء بطاقة تعليمية\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل السؤال الذي تريد مراجعته.\n\n"

            "مثال: ما وظيفة الميتوكوندريا؟"
        ),
        K(cards_back())
    )


# ==========================================
# TRAINING EXAM RESULTS
# ==========================================

def get_quiz_results(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM quiz_results

            WHERE telegram_id = %s

            ORDER BY created_at DESC, id DESC

            LIMIT 200
        """, (tg_id,))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


async def show_quiz_results(
    context,
    tg_id,
    page=0
):

    results = await bg(
        get_quiz_results,
        tg_id
    )

    items, page, maximum = paginate(
        results,
        page
    )

    text = (
        "📝 نتائج الاختبارات التدريبية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    for item in items:

        total = int(
            item["total_questions"]
        )

        correct = int(
            item["correct_answers"]
        )

        percent = round(
            correct / total * 100,
            1
        ) if total else 0

        text += (
            f"📚 {short(item['title'], 100)}\n"

            f"🎯 النتيجة: {correct}/{total}\n"

            f"📊 النسبة: {percent}%\n"

            f"📅 {format_date(item['created_at'])}\n\n"
        )

    if not items:

        text += (
            "لم تسجل نتائج اختبارات تدريبية بعد."
        )

    rows = navigation(
        page,
        maximum,
        "st_results_"
    )

    rows.extend(study_back())

    await render(
        context,
        tg_id,
        text,
        K(rows)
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

    current = now_ts()

    expired = current >= timer["ends_at"]

    if action == "auto" and not expired:
        return None

    if expired:

        minutes = timer["duration_minutes"]
        status = "completed"

    elif action == "finish":

        minutes = max(
            0,
            (current - timer["started_at"]) // 60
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
            min(
                current,
                timer["ends_at"]
            )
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


def get_focus_timer(tg_id, moodle_id):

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

        row = cur.fetchone()

    return dict(row) if row else None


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

    current = now_ts()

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
            current,
            current + minutes * 60,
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

    result = await bg(
        settle_focus,
        tg_id,
        uid,
        "auto"
    )

    timer = await bg(
        get_focus_timer,
        tg_id,
        uid
    )

    text = (
        "🎯 AZHAR FOCUS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    if timer:

        remaining = (
            timer["ends_at"] - time.time()
        )

        text += (
            "🟢 جلسة تركيز نشطة\n\n"

            f"⏱ الوقت المتبقي:\n"
            f"{format_remaining(remaining)}\n\n"

            f"مدة الجلسة: "
            f"{timer['duration_minutes']} دقيقة"
        )

        rows = [
            [
                btn(
                    "🔄 تحديث الوقت",
                    "focus"
                )
            ],
            [
                btn(
                    "✅ إنهاء وحفظ الوقت",
                    "focus_finish"
                )
            ],
            [
                btn(
                    "❌ إلغاء الجلسة",
                    "focus_cancel_ask"
                )
            ],
            *study_back()
        ]

    else:

        text += (
            "اختر مدة جلسة التركيز.\n\n"

            "سيظل موعد انتهاء الجلسة محفوظاً "
            "حتى عند مغادرة البوت."
        )

        if result:

            text += (
                "\n\n✅ انتهت جلستك السابقة "
                "وتم تسجيل وقتها."
            )

        rows = [
            [
                btn("⏱ 25 دقيقة", "focus_25"),
                btn("⏱ 50 دقيقة", "focus_50")
            ],
            [
                btn("⏱ 90 دقيقة", "focus_90"),
                btn("⚙️ مدة مخصصة", "focus_custom")
            ],
            [
                btn(
                    "📊 سجل جلساتي",
                    "focus_history"
                )
            ],
            *study_back()
        ]

    await render(
        context,
        tg_id,
        text,
        K(rows)
    )


async def finish_focus(
    context,
    tg_id,
    user,
    action
):

    result = await bg(
        settle_focus,
        tg_id,
        user["moodle_id"],
        action
    )

    if not result:

        text = "لا توجد جلسة تركيز نشطة."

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
            f"{format_minutes(result['minutes'])}"
        )

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "🎯 جلسة جديدة",
                    "focus"
                )
            ],
            [
                btn(
                    "📊 إحصائياتي",
                    "analytics"
                )
            ],
            *study_back()
        ])
    )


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

    history = await bg(
        get_focus_history,
        tg_id
    )

    text = (
        "⏱ سجل جلسات الدراسة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    for index, session in enumerate(
        history, 1
    ):

        text += (
            f"{index}. 🎯 جلسة دراسة\n"

            f"⏱ {format_minutes(session['duration_minutes'])}\n"

            f"📅 {format_date(session['created_at'])}\n\n"
        )

    if not history:

        text += "لا توجد جلسات مسجلة بعد."

    await render(
        context,
        tg_id,
        text,
        K([
            [
                btn(
                    "🎯 وضع التركيز",
                    "focus"
                )
            ],
            *study_back()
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
        """, (now_ts(),))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


def can_notify_focus(tg_id, moodle_id):

    import security

    if not security.can_receive_notifications(
        tg_id
    ):
        return False

    allowed, _ = security.can_access(
        tg_id
    )

    if not allowed:
        return False

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM users

            WHERE telegram_id = %s
            AND moodle_id = %s
            AND notifications = 1
        """, (
            tg_id,
            moodle_id
        ))

        return cur.fetchone() is not None


async def focus_worker(context):

    if _focus_worker_lock.locked():
        return

    async with _focus_worker_lock:

        timers = await bg(
            get_due_timers
        )

        for timer in timers:

            tg_id = timer["telegram_id"]
            uid = timer["moodle_id"]

            try:

                result = await bg(
                    settle_focus,
                    tg_id,
                    uid,
                    "auto"
                )

                if not result:
                    continue

                allowed = await bg(
                    can_notify_focus,
                    tg_id,
                    uid
                )

                if not allowed:
                    continue

                await send_independent_message(
                    context,
                    tg_id,
                    (
                        "🎉 AZHAR FOCUS\n"
                        "━━━━━━━━━━━━━━━━━━\n\n"

                        "أحسنت! انتهت جلسة التركيز.\n\n"

                        f"⏱ تم تسجيل "
                        f"{result['minutes']} دقيقة "
                        "في إحصائياتك.\n\n"

                        "حان وقت الاستراحة."
                    ),
                    keyboard=K([
                        [
                            btn(
                                "📊 إحصائياتي",
                                "analytics"
                            )
                        ],
                        [
                            btn(
                                "🎯 جلسة جديدة",
                                "focus"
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
# STUDY CALLBACK ROUTER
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

    aliases = {
        "planner": "st_planner",
        "planner_today": "st_tasks_today_0",
        "planner_week": "st_tasks_week_0",
        "planner_add": "st_task_add",
        "planner_create": "st_plan_create",
        "planner_rebuild": "st_plan_rebuild",
        "planner_settings": "st_plan_settings",
        "flashcards": "st_cards",
        "exam_results": "st_results_0"
    }

    data = aliases.get(
        data,
        data
    )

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
        or update.effective_chat.type != "private"
    ):

        await query.answer(
            "استخدم المحادثة الخاصة.",
            show_alert=True
        )

        return True

    try:

        await query.answer()

    except TelegramError:
        pass

    tg_id = update.effective_user.id

    if not user:

        await render(
            context,
            tg_id,
            "🔗 اربط حسابك الجامعي أولاً.",
            K([back_button()])
        )

        return True

    uid = user["moodle_id"]

    clear_step(context)

    try:

        # ==================================
        # STUDY AND PROGRESS
        # ==================================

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
                data.removeprefix(
                    "st_courses_"
                )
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
                data[8:].split("_")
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
                data[10:].split("_")
            )

            loaded = await bg(
                load_course,
                user,
                cid
            )

            _, modules = loaded

            module = next(
                (
                    item for item in modules

                    if int(item["id"]) == mid
                ),
                None
            )

            if not module:

                raise MoodleError(
                    "هذا المحتوى غير متاح."
                )

            await bg(
                toggle_progress,
                tg_id,
                uid,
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
                data.removeprefix(
                    "st_backlog_"
                )
            )

            await show_backlog(
                context,
                tg_id,
                user,
                page
            )

        # ==================================
        # PLANNER
        # ==================================

        elif data == "st_planner":

            await show_planner(
                context,
                tg_id
            )

        elif data.startswith("st_tasks_"):

            mode, page = (
                data[9:].rsplit("_", 1)
            )

            await show_tasks(
                context,
                tg_id,
                mode,
                int(page)
            )

        elif data == "st_task_add":

            await ask_task_title(
                context,
                tg_id,
                user
            )

        elif data.startswith("st_task_toggle_"):

            tid = int(
                data.removeprefix(
                    "st_task_toggle_"
                )
            )

            await bg(
                toggle_task,
                tg_id,
                uid,
                tid
            )

            await show_task(
                context,
                tg_id,
                tid
            )

        elif data.startswith("st_task_deleteask_"):

            tid = int(
                data.removeprefix(
                    "st_task_deleteask_"
                )
            )

            task = await bg(
                get_task,
                tg_id,
                tid
            )

            if not task:

                raise ValueError(
                    "المهمة غير موجودة."
                )

            await render(
                context,
                tg_id,
                (
                    "⚠️ حذف المهمة\n\n"

                    f"{short(task['title'], 180)}\n\n"

                    "هل تريد حذفها نهائياً؟"
                ),
                K([
                    [
                        btn(
                            "🗑 تأكيد الحذف",
                            f"st_task_delete_{tid}"
                        )
                    ],
                    [
                        btn(
                            "❌ إلغاء",
                            f"st_task_{tid}"
                        )
                    ]
                ])
            )

        elif data.startswith("st_task_delete_"):

            tid = int(
                data.removeprefix(
                    "st_task_delete_"
                )
            )

            await bg(
                delete_task,
                tg_id,
                uid,
                tid
            )

            await show_tasks(
                context,
                tg_id
            )

        elif data.startswith("st_task_"):

            tid = int(
                data.removeprefix(
                    "st_task_"
                )
            )

            await show_task(
                context,
                tg_id,
                tid
            )

        elif data == "st_plan_create":

            await show_plan_confirmation(
                context,
                tg_id,
                False
            )

        elif data == "st_plan_rebuild":

            await show_plan_confirmation(
                context,
                tg_id,
                True
            )

        elif data in (
            "st_plan_run_create",
            "st_plan_run_rebuild"
        ):

            await run_plan(
                context,
                tg_id,
                user,
                data.endswith("rebuild")
            )

        elif data == "st_plan_settings":

            await show_planner_settings(
                context,
                tg_id
            )

        elif data == "st_daily_custom":

            set_step(
                context,
                user,
                "daily_minutes"
            )

            await render(
                context,
                tg_id,
                (
                    "⚙️ وقت الدراسة اليومي\n\n"

                    "أرسل عدد الدقائق.\n\n"

                    "من 30 إلى 720 دقيقة."
                ),
                K(planner_back())
            )

        elif data.startswith("st_daily_"):

            minutes = int(
                data.removeprefix(
                    "st_daily_"
                )
            )

            await bg(
                save_daily_minutes,
                tg_id,
                uid,
                minutes
            )

            await show_planner_settings(
                context,
                tg_id
            )

        # ==================================
        # FLASHCARDS
        # ==================================

        elif data == "st_cards":

            await show_flashcards(
                context,
                tg_id
            )

        elif data == "st_card_add":

            await ask_card_question(
                context,
                tg_id,
                user
            )

        elif data == "st_cards_review":

            await start_card_review(
                context,
                tg_id
            )

        elif data.startswith("st_cards_all_"):

            page = int(
                data.removeprefix(
                    "st_cards_all_"
                )
            )

            await show_card_list(
                context,
                tg_id,
                page
            )

        elif data.startswith("st_card_open_"):

            cid = int(
                data.removeprefix(
                    "st_card_open_"
                )
            )

            await show_card(
                context,
                tg_id,
                cid
            )

        elif data.startswith("st_card_revealreview_"):

            cid = int(
                data.removeprefix(
                    "st_card_revealreview_"
                )
            )

            await show_card(
                context,
                tg_id,
                cid,
                True,
                True
            )

        elif data.startswith("st_card_reveal_"):

            cid = int(
                data.removeprefix(
                    "st_card_reveal_"
                )
            )

            await show_card(
                context,
                tg_id,
                cid,
                True,
                False
            )

        elif data.startswith("st_rate_"):

            cid, rating, stamp = (
                data[8:].split("_", 2)
            )

            next_review = await bg(
                review_card,
                tg_id,
                uid,
                int(cid),
                rating,
                int(stamp)
            )

            await start_card_review(
                context,
                tg_id,
                (
                    "المراجعة التالية للبطاقة: "
                    f"{format_date(next_review)}"
                )
            )

        elif data.startswith("st_card_deleteask_"):

            cid = int(
                data.removeprefix(
                    "st_card_deleteask_"
                )
            )

            card = await bg(
                get_card,
                tg_id,
                cid
            )

            if not card:

                raise ValueError(
                    "البطاقة غير موجودة."
                )

            await render(
                context,
                tg_id,
                (
                    "⚠️ حذف البطاقة\n\n"

                    f"{short(card['question'], 300)}\n\n"

                    "هل تريد حذفها نهائياً؟"
                ),
                K([
                    [
                        btn(
                            "🗑 تأكيد الحذف",
                            f"st_card_delete_{cid}"
                        )
                    ],
                    [
                        btn(
                            "❌ إلغاء",
                            f"st_card_open_{cid}"
                        )
                    ]
                ])
            )

        elif data.startswith("st_card_delete_"):

            cid = int(
                data.removeprefix(
                    "st_card_delete_"
                )
            )

            await bg(
                delete_card,
                tg_id,
                uid,
                cid
            )

            await show_flashcards(
                context,
                tg_id
            )

        # ==================================
        # TRAINING RESULTS
        # ==================================

        elif data.startswith("st_results_"):

            page = int(
                data.removeprefix(
                    "st_results_"
                )
            )

            await show_quiz_results(
                context,
                tg_id,
                page
            )

        # ==================================
        # FOCUS
        # ==================================

        elif data == "focus":

            await show_focus(
                context,
                tg_id,
                user
            )

        elif data == "focus_custom":

            set_step(
                context,
                user,
                "focus_duration"
            )

            await render(
                context,
                tg_id,
                (
                    "⏱ مدة جلسة التركيز\n\n"

                    "أرسل عدد الدقائق المطلوبة.\n\n"

                    "من 1 إلى 180 دقيقة."
                ),
                K([
                    [
                        btn(
                            "↩ العودة",
                            "focus"
                        )
                    ]
                ])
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
                    "دون تسجيل وقتها الحالي؟"
                ),
                K([
                    [
                        btn(
                            "❌ تأكيد الإلغاء",
                            "focus_cancel"
                        )
                    ],
                    [
                        btn(
                            "↩ العودة",
                            "focus"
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

            await bg(
                start_focus,
                tg_id,
                uid,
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

    except ValueError as error:

        await render(
            context,
            tg_id,
            f"⚠️ {short(error, 300)}",
            K(study_back())
        )

    return True


# ==========================================
# STUDY INPUT ROUTER
# ==========================================

async def handle_study_message(
    update,
    context,
    user
):

    step = context.user_data.get(
        "study_step"
    )

    if not step:
        return False

    if (
        not user
        or not update.message
        or not update.effective_chat
        or update.effective_chat.type != "private"
    ):

        clear_step(context)

        return False

    tg_id = update.effective_user.id

    uid = user["moodle_id"]

    if not isinstance(step, dict):

        clear_step(context)

        await show_study_menu(
            context,
            tg_id
        )

        return True

    if step.get("moodle_id") != uid:

        clear_step(context)

        await show_study_menu(
            context,
            tg_id
        )

        return True

    mode = step.get("mode")

    text = (
        update.message.text or ""
    ).strip()

    try:

        # ==================================
        # FOCUS DURATION
        # ==================================

        if mode == "focus_duration":

            if (
                not text.isdecimal()
                or len(text) > 3
                or not 1 <= int(text) <= 180
            ):

                raise ValueError(
                    "أرسل عدداً بين 1 و180 دقيقة."
                )

            await bg(
                start_focus,
                tg_id,
                uid,
                int(text)
            )

            clear_step(context)

            await delete_input(
                update,
                context
            )

            await show_focus(
                context,
                tg_id,
                user
            )

        # ==================================
        # DAILY STUDY TARGET
        # ==================================

        elif mode == "daily_minutes":

            if (
                not text.isdecimal()
                or len(text) > 3
                or not 30 <= int(text) <= 720
            ):

                raise ValueError(
                    "أرسل عدداً بين 30 و720 دقيقة."
                )

            await bg(
                save_daily_minutes,
                tg_id,
                uid,
                int(text)
            )

            clear_step(context)

            await delete_input(
                update,
                context
            )

            await show_planner_settings(
                context,
                tg_id
            )

        # ==================================
        # TASK TITLE
        # ==================================

        elif mode == "task_title":

            if not text or len(text) > 180:

                raise ValueError(
                    "أرسل اسماً للمهمة لا يتجاوز 180 حرفاً."
                )

            await delete_input(
                update,
                context
            )

            await ask_task_date(
                context,
                tg_id,
                user,
                text
            )

        # ==================================
        # TASK DATE
        # ==================================

        elif mode == "task_date":

            if text == "بدون":

                scheduled_at = None

            else:

                try:

                    date = datetime.strptime(
                        text,
                        "%Y-%m-%d %H:%M"
                    ).replace(
                        tzinfo=Config.TIMEZONE
                    )

                except ValueError:

                    raise ValueError(
                        "استخدم الصيغة: YYYY-MM-DD HH:MM"
                    )

                if date <= local_now():

                    raise ValueError(
                        "اختر موعداً في المستقبل."
                    )

                scheduled_at = int(
                    date.timestamp()
                )

            await delete_input(
                update,
                context
            )

            await ask_task_duration(
                context,
                tg_id,
                user,
                step["title"],
                scheduled_at
            )

        # ==================================
        # SAVE TASK
        # ==================================

        elif mode == "task_duration":

            if (
                not text.isdecimal()
                or len(text) > 3
                or not 5 <= int(text) <= 720
            ):

                raise ValueError(
                    "أرسل مدة بين 5 و720 دقيقة."
                )

            tid = await bg(
                create_task,
                tg_id,
                uid,
                step["title"],
                step.get("scheduled_at"),
                int(text)
            )

            clear_step(context)

            await delete_input(
                update,
                context
            )

            await show_task(
                context,
                tg_id,
                tid
            )

        # ==================================
        # FLASHCARD QUESTION
        # ==================================

        elif mode == "card_question":

            if not text or len(text) > 600:

                raise ValueError(
                    "أرسل سؤالاً لا يتجاوز 600 حرف."
                )

            await delete_input(
                update,
                context
            )

            set_step(
                context,
                user,
                "card_answer",
                question=text
            )

            await render(
                context,
                tg_id,
                (
                    "💡 إجابة البطاقة\n"
                    "━━━━━━━━━━━━━━━━━━\n\n"

                    f"السؤال:\n{text}\n\n"

                    "أرسل الإجابة الصحيحة."
                ),
                K(cards_back())
            )

        # ==================================
        # SAVE FLASHCARD
        # ==================================

        elif mode == "card_answer":

            if not text or len(text) > 1400:

                raise ValueError(
                    "أرسل إجابة لا تتجاوز 1400 حرف."
                )

            cid = await bg(
                create_flashcard,
                tg_id,
                uid,
                step["question"],
                text
            )

            clear_step(context)

            await delete_input(
                update,
                context
            )

            await render(
                context,
                tg_id,
                (
                    "✅ تم إنشاء البطاقة التعليمية.\n\n"

                    "يمكنك مراجعتها في أي وقت."
                ),
                K([
                    [
                        btn(
                            "👁 عرض البطاقة",
                            f"st_card_open_{cid}"
                        )
                    ],
                    [
                        btn(
                            "➕ إضافة بطاقة أخرى",
                            "st_card_add"
                        )
                    ],
                    *cards_back()
                ])
            )

        else:

            clear_step(context)

            await show_study_menu(
                context,
                tg_id
            )

    except ValueError as error:

        if mode.startswith("card_"):

            rows = cards_back()

        elif mode == "focus_duration":

            rows = [[
                btn(
                    "↩ وضع التركيز",
                    "focus"
                )
            ]]

        else:

            rows = planner_back()

        await render(
            context,
            tg_id,
            (
                f"⚠️ {short(error, 300)}\n\n"

                "حاول إرسال البيانات مرة أخرى."
            ),
            K(rows)
        )

    return True


# ==========================================
# AZHAR PLUS 2.1
# END OF STUDY ENGINE
# ==========================================
