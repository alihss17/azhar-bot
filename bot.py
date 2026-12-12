import os
import io
import time
import asyncio
import logging
import threading

from urllib.parse import urlsplit

from flask import Flask
from waitress import serve

from telegram import (
    Update,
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
# AZHAR PLUS 2.0
# MAIN APPLICATION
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

PAGE_SIZE = 6

app_web = Flask(__name__)

READY = False


# ==========================================
# WEB SERVER
# ==========================================

@app_web.route("/")
def health():

    if READY:
        return "Azhar Plus 2.0 is Running!", 200

    return "Azhar Plus is starting", 503


def run_web():

    serve(
        app_web,
        host=Config.HOST,
        port=Config.PORT,
        threads=2
    )


# ==========================================
# HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function,
        *args
    )


def button(text, data):

    return B(text, callback_data=data)


def markup(rows):

    return K(rows)


def home_button():

    return [
        button(
            "🏠 القائمة الرئيسية",
            "home"
        )
    ]


def back(data="home", label="↩ العودة"):

    return markup([
        [button(label, data)],
        home_button()
    ])


def short(value, limit=100):

    return str(
        value or ""
    ).strip()[:limit]


def private(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type
            == "private"
    )


def module_kind(module):

    return radar.classify_module(module)[0]


def date_text(timestamp):

    return radar.format_date(timestamp)


