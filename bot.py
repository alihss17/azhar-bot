import io
import time
import secrets
import asyncio
import logging
import threading
import weakref

from functools import wraps
from types import SimpleNamespace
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
import support
import account_control as ac

from moodle import (
    Moodle,
    MoodleError,
    SessionExpiredError,
    FileTooLargeError
)


# ==========================================
# AZHAR PLUS 2.1
# MAIN APPLICATION
# ==========================================

VERSION = "2.1.0"

Config.APP_VERSION = VERSION

PAGE_SIZE = Config.PAGE_SIZE
CACHE_TTL = Config.CACHE_TTL
MAX_CACHE_ENTRIES = 24

AI_FLOW_TIMEOUT = 900
EXAM_TIMEOUT = 3600
SIMULATION_MINUTES = 20

READY = False

app_web = Flask(__name__)

_user_locks = weakref.WeakValueDictionary()

logging.basicConfig(level=logging.WARNING)

for name in (
    "httpx",
    "httpcore",
    "werkzeug",
    "waitress",
    "apscheduler"
):
    logging.getLogger(name).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


# ==========================================
# WEB SERVER
# ==========================================

@app_web.route("/")
def health():

    if READY:
        return f"Azhar Plus {VERSION} is Running!", 200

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
        function, *args
    )


def button(text, data):

    return B(text, callback_data=data)


def markup(rows):

    return K([row for row in rows if row])


def home_button():

    return [button("🏠 الرئيسية", "home")]


def support_button():

    return [
        button("🎧 الدعم والمساعدة", "sup_menu")
    ]


def back(data="home", label="↩ العودة"):

    rows = [[button(label, data)]]

    if data != "home":
        rows.append(home_button())

    return markup(rows)


def short(value, limit=100):

    return str(value or "").strip()[:limit]


def private(update):

    return bool(
        update.effective_user
        and update.effective_chat
        and update.effective_chat.type == "private"
    )


def module_kind(module):

    return radar.classify_module(module)[0]


def date_text(timestamp):

    return (
        radar.format_date(timestamp)
        if timestamp else "غير محدد"
    )


def safe_moodle_url(url):

    try:

        parsed = urlsplit(str(url or ""))
        original = urlsplit(Config.MOODLE_URL)

        if (
            parsed.scheme == "https"
            and parsed.hostname == original.hostname
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 443)
            and "\\" not in str(url)
            and not any(ord(c) < 32 for c in str(url))
        ):
            return str(url)

    except ValueError:
        pass

    return None


async def answer(query, text=None, alert=False):

    if query:

        try:

            await query.answer(
                text=text,
                show_alert=alert
            )

        except TelegramError:
            pass


async def report_error(source, error):

    try:

        await bg(
            security.record_error,
            source,
            error
        )

    except Exception:

        logger.warning(
            "%s: %s",
            source,
            type(error).__name__
        )


async def delete_input_safely(update, context):

    try:

        await ui.delete_input(update, context)

    except Exception as error:

        logger.warning(
            "Input deletion: %s",
            type(error).__name__
        )


async def track_message(update):

    if private(update) and update.message:

        try:

            await ui.mark_new_message(
                update.effective_user.id,
                update.message.message_id
            )

        except Exception as error:

            await report_error(
                "interface_tracking",
                error
            )


async def track_activity(tg_id):

    try:

        await bg(security.track_activity, tg_id)

    except Exception as error:

        await report_error("activity", error)


async def show_screen(
    context,
    tg_id,
    text,
    keyboard,
    new=False
):

    return await ui.render(
        context,
        tg_id,
        text,
        keyboard,
        new=new
    )


# ==========================================
# CONCURRENCY PROTECTION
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

        if lock.locked() and update.callback_query:

            await answer(
                update.callback_query,
                "جاري معالجة الطلب..."
            )

            return

        async with lock:

            return await handler(update, context)

    return wrapper


# ==========================================
# SMART CACHE
# ==========================================

def get_cache(context):

    return context.user_data.setdefault(
        "moodle_cache", {}
    )


