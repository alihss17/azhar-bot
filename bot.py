import io
import time
import asyncio
import logging
import threading
import weakref

from functools import wraps
from urllib.parse import urlsplit

from flask import Flask
from waitress import serve
from psycopg2.errors import UniqueViolation

from telegram import (
    InputFile,
    InlineKeyboardButton as B,
    InlineKeyboardMarkup as K
)

from telegram.error import TelegramError

from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters
)

from config import Config

import database as db
import keyboards as kb
import notifications as radar
import interface as ui
import ai_engine as ai
import admin
import security
import moderation
import broadcast
import study

from moodle import (
    Moodle,
    MoodleError,
    SessionExpiredError,
    FileTooLargeError
)


# ==========================================
# AZHAR PLUS 2.0.2
# ==========================================

logging.basicConfig(level=logging.WARNING)

for name in (
    "httpx",
    "httpcore",
    "werkzeug",
    "waitress",
    "apscheduler"
):
    logging.getLogger(name).setLevel(
        logging.WARNING
    )

logger = logging.getLogger(__name__)

VERSION = "2.0.2"

PAGE_SIZE = 6
CACHE_TTL = 300
MAX_CACHE_ENTRIES = 24
MAX_CONCURRENT_UPDATES = 8

app_web = Flask(__name__)

READY = False

_user_locks = weakref.WeakValueDictionary()


# ==========================================
# WEB SERVER
# ==========================================

@app_web.route("/")
def health():

    if READY:
        return "Azhar Plus is Running!", 200

    return "Azhar Plus is starting", 503


def run_web():

    serve(
        app_web,
        host=Config.HOST,
        port=Config.PORT,
        threads=2
    )


# ==========================================
# GENERAL HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function,
        *args
    )


def button(text, data):

    return B(
        text,
        callback_data=data
    )


def markup(rows):

    return K(rows)


def home_button():

    return [
        button(
            "🏠 الرئيسية",
            "home"
        )
    ]


def back(data="home", label="↩ العودة"):

    rows = [[button(label, data)]]

    if data != "home":
        rows.append(home_button())

    return markup(rows)


def short(value, limit=100):

    return str(
        value or ""
    ).strip()[:limit]


def private(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == "private"
    )


def module_kind(module):

    return radar.classify_module(module)[0]


def date_text(timestamp):

    if not timestamp:
        return "غير محدد"

    return radar.format_date(timestamp)


def safe_moodle_url(url):

    try:

        parsed = urlsplit(str(url or ""))

        original = urlsplit(
            Config.MOODLE_URL
        )

        if (
            parsed.scheme == "https"
            and parsed.hostname == original.hostname
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
            and "\\" not in str(url)
        ):

            return str(url)

    except ValueError:
        pass

    return None


async def delete_input_safely(
    update,
    context
):

    try:

        await ui.delete_input(
            update,
            context
        )

    except TelegramError:
        pass


# ==========================================
# CONCURRENT UPDATE PROTECTION
# ==========================================

def get_user_lock(tg_id):

    lock = _user_locks.get(tg_id)

    if lock is None:

        lock = asyncio.Lock()

        _user_locks[tg_id] = lock

    return lock


def serialized(handler):

    @wraps(handler)
    async def wrapper(update, context):

        if not update.effective_user:
            return

        tg_id = update.effective_user.id

        lock = get_user_lock(tg_id)

        if (
            lock.locked()
            and update.callback_query
        ):

            try:

                await update.callback_query.answer(
                    "جاري التحميل..."
                )

            except TelegramError:
                pass

            return

        async with lock:

            return await handler(
                update,
                context
            )

    return wrapper


# ==========================================
# SMART CACHE
# ==========================================

def get_cache(context):

    return context.user_data.setdefault(
        "moodle_cache",
        {}
    )


def clear_cache(context):

    context.user_data.pop(
        "moodle_cache",
        None
    )


def cache_key(user, key):

    return f"{user['moodle_id']}:{key}"


def cache_read(context, user, key):

    cache = get_cache(context)

    key = cache_key(user, key)

    item = cache.get(key)

    if item is None:
        return None

    if time.monotonic() >= item["expires"]:

        cache.pop(key, None)

        return None

    return item["data"]


def cache_write(
    context,
    user,
    key,
    data
):

    cache = get_cache(context)

    now = time.monotonic()

    for old_key in list(cache):

        if cache[old_key]["expires"] <= now:

            cache.pop(old_key, None)

    key = cache_key(user, key)

    cache.pop(key, None)

    while len(cache) >= MAX_CACHE_ENTRIES:

        oldest = next(iter(cache))

        cache.pop(oldest, None)

    cache[key] = {
        "data": data,
        "expires": now + CACHE_TTL
    }


async def cached_load(
    context,
    tg_id,
    user,
    key,
    loader,
    *args,
    title="جاري التحميل",
    force=False
):

    if not force:

        cached = cache_read(
            context,
            user,
            key
        )

        if cached is not None:
            return cached

    await ui.loading(
        context,
        tg_id,
        title
    )

    result = await bg(
        loader,
        *args
    )

    cache_write(
        context,
        user,
        key,
        result
    )

    return result


# ==========================================
# CLEAR INTERFACE STATE
# ==========================================

async def clear_flow(
    context,
    tg_id,
    keep=None
):

    if keep != "broadcast":

        await broadcast.clear_broadcast_draft(
            context,
            tg_id
        )

    if keep != "moderation":

        context.user_data.pop(
            "mod_step", None
        )

        context.user_data.pop(
            "mod_draft", None
        )

    if keep != "admin":

        context.user_data.pop(
            "admin_step", None
        )

        context.user_data.pop(
            "admin_draft", None
        )

    if keep != "study":

        context.user_data.pop(
            "study_step", None
        )

    if keep != "link":

        for key in (
            "link_state",
            "link_username",
            "link_started"
        ):

            context.user_data.pop(
                key, None
            )


# ==========================================
# ACCESS CONTROL
# ==========================================

async def access_allowed(
    update,
    context
):

    tg_id = update.effective_user.id

    allowed, reason = await bg(
        security.can_access,
        tg_id
    )

    if allowed:
        return True

    if update.callback_query:

        await update.callback_query.answer()

    await clear_flow(
        context,
        tg_id
    )

    if reason == "blocked":

        block = await bg(
            moderation.get_active_block,
            tg_id
        )

        if block:

            await ui.render(
                context,
                tg_id,
                moderation.blocked_text(block),
                markup([
                    [
                        button(
                            "🔄 تحديث الحالة",
                            "home"
                        )
                    ]
                ])
            )

            return False

        allowed, reason = await bg(
            security.can_access,
            tg_id
        )

        if allowed:
            return True

    await security.show_access_denied(
        context,
        tg_id,
        reason
    )

    return False


# ==========================================
# HOME MENU
# ==========================================