def safe_moodle_url(url):

    try:

        parsed = urlsplit(
            str(url or "")
        )

        original = urlsplit(
            Config.MOODLE_URL
        )

        if (
            parsed.scheme == "https"
            and parsed.hostname
                == original.hostname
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
# INTERFACE STATE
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

        context.user_data.pop(
            "link_state", None
        )

        context.user_data.pop(
            "link_username", None
        )

        context.user_data.pop(
            "link_started", None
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

    text, keyboard = kb.main_menu(
        user,
        tg_id
    )

    hidden = {

        "ai",

        "smart_exam",

        "planner",

        "flashcards",

        "exam_sos"
    }

    rows = []

    for row in keyboard.inline_keyboard:

        new_row = [

            item

            for item in row

            if item.callback_data not in hidden
        ]

        if new_row:
            rows.append(new_row)

    if user:

        rows.insert(
            0,
            [
                button(
                    "🎯 AZHAR STUDY",
                    "study"
                )
            ]
        )

    else:

        text = (
            "🎓 AZHAR PLUS 2.0\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أهلاً بك في مساعدك الجامعي.\n\n"

            "📚 متابعة المواد والمحاضرات\n"
            "📝 متابعة الواجبات والاختبارات\n"
            "📊 متابعة الإنجاز الدراسي\n"
            "🎯 جلسات التركيز\n"
            "🔔 الإشعارات الذكية\n\n"

            "اربط حسابك الجامعي للبدء.\n\n"

            "━━━━━━━━━━━━━━━━━━\n"

            "جامعة الأزهر - غزة\n"

            "خدمة طلابية غير رسمية\n"

            "👨‍💻 تطوير: علي شبير"
        )

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# COMMANDS
# ==========================================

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

    await delete_input_safely(
        update,
        context
    )

    await show_home(
        context,
        tg_id
    )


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

    await delete_input_safely(
        update,
        context
    )

    await ui.render(
        context,
        tg_id,
        (
            "👤 Telegram ID\n\n"

            f"{tg_id}\n\n"

            f"صلاحيات الإدارة: "
            f"{'مفعلة' if kb.is_admin(tg_id) else 'غير مفعلة'}"
        ),
        back()
    )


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
            "⛔ ليس لديك صلاحيات الإدارة.",
            back()
        )

        return

    await delete_input_safely(
        update,
        context
    )

    await clear_flow(
        context,
        tg_id
    )

    await admin.show_admin(
        context,
        tg_id
    )


# ==========================================
# MOODLE ACCOUNT LINKING
# ==========================================

async def start_link(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    context.user_data[
        "link_state"
    ] = "username"

    context.user_data[
        "link_started"
    ] = time.monotonic()

    await ui.render(
        context,
        tg_id,
        (
            "🔗 ربط الحساب الجامعي\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أرسل رقمك الجامعي.\n\n"

            "هذه خدمة طلابية غير رسمية."
        ),
        markup([

            [
                button(
                    "❌ إلغاء",
                    "cancel_link"
                )
            ]
        ])
    )


def login_moodle(username, password):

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
                        "🔗 إعادة المحاولة",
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
            "⚠️ أرسل البيانات كنص.",
            kb.cancel_kb()
        )

        return True

    if state == "username":

        username = (
            update.message.text.strip()
        )

        if (
            not username.isdecimal()
            or len(username) > 30
        ):

            await ui.render(
                context,
                tg_id,
                "⚠️ أرسل رقماً جامعياً صالحاً.",
                kb.cancel_kb()
            )

            return True

        context.user_data[
            "link_username"
        ] = username

        context.user_data[
            "link_state"
        ] = "password"

        await delete_input_safely(
            update,
            context
        )

        await ui.render(
            context,
            tg_id,
            (
                "🔐 ربط الحساب الجامعي\n"
                "━━━━━━━━━━━━━━━━━━\n\n"

                "أرسل كلمة مرور Moodle.\n\n"

                "لن نخزن كلمة المرور في قاعدة البيانات.\n"

                "سنحاول حذف رسالة كلمة المرور "
                "بعد استلامها.\n\n"

                "تنبيه: محادثات بوتات تيليجرام "
                "ليست مشفرة من طرف إلى طرف."
            ),
            kb.cancel_kb()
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
            "جاري ربط حسابك الجامعي"
        )

        try:

            cookie, uid, fullname = await bg(

                login_moodle,

                username,

                password
            )

            await bg(

                db.save_user_direct,

                tg_id,

                uid,

                fullname,

                cookie
            )

        except MoodleError:

            await ui.render(
                context,
                tg_id,
                (
                    "⚠️ تعذر ربط الحساب.\n\n"

                    "تأكد من بيانات الدخول "
                    "وتوفر منصة Moodle."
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

            password = None

            username = None

        await show_home(
            context,
            tg_id
        )

        return True

    return False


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

            "سيتم حذف جلسة Moodle "
            "المحفوظة في البوت.\n\n"

            "قد يتم حذف بيانات تقدمك "
            "الدراسي المرتبطة بالحساب.\n\n"

            "هل أنت متأكد؟"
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


async def unlink_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await delete_input_safely(
        update,
        context
    )

    await ask_unlink(
        context,
        tg_id
    )


# ==========================================
# MOODLE DATA LOADING
# ==========================================

def fetch_courses(tg_id, user):

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

    broadcast.sync_student_courses(

        tg_id,

        user["moodle_id"],

        courses
    )

    return courses


def fetch_course(user, cid):

    with Moodle(user["token"]) as api:

        courses = api.courses(
            user["moodle_id"]
        )

        course = next(

            (
                item

                for item in courses

                if int(item["id"]) == cid
            ),

            None
        )

        if not course:

            raise MoodleError(
                "المادة غير متاحة."
            )

        modules = api.get_modules(cid)

    return course, modules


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


# ==========================================
# STUDENT COURSES
# ==========================================

async def show_courses(
    context,
    tg_id,
    user,
    page=0
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل المواد"
    )

    courses = await bg(
        fetch_courses,
        tg_id,
        user
    )

    items, page, maximum = paginate(
        courses,
        page
    )

    text = (
        "📚 موادي الدراسية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"عدد المواد: {len(courses)}\n\n"

        "اختر المادة التي تريد عرضها.\n\n"

        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    rows = []

    for item in items:

        rows.append([

            button(
                "📘 " + short(
                    item["fullname"],
                    50
                ),

                f"c_{item['id']}"
            )
        ])

    if not items:

        text += "\n\nلا توجد مواد متاحة."

    rows.extend(
        navigation(
            "courses",
            0,
            page,
            maximum
        )
    )

    rows.append(home_button())

    await ui.render(
        context,
        tg_id,
        text,
        markup(rows)
    )


# ==========================================
# COURSE DASHBOARD
# ==========================================

def module_filter(module, kind):

    category = module_kind(module)

    groups = {

        "files": {
            "pdf", "file"
        },

        "lect": {
            "lecture", "video",
            "pdf", "file", "link"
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


async def show_course(
    context,
    tg_id,
    user,
    cid
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل المادة"
    )

    course, modules = await bg(
        fetch_course,
        user,
        cid
    )

    counts = {

        "files": sum(
            module_filter(m, "files")
            for m in modules
        ),

        "lectures": sum(
            module_filter(m, "lect")
            for m in modules
        ),

        "videos": sum(
            module_filter(m, "videos")
            for m in modules
        ),

        "announcements": sum(
            module_filter(m, "announce")
            for m in modules
        ),

        "assignments": sum(
            module_kind(m) == "assign"
            for m in modules
        ),

        "quizzes": sum(
            module_kind(m) == "quiz"
            for m in modules
        )
    }

    keyboard = kb.course_menu(
        cid,
        counts
    )

    rows = []

    for row in keyboard.inline_keyboard:

        filtered = [

            item

            for item in row

            if not (
                item.callback_data or ""
            ).startswith("ai_")
        ]

        if filtered:
            rows.append(filtered)

    await ui.render(
        context,
        tg_id,
        (
            "📚 AZHAR COURSE\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"📘 {short(course['fullname'], 180)}\n\n"

            "اختر المحتوى الذي تريد عرضه."
        ),
        markup(rows)
    )


# ==========================================
# MODULE LIST
# ==========================================

async def show_modules(
    context,
    tg_id,
    user,
    cid,
    kind,
    page=0
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل المحتوى"
    )

    course, modules = await bg(
        fetch_course,
        user,
        cid
    )

    modules = [

        m for m in modules

        if module_filter(m, kind)
    ]

    items, page, maximum = paginate(
        modules,
        page
    )

    titles = {

        "files": "📄 الملفات",

        "lect": "📚 المحاضرات والمحتوى",

        "videos": "🎥 الفيديوهات",

        "announce": "📢 الإعلانات والمنتديات"
    }

    text = (
        f"{titles[kind]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"{short(course['fullname'], 120)}\n\n"

        f"عدد العناصر: {len(modules)}\n\n"
    )

    rows = []

    for m in items:

        _, icon, _ = radar.classify_module(m)

        name = short(
            m.get("name"),
            100
        )

        mid = str(m["id"])

        callback = f"file_{cid}_{mid}"

        if len(callback.encode()) <= 64:

            rows.append([

                button(
                    f"{icon} {name[:42]}",
                    callback
                )
            ])

        text += (
            f"{icon} {name}\n\n"
        )

    if not items:

        text += "لا يوجد محتوى متاح."

    text += (
        f"\nالصفحة: "
        f"{page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(
            kind,
            cid,
            page,
            maximum
        )
    )

    rows.extend([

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

def find_module(
    user,
    cid,
    mid
):

    course, modules = fetch_course(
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
            "المحتوى غير متاح."
        )

    return course, module


async def show_module(
    context,
    tg_id,
    user,
    cid,
    mid
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل المحتوى"
    )

    course, module = await bg(
        find_module,
        user,
        cid,
        mid
    )

    _, icon, label = (
        radar.classify_module(module)
    )

    text = (
        f"{icon} {label}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📚 {short(course['fullname'], 120)}\n\n"

        f"📌 {short(module.get('name'), 150)}"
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
                "🌐 فتح في Moodle",
                url=url
            )
        ])

    rows.extend([

        [
            button(
                "📊 متابعة تقدمي",
                f"progress_{cid}"
            )
        ],

        [
            button(
                "↩ المادة",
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

def download_module(
    user,
    cid,
    mid
):

    _, module = find_module(
        user,
        cid,
        mid
    )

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

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل الملف"
    )

    result = await bg(
        download_module,
        user,
        cid,
        mid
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

    await context.bot.send_document(

        chat_id=tg_id,

        document=InputFile(

            io.BytesIO(result["data"]),

            filename=result["filename"]
        ),

        caption="📎 AZHAR PLUS"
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


async def show_events(
    context,
    tg_id,
    user,
    kind,
    cid=0,
    page=0
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل المواعيد"
    )

    if kind == "assign":

        items = await bg(
            fetch_assignments,
            user
        )

        title = "📝 الواجبات"

    elif kind == "quizzes":

        items = await bg(
            fetch_quizzes,
            user
        )

        title = "⏱ الاختبارات"

    else:

        items = await bg(
            fetch_events,
            user
        )

        title = "📅 المواعيد الجامعية"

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
        f"{title}\n"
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

            text += f"📚 {course_name}\n"

        text += (
            f"📅 {date_text(deadline)}\n"
        )

        if kind != "calendar":

            status = STATUS.get(

                item.get("status"),

                "غير معروف"
            )

            text += f"📊 {status}\n"

        text += "\n"

        if kind == "assign":

            rows.append([

                button(
                    "📝 " + name[:40],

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
                        name[:40],
                        url=url
                    )
                ])

    if not items:

        text += "لا توجد نتائج متاحة."

    text += (
        f"\nالصفحة: "
        f"{page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(
            kind,
            cid,
            page,
            maximum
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


async def show_assignment(
    context,
    tg_id,
    user,
    aid
):

    await ui.loading(
        context,
        tg_id,
        "جاري تحميل الواجب"
    )

    assignments = await bg(
        fetch_assignments,
        user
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
            "الواجب غير متاح."
        )

    status = STATUS.get(

        item.get("status"),

        "غير معروف"
    )

    text = (
        "📝 تفاصيل الواجب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"📌 {short(item.get('name'), 160)}\n\n"

        f"📚 {short(item.get('course_name'), 120)}\n\n"

        f"📊 الحالة: {status}\n\n"

        f"📅 التسليم:\n"

        f"{date_text(item.get('duedate'))}"
    )

    rows = []

    url = safe_moodle_url(
        item.get("url")
    )

    if url:

        rows.append([

            B(
                "🌐 فتح الواجب في Moodle",
                url=url
            )
        ])

    rows.extend([

        [
            button(
                "↩ الواجبات",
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

    await ui.render(
        context,
        tg_id,
        (
            "🔔 إعدادات الإشعارات\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"إشعارات Moodle: "
            f"{'مفعلة ✅' if enabled else 'متوقفة 🔕'}\n\n"

            f"إعلانات الإدارة: "
            f"{'مفعلة ✅' if announcements else 'متوقفة 🔕'}"
        ),
        markup([

            [
                button(

                    "🔕 إيقاف إشعارات Moodle"
                    if enabled else
                    "🔔 تفعيل إشعارات Moodle",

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
        ])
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

        text += "لا توجد إشعارات مسجلة."

    await ui.render(
        context,
        tg_id,
        text,
        back("settings")
    )


# ==========================================
# GLOBAL RADAR CONTROL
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

            f"AZHAR RADAR: "
            f"{'مفعل ✅' if enabled else 'متوقف 🔕'}"
        ),
        markup([

            [
                button(

                    "🔕 إيقاف RADAR"
                    if enabled else
                    "🔔 تفعيل RADAR",

                    "admin_radar_toggle"
                )
            ],

            [
                button(
                    "🛠 وضع الصيانة",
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
                    "↩ لوحة التحكم",
                    "admin"
                )
            ]
        ])
    )


# ==========================================
# ADMIN ROUTING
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

    # Disable legacy direct-action routes.

    if data.startswith((

        "admin_doblock_",

        "admin_confirm_"
    )):

        await query.answer(
            "هذا الزر قديم.",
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
# CALLBACK ROUTER
# ==========================================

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

        # Allow navigation from notification
        # messages but reject obsolete actions.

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
                "هذا الزر قديم. استخدم /start",
                show_alert=True
            )

            return

        # Account deletion remains available.

        if data == "confirm_unlink":

            await query.answer()

            await bg(
                db.unlink_user,
                tg_id
            )

            await clear_flow(
                context,
                tg_id
            )

            await ui.render(
                context,
                tg_id,
                "✅ تم فك ربط الحساب.",
                back()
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

            await ui.render(
                context,
                tg_id,
                (
                    "🎓 AZHAR PLUS\n"
                    "━━━━━━━━━━━━━━━━━━\n\n"

                    "خدمة طلابية غير رسمية "
                    "لطلاب جامعة الأزهر - غزة.\n\n"

                    "يتم الربط بحساب Moodle "
                    "باستخدام بيانات الدخول.\n\n"

                    "لا نخزن كلمة المرور، "
                    "ونحفظ جلسة الدخول مشفرة.\n\n"

                    "يمكنك فك الربط باستخدام /unlink.\n\n"

                    "👨‍💻 تطوير: علي شبير\n"

                    f"الإصدار: {Config.APP_VERSION}"
                ),
                back()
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
                "_", 1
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
                "_", 1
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
                "_", 1
            )

            await show_modules(
                context,
                tg_id,
                user,
                int(cid),
                kind
            )

        elif data.startswith("v:"):

            _, kind, cid, page = data.split(
                ":"
            )

            cid = int(cid)

            page = int(page)

            if kind == "courses":

                await show_courses(
                    context,
                    tg_id,
                    user,
                    page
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
                    page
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
                    page
                )

        elif data == "account":

            text, keyboard = kb.account_menu(
                user
            )

            await ui.render(
                context,
                tg_id,
                text,
                keyboard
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

            enabled = data == "notify_on"

            await bg(

                db.set_notifications,

                tg_id,

                int(enabled)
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

        await ui.render(
            context,
            tg_id,
            (
                "⚠️ انتهت جلسة Moodle.\n\n"

                "أعد ربط حسابك الجامعي."
            ),
            kb.session_expired_kb()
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
            (
                "تعذر تحميل البيانات من Moodle.\n"

                "حاول مرة أخرى."
            )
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
            "حدث خطأ أثناء تنفيذ العملية."
        )


# ==========================================
# MESSAGE ROUTER
# ==========================================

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

        await ui.render(
            context,
            tg_id,
            "⚠️ انتهت جلسة Moodle.",
            kb.session_expired_kb()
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

    if await bg(admin.maintenance_enabled):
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


# ==========================================
# POST INITIALIZATION
# ==========================================

async def post_init(application):

    global READY

    await application.bot.set_my_commands([

        ("start", "القائمة الرئيسية"),

        ("id", "رقم حسابك"),

        ("unlink", "فك ربط الحساب")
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

    READY = True

    print(
        "AZHAR PLUS 2.0 READY",
        flush=True
    )


# ==========================================
# DATABASE INITIALIZATION
# ==========================================

def initialize():

    Config.validate()

    db.init_database()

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
# MAIN
# ==========================================

def main():

    initialize()

    threading.Thread(

        target=run_web,

        daemon=True

    ).start()

    application = (

        ApplicationBuilder()

        .token(Config.TOKEN)

        .concurrent_updates(False)

        .connection_pool_size(16)

        .pool_timeout(30)

        .post_init(post_init)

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

            filters.ALL
            & ~filters.COMMAND,

            message_handler
        )
    )

    application.add_error_handler(

        security.global_error_handler
    )

    print(
        "Starting AZHAR PLUS 2.0...",
        flush=True
    )

    application.run_polling(

        allowed_updates=[

            "message",

            "callback_query"
        ],

        drop_pending_updates=True
    )


if __name__ == "__main__":

    main()
