import io
import time
import secrets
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
import support
import account_control as ac

from moodle import (
    Moodle,
    MoodleError,
    SessionExpiredError,
    FileTooLargeError
)


# ==========================================
# AZHAR PLUS
# VERSION 2.0.4
# ==========================================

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

VERSION = "2.0.4"

PAGE_SIZE = Config.PAGE_SIZE
CACHE_TTL = Config.CACHE_TTL
MAX_CACHE_ENTRIES = 24

MAX_CONCURRENT_UPDATES = (
    Config.MAX_CONCURRENT_UPDATES
)

READY = False

app_web = Flask(__name__)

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
# HELPERS
# ==========================================

async def bg(function, *args):

    return await asyncio.to_thread(
        function, *args
    )


def button(text, data):

    return B(text, callback_data=data)


def markup(rows):

    return K(rows)


def home_button():

    return [
        button("🏠 الرئيسية", "home")
    ]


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

    if not timestamp:
        return "غير محدد"

    return radar.format_date(timestamp)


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


async def answer(query, text=None, alert=False):

    if not query:
        return

    try:

        await query.answer(
            text=text,
            show_alert=alert
        )

    except TelegramError:
        pass


async def delete_input_safely(update, context):

    try:

        await ui.delete_input(
            update,
            context
        )

    except TelegramError:
        pass


async def track_message(update):

    if not private(update):
        return

    if not update.message:
        return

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
        ):

            return str(url)

    except ValueError:
        pass

    return None


# ==========================================
# SMART MESSAGE SYSTEM
# ==========================================

async def send_new_screen(
    context,
    tg_id,
    text,
    keyboard
):

    return await ui.render_new(
        context,
        tg_id,
        text,
        keyboard
    )


async def show_screen(
    context,
    tg_id,
    text,
    keyboard,
    new=False
):

    if new:

        return await send_new_screen(
            context,
            tg_id,
            text,
            keyboard
        )

    return await ui.render(
        context,
        tg_id,
        text,
        keyboard
    )


# ==========================================
# CONCURRENT REQUEST PROTECTION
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
                "جاري التحميل..."
            )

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

        result = cache_read(
            context,
            user,
            key
        )

        if result is not None:
            return result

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
# CLEAR ACTIVE OPERATIONS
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

    if keep != "support":

        support.clear_support_flow(context)

    if keep != "unlink":

        context.user_data.pop(
            "unlink_confirmation", None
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

async def show_restricted_access(
    context,
    tg_id,
    reason,
    new=False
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
            button("🔓 فك الربط", "unlink")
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

        text = "تعذر الوصول إلى حسابك."

    rows.extend([
        support_button(),
        [
            button(
                "🔄 تحديث الحالة",
                "home"
            )
        ]
    ])

    await show_screen(
        context,
        tg_id,
        text,
        markup(rows),
        new=new
    )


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

    await answer(
        update.callback_query
    )

    await show_restricted_access(
        context,
        tg_id,
        reason
    )

    return False


# ==========================================
# HOME MENU
# ==========================================

def build_home(user, tg_id):

    if user:

        fullname = short(
            user.get("fullname"),
            150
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
                "🛡 مركز التحكم",
                "admin"
            )
        ])

    return text, markup(rows)