async def show_home(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    user = await bg(
        db.get_user,
        tg_id
    )

    if user:

        fullname = short(
            user.get("fullname"),
            120
        )

        first_name = (
            fullname.split()[0]
            if fullname else "طالب"
        )

        text = (
            "🎓 Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"أهلاً بك، {first_name} 👋\n\n"

            "جميع خدماتك الجامعية في مكان واحد."
        )

        rows = [
            [
                button(
                    "📚 موادي",
                    "courses"
                ),

                button(
                    "📝 واجباتي",
                    "assign"
                )
            ],

            [
                button(
                    "📋 اختباراتي",
                    "quizzes"
                ),

                button(
                    "📅 التقويم",
                    "calendar"
                )
            ],

            [
                button(
                    "📊 تقدمي الدراسي",
                    "study"
                ),

                button(
                    "⏱ جلسات التركيز",
                    "focus"
                )
            ],

            [
                button(
                    "🔔 الإشعارات",
                    "settings"
                ),

                button(
                    "👤 حسابي",
                    "account"
                )
            ]
        ]

    else:

        text = (
            "🎓 Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أهلاً بك 👋\n\n"

            "تابع موادك وواجباتك واختباراتك "
            "ومواعيدك الجامعية بسهولة.\n\n"

            "اربط حسابك للبدء."
        )

        rows = [
            [
                button(
                    "🔗 ربط حسابي",
                    "link"
                )
            ],

            [
                button(
                    "❓ المساعدة",
                    "help"
                )
            ]
        ]

    if kb.is_admin(tg_id):

        rows.append([
            button(
                "🛡 لوحة الإدارة",
                "admin"
            )
        ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# TELEGRAM COMMANDS
# ==========================================

@serialized
async def start_command(
    update,
    context
):

    if not private(update):
        return

    if not await access_allowed(
        update,
        context
    ):
        return

    tg_id = update.effective_user.id

    await bg(
        security.track_activity,
        tg_id
    )

    await show_home(
        context,
        tg_id
    )

    await delete_input_safely(
        update,
        context
    )


@serialized
async def id_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await clear_flow(
        context,
        tg_id
    )

    await ui.render(
        context,
        tg_id,
        f"رقم حسابك:\n\n{tg_id}",
        back()
    )

    await delete_input_safely(
        update,
        context
    )


@serialized
async def admin_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    if not kb.is_admin(tg_id):

        await ui.render(
            context,
            tg_id,
            "لا تملك صلاحية الوصول.",
            back()
        )

        return

    await clear_flow(
        context,
        tg_id
    )

    await admin.show_admin(
        context,
        tg_id
    )

    await delete_input_safely(
        update,
        context
    )


# ==========================================
# UNIQUE MOODLE ACCOUNT LINKING
# ==========================================

def linked_to_another_account(
    tg_id,
    moodle_id
):

    with db.database() as cur:

        cur.execute("""
            SELECT 1
            FROM users
            WHERE moodle_id = %s
            AND telegram_id <> %s
            LIMIT 1
        """, (
            moodle_id,
            tg_id
        ))

        return cur.fetchone() is not None


async def show_duplicate_account(
    context,
    tg_id
):

    await ui.render(
        context,
        tg_id,
        (
            "⚠️ الحساب مرتبط مسبقاً\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "حسابك الجامعي مرتبط بحساب "
            "تيليجرام آخر.\n\n"

            "يرجى فك الربط من الحساب السابق "
            "أولاً."
        ),
        markup([
            [
                button(
                    "🔄 إعادة المحاولة",
                    "link"
                )
            ],

            home_button()
        ])
    )


async def start_link(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    context.user_data["link_state"] = "username"

    context.user_data["link_started"] = (
        time.monotonic()
    )

    await ui.render(
        context,
        tg_id,
        (
            "🔗 ربط الحساب الجامعي\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أدخل رقمك الجامعي."
        ),
        kb.cancel_kb()
    )


def login_moodle(
    username,
    password
):

    with Moodle("") as api:

        return api.login_with_password(
            username,
            password
        )


async def handle_link_message(
    update,
    context
):

    tg_id = update.effective_user.id

    state = context.user_data.get(
        "link_state"
    )

    if not state:
        return False

    started = context.user_data.get(
        "link_started",
        0
    )

    if time.monotonic() - started > 300:

        await delete_input_safely(
            update,
            context
        )

        await clear_flow(
            context,
            tg_id
        )

        await ui.render(
            context,
            tg_id,
            "انتهت مهلة الربط. حاول مجدداً.",
            markup([
                [
                    button(
                        "🔄 إعادة المحاولة",
                        "link"
                    )
                ],
                home_button()
            ])
        )

        return True

    if not update.message.text:

        await ui.render(
            context,
            tg_id,
            "يرجى إدخال البيانات كنص.",
            kb.cancel_kb()
        )

        return True

    if state == "username":

        username = update.message.text.strip()

        if (
            not username.isdecimal()
            or len(username) > 30
        ):

            await ui.render(
                context,
                tg_id,
                "⚠️ أدخل رقماً جامعياً صحيحاً.",
                kb.cancel_kb()
            )

            return True

        context.user_data["link_username"] = username

        context.user_data["link_state"] = "password"

        context.user_data["link_started"] = (
            time.monotonic()
        )

        await ui.render(
            context,
            tg_id,
            (
                "🔐 ربط الحساب الجامعي\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أدخل كلمة مرور حسابك الجامعي.\n\n"

                "🔒 لا نحفظ كلمة مرورك، ونحاول حذف "
                "رسالتها فور استلامها.\n\n"

                "محادثات البوت ليست مشفرة "
                "من طرف إلى طرف."
            ),
            kb.cancel_kb()
        )

        await delete_input_safely(
            update,
            context
        )

        return True

    if state == "password":

        username = context.user_data.pop(
            "link_username",
            ""
        )

        password = update.message.text

        context.user_data.pop(
            "link_state",
            None
        )

        context.user_data.pop(
            "link_started",
            None
        )

        await delete_input_safely(
            update,
            context
        )

        await ui.loading(
            context,
            tg_id,
            "جاري ربط حسابك"
        )

        try:

            cookie, uid, fullname = await bg(
                login_moodle,
                username,
                password
            )

            allowed, reason = await bg(
                security.can_access,
                tg_id
            )

            if not allowed:

                await security.show_access_denied(
                    context,
                    tg_id,
                    reason
                )

                return True

            duplicate = await bg(
                linked_to_another_account,
                tg_id,
                uid
            )

            if duplicate:

                await show_duplicate_account(
                    context,
                    tg_id
                )

                return True

            await bg(
                db.save_user_direct,
                tg_id,
                uid,
                fullname,
                cookie
            )

            clear_cache(context)

            await bg(
                security.track_activity,
                tg_id
            )

        except UniqueViolation as error:

            if (
                error.diag.constraint_name
                != "users_moodle_id_unique"
            ):
                raise

            await show_duplicate_account(
                context,
                tg_id
            )

            return True

        except MoodleError:

            await ui.render(
                context,
                tg_id,
                (
                    "⚠️ تعذر ربط الحساب.\n\n"

                    "تأكد من بيانات الدخول "
                    "وحاول مرة أخرى."
                ),
                markup([
                    [
                        button(
                            "🔄 إعادة المحاولة",
                            "link"
                        )
                    ],

                    home_button()
                ])
            )

            return True

        finally:

            username = None
            password = None

        await show_home(
            context,
            tg_id
        )

        return True

    return False


# ==========================================
# ACCOUNT SCREEN
# ==========================================

async def show_account(
    context,
    tg_id,
    user
):

    text = (
        "👤 حسابي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: {short(user.get('fullname'), 150)}\n\n"

        "حالة الحساب: مرتبط ✅"
    )

    await ui.render(
        context,
        tg_id,
        text,
        markup([
            [
                button(
                    "🔄 تحديث الربط",
                    "relink"
                )
            ],

            [
                button(
                    "🔓 فك الربط",
                    "unlink"
                )
            ],

            [
                button(
                    "ℹ️ حول البوت",
                    "about"
                )
            ],

            home_button()
        ])
    )


# ==========================================
# UNLINK ACCOUNT
# ==========================================

async def ask_unlink(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    await ui.render(
        context,
        tg_id,
        (
            "🔓 فك ربط الحساب\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "بعد فك الربط، يمكنك ربط حسابك "
            "الجامعي بحساب تيليجرام آخر.\n\n"

            "⚠️ قد يتم حذف تقدمك الدراسي المحفوظ.\n\n"

            "هل تريد المتابعة؟"
        ),
        markup([
            [
                button(
                    "✅ تأكيد فك الربط",
                    "confirm_unlink"
                )
            ],

            [
                button(
                    "❌ إلغاء",
                    "home"
                )
            ]
        ])
    )


@serialized
async def unlink_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await ask_unlink(
        context,
        tg_id
    )

    await delete_input_safely(
        update,
        context
    )


# ==========================================
# MOODLE LOADERS
# ==========================================

def fetch_courses(tg_id, user):

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

    try:

        broadcast.sync_student_courses(
            tg_id,
            user["moodle_id"],
            courses
        )

    except Exception as error:

        logger.warning(
            "Course sync: %s",
            type(error).__name__
        )

    return courses


def fetch_modules(user, cid):

    with Moodle(user["token"]) as api:

        return api.get_modules(cid)


def fetch_assignments(user):

    with Moodle(user["token"]) as api:

        return api.assignments(
            user["moodle_id"]
        )


def fetch_quizzes(user):

    with Moodle(user["token"]) as api:

        return api.quizzes(
            user["moodle_id"]
        )


def fetch_events(user):

    with Moodle(user["token"]) as api:

        return api.events(
            user["moodle_id"]
        )


# ==========================================
# CACHED COURSE DATA
# ==========================================

async def get_courses(
    context,
    tg_id,
    user,
    force=False
):

    return await cached_load(
        context,
        tg_id,
        user,
        "courses",
        fetch_courses,
        tg_id,
        user,
        title="جاري تحميل المواد",
        force=force
    )


async def get_course(
    context,
    tg_id,
    user,
    cid,
    force=False
):

    courses = await get_courses(
        context,
        tg_id,
        user,
        force=force
    )

    course = next(
        (
            item for item in courses
            if int(item["id"]) == cid
        ),
        None
    )

    if not course:

        raise MoodleError(
            "Course unavailable"
        )

    modules = await cached_load(
        context,
        tg_id,
        user,
        f"modules:{cid}",
        fetch_modules,
        user,
        cid,
        title="جاري تحميل المحتوى",
        force=force
    )

    return course, modules


# ==========================================
# PAGINATION
# ==========================================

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


def navigation(
    kind,
    cid,
    page,
    maximum
):

    row = []

    if page > 0:

        row.append(
            button(
                "◀ السابق",
                f"v:{kind}:{cid}:{page - 1}"
            )
        )

    if page < maximum:

        row.append(
            button(
                "التالي ▶",
                f"v:{kind}:{cid}:{page + 1}"
            )
        )

    return [row] if row else []


def refresh_button(
    kind,
    cid=0
):

    return [
        button(
            "🔄 تحديث",
            f"r:{kind}:{cid}"
        )
    ]


# ==========================================
# STUDENT COURSES
# ==========================================

async def show_courses(
    context,
    tg_id,
    user,
    page=0,
    force=False
):

    courses = await get_courses(
        context,
        tg_id,
        user,
        force
    )

    items, page, maximum = paginate(
        courses,
        page
    )

    text = (
        "📚 موادي الدراسية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد المواد: {len(courses)}\n\n"

        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    rows = []

    for item in items:

        rows.append([
            button(
                "📘 " + short(
                    item["fullname"], 50
                ),
                f"c_{item['id']}"
            )
        ])

    if not items:

        text += "\n\nلا توجد مواد."

    rows.extend(
        navigation(
            "courses",
            0,
            page,
            maximum
        )
    )

    rows.extend([
        refresh_button("courses"),
        home_button()
    ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# COURSE CONTENT FILTERS
# ==========================================

def module_filter(module, kind):

    category = module_kind(module)

    groups = {
        "files": {
            "pdf",
            "file"
        },

        "lect": {
            "lecture",
            "video",
            "pdf",
            "file",
            "link"
        },

        "videos": {
            "video"
        },

        "announce": {
            "announcement",
            "forum",
            "post"
        }
    }

    return category in groups.get(
        kind,
        set()
    )


# ==========================================
# COURSE DASHBOARD
# ==========================================

async def show_course(
    context,
    tg_id,
    user,
    cid,
    force=False
):

    course, modules = await get_course(
        context,
        tg_id,
        user,
        cid,
        force
    )

    files = sum(
        module_filter(m, "files")
        for m in modules
    )

    lectures = sum(
        module_filter(m, "lect")
        for m in modules
    )

    videos = sum(
        module_filter(m, "videos")
        for m in modules
    )

    announcements = sum(
        module_filter(m, "announce")
        for m in modules
    )

    assignments = sum(
        module_kind(m) == "assign"
        for m in modules
    )

    quizzes = sum(
        module_kind(m) == "quiz"
        for m in modules
    )

    text = (
        f"📘 {short(course['fullname'], 180)}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "اختر القسم المطلوب."
    )

    rows = [
        [
            button(
                f"📚 المحاضرات ({lectures})",
                f"lect_{cid}"
            )
        ],

        [
            button(
                f"📄 الملفات ({files})",
                f"files_{cid}"
            ),

            button(
                f"🎥 الفيديوهات ({videos})",
                f"videos_{cid}"
            )
        ],

        [
            button(
                f"📝 الواجبات ({assignments})",
                f"assign_course_{cid}"
            ),

            button(
                f"📋 الاختبارات ({quizzes})",
                f"qcourse_{cid}"
            )
        ],

        [
            button(
                f"📢 الإعلانات ({announcements})",
                f"announce_{cid}"
            )
        ],

        [
            button(
                "📊 تقدمي في المادة",
                f"progress_{cid}"
            )
        ],

        refresh_button(
            "course",
            cid
        ),

        [
            button(
                "↩ موادي",
                "courses"
            )
        ],

        home_button()
    ]

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# COURSE MODULE LIST
# ==========================================

async def show_modules(
    context,
    tg_id,
    user,
    cid,
    kind,
    page=0,
    force=False
):

    course, modules = await get_course(
        context,
        tg_id,
        user,
        cid,
        force
    )

    modules = [
        item for item in modules
        if module_filter(item, kind)
    ]

    items, page, maximum = paginate(
        modules,
        page
    )

    titles = {
        "files": "📄 الملفات",
        "lect": "📚 المحاضرات",
        "videos": "🎥 الفيديوهات",
        "announce": "📢 الإعلانات"
    }

    text = (
        f"{titles[kind]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{short(course['fullname'], 120)}\n\n"

        f"عدد العناصر: {len(modules)}\n"

        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    rows = []

    for item in items:

        _, icon, _ = radar.classify_module(
            item
        )

        name = short(
            item.get("name"),
            100
        )

        mid = str(item["id"])

        callback = f"file_{cid}_{mid}"

        if len(callback.encode()) <= 64:

            rows.append([
                button(
                    f"{icon} {name[:50]}",
                    callback
                )
            ])

    if not items:

        text += "\n\nلا يوجد محتوى."

    rows.extend(
        navigation(
            kind,
            cid,
            page,
            maximum
        )
    )

    rows.extend([
        refresh_button(kind, cid),

        [
            button(
                "↩ العودة للمادة",
                f"c_{cid}"
            )
        ],

        home_button()
    ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# INDIVIDUAL MODULE
# ==========================================

async def find_module(
    context,
    tg_id,
    user,
    cid,
    mid
):

    course, modules = await get_course(
        context,
        tg_id,
        user,
        cid
    )

    module = next(
        (
            item for item in modules
            if str(item["id"]) == str(mid)
        ),
        None
    )

    if not module:

        raise MoodleError(
            "Module unavailable"
        )

    return course, module


async def show_module(
    context,
    tg_id,
    user,
    cid,
    mid
):

    course, module = await find_module(
        context,
        tg_id,
        user,
        cid,
        mid
    )

    _, icon, label = radar.classify_module(
        module
    )

    text = (
        f"{icon} {label}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📘 {short(course['fullname'], 120)}\n\n"

        f"📌 {short(module.get('name'), 180)}"
    )

    rows = []

    if module.get("modname") in (
        "resource",
        "folder"
    ):

        rows.append([
            button(
                "📥 تحميل الملف",
                f"dl_{cid}_{mid}"
            )
        ])

    url = safe_moodle_url(
        module.get("url")
    )

    if url:

        rows.append([
            B(
                "🌐 فتح المحتوى",
                url=url
            )
        ])

    rows.extend([
        [
            button(
                "📊 تقدمي الدراسي",
                f"progress_{cid}"
            )
        ],

        [
            button(
                "↩ العودة للمادة",
                f"c_{cid}"
            )
        ],

        home_button()
    ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# FILE DOWNLOAD
# ==========================================

def download_module(user, module):

    with Moodle(user["token"]) as api:

        return api.download_file(
            module,
            Config.MAX_FILE_SIZE
        )


async def send_file(
    context,
    tg_id,
    user,
    cid,
    mid
):

    _, module = await find_module(
        context,
        tg_id,
        user,
        cid,
        mid
    )

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل الملف"
    )

    result = await bg(
        download_module,
        user,
        module
    )

    allowed, reason = await bg(
        security.can_access,
        tg_id
    )

    if not allowed:

        await security.show_access_denied(
            context,
            tg_id,
            reason
        )

        return

    current = await bg(
        db.get_user,
        tg_id
    )

    if (
        not current
        or current["moodle_id"] != user["moodle_id"]
    ):

        return

    await context.bot.send_document(
        chat_id=tg_id,

        document=InputFile(
            io.BytesIO(result["data"]),
            filename=result["filename"]
        ),

        caption="Azhar Plus"
    )

    await ui.render(
        context,
        tg_id,
        "✅ تم إرسال الملف.",
        back(
            f"file_{cid}_{mid}"
        )
    )


# ==========================================
# ASSIGNMENTS / QUIZZES / CALENDAR
# ==========================================

STATUS = {
    "new": "لم يتم التسليم",
    "draft": "مسودة",
    "submitted": "تم التسليم",
    "open": "متاح",
    "ended": "انتهى",
    "not_started": "لم يبدأ",
    "unknown": "غير معروف"
}


EVENT_LOADERS = {
    "assign": fetch_assignments,
    "quizzes": fetch_quizzes,
    "calendar": fetch_events
}


EVENT_TITLES = {
    "assign": "📝 واجباتي",
    "quizzes": "📋 اختباراتي",
    "calendar": "📅 التقويم"
}


async def get_events(
    context,
    tg_id,
    user,
    kind,
    force=False
):

    return await cached_load(
        context,
        tg_id,
        user,
        f"events:{kind}",
        EVENT_LOADERS[kind],
        user,
        title="جاري التحميل",
        force=force
    )


async def show_events(
    context,
    tg_id,
    user,
    kind,
    cid=0,
    page=0,
    force=False
):

    items = await get_events(
        context,
        tg_id,
        user,
        kind,
        force
    )

    if cid:

        items = [
            item for item in items
            if str(
                item.get("course_id")
                or item.get("course")
            ) == str(cid)
        ]

    count = len(items)

    items, page, maximum = paginate(
        items,
        page
    )

    text = (
        f"{EVENT_TITLES[kind]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد النتائج: {count}\n\n"
    )

    rows = []

    for item in items:

        name = short(
            item.get("name")
            or item.get("fullname"),
            120
        )

        deadline = (
            item.get("deadline")
            or item.get("duedate")
            or item.get("timeclose")
            or 0
        )

        course_name = short(
            item.get("course_name")
            or item.get("course"),
            80
        )

        text += f"📌 {name}\n"

        if course_name:

            text += f"📘 {course_name}\n"

        text += (
            f"📅 {date_text(deadline)}\n"
        )

        if kind != "calendar":

            status = STATUS.get(
                item.get("status"),
                "غير معروف"
            )

            text += f"الحالة: {status}\n"

        text += "\n"

        if kind == "assign":

            rows.append([
                button(
                    "📝 " + name[:45],
                    f"a_{item['id']}"
                )
            ])

        else:

            url = safe_moodle_url(
                item.get("url")
            )

            if url:

                rows.append([
                    B(
                        name[:45],
                        url=url
                    )
                ])

    if not items:

        text += "لا توجد نتائج."

    text += (
        f"\nالصفحة: {page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(
            kind,
            cid,
            page,
            maximum
        )
    )

    rows.append(
        refresh_button(
            kind,
            cid
        )
    )

    if cid:

        rows.append([
            button(
                "↩ المادة",
                f"c_{cid}"
            )
        ])

    rows.append(home_button())

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# ASSIGNMENT DETAILS
# ==========================================

async def show_assignment(
    context,
    tg_id,
    user,
    aid
):

    assignments = await get_events(
        context,
        tg_id,
        user,
        "assign"
    )

    item = next(
        (
            a for a in assignments
            if str(a["id"]) == str(aid)
        ),
        None
    )

    if not item:

        raise MoodleError(
            "Assignment unavailable"
        )

    status = STATUS.get(
        item.get("status"),
        "غير معروف"
    )

    text = (
        "📝 تفاصيل الواجب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📌 {short(item.get('name'), 160)}\n\n"

        f"📘 {short(item.get('course_name'), 120)}\n\n"

        f"الحالة: {status}\n\n"

        f"📅 موعد التسليم:\n"

        f"{date_text(item.get('duedate'))}"
    )

    rows = []

    url = safe_moodle_url(
        item.get("url")
    )

    if url:

        rows.append([
            B(
                "🌐 فتح الواجب",
                url=url
            )
        ])

    rows.extend([
        [
            button(
                "↩ واجباتي",
                "assign"
            )
        ],

        home_button()
    ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# NOTIFICATION SETTINGS
# ==========================================

def announcements_enabled(tg_id):

    with db.database() as cur:

        cur.execute("""
            SELECT 1
            FROM admin_opt_out
            WHERE telegram_id = %s
        """, (tg_id,))

        return cur.fetchone() is None


async def show_settings(
    context,
    tg_id,
    user
):

    enabled = bool(
        user.get("notifications")
    )

    announcements = await bg(
        announcements_enabled,
        tg_id
    )

    text = (
        "🔔 الإشعارات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"إشعارات المواد: "
        f"{'مفعلة ✅' if enabled else 'متوقفة 🔕'}\n\n"

        f"الإعلانات: "
        f"{'مفعلة ✅' if announcements else 'متوقفة 🔕'}"
    )

    rows = [
        [
            button(
                "إيقاف إشعارات المواد"
                if enabled else
                "تفعيل إشعارات المواد",

                "notify_off"
                if enabled else
                "notify_on"
            )
        ],

        [
            button(
                "إيقاف الإعلانات"
                if announcements else
                "تفعيل الإعلانات",

                "ann_off"
                if announcements else
                "ann_on"
            )
        ],

        [
            button(
                "📋 سجل الإشعارات",
                "notify_history"
            )
        ],

        home_button()
    ]

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


async def show_notification_history(
    context,
    tg_id
):

    records = await bg(
        db.get_last_notifications,
        tg_id,
        5
    )

    text = (
        "📋 سجل الإشعارات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    for item in records:

        text += (
            f"🔔 {short(item.get('title'), 120)}\n"

            f"{short(item.get('body'), 250)}\n\n"
        )

    if not records:

        text += "لا توجد إشعارات."

    await ui.render(
        context,
        tg_id,
        text,
        back("settings")
    )


# ==========================================
# ABOUT / HELP
# ==========================================

async def show_help(
    context,
    tg_id,
    kind
):

    if kind == "about":

        text = (
            "🎓 Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "مساعدك لمتابعة موادك ومواعيدك "
            "في جامعة الأزهر - غزة.\n\n"

            "مشروع طلابي مستقل عن الجامعة.\n\n"

            "👨‍💻 تطوير: علي شبير"
        )

    elif kind == "privacy":

        text = (
            "🔒 الخصوصية\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "لا نحفظ كلمة مرور حسابك الجامعي.\n\n"

            "نحتفظ بجلسة الدخول مشفرة "
            "لتتمكن من متابعة موادك.\n\n"

            "يمكنك فك الربط في أي وقت."
        )

    else:

        text = (
            "❓ المساعدة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "1. اضغط ربط حسابي.\n\n"

            "2. أدخل رقمك الجامعي.\n\n"

            "3. أدخل كلمة المرور.\n\n"

            "بعد الربط يمكنك متابعة موادك "
            "وواجباتك واختباراتك."
        )

    await ui.render(
        context,
        tg_id,
        text,
        markup([
            [
                button(
                    "🔗 ربط حسابي",
                    "link"
                )
            ],

            [
                button(
                    "🔒 الخصوصية",
                    "privacy"
                )
            ],

            home_button()
        ])
    )


# ==========================================
# ADMIN RADAR SETTINGS
# ==========================================

def radar_enabled():

    return admin.get_setting(
        "radar_enabled",
        "1"
    ) == "1"


def toggle_radar(admin_id):

    admin.require_admin(admin_id)

    with db.database() as cur:

        cur.execute("""
            INSERT INTO admin_settings (
                setting_key,
                setting_value
            )

            VALUES ('radar_enabled', '0')

            ON CONFLICT (setting_key)

            DO UPDATE SET

                setting_value = CASE

                    WHEN admin_settings.setting_value = '1'
                    THEN '0'

                    ELSE '1'

                END
        """)

    admin.audit(
        admin_id,
        "radar_setting_changed"
    )


async def admin_features(
    context,
    tg_id
):

    enabled = await bg(
        radar_enabled
    )

    await ui.render(
        context,
        tg_id,
        (
            "⚙️ إدارة خصائص البوت\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"الإشعارات: "
            f"{'مفعلة ✅' if enabled else 'متوقفة 🔕'}"
        ),
        markup([
            [
                button(
                    "🔕 إيقاف الإشعارات"
                    if enabled else
                    "🔔 تفعيل الإشعارات",

                    "admin_radar_toggle"
                )
            ],

            [
                button(
                    "🛠 الصيانة",
                    "admin_maintenance"
                ),

                button(
                    "✨ الذكاء الاصطناعي",
                    "admin_ai"
                )
            ],

            [
                button(
                    "📊 نشاط المستخدمين",
                    "admin_activity"
                )
            ],

            [
                button(
                    "⚠️ سجل الأخطاء",
                    "admin_errors"
                )
            ],

            [
                button(
                    "↩ لوحة الإدارة",
                    "admin"
                )
            ]
        ])
    )


# ==========================================
# ADMIN ROUTER
# ==========================================

BROADCAST_ROUTES = {
    "admin_broadcast",
    "admin_message",
    "admin_group",
    "admin_send_all",
    "admin_send_one",
    "admin_send_selected",
    "admin_send_course",
    "admin_history"
}


async def route_admin(
    update,
    context,
    data
):

    tg_id = update.effective_user.id

    query = update.callback_query

    if not kb.is_admin(tg_id):

        await query.answer(
            "غير مصرح لك.",
            show_alert=True
        )

        return

    if (
        data.startswith((
            "bc_",
            "admin_msg_"
        ))

        or data in BROADCAST_ROUTES
    ):

        await clear_flow(
            context,
            tg_id,
            "broadcast"
        )

        await broadcast.handle_broadcast_callback(
            update,
            context
        )

        return

    if data.startswith((
        "mod_",
        "admin_block_",
        "admin_unblock_"
    )):

        await clear_flow(
            context,
            tg_id,
            "moderation"
        )

        await moderation.handle_moderation_callback(
            update,
            context
        )

        return

    if data.startswith((
        "admin_doblock_",
        "admin_confirm_"
    )):

        await query.answer(
            "هذا الزر غير متاح.",
            show_alert=True
        )

        return

    await clear_flow(
        context,
        tg_id,
        "admin"
    )

    if data == "admin_errors":

        await query.answer()

        await security.show_error_log(
            context,
            tg_id
        )

    elif data == "admin_activity":

        await query.answer()

        await security.show_activity(
            context,
            tg_id
        )

    elif data == "admin_features":

        await query.answer()

        await admin_features(
            context,
            tg_id
        )

    elif data == "admin_radar_toggle":

        await query.answer()

        await bg(
            toggle_radar,
            tg_id
        )

        await admin_features(
            context,
            tg_id
        )

    else:

        await admin.handle_admin_callback(
            update,
            context
        )


# ==========================================
# PAGINATED VIEW ROUTER
# ==========================================

async def open_view(
    context,
    tg_id,
    user,
    kind,
    cid=0,
    page=0,
    force=False
):

    if kind == "courses":

        await show_courses(
            context,
            tg_id,
            user,
            page,
            force
        )

    elif kind == "course":

        await show_course(
            context,
            tg_id,
            user,
            cid,
            force
        )

    elif kind in (
        "assign",
        "quizzes",
        "calendar"
    ):

        await show_events(
            context,
            tg_id,
            user,
            kind,
            cid,
            page,
            force
        )

    elif kind in (
        "files",
        "lect",
        "videos",
        "announce"
    ):

        await show_modules(
            context,
            tg_id,
            user,
            cid,
            kind,
            page,
            force
        )

    else:

        await ui.show_error(
            context,
            tg_id,
            "هذه الصفحة غير متاحة."
        )


# ==========================================
# MAIN CALLBACK ROUTER
# ==========================================

@serialized
async def callback_handler(
    update,
    context
):

    query = update.callback_query

    if not private(update):

        await query.answer(
            "استخدم المحادثة الخاصة.",
            show_alert=True
        )

        return

    tg_id = update.effective_user.id

    data = query.data or ""

    try:

        current = await ui.is_main_message(
            query
        )

        external_navigation = (
            data in (
                "home",
                "analytics",
                "focus",
                "relink"
            )

            or data.startswith((
                "c_",
                "file_",
                "a_"
            ))
        )

        if not current and not external_navigation:

            await query.answer(
                "افتح القائمة الرئيسية مجدداً.",
                show_alert=True
            )

            return

        if data == "confirm_unlink":

            await query.answer()

            await bg(
                db.unlink_user,
                tg_id
            )

            clear_cache(context)

            await clear_flow(
                context,
                tg_id
            )

            await ui.render(
                context,
                tg_id,
                "✅ تم فك ربط الحساب.",
                markup([
                    [
                        button(
                            "🔗 ربط حسابي",
                            "link"
                        )
                    ],

                    home_button()
                ])
            )

            return

        if not await access_allowed(
            update,
            context
        ):
            return

        await bg(
            security.track_activity,
            tg_id
        )

        if (
            data == "admin"

            or data.startswith((
                "admin_",
                "bc_",
                "mod_"
            ))
        ):

            await route_admin(
                update,
                context,
                data
            )

            return

        if data in (
            "link",
            "relink"
        ):

            await query.answer()

            await start_link(
                context,
                tg_id
            )

            return

        if data in (
            "home",
            "cancel_link"
        ):

            await query.answer()

            await show_home(
                context,
                tg_id
            )

            return

        if data in (
            "help",
            "about",
            "privacy"
        ):

            await query.answer()

            await clear_flow(
                context,
                tg_id
            )

            await show_help(
                context,
                tg_id,
                data
            )

            return

        if data == "unlink":

            await query.answer()

            await ask_unlink(
                context,
                tg_id
            )

            return

        user = await bg(
            db.get_user,
            tg_id
        )

        if not user:

            await query.answer()

            await show_home(
                context,
                tg_id
            )

            return

        study_route = (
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

        if study_route:

            await clear_flow(
                context,
                tg_id,
                "study"
            )

            await study.handle_study_callback(
                update,
                context,
                user
            )

            return

        await query.answer()

        await clear_flow(
            context,
            tg_id
        )

        if data == "courses":

            await show_courses(
                context,
                tg_id,
                user
            )

        elif data.startswith("c_"):

            cid = int(data[2:])

            await show_course(
                context,
                tg_id,
                user,
                cid
            )

        elif data in (
            "assign",
            "quizzes",
            "calendar"
        ):

            await show_events(
                context,
                tg_id,
                user,
                data
            )

        elif data.startswith("assign_course_"):

            cid = int(
                data.removeprefix(
                    "assign_course_"
                )
            )

            await show_events(
                context,
                tg_id,
                user,
                "assign",
                cid
            )

        elif data.startswith("qcourse_"):

            cid = int(
                data.removeprefix(
                    "qcourse_"
                )
            )

            await show_events(
                context,
                tg_id,
                user,
                "quizzes",
                cid
            )

        elif data.startswith("file_"):

            cid, mid = data[5:].split(
                "_",
                1
            )

            await show_module(
                context,
                tg_id,
                user,
                int(cid),
                mid
            )

        elif data.startswith("dl_"):

            cid, mid = data[3:].split(
                "_",
                1
            )

            await send_file(
                context,
                tg_id,
                user,
                int(cid),
                mid
            )

        elif data.startswith("a_"):

            await show_assignment(
                context,
                tg_id,
                user,
                data[2:]
            )

        elif data.startswith((
            "files_",
            "lect_",
            "videos_",
            "announce_"
        )):

            kind, cid = data.split(
                "_",
                1
            )

            await show_modules(
                context,
                tg_id,
                user,
                int(cid),
                kind
            )

        elif data.startswith("v:"):

            _, kind, cid, page = data.split(":")

            await open_view(
                context,
                tg_id,
                user,
                kind,
                int(cid),
                int(page)
            )

        elif data.startswith("r:"):

            _, kind, cid = data.split(":")

            await open_view(
                context,
                tg_id,
                user,
                kind,
                int(cid),
                force=True
            )

        elif data == "account":

            await show_account(
                context,
                tg_id,
                user
            )

        elif data == "settings":

            await show_settings(
                context,
                tg_id,
                user
            )

        elif data in (
            "notify_on",
            "notify_off"
        ):

            await bg(
                db.set_notifications,
                tg_id,
                int(data == "notify_on")
            )

            user = await bg(
                db.get_user,
                tg_id
            )

            await show_settings(
                context,
                tg_id,
                user
            )

        elif data in (
            "ann_on",
            "ann_off"
        ):

            await bg(
                admin.set_announcement_preference,
                tg_id,
                data == "ann_on"
            )

            await show_settings(
                context,
                tg_id,
                user
            )

        elif data == "notify_history":

            await show_notification_history(
                context,
                tg_id
            )

        else:

            await ui.render(
                context,
                tg_id,
                "هذه الخاصية غير متاحة حالياً.",
                back()
            )

    except SessionExpiredError:

        clear_cache(context)

        await ui.render(
            context,
            tg_id,
            (
                "⚠️ انتهت جلسة حسابك الجامعي.\n\n"

                "يرجى إعادة الربط."
            ),
            markup([
                [
                    button(
                        "🔗 إعادة الربط",
                        "relink"
                    )
                ],

                home_button()
            ])
        )

    except FileTooLargeError:

        await ui.show_error(
            context,
            tg_id,
            "حجم الملف أكبر من الحد المسموح."
        )

    except MoodleError as error:

        await bg(
            security.record_error,
            "moodle",
            error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر تحميل البيانات. حاول مجدداً."
        )

    except Exception as error:

        await bg(
            security.record_error,
            "interface",
            error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر تنفيذ العملية. حاول مجدداً."
        )


# ==========================================
# MESSAGE ROUTER
# ==========================================

@serialized
async def message_handler(
    update,
    context
):

    if not private(update):
        return

    if not update.message:
        return

    tg_id = update.effective_user.id

    try:

        if not await access_allowed(
            update,
            context
        ):

            if context.user_data.get(
                "link_state"
            ) == "password":

                await delete_input_safely(
                    update,
                    context
                )

            return

        await bg(
            security.track_activity,
            tg_id
        )

        if await handle_link_message(
            update,
            context
        ):

            return

        if kb.is_admin(tg_id):

            if await moderation.handle_moderation_message(
                update,
                context
            ):

                return

            if await broadcast.handle_broadcast_message(
                update,
                context
            ):

                return

            if await admin.handle_admin_message(
                update,
                context
            ):

                return

        user = await bg(
            db.get_user,
            tg_id
        )

        if user:

            if await study.handle_study_message(
                update,
                context,
                user
            ):

                return

        await show_home(
            context,
            tg_id
        )

    except SessionExpiredError:

        clear_cache(context)

        await ui.render(
            context,
            tg_id,
            "انتهت جلسة حسابك. يرجى إعادة الربط.",
            markup([
                [
                    button(
                        "🔗 إعادة الربط",
                        "relink"
                    )
                ],

                home_button()
            ])
        )

    except Exception as error:

        await bg(
            security.record_error,
            "telegram",
            error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر تنفيذ العملية."
        )


# ==========================================
# BACKGROUND JOBS
# ==========================================

async def radar_job(context):

    if not await bg(radar_enabled):
        return

    if await bg(
        admin.maintenance_enabled
    ):
        return

    await radar.check_reminders(
        context
    )


async def broadcast_job(context):

    await broadcast.broadcast_worker(
        context
    )


async def focus_job(context):

    await study.focus_worker(
        context
    )


async def cleanup_cache_job(context):

    now = time.monotonic()

    for user_data in list(
        context.application.user_data.values()
    ):

        cache = user_data.get(
            "moodle_cache"
        )

        if not cache:
            continue

        for key in list(cache):

            if cache[key]["expires"] <= now:

                cache.pop(key, None)

        if not cache:

            user_data.pop(
                "moodle_cache",
                None
            )


# ==========================================
# POST INITIALIZATION
# ==========================================

async def post_init(application):

    global READY

    await application.bot.set_my_commands([
        (
            "start",
            "القائمة الرئيسية"
        )
    ])

    application.job_queue.run_repeating(
        radar_job,
        interval=Config.NOTIFICATION_INTERVAL,
        first=60,
        name="azhar_radar"
    )

    application.job_queue.run_repeating(
        broadcast_job,
        interval=10,
        first=5,
        name="azhar_broadcast"
    )

    application.job_queue.run_repeating(
        focus_job,
        interval=15,
        first=15,
        name="azhar_focus"
    )

    application.job_queue.run_repeating(
        cleanup_cache_job,
        interval=60,
        first=60,
        name="azhar_cache_cleanup"
    )

    READY = True

    print(
        f"AZHAR PLUS {VERSION} READY",
        flush=True
    )

    print(
        "Unique account linking: enabled",
        flush=True
    )

    print(
        "Smart cache: enabled",
        flush=True
    )

    print(
        "Concurrent updates: 8",
        flush=True
    )


# ==========================================
# INITIALIZE ALL ENGINES
# ==========================================

def initialize():

    Config.validate()

    db.init_database()

    db.init_unique_moodle_link()

    ui.init_interface()

    radar.init_notifications()

    ai.init_ai()

    admin.init_admin()

    moderation.init_moderation()

    security.init_security()

    broadcast.init_broadcast()

    study.init_study()

    print(
        "All Azhar engines initialized",
        flush=True
    )


# ==========================================
# MAIN APPLICATION
# ==========================================

def main():

    initialize()

    threading.Thread(
        target=run_web,
        daemon=True
    ).start()

    application = (
        ApplicationBuilder()

        .token(
            Config.TOKEN
        )

        .concurrent_updates(
            MAX_CONCURRENT_UPDATES
        )

        .connection_pool_size(32)

        .pool_timeout(20)

        .post_init(
            post_init
        )

        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start_command
        )
    )

    application.add_handler(
        CommandHandler(
            "id",
            id_command
        )
    )

    application.add_handler(
        CommandHandler(
            "admin",
            admin_command
        )
    )

    application.add_handler(
        CommandHandler(
            "unlink",
            unlink_command
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            callback_handler
        )
    )

    application.add_handler(
        MessageHandler(
            filters.ALL & ~filters.COMMAND,
            message_handler
        )
    )

    application.add_error_handler(
        security.global_error_handler
    )

    print(
        f"Starting AZHAR PLUS {VERSION}...",
        flush=True
    )

    application.run_polling(
        allowed_updates=[
            "message",
            "callback_query"
        ],

        drop_pending_updates=True
    )

# ==========================================
# AZHAR PLUS - ACCOUNT & SUPPORT INTEGRATION
# ==========================================

import secrets
import support
import account_control as ac


_previous_clear_flow = clear_flow
_previous_link_message = handle_link_message

_previous_callback_handler = callback_handler.__wrapped__
_previous_message_handler = message_handler.__wrapped__
_previous_start_command = start_command.__wrapped__


# ==========================================
# SUPPORT BUTTONS
# ==========================================

def support_button():

    return [
        button(
            "🎧 الدعم والمساعدة",
            "sup_menu"
        )
    ]


# ==========================================
# CLEAR ACTIVE OPERATIONS
# ==========================================

async def clear_flow(
    context,
    tg_id,
    keep=None
):

    await _previous_clear_flow(
        context,
        tg_id,
        keep
    )

    if keep != "support":

        support.clear_support_flow(
            context
        )

    if keep != "unlink":

        context.user_data.pop(
            "unlink_confirmation",
            None
        )


# ==========================================
# NEW HOME SCREEN
# ==========================================

async def show_home(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    user = await bg(
        db.get_user,
        tg_id
    )

    if user:

        fullname = short(
            user.get("fullname"),
            120
        )

        first_name = (
            fullname.split()[0]
            if fullname else "طالب"
        )

        text = (
            "🎓 Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"أهلاً بك، {first_name} 👋"
        )

        rows = [
            [
                button(
                    "📚 موادي",
                    "courses"
                ),
                button(
                    "📝 واجباتي",
                    "assign"
                )
            ],
            [
                button(
                    "📋 اختباراتي",
                    "quizzes"
                ),
                button(
                    "📅 التقويم",
                    "calendar"
                )
            ],
            [
                button(
                    "📊 تقدمي الدراسي",
                    "study"
                ),
                button(
                    "⏱ جلسات التركيز",
                    "focus"
                )
            ],
            [
                button(
                    "🔔 الإشعارات",
                    "settings"
                ),
                button(
                    "👤 حسابي",
                    "account"
                )
            ],
            support_button()
        ]

    else:

        text = (
            "🎓 Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "أهلاً بك 👋\n\n"
            "اربط حسابك الجامعي للبدء."
        )

        rows = [
            [
                button(
                    "🔗 ربط حسابي",
                    "link"
                )
            ],
            support_button(),
            [
                button(
                    "❓ المساعدة",
                    "help"
                )
            ]
        ]

    if kb.is_admin(tg_id):

        rows.append([
            button(
                "🛡 لوحة الإدارة",
                "admin"
            )
        ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# RESTRICTION SCREEN
# ==========================================

async def show_restricted_access(
    context,
    tg_id,
    reason
):

    await clear_flow(
        context,
        tg_id
    )

    rows = []

    if reason == "blocked":

        block = await bg(
            moderation.get_active_block,
            tg_id
        )

        text = (
            moderation.blocked_text(block)
            if block else
            "تم تقييد استخدام حسابك."
        )

        rows.append([
            button(
                "🔓 فك ربط الحساب",
                "unlink"
            )
        ])

    elif reason == "account_restricted":

        restriction = await bg(
            ac.get_current_restriction,
            tg_id
        )

        text = (
            ac.restriction_text(restriction)
            if restriction else
            "يرجى تحديث حالة حسابك."
        )

        rows.extend([
            [
                button(
                    "🔗 ربط حساب آخر",
                    "relink"
                )
            ],
            [
                button(
                    "🔓 فك الربط",
                    "unlink"
                )
            ]
        ])

    elif reason == "maintenance":

        text = (
            "🛠 البوت تحت الصيانة حالياً.\n\n"
            "يرجى المحاولة لاحقاً."
        )

    else:

        text = (
            "تعذر الوصول إلى حسابك حالياً."
        )

    rows.extend([
        support_button(),
        [
            button(
                "🔄 تحديث الحالة",
                "home"
            )
        ]
    ])

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# MAIN ACCESS CONTROL
# ==========================================

async def access_allowed(
    update,
    context
):

    tg_id = update.effective_user.id

    allowed, reason = await bg(
        security.can_access,
        tg_id
    )

    if allowed:
        return True

    if update.callback_query:

        try:

            await update.callback_query.answer()

        except TelegramError:
            pass

    await show_restricted_access(
        context,
        tg_id,
        reason
    )

    return False


# ==========================================
# ACCOUNT ALREADY LINKED
# ==========================================

async def show_duplicate_account(
    context,
    tg_id
):

    await ui.render(
        context,
        tg_id,
        (
            "⚠️ الحساب مرتبط مسبقاً\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "حسابك الجامعي مرتبط بحساب "
            "تيليجرام آخر.\n\n"
            "فك الربط من الحساب السابق أو "
            "تواصل مع الدعم."
        ),
        markup([
            [
                button(
                    "🔄 إعادة المحاولة",
                    "link"
                )
            ],
            [
                button(
                    "⚠️ الحساب ليس معي",
                    "sup_new_stolen"
                )
            ],
            support_button(),
            home_button()
        ])
    )


# ==========================================
# RESTRICTED LOGIN SCREEN
# ==========================================

async def show_restricted_login(
    context,
    tg_id,
    restriction
):

    await ui.render(
        context,
        tg_id,
        ac.restriction_text(restriction),
        markup([
            [
                button(
                    "🔗 ربط حساب آخر",
                    "relink"
                )
            ],
            [
                button(
                    "🚫 الاعتراض على الحظر",
                    "sup_new_ban"
                )
            ],
            support_button(),
            home_button()
        ])
    )


# ==========================================
# SECURE UNIVERSITY ACCOUNT LINKING
# ==========================================

async def handle_link_message(
    update,
    context
):

    user = update.effective_user

    tg_id = user.id

    state = context.user_data.get(
        "link_state"
    )

    if not state:
        return False

    started = context.user_data.get(
        "link_started",
        0
    )

    if (
        state != "password"
        or time.monotonic() - started > 300
        or not update.message.text
    ):

        return await _previous_link_message(
            update,
            context
        )

    university_number = (
        context.user_data.pop(
            "link_username",
            ""
        )
    )

    password = update.message.text

    context.user_data.pop(
        "link_state",
        None
    )

    context.user_data.pop(
        "link_started",
        None
    )

    await delete_input_safely(
        update,
        context
    )

    await ui.loading(
        context,
        tg_id,
        "جاري ربط حسابك"
    )

    try:

        cookie, uid, fullname = await bg(
            login_moodle,
            university_number,
            password
        )

        uid = int(uid)

        # Check the Telegram account,
        # Moodle account and account pair.

        allowed, reason, restriction = await bg(
            security.can_link_account,
            tg_id,
            uid
        )

        if not allowed:

            if restriction:

                await show_restricted_login(
                    context,
                    tg_id,
                    restriction
                )

            else:

                await show_restricted_access(
                    context,
                    tg_id,
                    reason
                )

            return True

        duplicate = await bg(
            linked_to_another_account,
            tg_id,
            uid
        )

        if duplicate:

            await show_duplicate_account(
                context,
                tg_id
            )

            return True

        # Database unique index prevents
        # duplicate links during concurrent logins.

        await bg(
            db.save_user_direct,
            tg_id,
            uid,
            fullname,
            cookie
        )

        clear_cache(context)

        identity_saved = await bg(
            ac.save_identity,
            tg_id,
            uid,
            university_number,
            user.username
        )

        if not identity_saved:

            await ui.render(
                context,
                tg_id,
                "تعذر إكمال الربط. حاول مجدداً.",
                markup([
                    [
                        button(
                            "🔄 إعادة المحاولة",
                            "relink"
                        )
                    ],
                    support_button()
                ])
            )

            return True

        # Recheck access after saving.

        allowed, reason, restriction = await bg(
            security.can_link_account,
            tg_id,
            uid
        )

        if not allowed:

            if restriction:

                await show_restricted_login(
                    context,
                    tg_id,
                    restriction
                )

            else:

                await show_restricted_access(
                    context,
                    tg_id,
                    reason
                )

            return True

        await bg(
            security.track_activity,
            tg_id
        )

    except UniqueViolation as error:

        if (
            error.diag.constraint_name
            != "users_moodle_id_unique"
        ):
            raise

        await show_duplicate_account(
            context,
            tg_id
        )

        return True

    except MoodleError:

        await ui.render(
            context,
            tg_id,
            (
                "⚠️ تعذر ربط الحساب.\n\n"
                "تأكد من بياناتك وحاول مجدداً."
            ),
            markup([
                [
                    button(
                        "🔄 إعادة المحاولة",
                        "link"
                    )
                ],
                support_button(),
                home_button()
            ])
        )

        return True

    finally:

        password = None
        cookie = None

    await show_home(
        context,
        tg_id
    )

    return True


# ==========================================
# ACCOUNT INFORMATION
# ==========================================

async def show_account(
    context,
    tg_id,
    user
):

    identity = await bg(
        support.get_identity,
        tg_id
    )

    identity = identity or {}

    university_number = (
        identity.get("university_number")
        or "غير متوفر"
    )

    text = (
        "👤 حسابي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: "
        f"{short(user.get('fullname'), 150)}\n\n"

        f"الرقم الجامعي: "
        f"{university_number}\n\n"

        "حالة الحساب: مرتبط ✅"
    )

    await ui.render(
        context,
        tg_id,
        text,
        markup([
            [
                button(
                    "🔄 تحديث الربط",
                    "relink"
                )
            ],
            [
                button(
                    "🔓 فك الربط",
                    "unlink"
                )
            ],
            support_button(),
            [
                button(
                    "ℹ️ حول البوت",
                    "about"
                )
            ],
            home_button()
        ])
    )


# ==========================================
# SECURE UNLINK CONFIRMATION
# ==========================================

async def ask_unlink(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    identity = await bg(
        support.get_identity,
        tg_id
    )

    if not identity:

        await ui.render(
            context,
            tg_id,
            "لا يوجد حساب مرتبط.",
            markup([
                support_button(),
                home_button()
            ])
        )

        return

    nonce = secrets.token_hex(6)

    context.user_data[
        "unlink_confirmation"
    ] = {
        "nonce": nonce,
        "moodle_id": identity["moodle_id"],
        "created": time.monotonic()
    }

    await ui.render(
        context,
        tg_id,
        (
            "🔓 فك ربط الحساب\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "قد يؤدي فك الربط إلى حذف "
            "تقدمك الدراسي المحفوظ.\n\n"

            "هل تريد المتابعة؟"
        ),
        markup([
            [
                button(
                    "✅ تأكيد",
                    f"confirm_unlink:{nonce}"
                )
            ],
            [
                button(
                    "❌ إلغاء",
                    "home"
                )
            ]
        ])
    )


async def confirm_safe_unlink(
    context,
    tg_id,
    nonce
):

    confirmation = context.user_data.get(
        "unlink_confirmation"
    )

    if not confirmation:
        return

    if confirmation["nonce"] != nonce:
        return

    if (
        time.monotonic()
        - confirmation["created"] > 300
    ):

        context.user_data.pop(
            "unlink_confirmation",
            None
        )

        await ui.render(
            context,
            tg_id,
            "انتهت مهلة التأكيد.",
            back()
        )

        return

    identity = await bg(
        support.get_identity,
        tg_id
    )

    if (
        not identity
        or identity["moodle_id"]
        != confirmation["moodle_id"]
    ):

        await show_home(
            context,
            tg_id
        )

        return

    context.user_data.pop(
        "unlink_confirmation",
        None
    )

    await bg(
        db.unlink_user,
        tg_id
    )

    clear_cache(context)

    await clear_flow(
        context,
        tg_id
    )

    await ui.render(
        context,
        tg_id,
        "✅ تم فك ربط الحساب.",
        markup([
            [
                button(
                    "🔗 ربط حسابي",
                    "link"
                )
            ],
            support_button(),
            home_button()
        ])
    )


# ==========================================
# START COMMAND
# ==========================================

@serialized
async def start_command(
    update,
    context
):

    if not private(update):
        return

    user = update.effective_user

    try:

        await bg(
            ac.update_telegram_username,
            user.id,
            user.username
        )

    except Exception as error:

        logger.warning(
            "Identity update: %s",
            type(error).__name__
        )

    return await _previous_start_command(
        update,
        context
    )


# ==========================================
# ADVANCED CALLBACK ROUTER
# ==========================================

@serialized
async def callback_handler(
    update,
    context
):

    query = update.callback_query

    if not query:
        return

    if not private(update):

        await query.answer(
            "استخدم المحادثة الخاصة.",
            show_alert=True
        )

        return

    tg_id = update.effective_user.id

    data = query.data or ""

    try:

        # Support remains accessible
        # even during an account restriction.

        if data.startswith((
            "sup_",
            "asup_"
        )):

            if (
                data.startswith("asup_")
                and not kb.is_admin(tg_id)
            ):

                await query.answer(
                    "لا تملك صلاحية الوصول.",
                    show_alert=True
                )

                return

            current = await ui.is_main_message(
                query
            )

            external = (
                data == "sup_menu"

                or data.startswith((
                    "sup_open_",
                    "asup_open_"
                ))
            )

            if not current and not external:

                await query.answer(
                    "افتح القائمة الرئيسية.",
                    show_alert=True
                )

                return

            await clear_flow(
                context,
                tg_id,
                "support"
            )

            await support.handle_support_callback(
                update,
                context
            )

            return

        # Restricted users can unlink,
        # but cannot bypass their bans.

        if (
            data == "unlink"
            or data.startswith(
                "confirm_unlink:"
            )
        ):

            if not await ui.is_main_message(
                query
            ):

                await query.answer(
                    "افتح القائمة الرئيسية.",
                    show_alert=True
                )

                return

            await query.answer()

            if data == "unlink":

                await ask_unlink(
                    context,
                    tg_id
                )

            else:

                nonce = data.split(
                    ":", 1
                )[1]

                await confirm_safe_unlink(
                    context,
                    tg_id,
                    nonce
                )

            return

        if data == "confirm_unlink":

            await query.answer(
                "يرجى إعادة فتح خيار فك الربط.",
                show_alert=True
            )

            return

        # Allow changing the Moodle account
        # when only that account or pair is banned.

        if data in (
            "link",
            "relink"
        ):

            current = await ui.is_main_message(
                query
            )

            if (
                not current
                and data != "relink"
            ):

                await query.answer(
                    "افتح القائمة الرئيسية.",
                    show_alert=True
                )

                return

            allowed, reason = await bg(
                security.can_access,
                tg_id
            )

            await query.answer()

            if (
                allowed
                or reason == "account_restricted"
            ):

                await start_link(
                    context,
                    tg_id
                )

            else:

                await show_restricted_access(
                    context,
                    tg_id,
                    reason
                )

            return

        # Existing menus, administration,
        # courses and study functions.

        return await _previous_callback_handler(
            update,
            context
        )

    except Exception as error:

        await bg(
            security.record_error,
            "interface",
            error
        )

        await ui.render(
            context,
            tg_id,
            "تعذر تنفيذ العملية. حاول مجدداً.",
            markup([
                support_button(),
                home_button()
            ])
        )


# ==========================================
# ADVANCED MESSAGE ROUTER
# ==========================================

@serialized
async def message_handler(
    update,
    context
):

    if not private(update):
        return

    if not update.message:
        return

    tg_id = update.effective_user.id

    try:

        # Handle login input separately
        # so a Moodle restriction cannot
        # prevent linking a different account.

        link_state = context.user_data.get(
            "link_state"
        )

        if link_state:

            allowed, reason = await bg(
                security.can_access,
                tg_id
            )

            if (
                not allowed
                and reason != "account_restricted"
            ):

                if link_state == "password":

                    await delete_input_safely(
                        update,
                        context
                    )

                await show_restricted_access(
                    context,
                    tg_id,
                    reason
                )

                return

            await handle_link_message(
                update,
                context
            )

            return

        # Support is independent from
        # normal student access.

        if context.user_data.get(
            "support_step"
        ):

            await support.handle_support_message(
                update,
                context
            )

            return

        return await _previous_message_handler(
            update,
            context
        )

    except Exception as error:

        if context.user_data.get(
            "link_state"
        ) == "password":

            await delete_input_safely(
                update,
                context
            )

        await bg(
            security.record_error,
            "telegram",
            error
        )

        await ui.render(
            context,
            tg_id,
            "تعذر تنفيذ العملية. حاول مجدداً.",
            markup([
                support_button(),
                home_button()
            ])
        )


# ==========================================
# START AZHAR PLUS
# ==========================================

if __name__ == "__main__":

    main()