def clear_cache(context):

    context.user_data.pop(
        "moodle_cache", None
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


def cache_write(context, user, key, data):

    cache = get_cache(context)
    now = time.monotonic()

    for old_key in list(cache):

        if cache[old_key]["expires"] <= now:

            cache.pop(old_key, None)

    key = cache_key(user, key)

    cache.pop(key, None)

    while len(cache) >= MAX_CACHE_ENTRIES:

        cache.pop(next(iter(cache)), None)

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

        result = cache_read(context, user, key)

        if result is not None:
            return result

    await ui.loading(context, tg_id, title)

    result = await bg(loader, *args)

    await ensure_current(tg_id, user)

    cache_write(context, user, key, result)

    return result


# ==========================================
# ACTIVE FLOW MANAGEMENT
# ==========================================

async def clear_flow(context, tg_id, keep=None):

    if keep != "broadcast":

        await broadcast.clear_broadcast_draft(
            context, tg_id
        )

    groups = {
        "moderation": ("mod_step", "mod_draft"),
        "admin": ("admin_step", "admin_draft"),
        "study": ("study_step",),
        "unlink": ("unlink_confirmation",),
        "link": (
            "link_state",
            "link_username",
            "link_started"
        ),
        "ai": ("ai_flow", "exam_attempt")
    }

    for group, keys in groups.items():

        if group != keep:

            for key in keys:

                context.user_data.pop(key, None)

    if keep != "support":

        support.clear_support_flow(context)


def clear_private_state(context):

    clear_cache(context)

    for key in (
        "ai_flow",
        "exam_attempt",
        "exam_result",
        "study_step"
    ):

        context.user_data.pop(key, None)


# ==========================================
# SECURITY
# ==========================================

async def ensure_current(tg_id, user):

    allowed, reason = await bg(
        security.can_access, tg_id
    )

    if not allowed:

        raise PermissionError(reason)

    current = await bg(
        support.get_identity, tg_id
    )

    if (
        not current
        or current["moodle_id"] != user["moodle_id"]
    ):

        raise PermissionError(
            "Account changed"
        )


async def show_restricted_access(
    context,
    tg_id,
    reason,
    new=False
):

    await clear_flow(context, tg_id)

    rows = []

    if reason == "blocked":

        block = await bg(
            moderation.get_active_block, tg_id
        )

        text = (
            moderation.blocked_text(block)
            if block else "تم تقييد استخدام حسابك."
        )

        rows.append([
            button("🔓 فك الربط", "unlink")
        ])

    elif reason == "account_restricted":

        restriction = await bg(
            ac.get_current_restriction, tg_id
        )

        text = (
            ac.restriction_text(restriction)
            if restriction else "تم تقييد الحساب."
        )

        rows.extend([
            [button("🔗 ربط حساب آخر", "relink")],
            [button("🔓 فك الربط", "unlink")]
        ])

    elif reason == "maintenance":

        text = (
            "🛠 البوت تحت الصيانة حالياً.\n\n"
            "يرجى المحاولة لاحقاً."
        )

    else:

        text = "تعذر الوصول إلى حسابك."

    rows.extend([
        support_button(),
        [button("🔄 تحديث الحالة", "home")]
    ])

    await show_screen(
        context,
        tg_id,
        text,
        markup(rows),
        new
    )


async def access_allowed(update, context):

    tg_id = update.effective_user.id

    allowed, reason = await bg(
        security.can_access, tg_id
    )

    if allowed:
        return True

    await answer(update.callback_query)

    await show_restricted_access(
        context, tg_id, reason
    )

    return False


async def feature_allowed(
    context,
    tg_id,
    feature,
    notify=True
):

    if not feature:
        return True

    enabled = await bg(
        admin.effective_feature_enabled,
        feature
    )

    if enabled:
        return True

    if notify:

        await ui.render(
            context,
            tg_id,
            "⚠️ هذه الخاصية غير متاحة حالياً.",
            back()
        )

    return False


# ==========================================
# HOME MENU
# ==========================================

def build_home(user, tg_id, features=None):

    return kb.main_menu(
        user,
        tg_id,
        features
    )


async def show_home(context, tg_id, new=False):

    await clear_flow(context, tg_id)

    user = await bg(
        support.get_identity, tg_id
    )

    features = await bg(
        admin.get_effective_features
    )

    text, keyboard = build_home(
        user, tg_id, features
    )

    await show_screen(
        context,
        tg_id,
        text,
        keyboard,
        new
    )


# ==========================================
# COMMANDS
# ==========================================

@serialized
async def start_command(update, context):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await track_message(update)

    try:

        allowed, reason = await bg(
            security.can_access, tg_id
        )

        if not allowed:

            await show_restricted_access(
                context, tg_id, reason, True
            )

            return

        await show_home(context, tg_id, True)

        await bg(
            ac.update_telegram_username,
            tg_id,
            update.effective_user.username
        )

        await track_activity(tg_id)

    except Exception as error:

        await report_error("start", error)

        try:

            await context.bot.send_message(
                chat_id=tg_id,
                text=(
                    "⚠️ تعذر فتح القائمة.\n\n"
                    "أرسل /start للمحاولة مجدداً."
                )
            )

        except TelegramError:
            pass


@serialized
async def id_command(update, context):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await track_message(update)
    await clear_flow(context, tg_id)

    await ui.render_new(
        context,
        tg_id,
        f"رقم حسابك في تيليجرام:\n\n{tg_id}",
        back()
    )


@serialized
async def admin_command(update, context):

    if not private(update):
        return

    tg_id = update.effective_user.id

    if not kb.is_admin(tg_id):

        await ui.send_independent_message(
            context,
            tg_id,
            "⛔ لا تملك صلاحية الوصول."
        )

        return

    await track_message(update)
    await clear_flow(context, tg_id)

    try:

        await admin.show_admin(context, tg_id)

    except Exception as error:

        await report_error("admin", error)

        await ui.show_error(
            context,
            tg_id,
            "تعذر فتح مركز التحكم."
        )


# ==========================================
# ACCOUNT LINKING
# ==========================================

def linked_to_another_account(tg_id, moodle_id):

    with db.database() as cur:

        cur.execute("""
            SELECT 1
            FROM users
            WHERE moodle_id = %s
            AND telegram_id <> %s
            LIMIT 1
        """, (moodle_id, tg_id))

        return cur.fetchone() is not None


async def show_duplicate_account(context, tg_id):

    await ui.render(
        context,
        tg_id,
        (
            "⚠️ الحساب مرتبط مسبقاً\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "حسابك الجامعي مرتبط بحساب تيليجرام آخر.\n\n"
            "فك الربط من الحساب السابق أو تواصل مع الدعم."
        ),
        markup([
            [button("🔄 إعادة المحاولة", "link")],
            [button("⚠️ الحساب ليس معي", "sup_new_stolen")],
            support_button(),
            home_button()
        ])
    )


async def show_restricted_login(
    context, tg_id, restriction
):

    await ui.render(
        context,
        tg_id,
        ac.restriction_text(restriction),
        markup([
            [button("🔗 ربط حساب آخر", "relink")],
            [button("🚫 الاعتراض على الحظر", "sup_new_ban")],
            support_button(),
            home_button()
        ])
    )


async def start_link(context, tg_id):

    await clear_flow(context, tg_id)

    context.user_data["link_state"] = "username"
    context.user_data["link_started"] = time.monotonic()

    await ui.render(
        context,
        tg_id,
        (
            "🔗 ربط الحساب الجامعي\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "أدخل رقمك الجامعي."
        ),
        markup([
            support_button(),
            [button("❌ إلغاء", "home")]
        ])
    )


def login_error_text(error):

    code = getattr(error, "code", None)

    if code in {
        "TIMEOUT",
        "CONNECTION_ERROR",
        "REQUEST_ERROR",
        "SSL_ERROR"
    }:

        return (
            "⚠️ تعذر الاتصال بمودل الجامعة.\n\n"
            "حاول مجدداً لاحقاً."
        )

    if code == "HTTP_429":

        return "⚠️ منصة الجامعة مشغولة حالياً."

    if code in {
        "IDENTITY_MISMATCH",
        "PROFILE_ID_MISMATCH",
        "USER_ID_NOT_FOUND",
        "AUTH_NOT_VERIFIED",
        "RESTORE_FAILED",
        "SESSION_COOKIE_MISSING",
        "RESTORE_COOKIE_MISSING"
    }:

        return (
            "⚠️ تعذر التحقق من جلسة حسابك.\n\n"
            "يرجى إعادة المحاولة أو التواصل مع الدعم."
        )

    if code == "LOGIN_FORM_RETURNED":

        return (
            "⚠️ لم يقبل مودل تسجيل الدخول.\n\n"
            "تحقق من بياناتك وحالة حسابك."
        )

    return "⚠️ تعذر ربط الحساب. حاول مجدداً."


async def handle_link_message(update, context):

    user = update.effective_user
    tg_id = user.id

    state = context.user_data.get("link_state")

    if not state:
        return False

    started = context.user_data.get(
        "link_started", 0
    )

    if time.monotonic() - started > 300:

        if state == "password":

            await delete_input_safely(update, context)

        await clear_flow(context, tg_id)

        await ui.render(
            context,
            tg_id,
            "انتهت مهلة الربط. حاول مجدداً.",
            back("link", "🔄 إعادة المحاولة")
        )

        return True

    if not update.message.text:

        if state == "password":

            await delete_input_safely(update, context)

        await ui.render(
            context,
            tg_id,
            "أدخل البيانات كنص.",
            back()
        )

        return True

    if state == "username":

        number = update.message.text.strip()

        if not number.isdecimal() or len(number) > 30:

            await ui.render(
                context,
                tg_id,
                "⚠️ أدخل رقماً جامعياً صحيحاً.",
                back()
            )

            return True

        context.user_data["link_username"] = number
        context.user_data["link_state"] = "password"
        context.user_data["link_started"] = time.monotonic()

        await delete_input_safely(update, context)

        await ui.render(
            context,
            tg_id,
            (
                "🔐 ربط الحساب الجامعي\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "أدخل كلمة مرور حسابك الجامعي.\n\n"
                "لا نحفظ كلمة المرور في قاعدة البيانات، "
                "ونحاول حذف رسالتها فور استلامها.\n\n"
                "محادثات البوت ليست مشفرة من طرف إلى طرف."
            ),
            markup([
                support_button(),
                [button("❌ إلغاء", "home")]
            ])
        )

        return True

    if state != "password":
        return False

    number = context.user_data.pop(
        "link_username", ""
    )

    password = update.message.text

    context.user_data.pop("link_state", None)
    context.user_data.pop("link_started", None)

    cookie = None

    try:

        await delete_input_safely(update, context)

        await ui.loading(
            context, tg_id, "جاري ربط الحساب"
        )

        cookie, uid, fullname = await bg(
            Moodle.login_with_password,
            number,
            password
        )

        uid = int(uid)

        allowed, reason, restriction = await bg(
            security.can_link_account,
            tg_id,
            uid
        )

        if not allowed:

            if restriction:

                await show_restricted_login(
                    context, tg_id, restriction
                )

            else:

                await show_restricted_access(
                    context, tg_id, reason
                )

            return True

        duplicate = await bg(
            linked_to_another_account,
            tg_id,
            uid
        )

        if duplicate:

            await show_duplicate_account(
                context, tg_id
            )

            return True

        await bg(
            db.save_user_direct,
            tg_id,
            uid,
            fullname,
            cookie
        )

        clear_private_state(context)

        await bg(
            ac.save_identity,
            tg_id,
            uid,
            number,
            user.username
        )

        allowed, reason, restriction = await bg(
            security.can_link_account,
            tg_id,
            uid
        )

        if not allowed:

            if restriction:

                await show_restricted_login(
                    context, tg_id, restriction
                )

            else:

                await show_restricted_access(
                    context, tg_id, reason
                )

            return True

        await track_activity(tg_id)

    except UniqueViolation as error:

        if (
            error.diag.constraint_name
            != "users_moodle_id_unique"
        ):

            raise

        await show_duplicate_account(
            context, tg_id
        )

        return True

    except MoodleError as error:

        await report_error("moodle_login", error)

        await ui.render(
            context,
            tg_id,
            login_error_text(error),
            markup([
                [button("🔄 إعادة المحاولة", "link")],
                support_button(),
                home_button()
            ])
        )

        return True

    finally:

        password = None
        cookie = None

    await show_home(context, tg_id)

    return True


# ==========================================
# ACCOUNT MANAGEMENT
# ==========================================

async def show_account(context, tg_id, user):

    identity = await bg(
        support.get_identity, tg_id
    )

    account = {
        **user,
        **(identity or {})
    }

    text, keyboard = kb.account_menu(account)

    await ui.render(
        context, tg_id, text, keyboard
    )


async def ask_unlink(context, tg_id):

    await clear_flow(context, tg_id)

    identity = await bg(
        support.get_identity, tg_id
    )

    if not identity:

        await ui.render(
            context,
            tg_id,
            "لا يوجد حساب مرتبط.",
            back()
        )

        return

    nonce = secrets.token_hex(6)

    context.user_data["unlink_confirmation"] = {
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
            "سيتم حذف جلسة الربط والبيانات الدراسية "
            "المحفوظة المرتبطة بالحساب.\n\n"
            "هل تريد المتابعة؟"
        ),
        markup([
            [
                button(
                    "✅ تأكيد فك الربط",
                    f"confirm_unlink:{nonce}"
                )
            ],
            [button("❌ إلغاء", "home")]
        ])
    )


def unlink_if_same(tg_id, expected_moodle_id):

    with db.database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(%s::BIGINT)",
            (tg_id,)
        )

        cur.execute("""
            SELECT moodle_id
            FROM users
            WHERE telegram_id = %s
            FOR UPDATE
        """, (tg_id,))

        user = cur.fetchone()

        if (
            not user
            or user["moodle_id"] != expected_moodle_id
        ):

            return False

        db._delete_user_data(cur, tg_id)

        return True


async def confirm_safe_unlink(context, tg_id, nonce):

    confirmation = context.user_data.get(
        "unlink_confirmation"
    )

    if (
        not confirmation
        or confirmation["nonce"] != nonce
        or time.monotonic() - confirmation["created"] > 300
    ):

        await ui.show_error(
            context,
            tg_id,
            "انتهت مهلة التأكيد. أعد فتح خيار فك الربط."
        )

        return

    context.user_data.pop(
        "unlink_confirmation", None
    )

    removed = await bg(
        unlink_if_same,
        tg_id,
        confirmation["moodle_id"]
    )

    clear_private_state(context)

    await clear_flow(context, tg_id)

    if not removed:

        await ui.show_error(
            context,
            tg_id,
            "تغيرت حالة الحساب. حاول مجدداً."
        )

        return

    await ui.render(
        context,
        tg_id,
        "✅ تم فك ربط الحساب.",
        markup([
            [button("🔗 ربط حسابي", "link")],
            support_button(),
            home_button()
        ])
    )


@serialized
async def unlink_command(update, context):

    if private(update):

        await track_message(update)

        await ask_unlink(
            context,
            update.effective_user.id
        )


# ==========================================
# MOODLE LOADERS
# ==========================================

def fetch_courses(tg_id, user):

    with Moodle(user["token"]) as api:

        courses = api.courses(user["moodle_id"])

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

        return api.assignments(user["moodle_id"])


def fetch_quizzes(user):

    with Moodle(user["token"]) as api:

        return api.quizzes(user["moodle_id"])


def fetch_events(user):

    with Moodle(user["token"]) as api:

        return api.events(user["moodle_id"])


def fetch_grades(user):

    with Moodle(user["token"]) as api:

        return api.grade_overview(user["moodle_id"])


def fetch_course_grades(user, cid):

    with Moodle(user["token"]) as api:

        return api.grades_for_course(
            cid,
            user["moodle_id"]
        )