async def show_home(
    context,
    tg_id,
    new=False
):

    await clear_flow(
        context,
        tg_id
    )

    user = await bg(
        support.get_identity,
        tg_id
    )

    text, keyboard = build_home(
        user,
        tg_id
    )

    await show_screen(
        context,
        tg_id,
        text,
        keyboard,
        new=new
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

    tg_id = user.id

    await track_message(update)

    try:

        allowed, reason = await bg(
            security.can_access,
            tg_id
        )

        if not allowed:

            await show_restricted_access(
                context,
                tg_id,
                reason,
                new=True
            )

            return

        await show_home(
            context,
            tg_id,
            new=True
        )

    except Exception as error:

        await report_error(
            "start",
            error
        )

        try:

            await context.bot.send_message(
                chat_id=tg_id,
                text=(
                    "⚠️ تعذر فتح القائمة.\n\n"
                    "حاول إرسال /start مجدداً."
                )
            )

        except TelegramError:
            pass

        return

    try:

        await bg(
            ac.update_telegram_username,
            tg_id,
            user.username
        )

        await bg(
            security.track_activity,
            tg_id
        )

    except Exception as error:

        await report_error(
            "activity",
            error
        )


# ==========================================
# ID COMMAND
# ==========================================

@serialized
async def id_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await track_message(update)

    await clear_flow(
        context,
        tg_id
    )

    await ui.render_new(
        context,
        tg_id,
        f"رقم حسابك:\n\n{tg_id}",
        back()
    )


# ==========================================
# ADMIN COMMAND
# ==========================================

@serialized
async def admin_command(
    update,
    context
):

    if not private(update):
        return

    tg_id = update.effective_user.id

    await track_message(update)

    if not kb.is_admin(tg_id):

        await ui.send_independent_message(
            context,
            tg_id,
            "لا تملك صلاحية الوصول."
        )

        return

    await clear_flow(
        context,
        tg_id
    )

    try:

        await admin.show_admin(
            context,
            tg_id
        )

    except Exception as error:

        await report_error(
            "admin",
            error
        )

        await ui.show_error(
            context,
            tg_id,
            "تعذر فتح مركز التحكم."
        )


# ==========================================
# ACCOUNT LINKING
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
            "فك الربط من الحساب السابق "
            "أو تواصل مع الدعم."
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


async def show_restricted_login(
    context,
    tg_id,
    restriction
):

    await ui.render(
        context,
        tg_id,
        ac.restriction_text(
            restriction
        ),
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


async def start_link(
    context,
    tg_id
):

    await clear_flow(
        context,
        tg_id
    )

    context.user_data["link_state"] = (
        "username"
    )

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
        markup([
            support_button(),
            [
                button(
                    "❌ إلغاء",
                    "home"
                )
            ]
        ])
    )


def login_moodle(
    username,
    password
):

    return Moodle.login_with_password(
        username,
        password
    )


def login_error_text(error):

    code = getattr(
        error,
        "code",
        None
    )

    connection_errors = {
        "TIMEOUT",
        "CONNECTION_ERROR",
        "REQUEST_ERROR",
        "SSL_ERROR"
    }

    identity_errors = {
        "IDENTITY_MISMATCH",
        "PROFILE_ID_MISMATCH",
        "USER_ID_NOT_FOUND",
        "AUTH_NOT_VERIFIED",
        "RESTORE_FAILED",
        "SESSION_COOKIE_MISSING",
        "RESTORE_COOKIE_MISSING"
    }

    if code in connection_errors:

        return (
            "⚠️ تعذر الاتصال بمودل الجامعة.\n\n"
            "حاول مجدداً لاحقاً."
        )

    if code == "HTTP_429":

        return (
            "⚠️ منصة الجامعة مشغولة حالياً.\n\n"
            "يرجى المحاولة لاحقاً."
        )

    if code in identity_errors:

        return (
            "⚠️ تعذر التحقق من جلسة حسابك.\n\n"
            "يرجى إعادة المحاولة أو التواصل "
            "مع الدعم."
        )

    if code == "LOGIN_FORM_RETURNED":

        return (
            "⚠️ لم يقبل مودل تسجيل الدخول.\n\n"
            "تحقق من بياناتك وحالة حسابك "
            "على موقع الجامعة."
        )

    return (
        "⚠️ تعذر ربط الحساب.\n\n"
        "حاول مجدداً أو تواصل مع الدعم."
    )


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
        "link_started", 0
    )

    if time.monotonic() - started > 300:

        if state == "password":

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
                support_button(),
                home_button()
            ])
        )

        return True

    if not update.message.text:

        if state == "password":

            await delete_input_safely(
                update,
                context
            )

        await ui.render(
            context,
            tg_id,
            "أدخل البيانات كنص.",
            markup([
                support_button(),
                [
                    button(
                        "❌ إلغاء",
                        "home"
                    )
                ]
            ])
        )

        return True

    if state == "username":

        university_number = (
            update.message.text.strip()
        )

        if (
            not university_number.isdecimal()
            or len(university_number) > 30
        ):

            await ui.render(
                context,
                tg_id,
                "⚠️ أدخل رقماً جامعياً صحيحاً.",
                markup([
                    support_button(),
                    [
                        button(
                            "❌ إلغاء",
                            "home"
                        )
                    ]
                ])
            )

            return True

        context.user_data["link_username"] = (
            university_number
        )

        context.user_data["link_state"] = (
            "password"
        )

        context.user_data["link_started"] = (
            time.monotonic()
        )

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
                "أدخل كلمة مرور حسابك الجامعي.\n\n"
                "لا نحفظ كلمة مرورك، ونحاول حذف "
                "رسالتها فور استلامها.\n\n"
                "محادثات البوت ليست مشفرة "
                "من طرف إلى طرف."
            ),
            markup([
                support_button(),
                [
                    button(
                        "❌ إلغاء",
                        "home"
                    )
                ]
            ])
        )

        return True

    if state != "password":
        return False

    university_number = context.user_data.pop(
        "link_username", ""
    )

    password = update.message.text

    context.user_data.pop(
        "link_state", None
    )

    context.user_data.pop(
        "link_started", None
    )

    cookie = None

    try:

        await delete_input_safely(
            update,
            context
        )

        await ui.loading(
            context,
            tg_id,
            "جاري ربط حسابك"
        )

        cookie, uid, fullname = await bg(
            login_moodle,
            university_number,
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

        await bg(
            db.save_user_direct,
            tg_id,
            uid,
            fullname,
            cookie
        )

        clear_cache(context)

        await bg(
            ac.save_identity,
            tg_id,
            uid,
            university_number,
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

    except MoodleError as error:

        await report_error(
            "moodle_login",
            error
        )

        await ui.render(
            context,
            tg_id,
            login_error_text(error),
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

    number = (
        identity.get("university_number")
        or "غير متوفر"
    )

    text = (
        "👤 حسابي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"الاسم: {short(user.get('fullname'), 150)}\n\n"
        f"الرقم الجامعي: {number}\n\n"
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
# ACCOUNT UNLINK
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
            "سيتم حذف تقدمك الدراسي المحفوظ "
            "مع فك الربط.\n\n"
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


def unlink_if_same(
    tg_id,
    expected_moodle_id
):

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

        db._delete_user_data(
            cur,
            tg_id
        )

        return True


async def confirm_safe_unlink(
    context,
    tg_id,
    nonce
):

    confirmation = context.user_data.get(
        "unlink_confirmation"
    )

    if not confirmation:

        await ui.show_error(
            context,
            tg_id,
            "أعد فتح خيار فك الربط."
        )

        return

    if confirmation["nonce"] != nonce:
        return

    if (
        time.monotonic()
        - confirmation["created"] > 300
    ):

        context.user_data.pop(
            "unlink_confirmation", None
        )

        await ui.render(
            context,
            tg_id,
            "انتهت مهلة التأكيد.",
            back()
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

    clear_cache(context)

    await clear_flow(
        context,
        tg_id
    )

    if not removed:

        await ui.render(
            context,
            tg_id,
            "تغيرت حالة الحساب. حاول مجدداً.",
            back()
        )

        return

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


@serialized
async def unlink_command(
    update,
    context
):

    if not private(update):
        return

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
# CACHED COURSES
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
        force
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


def refresh_button(kind, cid=0):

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
                    item["fullname"],
                    50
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
# COURSE CONTENT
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

    counts = {

        "lect": sum(
            module_filter(m, "lect")
            for m in modules
        ),

        "files": sum(
            module_filter(m, "files")
            for m in modules
        ),

        "videos": sum(
            module_filter(m, "videos")
            for m in modules
        ),

        "announce": sum(
            module_filter(m, "announce")
            for m in modules
        ),

        "assign": sum(
            module_kind(m) == "assign"
            for m in modules
        ),

        "quiz": sum(
            module_kind(m) == "quiz"
            for m in modules
        )
    }

    text = (
        f"📘 {short(course['fullname'], 180)}\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "اختر القسم."
    )

    rows = [
        [
            button(
                f"📚 المحاضرات ({counts['lect']})",
                f"lect_{cid}"
            )
        ],
        [
            button(
                f"📄 الملفات ({counts['files']})",
                f"files_{cid}"
            ),
            button(
                f"🎥 الفيديوهات ({counts['videos']})",
                f"videos_{cid}"
            )
        ],
        [
            button(
                f"📝 الواجبات ({counts['assign']})",
                f"assign_course_{cid}"
            ),
            button(
                f"📋 الاختبارات ({counts['quiz']})",
                f"qcourse_{cid}"
            )
        ],
        [
            button(
                f"📢 الإعلانات ({counts['announce']})",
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
            50
        )

        callback = (
            f"file_{cid}_{item['id']}"
        )

        if len(callback.encode()) <= 64:

            rows.append([
                button(
                    f"{icon} {name}",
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
        refresh_button(
            kind,
            cid
        ),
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

        callback = f"dl_{cid}_{mid}"

        if len(callback.encode()) <= 64:

            rows.append([
                button(
                    "📥 تحميل الملف",
                    callback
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

        await show_restricted_access(
            context,
            tg_id,
            reason
        )

        return

    current = await bg(
        support.get_identity,
        tg_id
    )

    if (
        not current
        or current["moodle_id"] != user["moodle_id"]
    ):
        return

    # Send file independently and move
    # the active interface below it.

    await ui.send_independent_document(
        context=context,
        tg_id=tg_id,
        document=InputFile(
            io.BytesIO(result["data"]),
            filename=result["filename"]
        ),
        caption=short(
            module.get("name") or
            "Azhar Plus",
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
            [
                button(
                    "📚 العودة للمادة",
                    f"c_{cid}"
                )
            ],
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
            100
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

    rows.append(
        home_button()
    )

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
# HELP AND PRIVACY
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
            "مساعدك لمتابعة موادك ومواعيدك الجامعية.\n\n"
            "مشروع طلابي مستقل عن الجامعة.\n\n"
            "👨‍💻 تطوير: علي شبير"
        )

    elif kind == "privacy":

        text = (
            "🔒 الخصوصية\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "لا نحفظ كلمة مرورك.\n\n"
            "نحتفظ بجلسة الدخول مشفرة "
            "لمتابعة حسابك الجامعي.\n\n"
            "يمكنك فك الربط في أي وقت.\n\n"
            "محادثات البوت ليست مشفرة "
            "من طرف إلى طرف."
        )

    else:

        text = (
            "❓ المساعدة\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "1. اضغط ربط حسابي.\n\n"
            "2. أدخل رقمك الجامعي.\n\n"
            "3. أدخل كلمة المرور.\n\n"
            "إذا واجهت مشكلة تواصل مع الدعم."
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
            support_button(),
            home_button()
        ])
    )


# ==========================================
# ADMIN FEATURES
# ==========================================

def radar_enabled():

    return admin.radar_enabled()


def toggle_radar(admin_id):

    admin.require_admin(
        admin_id
    )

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
            "⚙️ إدارة الخصائص\n"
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
                    "↩ مركز التحكم",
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

        await answer(
            query,
            "لا تملك صلاحية الوصول.",
            True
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

        await answer(
            query,
            "هذا الزر غير متاح.",
            True
        )

        return

    await clear_flow(
        context,
        tg_id,
        "admin"
    )

    if data == "admin":

        await answer(query)

        await admin.show_admin(
            context,
            tg_id
        )

    elif data == "admin_errors":

        await answer(query)

        await security.show_error_log(
            context,
            tg_id
        )

    elif data == "admin_activity":

        await answer(query)

        await security.show_activity(
            context,
            tg_id
        )

    elif data == "admin_features":

        await answer(query)

        await admin_features(
            context,
            tg_id
        )

    elif data == "admin_radar_toggle":

        await answer(query)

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
# PAGINATED VIEWS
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

        await ui.render(
            context,
            tg_id,
            "هذه الصفحة غير متاحة.",
            back()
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

        current = await ui.is_main_message(
            query
        )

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

        # ==================================
        # SUPPORT
        # ==================================

        if data.startswith((
            "sup_",
            "asup_"
        )):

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
                context,
                tg_id,
                "support"
            )

            await support.handle_support_callback(
                update,
                context
            )

            return

        # ==================================
        # UNLINK
        # ==================================

        if data == "unlink":

            await answer(query)

            await ask_unlink(
                context,
                tg_id
            )

            return

        if data.startswith(
            "confirm_unlink:"
        ):

            await answer(query)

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

            await answer(
                query,
                "أعد فتح خيار فك الربط.",
                True
            )

            return

        # ==================================
        # ACCOUNT LINKING
        # ==================================

        if data in (
            "link",
            "relink"
        ):

            await answer(query)

            allowed, reason = await bg(
                security.can_access,
                tg_id
            )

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

        # ==================================
        # NORMAL ACCESS
        # ==================================

        if not await access_allowed(
            update,
            context
        ):
            return

        try:

            await bg(
                security.track_activity,
                tg_id
            )

        except Exception as error:

            await report_error(
                "activity",
                error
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
            "home",
            "cancel_link"
        ):

            await answer(query)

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

            await answer(query)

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

        user = await bg(
            db.get_user,
            tg_id
        )

        if not user:

            await answer(query)

            await show_home(
                context,
                tg_id
            )

            return

        # ==================================
        # STUDY
        # ==================================

        if (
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
        ):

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

        await answer(query)

        await clear_flow(
            context,
            tg_id
        )

        # ==================================
        # COURSES
        # ==================================

        if data == "courses":

            await show_courses(
                context,
                tg_id,
                user
            )

        elif data.startswith("c_"):

            await show_course(
                context,
                tg_id,
                user,
                int(data[2:])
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

        elif data.startswith(
            "assign_course_"
        ):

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

            await open_view(
                context,
                tg_id,
                user,
                kind,
                int(cid),
                int(page)
            )

        elif data.startswith("r:"):

            _, kind, cid = data.split(
                ":"
            )

            await open_view(
                context,
                tg_id,
                user,
                kind,
                int(cid),
                force=True
            )

        # ==================================
        # ACCOUNT / SETTINGS
        # ==================================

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

            if user:

                await show_settings(
                    context,
                    tg_id,
                    user
                )

            else:

                await show_home(
                    context,
                    tg_id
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
                "هذه الخاصية غير متاحة.",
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
                support_button(),
                home_button()
            ])
        )

    except FileTooLargeError:

        await ui.render(
            context,
            tg_id,
            "حجم الملف أكبر من الحد المسموح.",
            back()
        )

    except MoodleError as error:

        await report_error(
            "moodle",
            error
        )

        await ui.render(
            context,
            tg_id,
            "تعذر تحميل البيانات. حاول مجدداً.",
            markup([
                support_button(),
                home_button()
            ])
        )

    except Exception as error:

        source = (
            "admin"
            if data == "admin"
            or data.startswith("admin_")
            else "interface"
        )

        await report_error(
            source,
            error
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

    link_state = context.user_data.get(
        "link_state"
    )

    try:

        # Record the user's new message,
        # so the next screen appears below it.

        await track_message(update)

        # ==================================
        # ACCOUNT LINKING
        # ==================================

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

        # ==================================
        # SUPPORT
        # ==================================

        if context.user_data.get(
            "support_step"
        ):

            await support.handle_support_message(
                update,
                context
            )

            return

        # ==================================
        # ACCESS
        # ==================================

        if not await access_allowed(
            update,
            context
        ):
            return

        try:

            await bg(
                security.track_activity,
                tg_id
            )

        except Exception as error:

            await report_error(
                "activity",
                error
            )

        # ==================================
        # ADMIN INPUT
        # ==================================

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

        # ==================================
        # STUDY INPUT
        # ==================================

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
            (
                "⚠️ انتهت جلسة حسابك.\n\n"
                "يرجى إعادة الربط."
            ),
            markup([
                [
                    button(
                        "🔗 إعادة الربط",
                        "relink"
                    )
                ],
                support_button(),
                home_button()
            ])
        )

    except Exception as error:

        if link_state == "password":

            await delete_input_safely(
                update,
                context
            )

            await clear_flow(
                context,
                tg_id
            )

        await report_error(
            "telegram_message",
            error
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
# BACKGROUND JOBS
# ==========================================

async def radar_job(context):

    try:

        if not await bg(
            radar_enabled
        ):
            return

        if await bg(
            admin.maintenance_enabled
        ):
            return

        await radar.check_reminders(
            context
        )

    except Exception as error:

        await report_error(
            "radar_job",
            error
        )


async def broadcast_job(context):

    try:

        await broadcast.broadcast_worker(
            context
        )

    except Exception as error:

        await report_error(
            "broadcast_job",
            error
        )


async def focus_job(context):

    try:

        await study.focus_worker(
            context
        )

    except Exception as error:

        await report_error(
            "focus_job",
            error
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

                cache.pop(
                    key, None
                )

        if not cache:

            user_data.pop(
                "moodle_cache", None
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
        "Smart bottom interface: enabled",
        flush=True
    )

    print(
        "Fresh start menu: enabled",
        flush=True
    )

    print(
        "Account restrictions: enabled",
        flush=True
    )

    print(
        "Support system: enabled",
        flush=True
    )

    print(
        "Moodle login diagnostics: enabled",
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
        .token(Config.TOKEN)
        .concurrent_updates(
            MAX_CONCURRENT_UPDATES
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