async def get_courses(
    context, tg_id, user, force=False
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
    context, tg_id, user, cid, force=False
):

    courses = await get_courses(
        context, tg_id, user, force
    )

    course = next(
        (
            item for item in courses
            if int(item["id"]) == int(cid)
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
        0, (len(items) - 1) // PAGE_SIZE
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


def navigation(kind, cid, page, maximum):

    return kb.pagination(
        page,
        maximum,
        f"v:{kind}:{cid}:"
    )


def refresh_button(kind, cid=0):

    return [
        button("🔄 تحديث", f"r:{kind}:{cid}")
    ]


# ==========================================
# COURSES
# ==========================================

async def show_courses(
    context, tg_id, user, page=0, force=False
):

    courses = await get_courses(
        context, tg_id, user, force
    )

    items, page, maximum = paginate(courses, page)

    text = (
        "📚 موادي الدراسية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"عدد المواد: {len(courses)}\n\n"
        f"الصفحة: {page + 1}/{maximum + 1}"
    )

    rows = [
        [
            button(
                "📘 " + short(item["fullname"], 55),
                f"c_{item['id']}"
            )
        ]
        for item in items
    ]

    if not items:

        text += "\n\nلا توجد مواد متاحة."

    rows.extend(
        navigation("courses", 0, page, maximum)
    )

    rows.extend([
        refresh_button("courses"),
        home_button()
    ])

    await ui.render(
        context, tg_id, text, markup(rows)
    )


def module_filter(module, kind):

    category = module_kind(module)

    groups = {
        "files": {"pdf", "file"},
        "lect": {"lecture", "video", "pdf", "file", "link"},
        "videos": {"video"},
        "announce": {"announcement", "forum", "post"}
    }

    return category in groups.get(kind, set())


async def show_course(
    context, tg_id, user, cid, force=False
):

    course, modules = await get_course(
        context, tg_id, user, cid, force
    )

    counts = {
        "lectures": sum(
            module_filter(m, "lect") for m in modules
        ),
        "files": sum(
            module_filter(m, "files") for m in modules
        ),
        "videos": sum(
            module_filter(m, "videos") for m in modules
        ),
        "announcements": sum(
            module_filter(m, "announce") for m in modules
        ),
        "assignments": sum(
            module_kind(m) == "assign" for m in modules
        ),
        "quizzes": sum(
            module_kind(m) == "quiz" for m in modules
        )
    }

    features = await bg(
        admin.get_effective_features
    )

    keyboard = kb.course_menu(
        cid, counts, features
    )

    rows = [
        list(row)
        for row in keyboard.inline_keyboard
    ]

    rows.insert(
        max(0, len(rows) - 2),
        refresh_button("course", cid)
    )

    text = (
        f"📘 {short(course['fullname'], 180)}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "اختر القسم المطلوب."
    )

    await ui.render(
        context, tg_id, text, markup(rows)
    )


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
        context, tg_id, user, cid, force
    )

    modules = [
        module for module in modules
        if module_filter(module, kind)
    ]

    items, page, maximum = paginate(modules, page)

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

        _, icon, _ = radar.classify_module(item)

        callback = f"file_{cid}_{item['id']}"

        if len(callback.encode()) <= 64:

            rows.append([
                button(
                    f"{icon} {short(item.get('name'), 50)}",
                    callback
                )
            ])

    if not items:

        text += "\n\nلا يوجد محتوى."

    rows.extend(
        navigation(kind, cid, page, maximum)
    )

    rows.extend([
        refresh_button(kind, cid),
        [button("↩ العودة للمادة", f"c_{cid}")],
        home_button()
    ])

    await ui.render(
        context, tg_id, text, markup(rows)
    )


async def find_module(context, tg_id, user, cid, mid):

    course, modules = await get_course(
        context, tg_id, user, cid
    )

    module = next(
        (
            item for item in modules
            if str(item["id"]) == str(mid)
        ),
        None
    )

    if not module:

        raise MoodleError("Module unavailable")

    return course, module


async def show_module(
    context, tg_id, user, cid, mid
):

    course, module = await find_module(
        context, tg_id, user, cid, mid
    )

    _, icon, label = radar.classify_module(module)

    text = (
        f"{icon} {label}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📘 {short(course['fullname'], 120)}\n\n"
        f"📌 {short(module.get('name'), 180)}"
    )

    description = short(
        module.get("description"), 600
    )

    if description:

        text += f"\n\n{description}"

    rows = []

    if module.get("modname") in ("resource", "folder"):

        rows.append([
            button(
                "📥 تحميل الملف",
                f"dl_{cid}_{mid}"
            )
        ])

    url = safe_moodle_url(module.get("url"))

    if url:

        rows.append([
            B("🌐 فتح المحتوى", url=url)
        ])

    features = await bg(admin.get_effective_features)

    if (
        features.get("ai")
        and features.get("ai_lecture")
        and module.get("modname") in (
            "resource", "page", "book"
        )
    ):

        rows.append([
            button(
                "✨ شرح بالذكاء الاصطناعي",
                f"ai_module_{cid}_{mid}"
            )
        ])

    if features.get("study"):

        rows.append([
            button(
                "📊 تقدمي الدراسي",
                f"progress_{cid}"
            )
        ])

    rows.extend([
        [button("↩ العودة للمادة", f"c_{cid}")],
        home_button()
    ])

    await ui.render(
        context, tg_id, text, markup(rows)
    )


# ==========================================
# FILE DELIVERY
# ==========================================

def download_module(user, module):

    with Moodle(user["token"]) as api:

        return api.download_file(
            module,
            Config.MAX_FILE_SIZE
        )


async def send_file(
    context, tg_id, user, cid, mid
):

    _, module = await find_module(
        context, tg_id, user, cid, mid
    )

    await ui.loading(
        context, tg_id, "جاري تحميل الملف"
    )

    result = await bg(
        download_module, user, module
    )

    await ensure_current(tg_id, user)

    await ui.send_independent_document(
        context=context,
        tg_id=tg_id,
        document=InputFile(
            io.BytesIO(result["data"]),
            filename=result["filename"]
        ),
        caption=short(
            module.get("name") or "Azhar Plus",
            500
        )
    )

    await ui.render(
        context,
        tg_id,
        "✅ تم إرسال الملف.",
        markup([
            [
                button(
                    "↩ العودة للمحاضرة",
                    f"file_{cid}_{mid}"
                )
            ],
            [button("📚 العودة للمادة", f"c_{cid}")],
            home_button()
        ])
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
    context, tg_id, user, kind, force=False
):

    return await cached_load(
        context,
        tg_id,
        user,
        f"events:{kind}",
        EVENT_LOADERS[kind],
        user,
        title="جاري تحميل البيانات",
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
        context, tg_id, user, kind, force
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

    items, page, maximum = paginate(items, page)

    text = (
        f"{EVENT_TITLES[kind]}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"عدد النتائج: {count}\n\n"
    )

    rows = []

    for item in items:

        name = short(
            item.get("name") or item.get("fullname"),
            100
        )

        deadline = (
            item.get("deadline")
            or item.get("duedate")
            or item.get("timeclose")
            or 0
        )

        course_name = short(
            item.get("course_name") or item.get("course"),
            80
        )

        text += f"📌 {name}\n"

        if course_name:

            text += f"📘 {course_name}\n"

        text += f"📅 {date_text(deadline)}\n"

        if kind != "calendar":

            text += (
                f"الحالة: "
                f"{STATUS.get(item.get('status'), 'غير معروف')}\n"
            )

        elif item.get("type"):

            text += f"النوع: {short(item['type'], 40)}\n"

        text += "\n"

        if kind == "assign":

            rows.append([
                button(
                    "📝 " + name[:45],
                    f"a_{item['id']}"
                )
            ])

        else:

            url = safe_moodle_url(item.get("url"))

            if url:

                rows.append([
                    B(name[:45], url=url)
                ])

            elif item.get("course_id"):

                rows.append([
                    button(
                        name[:45],
                        f"c_{item['course_id']}"
                    )
                ])

    if not items:

        text += "لا توجد نتائج."

    text += (
        f"\nالصفحة: {page + 1}/{maximum + 1}"
    )

    rows.extend(
        navigation(kind, cid, page, maximum)
    )

    rows.append(refresh_button(kind, cid))

    if cid:

        rows.append([
            button("↩ المادة", f"c_{cid}")
        ])

    rows.append(home_button())

    await ui.render(
        context, tg_id, text, markup(rows)
    )


async def show_assignment(
    context, tg_id, user, aid
):

    assignments = await get_events(
        context, tg_id, user, "assign"
    )

    item = next(
        (
            row for row in assignments
            if str(row["id"]) == str(aid)
        ),
        None
    )

    if not item:

        raise MoodleError(
            "Assignment unavailable"
        )

    text = (
        "📝 تفاصيل الواجب\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📌 {short(item.get('name'), 160)}\n\n"
        f"📘 {short(item.get('course_name'), 120)}\n\n"
        f"الحالة: {STATUS.get(item.get('status'), 'غير معروف')}\n\n"
        f"📅 موعد التسليم:\n"
        f"{date_text(item.get('duedate'))}"
    )

    rows = []

    url = safe_moodle_url(item.get("url"))

    if url:

        rows.append([
            B("🌐 فتح الواجب", url=url)
        ])

    rows.extend([
        [button("↩ واجباتي", "assign")],
        home_button()
    ])

    await ui.render(
        context, tg_id, text, markup(rows)
    )


# ==========================================
# GRADES
# ==========================================

async def show_grades(
    context, tg_id, user, page=0, force=False
):

    reports = await cached_load(
        context,
        tg_id,
        user,
        "grades",
        fetch_grades,
        user,
        title="جاري تحميل العلامات",
        force=force
    )

    items, page, maximum = paginate(reports, page)

    text = (
        "📊 علاماتي الجامعية\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "العلامات المتاحة في تقرير Moodle.\n\n"
    )

    for item in items:

        name = short(
            item.get("course_name")
            or item.get("fullname"),
            100
        )

        grade = item.get("grade")

        text += f"📘 {name}\n"

        if not item.get("available"):

            text += "⚠️ التقرير غير متاح.\n\n"

        elif grade is None:

            text += "العلامة الإجمالية غير منشورة.\n\n"

        else:

            text += f"العلامة: {short(grade, 50)}\n"

            if item.get("range"):

                text += (
                    f"النطاق: {short(item['range'], 40)}\n"
                )

            if item.get("percentage"):

                text += (
                    f"النسبة: {short(item['percentage'], 30)}\n"
                )

            text += "\n"

    if not reports:

        text += "لا توجد تقارير متاحة."

    text += (
        f"\nالصفحة: {page + 1}/{maximum + 1}"
    )

    await ui.render(
        context,
        tg_id,
        text,
        kb.grades_menu(reports, page, PAGE_SIZE)
    )


async def show_course_grades(
    context, tg_id, user, cid, page=0, force=False
):

    report = await cached_load(
        context,
        tg_id,
        user,
        f"grades_course:{cid}",
        fetch_course_grades,
        user,
        cid,
        title="جاري تحميل علامات المادة",
        force=force
    )

    items, page, maximum = paginate(
        report.get("items", []),
        page
    )

    text = (
        "📊 علامات المادة\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📘 {short(report['course_name'], 150)}\n\n"
    )

    total = report.get("grade")

    text += (
        f"العلامة الإجمالية: "
        f"{total if total is not None else 'غير منشورة'}\n\n"
    )

    for item in items:

        grade = item.get("grade")

        text += (
            f"📌 {short(item['name'], 120)}\n"
            f"العلامة: "
            f"{short(grade, 50) if grade is not None else 'غير منشورة'}\n"
        )

        if item.get("range"):

            text += f"النطاق: {short(item['range'], 40)}\n"

        if item.get("percentage"):

            text += (
                f"النسبة: {short(item['percentage'], 30)}\n"
            )

        if item.get("feedback"):

            text += (
                f"ملاحظات: {short(item['feedback'], 120)}\n"
            )

        text += "\n"

    if not items:

        text += "لا توجد علامات منشورة."

    text += f"\nالصفحة: {page + 1}/{maximum + 1}"

    await ui.render(
        context,
        tg_id,
        text,
        kb.grade_course_menu(cid, page, maximum)
    )


async def handle_grades(
    context, tg_id, user, data
):

    if data in ("grades", "grades_refresh"):

        await show_grades(
            context,
            tg_id,
            user,
            force=data.endswith("refresh")
        )

    elif data.startswith("grades_page_"):

        await show_grades(
            context,
            tg_id,
            user,
            int(data.removeprefix("grades_page_"))
        )

    elif data.startswith("grades_course_"):

        await show_course_grades(
            context,
            tg_id,
            user,
            int(data.removeprefix("grades_course_")),
            force=True
        )

    elif data.startswith("grades_detail_"):

        cid, page = map(
            int,
            data.removeprefix("grades_detail_").split("_")
        )

        await show_course_grades(
            context, tg_id, user, cid, page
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


async def show_settings(context, tg_id, user):

    enabled = bool(user.get("notifications"))

    announcements = await bg(
        announcements_enabled, tg_id
    )

    text = (
        "🔔 الإشعارات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"إشعارات المواد: "
        f"{'مفعلة ✅' if enabled else 'متوقفة 🔕'}\n\n"
        f"إعلانات الإدارة: "
        f"{'مفعلة ✅' if announcements else 'متوقفة 🔕'}"
    )

    await ui.render(
        context,
        tg_id,
        text,
        markup([
            [
                button(
                    "إيقاف إشعارات المواد"
                    if enabled else "تفعيل إشعارات المواد",
                    "notify_off" if enabled else "notify_on"
                )
            ],
            [
                button(
                    "إيقاف الإعلانات"
                    if announcements else "تفعيل الإعلانات",
                    "ann_off" if announcements else "ann_on"
                )
            ],
            [button("📋 سجل الإشعارات", "notify_history")],
            home_button()
        ])
    )


async def show_notification_history(context, tg_id):

    records = await bg(
        db.get_last_notifications, tg_id, 5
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
        context, tg_id, text, back("settings")
    )


# ==========================================
# HELP AND PRIVACY
# ==========================================

async def show_help(context, tg_id, kind):

    if kind == "about":

        text = (
            f"🎓 Azhar Plus {VERSION}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "مساعدك لمتابعة موادك ودراستك الجامعية.\n\n"
            "مشروع طلابي مستقل وغير رسمي.\n\n"
            "👨‍💻 تطوير: علي شبير"
        )

    elif kind == "privacy":

        text = (
            "🔒 الخصوصية والأمان\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "لا نخزن كلمة مرور حسابك الجامعي.\n\n"
            "نحتفظ بجلسة الدخول مشفرة لتمكين متابعة المواد.\n\n"
            "محادثات البوت ليست مشفرة من طرف إلى طرف.\n\n"
            "خدمات AI ترسل المحتوى الذي تختاره إلى Groq "
            "بعد الموافقة على المعالجة.\n\n"
            "يمكنك فك ربط الحساب في أي وقت."
        )

    else:

        text = (
            "❓ المساعدة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "1. اضغط ربط حسابي.\n\n"
            "2. أدخل الرقم الجامعي.\n\n"
            "3. أدخل كلمة المرور.\n\n"
            "بعد الربط يمكنك متابعة المواد والواجبات "
            "والعلامات وتنظيم الدراسة.\n\n"
            "تواصل مع الدعم عند حدوث مشكلة."
        )

    await ui.render(
        context,
        tg_id,
        text,
        markup([
            [button("🔒 الخصوصية", "privacy")],
            support_button(),
            home_button()
        ])
    )


# ==========================================
# AI FLOW CONFIGURATION
# ==========================================

AI_FEATURES = {
    "chat": "ai_chat",
    "pdf": "ai_pdf",
    "image": "ai_image",
    "voice": "ai_voice",
    "lecture": "ai_lecture",
    "summary": "ai_summary",
    "translate": "ai_translate",
    "flashcards": "ai_flashcards",
    "planner": "ai_planner",
    "exam": "smart_exam",
    "sos": "exam_sos"
}

AI_TITLES = {
    "chat": "💬 المحادثة الذكية",
    "pdf": "📄 تحليل PDF",
    "image": "📷 تحليل الصور",
    "voice": "🎙 المساعد الصوتي",
    "lecture": "📚 شرح المحاضرات",
    "summary": "📝 تلخيص المحتوى",
    "translate": "🌐 الترجمة",
    "flashcards": "🧠 إنشاء بطاقات المراجعة",
    "planner": "🗓 مساعد التخطيط الدراسي",
    "exam": "🎯 الاختبار الذكي",
    "sos": "🚨 طوارئ الامتحان"
}


def create_ai_flow(context, user, mode, **kwargs):

    if mode not in AI_FEATURES:

        raise ai.AIError("الخدمة غير مدعومة.")

    flow = {
        "mode": mode,
        "moodle_id": user["moodle_id"],
        "created": time.monotonic(),
        "consent": False,
        "step": "consent",
        **kwargs
    }

    context.user_data["ai_flow"] = flow

    return flow


def get_ai_flow(context, user):

    flow = context.user_data.get("ai_flow")

    if (
        not flow
        or flow.get("moodle_id") != user["moodle_id"]
        or time.monotonic() - flow["created"] > AI_FLOW_TIMEOUT
    ):

        context.user_data.pop("ai_flow", None)

        raise ai.AIError(
            "انتهت مهلة الطلب. افتح الخدمة مجدداً."
        )

    return flow


async def check_ai_flow(context, tg_id, user):

    flow = get_ai_flow(context, user)

    await ensure_current(tg_id, user)

    if not await feature_allowed(
        context,
        tg_id,
        AI_FEATURES[flow["mode"]],
        False
    ):

        context.user_data.pop("ai_flow", None)

        raise ai.AIDisabledError(
            "تم إيقاف هذه الخدمة."
        )

    return flow


async def show_ai_menu(context, tg_id):

    context.user_data.pop("ai_flow", None)
    context.user_data.pop("exam_attempt", None)

    features = await bg(
        admin.get_effective_features
    )

    text, keyboard = kb.ai_menu(
        features,
        ai.capabilities()
    )

    await ui.render(
        context, tg_id, text, keyboard
    )


async def begin_ai(
    context, tg_id, user, mode, **kwargs
):

    if not await feature_allowed(
        context, tg_id, AI_FEATURES.get(mode)
    ):

        return

    await clear_flow(context, tg_id)

    create_ai_flow(context, user, mode, **kwargs)

    text, keyboard = kb.ai_consent_menu()

    text = f"{AI_TITLES[mode]}\n\n{text}"

    await ui.render(
        context, tg_id, text, keyboard
    )


# ==========================================
# AI SOURCE SELECTION
# ==========================================

async def show_ai_source(context, tg_id, user):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    mode = flow["mode"]

    if flow.get("module_id"):

        await process_moodle_source(
            context,
            tg_id,
            user,
            flow["course_id"],
            flow["module_id"]
        )

        return

    if flow.get("course_id"):

        await show_ai_modules(
            context,
            tg_id,
            user,
            flow["course_id"]
        )

        return

    flow["step"] = "source"

    await ui.render(
        context,
        tg_id,
        (
            f"{AI_TITLES[mode]}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "اختر مصدر المحتوى الدراسي."
        ),
        kb.ai_source_menu(mode)
    )


async def ask_ai_input(
    context, tg_id, user, source_type
):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    if source_type == "text":

        prompt = (
            "أرسل سؤالك أو المحتوى الدراسي كنص."
        )

    elif source_type == "pdf":

        prompt = (
            "أرسل ملف PDF.\n\n"
            "الحد الأقصى: 10MB و30 صفحة.\n\n"
            "يجب أن يحتوي الملف على نص قابل للاستخراج."
        )

    elif source_type == "image":

        prompt = (
            "أرسل صورة المحتوى الدراسي.\n\n"
            "يمكنك كتابة سؤالك في وصف الصورة."
        )

    elif source_type == "voice":

        prompt = (
            "أرسل تسجيلك الصوتي أو ملفاً صوتياً.\n\n"
            "الحد الأقصى: 10MB."
        )

    else:

        raise ai.AIError("مصدر غير صالح.")

    flow["step"] = "input"
    flow["source_type"] = source_type

    await ui.render(
        context,
        tg_id,
        (
            f"{AI_TITLES[flow['mode']]}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"{prompt}\n\n"
            "لا ترسل كلمات المرور أو البيانات الحساسة."
        ),
        markup([
            [button("❌ إلغاء", "ai")],
            home_button()
        ])
    )


async def show_ai_courses(
    context, tg_id, user, page=0
):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    courses = await get_courses(
        context, tg_id, user
    )

    items, page, maximum = paginate(courses, page)

    rows = [
        [
            button(
                short(item["fullname"], 55),
                f"ai_pickcourse_{item['id']}"
            )
        ]
        for item in items
    ]

    rows.extend(
        kb.pagination(
            page,
            maximum,
            "ai_courses_page_"
        )
    )

    rows.extend(kb.ai_back())

    flow["step"] = "pick_course"

    await ui.render(
        context,
        tg_id,
        (
            "📚 اختر المادة الدراسية\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"عدد المواد: {len(courses)}"
        ),
        markup(rows)
    )


def supported_ai_module(module):

    if module.get("modname") in ("page", "book"):

        return True

    if module.get("modname") == "resource":

        return (
            module_kind(module) == "pdf"
            or str(
                module.get("filename", "")
            ).lower().endswith(".pdf")
        )

    return False


async def show_ai_modules(
    context, tg_id, user, cid, page=0
):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    course, modules = await get_course(
        context, tg_id, user, cid
    )

    modules = [
        module for module in modules
        if supported_ai_module(module)
    ]

    items, page, maximum = paginate(modules, page)

    rows = []

    for item in items:

        _, icon, _ = radar.classify_module(item)

        rows.append([
            button(
                f"{icon} {short(item['name'], 45)}",
                f"ai_pickmod_{cid}_{item['id']}"
            )
        ])

    text = (
        "📖 اختر المحتوى الدراسي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📘 {short(course['fullname'], 120)}\n\n"
        f"عدد الملفات والصفحات المدعومة: {len(modules)}"
    )

    if not modules:

        text += (
            "\n\nلا يوجد محتوى مدعوم.\n"
            "يمكنك رفع ملف PDF من جهازك بدلاً من ذلك."
        )

        rows.append([
            button(
                "📄 رفع PDF",
                f"ai_source_{flow['mode']}_pdf"
            )
        ])

    rows.extend(
        kb.pagination(
            page,
            maximum,
            f"ai_modules_page_{cid}_"
        )
    )

    rows.extend([
        [button("↩ المواد", "ai_pickcourses")],
        *kb.ai_back()
    ])

    flow["step"] = "pick_module"

    await ui.render(
        context, tg_id, text, markup(rows)
    )


# ==========================================
# AI CONSENT
# ==========================================

async def accept_ai_consent(context, tg_id, user):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    if flow["step"] != "consent":

        raise ai.AIError("طلب الموافقة غير صالح.")

    flow["consent"] = True

    mode = flow["mode"]

    direct_sources = {
        "chat": "text",
        "pdf": "pdf",
        "image": "image",
        "voice": "voice"
    }

    if mode in direct_sources:

        await ask_ai_input(
            context,
            tg_id,
            user,
            direct_sources[mode]
        )

    elif mode == "planner":

        await run_ai_planner(
            context, tg_id, user
        )

    elif mode == "exam":

        flow["step"] = "exam_count"

        await ui.render(
            context,
            tg_id,
            "🎯 اختر عدد أسئلة الاختبار التدريبي.",
            kb.exam_count_menu()
        )

    elif mode == "sos":

        flow["step"] = "sos_time"

        await ui.render(
            context,
            tg_id,
            "🚨 كم تبقى لديك من وقت للمراجعة؟",
            kb.exam_sos_menu()
        )

    else:

        await show_ai_source(
            context, tg_id, user
        )


# ==========================================
# AI CONTENT EXTRACTION
# ==========================================

async def telegram_file_bytes(
    context, attachment, limit
):

    size = attachment.file_size

    if size is not None and size > limit:

        raise ai.AIContentError(
            "حجم الملف أكبر من الحد المسموح."
        )

    remote = await context.bot.get_file(
        attachment.file_id
    )

    if (
        remote.file_size is not None
        and remote.file_size > limit
    ):

        raise ai.AIContentError(
            "حجم الملف أكبر من الحد المسموح."
        )

    data = bytes(
        await remote.download_as_bytearray()
    )

    if not data or len(data) > limit:

        raise ai.AIContentError(
            "الملف فارغ أو يتجاوز الحد المسموح."
        )

    return data


def moodle_source_text(user, module):

    with Moodle(user["token"]) as api:

        if module.get("modname") in ("page", "book"):

            result = api.get_page_content(module)

            return ai.require_source(
                result["text"]
            ), []

        if module.get("modname") == "resource":

            file = api.download_file(
                module,
                Config.MAX_AI_FILE_SIZE
            )

            document = ai.extract_pdf(
                file["data"]
            )

            return (
                document["text"],
                document["skipped_pages"]
            )

    raise ai.AIContentError(
        "هذا النوع من المحتوى غير مدعوم."
    )


async def process_moodle_source(
    context, tg_id, user, cid, mid
):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    _, module = await find_module(
        context, tg_id, user, cid, mid
    )

    if not supported_ai_module(module):

        raise ai.AIContentError(
            "اختر ملف PDF أو صفحة نصية."
        )

    flow["course_id"] = int(cid)

    await ui.loading(
        context, tg_id, "جاري قراءة المحتوى"
    )

    source, skipped = await bg(
        moodle_source_text,
        user,
        module
    )

    if skipped:

        flow["source_notice"] = (
            "⚠️ لم يتم استخراج النص من الصفحات: "
            + ", ".join(map(str, skipped))
        )

    await run_ai_source(
        context, tg_id, user, source
    )


# ==========================================
# AI ANSWER DELIVERY
# ==========================================

async def send_ai_result(
    context, tg_id, user, text
):

    await ensure_current(tg_id, user)

    parts = ai.split_reply(text)

    if not parts:

        raise ai.AIError("الرد فارغ.")

    for index, part in enumerate(parts, 1):

        await ensure_current(tg_id, user)

        header = (
            f"✨ AZHAR INTELLIGENCE\n"
            f"الجزء {index}/{len(parts)}\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
        )

        await ui.send_independent_message(
            context,
            tg_id,
            header + part
        )

    context.user_data.pop("ai_flow", None)

    await ui.render(
        context,
        tg_id,
        "✅ تمت معالجة طلبك.",
        kb.ai_result_menu()
    )


# ==========================================
# AI STUDY SOURCE PROCESSING
# ==========================================

async def run_ai_source(
    context, tg_id, user, source
):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    source = ai.require_source(source)
    mode = flow["mode"]

    await ui.loading(
        context, tg_id, "جاري معالجة المحتوى بالذكاء الاصطناعي"
    )

    if mode == "exam":

        exam = await ai.generate_interactive_exam(
            tg_id,
            source,
            questions=flow.get("questions", 5),
            difficulty=flow.get("difficulty", "متوسطة"),
            consent=True
        )

        await check_ai_flow(
            context, tg_id, user
        )

        if flow.get("source_notice"):

            await ui.send_independent_message(
                context,
                tg_id,
                flow["source_notice"]
            )

        context.user_data["exam_attempt"] = {
            "key": secrets.token_hex(8),
            "moodle_id": user["moodle_id"],
            "course_id": flow.get("course_id"),
            "exam": exam,
            "answers": [],
            "created": time.monotonic(),
            "deadline": (
                time.monotonic() + SIMULATION_MINUTES * 60
                if flow.get("simulation")
                else time.monotonic() + EXAM_TIMEOUT
            ),
            "simulation": flow.get("simulation", False)
        }

        context.user_data.pop("ai_flow", None)

        await show_exam_question(
            context, tg_id, user
        )

        return

    if mode == "flashcards":

        cards = await ai.generate_flashcard_set(
            tg_id,
            source,
            count=5,
            consent=True
        )

        await check_ai_flow(
            context, tg_id, user
        )

        result = await bg(
            ai.save_flashcard_set,
            tg_id,
            user["moodle_id"],
            cards,
            flow.get("course_id")
        )

        notice = flow.get("source_notice", "")

        context.user_data.pop("ai_flow", None)

        await ui.render(
            context,
            tg_id,
            (
                "✅ تم إنشاء البطاقات التعليمية\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"البطاقات الجديدة: {result['created']}\n\n"
                f"المكررة أو المتخطاة: {result['skipped']}\n\n"
                f"{notice}"
            ),
            markup([
                [
                    button(
                        "🧠 مراجعة البطاقات",
                        "st_cards"
                    )
                ],
                [button("✨ Azhar Intelligence", "ai")],
                home_button()
            ])
        )

        return

    if mode == "lecture":

        result = await ai.explain_lecture(
            tg_id, source, consent=True
        )

    elif mode in ("summary", "pdf"):

        result = await ai.summarize_lecture(
            tg_id, source, consent=True
        )

    elif mode == "translate":

        result = await ai.translate_text(
            tg_id,
            source,
            target="العربية",
            consent=True
        )

    elif mode == "sos":

        result = await ai.exam_sos(
            tg_id,
            source,
            flow.get("minutes", 60),
            consent=True
        )

    else:

        result = await ai.ask_ai(
            tg_id,
            question=source,
            mode="chat",
            consent=True
        )

    await check_ai_flow(
        context, tg_id, user
    )

    if flow.get("source_notice"):

        result += (
            "\n\n" + flow["source_notice"]
        )

    await send_ai_result(
        context, tg_id, user, result
    )


# ==========================================
# AI PERSONAL PLANNER
# ==========================================

async def run_ai_planner(context, tg_id, user):

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    await ui.loading(
        context,
        tg_id,
        "جاري تحليل تقدمك الدراسي"
    )

    backlog, errors = await bg(
        study.calculate_backlog,
        tg_id,
        user
    )

    daily = await bg(
        study.get_daily_minutes,
        tg_id
    )

    student_context = {
        "daily_study_minutes": daily,
        "courses": [
            {
                "name": item["name"],
                "pending": item["pending"],
                "completed": item["completed"]
            }
            for item in backlog
        ],
        "unavailable_courses": errors
    }

    await check_ai_flow(
        context, tg_id, user
    )

    result = await ai.generate_plan(
        tg_id,
        student_context,
        consent=True
    )

    await check_ai_flow(
        context, tg_id, user
    )

    if errors:

        result += (
            f"\n\n⚠️ تعذر تحميل {errors} مادة."
        )

    result += (
        "\n\nهذه خطة مقترحة، ولم تتم إضافتها "
        "تلقائياً إلى مهامك."
    )

    await send_ai_result(
        context, tg_id, user, result
    )


# ==========================================
# SMART EXAM ENGINE
# ==========================================

def get_exam_attempt(context, user):

    attempt = context.user_data.get(
        "exam_attempt"
    )

    if (
        not attempt
        or attempt["moodle_id"] != user["moodle_id"]
    ):

        raise ai.AIError(
            "لا يوجد اختبار تدريبي نشط."
        )

    if time.monotonic() >= attempt["deadline"]:

        context.user_data.pop(
            "exam_attempt", None
        )

        raise ai.AIError(
            "انتهت مدة الاختبار قبل إكمال جميع الأسئلة."
        )

    return attempt


async def show_exam_menu(context, tg_id):

    stats = await bg(
        ai.exam_performance, tg_id
    )

    text = (
        "🎯 AZHAR SMART EXAM\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"عدد الاختبارات السابقة: {stats['exams']}\n\n"
        "أنشئ اختباراً تدريبياً من محتواك الدراسي.\n\n"
        "الأسئلة مولدة بالذكاء الاصطناعي، "
        "وقد تحتاج إلى مراجعة علمية."
    )

    await ui.render(
        context,
        tg_id,
        text,
        kb.exam_menu()
    )


async def show_exam_question(
    context, tg_id, user
):

    attempt = get_exam_attempt(context, user)

    questions = attempt["exam"]["questions"]
    index = len(attempt["answers"])

    if index >= len(questions):

        await finish_exam(context, tg_id, user)

        return

    question = questions[index]

    text = (
        "🎯 الاختبار التدريبي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"{short(attempt['exam']['title'], 150)}\n\n"
        f"السؤال: {index + 1}/{len(questions)}\n"
        f"{study.progress_bar(index, len(questions))}\n\n"
        f"❓ {question['question']}\n\n"
    )

    if attempt["simulation"]:

        remaining = max(
            0,
            int(attempt["deadline"] - time.monotonic())
        )

        text += (
            f"⏱ الوقت المتبقي: "
            f"{study.format_remaining(remaining)}\n\n"
        )

    for i, option in enumerate(question["options"]):

        text += (
            f"{'ABCD'[i]}. {option}\n\n"
        )

    await ui.render(
        context,
        tg_id,
        text,
        kb.exam_question_menu(
            attempt["key"],
            index,
            question["options"]
        )
    )


async def handle_exam_answer(
    context, tg_id, user, data
):

    attempt = get_exam_attempt(context, user)

    key, index, choice = (
        data.removeprefix("exam_answer_").rsplit("_", 2)
    )

    index = int(index)
    choice = int(choice)

    if (
        key != attempt["key"]
        or index != len(attempt["answers"])
        or choice not in range(4)
    ):

        return

    await ensure_current(tg_id, user)

    attempt["answers"].append(choice)

    if len(attempt["answers"]) == len(
        attempt["exam"]["questions"]
    ):

        await finish_exam(context, tg_id, user)

    else:

        await show_exam_question(
            context, tg_id, user
        )


async def finish_exam(context, tg_id, user):

    attempt = get_exam_attempt(context, user)

    await ensure_current(tg_id, user)

    result = await bg(
        ai.save_exam_result,
        tg_id,
        user["moodle_id"],
        attempt["exam"],
        attempt["answers"],
        attempt["key"],
        attempt.get("course_id")
    )

    context.user_data["exam_result"] = {
        "moodle_id": user["moodle_id"],
        "created": time.monotonic(),
        "result": result
    }

    context.user_data.pop(
        "exam_attempt", None
    )

    text = (
        "🎉 نتيجة الاختبار\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📚 {short(result['title'], 150)}\n\n"
        f"✅ الإجابات الصحيحة: {result['correct']}\n\n"
        f"❌ الإجابات الخاطئة: {result['incorrect']}\n\n"
        f"📊 النتيجة: {result['percentage']}%\n\n"
        f"{study.progress_bar(result['correct'], result['total'])}\n\n"
        "تم تسجيل النتيجة في إحصائياتك."
    )

    await ui.render(
        context,
        tg_id,
        text,
        kb.exam_result_menu()
    )


def get_exam_result(context, user):

    stored = context.user_data.get("exam_result")

    if (
        not stored
        or stored["moodle_id"] != user["moodle_id"]
        or time.monotonic() - stored["created"] > EXAM_TIMEOUT
    ):

        return None

    return stored["result"]


async def show_exam_review(
    context, tg_id, user, index=0
):

    result = get_exam_result(context, user)

    if not result:

        await ui.render(
            context,
            tg_id,
            "لا توجد إجابات محفوظة للمراجعة حالياً.",
            back("smart_exam")
        )

        return

    details = result["details"]

    index = max(
        0,
        min(int(index), len(details) - 1)
    )

    item = details[index]

    text = (
        "📖 مراجعة الإجابات\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"السؤال: {index + 1}/{len(details)}\n\n"
        f"❓ {item['question']}\n\n"
        f"إجابتك: {item['selected_answer']}\n\n"
        f"✅ الإجابة الصحيحة: {item['correct_answer']}\n\n"
        f"{'✅ إجابة صحيحة' if item['is_correct'] else '❌ إجابة خاطئة'}\n\n"
        f"💡 التفسير:\n{item['explanation']}"
    )

    rows = kb.pagination(
        index,
        len(details) - 1,
        "exam_review_"
    )

    rows.extend([
        [button("🎯 نقاط الضعف", "exam_weakness")],
        [button("↩ الاختبارات الذكية", "smart_exam")],
        home_button()
    ])

    await ui.render(
        context, tg_id, text, markup(rows)
    )


async def show_exam_weakness(
    context, tg_id, user
):

    result = get_exam_result(context, user)

    text = (
        "🎯 نقاط الضعف\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
    )

    if result is None:

        text += (
            "أكمل اختباراً تدريبياً أولاً "
            "لعرض نقاط الضعف."
        )

    elif not result["weak_topics"]:

        text += (
            "لا توجد موضوعات حصلت فيها على أقل من 70% "
            "في آخر اختبار."
        )

    else:

        text += "حسب آخر اختبار تدريبي:\n\n"

        for item in result["weak_topics"]:

            text += (
                f"📌 {short(item['topic'], 100)}\n"
                f"الدقة: {item['accuracy']}%\n"
                f"الصحيح: {item['correct']}/{item['total']}\n\n"
            )

        text += (
            "راجع هذه الموضوعات ثم أعد الاختبار."
        )

    await ui.render(
        context,
        tg_id,
        text,
        back("smart_exam")
    )


# ==========================================
# AI MESSAGE HANDLER
# ==========================================

async def handle_ai_message(update, context, user):

    if not context.user_data.get("ai_flow"):
        return False

    tg_id = update.effective_user.id

    flow = await check_ai_flow(
        context, tg_id, user
    )

    ai.ensure_consent(flow["consent"])

    message = update.message
    step = flow["step"]

    if step == "sos_custom":

        value = (message.text or "").strip()

        if (
            not value.isdecimal()
            or len(value) > 3
            or not 10 <= int(value) <= 720
        ):

            raise ai.AIContentError(
                "أرسل عدداً بين 10 و720 دقيقة."
            )

        flow["minutes"] = int(value)

        await delete_input_safely(update, context)

        await show_ai_source(
            context, tg_id, user
        )

        return True

    if step != "input":

        return True

    source_type = flow["source_type"]

    await ui.loading(
        context, tg_id, "جاري تجهيز المحتوى"
    )

    if source_type == "text":

        source = (message.text or "").strip()

        if not source:

            raise ai.AIContentError(
                "أرسل المحتوى كنص."
            )

        if flow["mode"] == "chat":

            result = await ai.chat(
                tg_id,
                source,
                consent=True
            )

            await check_ai_flow(
                context, tg_id, user
            )

            await send_ai_result(
                context, tg_id, user, result
            )

        else:

            await run_ai_source(
                context, tg_id, user, source
            )

    elif source_type == "pdf":

        if not message.document:

            raise ai.AIContentError(
                "أرسل ملف PDF صالحاً."
            )

        data = await telegram_file_bytes(
            context,
            message.document,
            Config.MAX_AI_FILE_SIZE
        )

        document = await bg(
            ai.extract_pdf, data
        )

        flow["source_notice"] = (
            f"📄 الصفحات المقروءة: "
            f"{document['readable_pages']}/{document['total_pages']}"
        )

        if document["skipped_pages"]:

            flow["source_notice"] += (
                "\n⚠️ الصفحات غير المقروءة: "
                + ", ".join(
                    map(str, document["skipped_pages"])
                )
            )

        await run_ai_source(
            context,
            tg_id,
            user,
            document["text"]
        )

    elif source_type == "image":

        if message.photo:

            attachment = message.photo[-1]

        elif message.document:

            attachment = message.document

        else:

            raise ai.AIContentError(
                "أرسل صورة دراسية."
            )

        data = await telegram_file_bytes(
            context,
            attachment,
            ai.MAX_IMAGE_SIZE
        )

        question = (
            message.caption
            or "اشرح محتوى الصورة"
        )

        await check_ai_flow(
            context, tg_id, user
        )

        result = await ai.analyze_image(
            tg_id,
            data,
            question,
            consent=True
        )

        await check_ai_flow(
            context, tg_id, user
        )

        await send_ai_result(
            context, tg_id, user, result
        )

    elif source_type == "voice":

        attachment = (
            message.voice
            or message.audio
            or message.document
        )

        if not attachment:

            raise ai.AIContentError(
                "أرسل تسجيلاً صوتياً صالحاً."
            )

        filename = (
            getattr(attachment, "file_name", None)
            or "voice.ogg"
        )

        data = await telegram_file_bytes(
            context,
            attachment,
            ai.MAX_AUDIO_SIZE
        )

        await check_ai_flow(
            context, tg_id, user
        )

        result = await ai.analyze_voice(
            tg_id,
            data,
            filename=filename,
            consent=True
        )

        await check_ai_flow(
            context, tg_id, user
        )

        text = (
            "🎙 النص المستخرج من التسجيل:\n\n"
            f"{result['transcript']}\n\n"
            "💡 الإجابة:\n\n"
            f"{result['answer']}"
        )

        await send_ai_result(
            context, tg_id, user, text
        )

    return True


# ==========================================
# AI CALLBACK ROUTER
# ==========================================

async def handle_ai_callback(
    context, tg_id, user, data
):

    direct_modes = {
        "ai_chat": "chat",
        "ai_pdf": "pdf",
        "ai_image": "image",
        "ai_voice": "voice",
        "ai_lecture": "lecture",
        "ai_summary": "summary",
        "ai_translate": "translate",
        "ai_flashcards": "flashcards",
        "ai_planner": "planner",
        "exam_sos": "sos"
    }

    if data == "ai":

        await show_ai_menu(context, tg_id)

    elif data in direct_modes:

        await begin_ai(
            context,
            tg_id,
            user,
            direct_modes[data]
        )

    elif data == "ai_usage":

        usage = await bg(
            ai.usage_info, tg_id
        )

        await ui.render(
            context,
            tg_id,
            (
                "📊 استخدام الذكاء الاصطناعي\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"المستخدم اليوم: {usage['used']}\n\n"
                f"الحد اليومي: {usage['limit']}\n\n"
                f"المتبقي: {usage['remaining']}"
            ),
            back("ai")
        )

    elif data == "ai_privacy":

        await ui.render(
            context,
            tg_id,
            (
                "🔒 خصوصية الذكاء الاصطناعي\n\n"
                "يتم إرسال المحتوى الذي تختاره إلى Groq "
                "بعد موافقتك لكل طلب.\n\n"
                "لا ترسل كلمات المرور أو معلومات خاصة.\n\n"
                "يمكنك رفض المعالجة وإلغاء الطلب."
            ),
            back("ai")
        )

    elif data == "ai_consent_yes":

        await accept_ai_consent(
            context, tg_id, user
        )

    elif data == "ai_consent_no":

        context.user_data.pop("ai_flow", None)

        await ui.render(
            context,
            tg_id,
            "تم إلغاء الطلب دون إرسال المحتوى للمزود.",
            back("ai")
        )

    elif data.startswith("ai_source_"):

        flow = await check_ai_flow(
            context, tg_id, user
        )

        _, _, mode, source_type = data.split("_", 3)

        if mode != flow["mode"]:

            raise ai.AIError(
                "الطلب غير متطابق."
            )

        if source_type == "course":

            await show_ai_courses(
                context, tg_id, user
            )

        else:

            await ask_ai_input(
                context,
                tg_id,
                user,
                source_type
            )

    elif data == "ai_pickcourses":

        await show_ai_courses(
            context, tg_id, user
        )

    elif data.startswith("ai_courses_page_"):

        await show_ai_courses(
            context,
            tg_id,
            user,
            int(data.removeprefix("ai_courses_page_"))
        )

    elif data.startswith("ai_pickcourse_"):

        cid = int(
            data.removeprefix("ai_pickcourse_")
        )

        await show_ai_modules(
            context, tg_id, user, cid
        )

    elif data.startswith("ai_modules_page_"):

        cid, page = map(
            int,
            data.removeprefix("ai_modules_page_").split("_")
        )

        await show_ai_modules(
            context, tg_id, user, cid, page
        )

    elif data.startswith("ai_pickmod_"):

        cid, mid = data.removeprefix(
            "ai_pickmod_"
        ).split("_", 1)

        await process_moodle_source(
            context, tg_id, user, int(cid), mid
        )

    elif data.startswith("ai_courseact_"):

        cid, mode = data.removeprefix(
            "ai_courseact_"
        ).split("_", 1)

        await get_course(
            context, tg_id, user, int(cid)
        )

        await begin_ai(
            context,
            tg_id,
            user,
            mode,
            course_id=int(cid)
        )

    elif data.startswith("ai_course_"):

        cid = int(
            data.removeprefix("ai_course_")
        )

        course, _ = await get_course(
            context, tg_id, user, cid
        )

        keyboard = kb.course_ai_menu(cid)

        features = await bg(
            admin.get_effective_features
        )

        rows = []

        for row in keyboard.inline_keyboard:

            filtered = []

            for item in row:

                feature = admin.feature_for_callback(
                    item.callback_data
                )

                if not feature or features.get(feature, True):

                    filtered.append(item)

            if filtered:

                rows.append(filtered)

        await ui.render(
            context,
            tg_id,
            (
                "✨ مساعد المادة الذكي\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"📘 {short(course['fullname'], 150)}"
            ),
            markup(rows)
        )

    elif data.startswith("ai_module_"):

        cid, mid = data.removeprefix(
            "ai_module_"
        ).split("_", 1)

        await find_module(
            context, tg_id, user, int(cid), mid
        )

        await begin_ai(
            context,
            tg_id,
            user,
            "lecture",
            course_id=int(cid),
            module_id=mid
        )

    elif data == "smart_exam":

        context.user_data.pop("ai_flow", None)
        context.user_data.pop("exam_attempt", None)

        await show_exam_menu(context, tg_id)

    elif data in ("exam_create", "exam_simulation"):

        await begin_ai(
            context,
            tg_id,
            user,
            "exam",
            simulation=data == "exam_simulation"
        )

    elif data.startswith("exam_count_"):

        flow = await check_ai_flow(
            context, tg_id, user
        )

        if (
            flow["mode"] != "exam"
            or flow["step"] != "exam_count"
        ):

            raise ai.AIError("طلب الاختبار غير صالح.")

        count = int(
            data.removeprefix("exam_count_")
        )

        if count not in (5, 10, 15, 20):

            raise ai.AIError("عدد الأسئلة غير صالح.")

        flow["questions"] = count
        flow["step"] = "exam_difficulty"

        await ui.render(
            context,
            tg_id,
            "🎯 اختر مستوى صعوبة الاختبار.",
            kb.exam_difficulty_menu()
        )

    elif data.startswith("exam_level_"):

        flow = await check_ai_flow(
            context, tg_id, user
        )

        if (
            flow["mode"] != "exam"
            or flow["step"] != "exam_difficulty"
        ):

            raise ai.AIError("طلب الاختبار غير صالح.")

        levels = {
            "easy": "سهلة",
            "medium": "متوسطة",
            "hard": "صعبة",
            "mixed": "متنوعة"
        }

        level = data.removeprefix("exam_level_")

        if level not in levels:

            raise ai.AIError("مستوى غير صالح.")

        flow["difficulty"] = levels[level]

        await show_ai_source(
            context, tg_id, user
        )

    elif data.startswith("exam_answer_"):

        await handle_exam_answer(
            context, tg_id, user, data
        )

    elif data == "exam_cancel_ask":

        get_exam_attempt(context, user)

        await ui.render(
            context,
            tg_id,
            "⚠️ هل تريد إلغاء الاختبار دون حفظ نتيجته؟",
            markup([
                [button("❌ تأكيد الإلغاء", "exam_cancel")],
                [button("↩ متابعة الاختبار", "exam_continue")]
            ])
        )

    elif data == "exam_continue":

        await show_exam_question(
            context, tg_id, user
        )

    elif data == "exam_cancel":

        context.user_data.pop("exam_attempt", None)

        await show_exam_menu(context, tg_id)

    elif data.startswith("exam_review_"):

        await show_exam_review(
            context,
            tg_id,
            user,
            int(data.removeprefix("exam_review_"))
        )

    elif data == "exam_weakness":

        await show_exam_weakness(
            context, tg_id, user
        )

    elif data.startswith("ai_sos_time_"):

        flow = await check_ai_flow(
            context, tg_id, user
        )

        if flow["mode"] != "sos":

            raise ai.AIError("طلب المراجعة غير صالح.")

        value = data.removeprefix("ai_sos_time_")

        if value == "custom":

            flow["step"] = "sos_custom"

            await ui.render(
                context,
                tg_id,
                "أرسل عدد الدقائق المتاحة، من 10 إلى 720.",
                back("ai")
            )

        else:

            minutes = int(value)

            if minutes not in (30, 60, 120, 180):

                raise ai.AIError("المدة غير صالحة.")

            flow["minutes"] = minutes

            await show_ai_source(
                context, tg_id, user
            )

    else:

        await show_ai_menu(context, tg_id)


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


async def route_admin(update, context, data):

    tg_id = update.effective_user.id
    query = update.callback_query

    if not kb.is_admin(tg_id):

        await answer(
            query,
            "لا تملك صلاحية الوصول.",
            True
        )

        return

    if (
        data.startswith(("bc_", "admin_msg_"))
        or data in BROADCAST_ROUTES
    ):

        await clear_flow(
            context, tg_id, "broadcast"
        )

        await broadcast.handle_broadcast_callback(
            update, context
        )

        return

    if data.startswith((
        "mod_",
        "admin_block_",
        "admin_unblock_"
    )):

        await clear_flow(
            context, tg_id, "moderation"
        )

        await moderation.handle_moderation_callback(
            update, context
        )

        return

    await clear_flow(
        context, tg_id, "admin"
    )

    await admin.handle_admin_callback(
        update, context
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
            context, tg_id, user, page, force
        )

    elif kind == "course":

        await show_course(
            context, tg_id, user, cid, force
        )

    elif kind in EVENT_LOADERS:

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

STUDY_ALIASES = {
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


@serialized
async def callback_handler(update, context):

    query = update.callback_query

    if not query:
        return

    if not private(update):

        await answer(
            query,
            "استخدم المحادثة الخاصة.",
            True
        )

        return

    tg_id = update.effective_user.id
    data = query.data or ""

    try:

        current = await ui.is_main_message(query)

        external_navigation = (
            data in (
                "home",
                "analytics",
                "focus",
                "relink",
                "sup_menu"
            )
            or data.startswith((
                "c_",
                "file_",
                "a_",
                "sup_open_",
                "asup_open_"
            ))
        )

        if not current and not external_navigation:

            await answer(
                query,
                "افتح القائمة باستخدام /start",
                True
            )

            return

        if not current and query.message:

            await ui.mark_new_message(
                tg_id,
                query.message.message_id
            )

        # SUPPORT REMAINS AVAILABLE
        # EVEN WHEN REGULAR ACCESS IS RESTRICTED.

        if data.startswith(("sup_", "asup_")):

            if (
                data.startswith("asup_")
                and not kb.is_admin(tg_id)
            ):

                await answer(
                    query,
                    "غير مصرح لك.",
                    True
                )

                return

            await clear_flow(
                context, tg_id, "support"
            )

            await support.handle_support_callback(
                update, context
            )

            return

        # UNLINK

        if data == "unlink":

            await answer(query)
            await ask_unlink(context, tg_id)

            return

        if data.startswith("confirm_unlink:"):

            await answer(query)

            await confirm_safe_unlink(
                context,
                tg_id,
                data.split(":", 1)[1]
            )

            return

        # ACCOUNT LINKING

        if data in ("link", "relink"):

            await answer(query)

            allowed, reason = await bg(
                security.can_access,
                tg_id
            )

            if allowed or reason == "account_restricted":

                await start_link(context, tg_id)

            else:

                await show_restricted_access(
                    context, tg_id, reason
                )

            return

        # REGULAR ACCESS

        if not await access_allowed(update, context):

            return

        await track_activity(tg_id)

        # ADMIN

        if (
            data == "admin"
            or data.startswith(("admin_", "bc_", "mod_"))
        ):

            await route_admin(
                update, context, data
            )

            return

        # HOME

        if data in ("home", "cancel_link"):

            await answer(query)

            await show_home(context, tg_id)

            return

        # HELP

        if data in ("help", "about", "privacy"):

            await answer(query)

            await clear_flow(context, tg_id)

            await show_help(
                context, tg_id, data
            )

            return

        user = await bg(db.get_user, tg_id)

        if not user:

            await answer(query)

            await show_home(context, tg_id)

            return

        # FEATURE ACCESS CHECK

        feature = admin.feature_for_callback(data)

        if data.startswith("ai_module_"):

            feature = "ai_lecture"

        if not await feature_allowed(
            context, tg_id, feature
        ):

            await answer(query)

            return

        # STUDY

        study_data = STUDY_ALIASES.get(data, data)

        if (
            study_data in ("study", "analytics", "focus")
            or study_data.startswith((
                "st_", "progress_", "focus_"
            ))
        ):

            await clear_flow(
                context, tg_id, "study"
            )

            await study.handle_study_callback(
                update, context, user
            )

            return

        # GRADES

        if data == "grades" or data.startswith("grades_"):

            await answer(query)
            await clear_flow(context, tg_id)

            await handle_grades(
                context, tg_id, user, data
            )

            return

        # AI

        if (
            data in ("ai", "smart_exam", "exam_sos")
            or data.startswith(("ai_", "exam_"))
        ):

            await answer(query)

            await clear_flow(
                context, tg_id, "ai"
            )

            await handle_ai_callback(
                context, tg_id, user, data
            )

            return

        await answer(query)
        await clear_flow(context, tg_id)

        # COURSES

        if data == "courses":

            await show_courses(
                context, tg_id, user
            )

        elif data.startswith("c_"):

            await show_course(
                context,
                tg_id,
                user,
                int(data[2:])
            )

        elif data in EVENT_LOADERS:

            await show_events(
                context, tg_id, user, data
            )

        elif data.startswith("assign_course_"):

            await show_events(
                context,
                tg_id,
                user,
                "assign",
                int(data.removeprefix("assign_course_"))
            )

        elif data.startswith("qcourse_"):

            await show_events(
                context,
                tg_id,
                user,
                "quizzes",
                int(data.removeprefix("qcourse_"))
            )

        elif data.startswith("file_"):

            cid, mid = data[5:].split("_", 1)

            await show_module(
                context, tg_id, user, int(cid), mid
            )

        elif data.startswith("dl_"):

            cid, mid = data[3:].split("_", 1)

            await send_file(
                context, tg_id, user, int(cid), mid
            )

        elif data.startswith("a_"):

            await show_assignment(
                context, tg_id, user, data[2:]
            )

        elif data.startswith((
            "files_",
            "lect_",
            "videos_",
            "announce_"
        )):

            kind, cid = data.split("_", 1)

            await show_modules(
                context, tg_id, user, int(cid), kind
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

        # ACCOUNT

        elif data == "account":

            await show_account(
                context, tg_id, user
            )

        # NOTIFICATIONS

        elif data == "settings":

            await show_settings(
                context, tg_id, user
            )

        elif data in ("notify_on", "notify_off"):

            await bg(
                db.set_notifications,
                tg_id,
                int(data == "notify_on")
            )

            user = await bg(db.get_user, tg_id)

            if user:

                await show_settings(
                    context, tg_id, user
                )

            else:

                await show_home(context, tg_id)

        elif data in ("ann_on", "ann_off"):

            await bg(
                admin.set_announcement_preference,
                tg_id,
                data == "ann_on"
            )

            await show_settings(
                context, tg_id, user
            )

        elif data == "notify_history":

            await show_notification_history(
                context, tg_id
            )

        else:

            await ui.show_error(
                context,
                tg_id,
                "هذه الخاصية غير متاحة."
            )

    except SessionExpiredError:

        clear_cache(context)

        await clear_flow(context, tg_id)

        await ui.render(
            context,
            tg_id,
            (
                "⚠️ انتهت جلسة حسابك الجامعي.\n\n"
                "يرجى إعادة الربط."
            ),
            kb.session_expired_kb()
        )

    except FileTooLargeError:

        await ui.show_error(
            context,
            tg_id,
            "حجم الملف أكبر من الحد المسموح."
        )

    except ai.AIError as error:

        await ui.render(
            context,
            tg_id,
            f"⚠️ {short(error, 500)}",
            markup([
                [button("↩ Azhar Intelligence", "ai")],
                home_button()
            ])
        )

    except PermissionError:

        await clear_flow(context, tg_id)

        await ui.show_error(
            context,
            tg_id,
            "تعذر الوصول إلى هذه الخدمة."
        )

    except MoodleError as error:

        await report_error("moodle", error)

        await ui.show_error(
            context,
            tg_id,
            "تعذر تحميل البيانات من Moodle.",
            markup([
                support_button(),
                home_button()
            ])
        )

    except Exception as error:

        await report_error(
            "callback_handler", error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر تنفيذ العملية. حاول مجدداً.",
            markup([
                support_button(),
                home_button()
            ])
        )


# ==========================================
# STUDY MESSAGE FEATURE CONTROL
# ==========================================

def study_input_feature(step):

    if isinstance(step, dict):

        mode = step.get("mode", "")

    else:

        mode = str(step or "")

    if mode.startswith("card_"):

        return "flashcards"

    if mode.startswith("task_") or mode == "daily_minutes":

        return "planner"

    if mode.startswith("focus_"):

        return "focus"

    return "study"


# ==========================================
# MAIN MESSAGE ROUTER
# ==========================================

@serialized
async def message_handler(update, context):

    if not private(update) or not update.message:

        return

    tg_id = update.effective_user.id

    link_state = context.user_data.get(
        "link_state"
    )

    try:

        await track_message(update)

        # LOGIN INPUT

        if link_state:

            allowed, reason = await bg(
                security.can_access, tg_id
            )

            if not allowed and reason != "account_restricted":

                if link_state == "password":

                    await delete_input_safely(
                        update, context
                    )

                await show_restricted_access(
                    context, tg_id, reason
                )

                return

            await handle_link_message(
                update, context
            )

            return

        # SUPPORT INPUT

        if context.user_data.get("support_step"):

            await support.handle_support_message(
                update, context
            )

            return

        # ACCESS

        if not await access_allowed(update, context):

            return

        await track_activity(tg_id)

        # ADMIN INPUT

        if kb.is_admin(tg_id):

            if await moderation.handle_moderation_message(
                update, context
            ):

                return

            if await broadcast.handle_broadcast_message(
                update, context
            ):

                return

            if await admin.handle_admin_message(
                update, context
            ):

                return

        # STUDENT INPUT

        user = await bg(db.get_user, tg_id)

        if user:

            if context.user_data.get("ai_flow"):

                if await handle_ai_message(
                    update, context, user
                ):

                    return

            step = context.user_data.get(
                "study_step"
            )

            if step:

                feature = study_input_feature(step)

                if not await feature_allowed(
                    context, tg_id, feature
                ):

                    context.user_data.pop(
                        "study_step", None
                    )

                    return

                if await study.handle_study_message(
                    update, context, user
                ):

                    return

        await show_home(context, tg_id)

    except SessionExpiredError:

        clear_cache(context)

        await clear_flow(context, tg_id)

        await ui.render(
            context,
            tg_id,
            "⚠️ انتهت جلسة حسابك. يرجى إعادة الربط.",
            kb.session_expired_kb()
        )

    except ai.AIError as error:

        await ui.render(
            context,
            tg_id,
            (
                f"⚠️ {short(error, 500)}\n\n"
                "يمكنك المحاولة مجدداً أو إلغاء الطلب."
            ),
            back("ai")
        )

    except FileTooLargeError:

        await ui.show_error(
            context,
            tg_id,
            "حجم الملف أكبر من الحد المسموح."
        )

    except PermissionError:

        await clear_flow(context, tg_id)

        await ui.show_error(
            context,
            tg_id,
            "تعذر الوصول إلى الخدمة."
        )

    except Exception as error:

        if link_state == "password":

            await delete_input_safely(
                update, context
            )

            await clear_flow(
                context, tg_id
            )

        await report_error(
            "message_handler", error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر تنفيذ العملية. حاول مجدداً.",
            markup([
                support_button(),
                home_button()
            ])
        )


# ==========================================
# SMART BOTTOM NOTIFICATIONS
# ==========================================

async def smart_radar_alert(
    context,
    tg_id,
    moodle_id,
    text,
    keyboard=None
):

    allowed = await bg(
        radar.is_current_user,
        tg_id,
        moodle_id
    )

    if not allowed:

        return False

    await ui.send_independent_message(
        context,
        tg_id,
        text,
        keyboard=keyboard
    )

    return True


_original_deliver_parts = broadcast.deliver_parts


async def smart_deliver_parts(
    bot,
    target_id,
    payload,
    receipts
):

    try:

        return await _original_deliver_parts(
            bot,
            target_id,
            payload,
            receipts
        )

    finally:

        if receipts:

            try:

                context = SimpleNamespace(bot=bot)

                await ui.refresh_after_message(
                    context,
                    target_id,
                    receipts[-1].message_id
                )

            except Exception as error:

                logger.warning(
                    "Broadcast UI refresh: %s",
                    type(error).__name__
                )


def install_interface_integrations():

    radar.send_alert = smart_radar_alert

    broadcast.deliver_parts = smart_deliver_parts


# ==========================================
# BACKGROUND JOBS
# ==========================================

async def radar_job(context):

    try:

        if not await bg(admin.radar_enabled):

            return

        if await bg(admin.maintenance_enabled):

            return

        await radar.check_reminders(context)

    except Exception as error:

        await report_error("radar_job", error)


async def broadcast_job(context):

    try:

        await broadcast.broadcast_worker(context)

    except Exception as error:

        await report_error("broadcast_job", error)


async def focus_job(context):

    try:

        await study.focus_worker(context)

    except Exception as error:

        await report_error("focus_job", error)


async def cleanup_cache_job(context):

    now = time.monotonic()

    for tg_id, user_data in list(
        context.application.user_data.items()
    ):

        lock = get_user_lock(tg_id)

        if lock.locked():

            continue

        async with lock:

            cache = user_data.get("moodle_cache", {})

            for key in list(cache):

                if cache[key]["expires"] <= now:

                    cache.pop(key, None)

            if not cache:

                user_data.pop("moodle_cache", None)

            flow = user_data.get("ai_flow")

            if (
                flow
                and now - flow["created"] > AI_FLOW_TIMEOUT
            ):

                user_data.pop("ai_flow", None)

            attempt = user_data.get("exam_attempt")

            if attempt and now >= attempt["deadline"]:

                user_data.pop("exam_attempt", None)

            result = user_data.get("exam_result")

            if (
                result
                and now - result["created"] > EXAM_TIMEOUT
            ):

                user_data.pop("exam_result", None)

            started = user_data.get("link_started")

            if started and now - started > 300:

                for key in (
                    "link_state",
                    "link_username",
                    "link_started"
                ):

                    user_data.pop(key, None)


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
        "Smart interface: initialized",
        flush=True
    )

    print(
        "Academic grades: initialized",
        flush=True
    )

    print(
        "Study planner: initialized",
        flush=True
    )

    print(
        "Flashcards: initialized",
        flush=True
    )

    print(
        "Support system: initialized",
        flush=True
    )

    print(
        "Admin control: initialized",
        flush=True
    )

    print(
        f"AI configured: {ai.ai_available()}",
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

    support.init_support()

    install_interface_integrations()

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
        .token(Config.TOKEN)
        .concurrent_updates(
            Config.MAX_CONCURRENT_UPDATES
        )
        .connection_pool_size(32)
        .pool_timeout(20)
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


if __name__ == "__main__":

    main()
