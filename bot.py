
import os
import time
import asyncio
import logging
import sqlite3
import secrets
import hashlib
import requests
import threading

from base64 import urlsafe_b64encode
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from cryptography.fernet import Fernet
from flask import Flask, request, render_template_string
from waitress import serve

from telegram import Update
from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters
)

# ==========================================
# AZHAR PLUS 2.0
# Developed by Ali Shubeir
# ==========================================

logging.basicConfig(level=logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

TOKEN = os.environ.get("TOKEN")
MOODLE = "https://moodle.alazhar.edu.ps"

PUBLIC_URL = (
    os.environ.get("PUBLIC_BASE_URL")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or ""
).rstrip("/")

DB_PATH = os.environ.get("DB_PATH", "data/azhar.db")
FERNET_KEY = os.environ.get("FERNET_KEY")

TZ = ZoneInfo("Asia/Gaza")
PAGE_SIZE = 6

app_web = Flask(__name__)
app_web.config["MAX_CONTENT_LENGTH"] = 4096

crypto = None
locks = {}


# ==========================================
# DATABASE
# ==========================================

@contextmanager
def database():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row

    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_database():
    Path(DB_PATH).parent.mkdir(
        parents=True,
        exist_ok=True
    )

    with database() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                moodle_id INTEGER NOT NULL,
                fullname TEXT NOT NULL,
                token BLOB NOT NULL,
                notifications INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS links (
                code TEXT PRIMARY KEY,
                telegram_id INTEGER UNIQUE,
                expires INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reminders (
                telegram_id INTEGER,
                event_id TEXT,
                deadline INTEGER,
                PRIMARY KEY (
                    telegram_id,
                    event_id,
                    deadline
                )
            );
        """)


def get_user(tg_id):
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE telegram_id=?",
            (tg_id,)
        ).fetchone()

    if not row:
        return None

    user = dict(row)
    user["token"] = crypto.decrypt(
        user["token"]
    ).decode()

    return user


def hash_code(code):
    return hashlib.sha256(code.encode()).hexdigest()


def create_link(tg_id):
    code = secrets.token_urlsafe(32)

    with database() as conn:
        conn.execute(
            "DELETE FROM links WHERE telegram_id=? OR expires<=?",
            (tg_id, int(time.time()))
        )

        conn.execute(
            "INSERT INTO links VALUES (?,?,?)",
            (
                hash_code(code),
                tg_id,
                int(time.time()) + 600
            )
        )

    return code


def check_link(code):
    with database() as conn:
        row = conn.execute(
            """
            SELECT telegram_id FROM links
            WHERE code=? AND expires>?
            """,
            (hash_code(code), int(time.time()))
        ).fetchone()

    return row["telegram_id"] if row else None


def save_user(code, uid, fullname, token):
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute(
            """
            SELECT telegram_id FROM links
            WHERE code=? AND expires>?
            """,
            (hash_code(code), int(time.time()))
        ).fetchone()

        if not row:
            return False

        tg_id = row["telegram_id"]

        conn.execute(
            "DELETE FROM reminders WHERE telegram_id=?",
            (tg_id,)
        )

        conn.execute(
            """
            INSERT OR REPLACE INTO users
            VALUES (?,?,?,?,0)
            """,
            (
                tg_id,
                uid,
                fullname,
                crypto.encrypt(token.encode())
            )
        )

        conn.execute(
            "DELETE FROM links WHERE telegram_id=?",
            (tg_id,)
        )

    return True


def unlink_user(tg_id):
    with database() as conn:
        for table in ("users", "links", "reminders"):
            conn.execute(
                f"DELETE FROM {table} WHERE telegram_id=?",
                (tg_id,)
            )


def set_notifications(tg_id, enabled):
    with database() as conn:
        conn.execute(
            """
            UPDATE users SET notifications=?
            WHERE telegram_id=?
            """,
            (int(enabled), tg_id)
        )


def get_subscribers():
    with database() as conn:
        return [
            row["telegram_id"]
            for row in conn.execute(
                """
                SELECT telegram_id FROM users
                WHERE notifications=1
                """
            )
        ]


def reminder_sent(tg_id, event_id, deadline):
    with database() as conn:
        return conn.execute(
            """
            SELECT 1 FROM reminders
            WHERE telegram_id=?
            AND event_id=?
            AND deadline=?
            """,
            (tg_id, event_id, deadline)
        ).fetchone() is not None


def save_reminder(tg_id, event_id, deadline):
    with database() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO reminders
            VALUES (?,?,?)
            """,
            (tg_id, event_id, deadline)
        )


# ==========================================
# MOODLE API
# ==========================================

class MoodleError(Exception):
    pass


class Moodle:
    def __init__(self, token):
        self.token = token

    def call(self, function, **params):
        try:
            response = requests.post(
                MOODLE + "/webservice/rest/server.php",
                data={
                    "wstoken": self.token,
                    "wsfunction": function,
                    "moodlewsrestformat": "json",
                    **params
                },
                timeout=(5, 20),
                allow_redirects=False
            )

            if response.status_code != 200:
                raise MoodleError(
                    "تعذر الاتصال بمنصة Moodle."
                )

            data = response.json()

        except (requests.RequestException, ValueError):
            raise MoodleError(
                "تعذر الاتصال بمنصة الجامعة حالياً."
            ) from None

        if isinstance(data, dict) and (
            "exception" in data or "errorcode" in data
        ):
            error = data.get("errorcode", "")

            if error in (
                "invalidtoken",
                "expiredtoken",
                "invalidtokenip"
            ):
                raise MoodleError(
                    "مفتاح الربط غير صالح أو منتهي."
                )

            raise MoodleError(
                "هذه الخدمة غير متاحة لحسابك "
                "أو لم تفعلها الجامعة."
            )

        return data

    def identity(self):
        data = self.call(
            "core_webservice_get_site_info"
        )

        if not isinstance(data, dict):
            raise MoodleError("تعذر التحقق من الحساب.")

        if not data.get("userid"):
            raise MoodleError("تعذر التحقق من الحساب.")

        return (
            int(data["userid"]),
            str(data.get("fullname") or "طالب")
        )

    def courses(self, uid):
        data = self.call(
            "core_enrol_get_users_courses",
            userid=uid
        )

        if not isinstance(data, list):
            raise MoodleError("تعذر جلب المواد.")

        return [
            c for c in data
            if c.get("visible", 1) and c.get("id")
        ]

    def content(self, course_id):
        data = self.call(
            "core_course_get_contents",
            courseid=course_id
        )

        if not isinstance(data, list):
            raise MoodleError(
                "تعذر جلب محتوى المادة."
            )

        return data

    def assignments(self, uid):
        courses = self.courses(uid)

        if not courses:
            return []

        params = {
            f"courseids[{i}]": c["id"]
            for i, c in enumerate(courses)
        }

        data = self.call(
            "mod_assign_get_assignments",
            **params
        )

        if not isinstance(data, dict) or "courses" not in data:
            raise MoodleError("تعذر جلب الواجبات.")

        allowed = {c["id"] for c in courses}
        results = []

        for course in data["courses"]:
            if course["id"] not in allowed:
                continue

            for item in course.get("assignments", []):
                if not item.get("visible", 1):
                    continue

                results.append({
                    **item,
                    "course_name": course.get(
                        "fullname", "مادة"
                    )
                })

        return results

    def submission(self, aid, uid):
        data = self.call(
            "mod_assign_get_submission_status",
            assignid=aid,
            userid=uid
        )

        if not isinstance(data, dict):
            raise MoodleError(
                "تعذر جلب حالة التسليم."
            )

        attempt = data.get("lastattempt") or {}

        submission = (
            attempt.get("submission")
            or attempt.get("teamsubmission")
            or {}
        )

        return submission.get("status", "")

    def quizzes(self, uid):
        courses = self.courses(uid)

        if not courses:
            return []

        params = {
            f"courseids[{i}]": c["id"]
            for i, c in enumerate(courses)
        }

        data = self.call(
            "mod_quiz_get_quizzes_by_courses",
            **params
        )

        if not isinstance(data, dict) or "quizzes" not in data:
            raise MoodleError("تعذر جلب الاختبارات.")

        names = {
            c["id"]: c.get("fullname", "مادة")
            for c in courses
        }

        return [
            {
                **q,
                "course_name": names[q["course"]]
            }
            for q in data["quizzes"]
            if q.get("course") in names
        ]

    def grades(self, course_id, uid):
        data = self.call(
            "gradereport_user_get_grade_items",
            courseid=course_id,
            userid=uid
        )

        if not isinstance(data, dict) or "usergrades" not in data:
            raise MoodleError("تعذر جلب العلامات.")

        results = []

        for user in data["usergrades"]:
            if int(user.get("userid", uid)) != uid:
                continue

            for item in user.get("gradeitems", []):
                if item.get("gradehidden"):
                    continue

                if item.get("gradehiddenbydate"):
                    continue

                if item.get("gradeishidden"):
                    continue

                results.append(item)

        return results


# ==========================================
# WEB LINK PAGE
# ==========================================

HTML_PAGE = """
<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport"
content="width=device-width, initial-scale=1.0">
<title>Azhar Plus</title>

<style>
* {
    box-sizing: border-box;
}

body {
    background: #0f172a;
    color: white;
    font-family: system-ui, sans-serif;
    min-height: 100vh;
    margin: 0;
    padding: 24px;
    display: flex;
    align-items: center;
    justify-content: center;
}

.container {
    width: 100%;
    max-width: 420px;
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 24px;
    padding: 26px;
}

.logo {
    font-size: 48px;
    text-align: center;
}

h1 {
    text-align: center;
    margin-bottom: 5px;
}

.subtitle {
    color: #94a3b8;
    text-align: center;
    margin-bottom: 25px;
}

input {
    width: 100%;
    padding: 15px;
    color: white;
    background: #0f172a;
    border: 1px solid #475569;
    border-radius: 12px;
    font-size: 16px;
    margin-top: 12px;
}

button {
    width: 100%;
    padding: 15px;
    border: none;
    border-radius: 12px;
    background: #2563eb;
    color: white;
    font-weight: bold;
    font-size: 16px;
    margin-top: 16px;
    cursor: pointer;
}

.message {
    padding: 16px;
    border-radius: 12px;
    background: #172554;
    line-height: 1.8;
}

a {
    color: #60a5fa;
}

small {
    color: #94a3b8;
    line-height: 1.8;
}

footer {
    color: #64748b;
    font-size: 12px;
    text-align: center;
    margin-top: 30px;
}
</style>
</head>

<body>

<div class="container">

<div class="logo">🎓</div>

<h1>Azhar Plus</h1>

<div class="subtitle">
مساعدك الجامعي
</div>

<div class="message">
{{ message }}
</div>

{% if show_form %}

<p>
خدمة طلابية غير رسمية.
لا تدخل كلمة مرور الجامعة هنا.
</p>

<p>
<a href="https://moodle.alazhar.edu.ps/user/managetoken.php"
target="_blank" rel="noreferrer">
فتح مفاتيح الأمان في Moodle
</a>
</p>

<form method="POST" action="/link">

<input type="hidden"
name="code" value="{{ code }}">

<label>مفتاح خدمة Moodle</label>

<input
type="password"
name="token"
placeholder="Moodle Security Key"
maxlength="256"
autocomplete="off"
dir="ltr"
required
>

<button type="submit">
🔗 ربط حسابي
</button>

</form>

<p>
<small>
🔒 يتم تخزين مفتاح الربط بصورة مشفرة.
يُستخدم للوصول إلى بياناتك الدراسية وإرسال التذكيرات.
يمكنك فك الربط وإلغاء المفتاح من Moodle في أي وقت.
</small>
</p>

{% endif %}

<footer>
Developed by Ali Shubeir
<br>
Azhar Plus 2.0
</footer>

</div>
</body>
</html>
"""


@app_web.after_request
def secure_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"

    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'"
    )

    return response


@app_web.route("/")
def home():
    return "Azhar Plus 2.0 is Running!"


@app_web.route("/link", methods=["GET", "POST"])
def link_page():
    code = request.values.get("code", "")

    if len(code) > 128 or not check_link(code):
        return render_template_string(
            HTML_PAGE,
            message="❌ الرابط منتهي أو غير صالح.",
            show_form=False
        ), 400

    if request.method == "POST":
        token = request.form.get(
            "token", ""
        ).strip()

        if not token or len(token) > 256:
            return render_template_string(
                HTML_PAGE,
                message="أدخل مفتاح خدمة صالحاً.",
                code=code,
                show_form=True
            ), 400

        try:
            api = Moodle(token)
            uid, fullname = api.identity()
            api.courses(uid)

            if save_user(code, uid, fullname, token):
                return render_template_string(
                    HTML_PAGE,
                    message=(
                        "✅ تم ربط حسابك بنجاح! "
                        "ارجع إلى البوت واضغط تحديث حالة الربط."
                    ),
                    show_form=False
                )

        except MoodleError as error:
            return render_template_string(
                HTML_PAGE,
                message=str(error),
                code=code,
                show_form=True
            ), 400

        return render_template_string(
            HTML_PAGE,
            message="انتهت صلاحية رابط الربط.",
            show_form=False
        ), 400

    return render_template_string(
        HTML_PAGE,
        message="اربط حسابك الجامعي باستخدام مفتاح الخدمة.",
        code=code,
        show_form=True
    )


# ==========================================
# HELPERS
# ==========================================

def cut(text, size=100):
    return str(text or "")[:size]


def item_name(item):
    return str(
        item.get("fullname")
        or item.get("name")
        or "بدون اسم"
    )


def format_date(timestamp):
    if not timestamp:
        return "غير محدد"

    try:
        return datetime.fromtimestamp(
            int(timestamp),
            TZ
        ).strftime("%d/%m/%Y - %I:%M %p").replace(
            "AM", "ص"
        ).replace(
            "PM", "م"
        )

    except (ValueError, TypeError, OSError, OverflowError):
        return "غير محدد"


def user_lock(tg_id):
    return locks.setdefault(
        tg_id,
        asyncio.Lock()
    )


def back_button():
    return [
        B("🏠 القائمة الرئيسية", callback_data="home")
    ]


def back_menu():
    return K([back_button()])


def safe_url(url):
    if not url:
        return False

    parsed = urlsplit(url)

    return (
        parsed.scheme == "https"
        and parsed.hostname == urlsplit(MOODLE).hostname
        and not parsed.username
        and not parsed.password
    )


# ==========================================
# MAIN MENU
# ==========================================

def main_menu(user):
    if not user:
        text = (
            "🎓 أهلاً بك في Azhar Plus\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            "مساعدك الجامعي لمتابعة منصة مودل\n"
            "جامعة الأزهر - غزة\n\n"
            "📚 تابع موادك ومحاضراتك\n"
            "📝 تابع واجباتك وتسليماتك\n"
            "⏱ تابع اختباراتك\n"
            "📊 تابع علاماتك\n"
            "🔔 احصل على تذكيرات بالمواعيد\n\n"
            "اربط حسابك للبدء 👇\n\n"
            "خدمة طلابية غير رسمية\n"
            "👨‍💻 صنع بواسطة علي شبير"
        )

        keyboard = K([
            [
                B("🔗 ربط حسابي", callback_data="link")
            ],
            [
                B("❓ طريقة الربط", callback_data="help")
            ]
        ])

        return text, keyboard

    text = (
        f"🎓 أهلاً وسهلاً بك، {cut(user['fullname'])}\n"
        "━━━━━━━━━━━━━━━━━\n"
        "AZHAR PLUS • 2.0\n\n"
        "✅ حسابك الجامعي مرتبط\n\n"
        "ماذا تريد أن تتابع اليوم؟ 👇"
    )

    keyboard = K([
        [
            B("📚 موادي", callback_data="courses"),
            B("📝 واجباتي", callback_data="assign")
        ],
        [
            B("⏱ اختباراتي", callback_data="quizzes"),
            B("📊 علاماتي", callback_data="grades")
        ],
        [
            B("📅 المواعيد", callback_data="calendar"),
            B("🔔 الإشعارات", callback_data="settings")
        ],
        [
            B("🌐 منصة Moodle", url=MOODLE)
        ],
        [
            B("🔓 فك الربط", callback_data="unlink")
        ]
    ])

    return text, keyboard


# ==========================================
# PAGINATION
# ==========================================

def paginate(items, page, kind, title, formatter):
    max_page = max(
        0,
        (len(items) - 1) // PAGE_SIZE
    )

    page = min(max(page, 0), max_page)

    start_index = page * PAGE_SIZE

    rows = items[
        start_index:start_index + PAGE_SIZE
    ]

    text = (
        f"{title} ({len(items)})\n"
        "━━━━━━━━━━━━━━━━━\n\n"
    )

    buttons = []

    for index, item in enumerate(
        rows,
        start_index + 1
    ):
        line, button = formatter(item)

        text += f"{index}. {line}\n\n"

        if button:
            buttons.append([button])

    if not rows:
        text += "لا توجد بيانات متاحة حالياً.\n"

    text += f"\nالصفحة {page + 1} من {max_page + 1}"

    navigation = []

    if page > 0:
        navigation.append(
            B(
                "◀ السابق",
                callback_data=f"p:{kind}:{page - 1}"
            )
        )

    if page < max_page:
        navigation.append(
            B(
                "التالي ▶",
                callback_data=f"p:{kind}:{page + 1}"
            )
        )

    if navigation:
        buttons.append(navigation)

    buttons.append([
        B("🔄 تحديث", callback_data=f"r:{kind}")
    ])

    buttons.append(back_button())

    return text[:3900], K(buttons)


# ==========================================
# CALENDAR
# ==========================================

def get_events(api, uid):
    events = []
    errors = []

    try:
        for item in api.assignments(uid):
            deadline = item.get("duedate", 0)

            if deadline:
                events.append({
                    "id": f"assign_{item['id']}",
                    "name": item_name(item),
                    "course": item["course_name"],
                    "deadline": deadline,
                    "type": "تسليم واجب",
                    "assign_id": item["id"]
                })

    except MoodleError:
        errors.append("الواجبات")

    try:
        for item in api.quizzes(uid):
            for field, label in (
                ("timeopen", "فتح اختبار"),
                ("timeclose", "إغلاق اختبار")
            ):
                deadline = item.get(field, 0)

                if deadline:
                    events.append({
                        "id": f"quiz_{item['id']}_{field}",
                        "name": item_name(item),
                        "course": item["course_name"],
                        "deadline": deadline,
                        "type": label
                    })

    except MoodleError:
        errors.append("الاختبارات")

    return sorted(
        events,
        key=lambda x: x["deadline"]
    ), errors


# ==========================================
# START COMMAND
# ==========================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    tg_id = update.effective_user.id

    try:
        async with user_lock(tg_id):
            user = await asyncio.to_thread(
                get_user, tg_id
            )

            text, keyboard = main_menu(user)

            await update.message.reply_text(
                text,
                reply_markup=keyboard
            )

    except Exception:
        await update.message.reply_text(
            "⚠️ تعذر قراءة بيانات حسابك."
        )


async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    await update.message.reply_text(
        "استخدم /start لفتح القائمة الرئيسية.\n\n"
        "🔒 لا ترسل كلمة مرورك أو مفتاح الربط في المحادثة."
    )


# ==========================================
# BUTTON HANDLER
# ==========================================

async def button_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    if (
        not update.effective_chat
        or update.effective_chat.type != "private"
    ):
        await query.answer(
            "استخدم البوت في محادثة خاصة.",
            show_alert=True
        )
        return

    await query.answer()

    tg_id = update.effective_user.id

    async with user_lock(tg_id):
        try:
            await dispatch(query, context, tg_id)

        except MoodleError as error:
            await query.edit_message_text(
                f"⚠️ {error}",
                reply_markup=back_menu()
            )

        except Exception as error:
            logging.warning(
                "Handler error: %s",
                type(error).__name__
            )

            try:
                await query.edit_message_text(
                    "⚠️ حدث خطأ غير متوقع.\n"
                    "حاول مرة أخرى.",
                    reply_markup=back_menu()
                )
            except Exception:
                pass


async def dispatch(query, context, tg_id):
    data = query.data

    user = await asyncio.to_thread(
        get_user, tg_id
    )

    # HOME

    if data == "home":
        text, keyboard = main_menu(user)

        await query.edit_message_text(
            text,
            reply_markup=keyboard
        )
        return

    # HELP

    if data == "help":
        await query.edit_message_text(
            "❓ طريقة ربط الحساب\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            "1️⃣ سجل الدخول إلى موقع Moodle الرسمي.\n\n"
            "2️⃣ افتح التفضيلات.\n\n"
            "3️⃣ افتح Security keys.\n\n"
            "4️⃣ استخدم مفتاح خدمة مصرح بها إن توفر.\n\n"
            "5️⃣ ارجع للبوت واضغط ربط حسابي.\n\n"
            "إذا لم تجد مفتاحاً، تواصل مع إدارة الجامعة.\n\n"
            "🔒 لا ترسل كلمة السر للبوت.",
            reply_markup=K([
                [
                    B("🌐 فتح Moodle", url=MOODLE)
                ],
                back_button()
            ])
        )
        return

    # LINK

    if data == "link":
        if user:
            await query.edit_message_text(
                "✅ حسابك مرتبط بالفعل.",
                reply_markup=back_menu()
            )
            return

        if not PUBLIC_URL:
            await query.edit_message_text(
                "⚠️ رابط الاستضافة غير مضبوط.",
                reply_markup=back_menu()
            )
            return

        code = await asyncio.to_thread(
            create_link, tg_id
        )

        await query.edit_message_text(
            "🔗 ربط حسابي\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            "اضغط الزر بالأسفل للانتقال لصفحة الربط.\n\n"
            "⏳ الرابط صالح لمدة 10 دقائق.\n"
            "🔒 لا تشارك الرابط مع أي شخص.",
            reply_markup=K([
                [
                    B(
                        "🔗 فتح صفحة الربط",
                        url=f"{PUBLIC_URL}/link?code={code}"
                    )
                ],
                [
                    B(
                        "✅ تحديث حالة الربط",
                        callback_data="home"
                    )
                ],
                back_button()
            ])
        )
        return

    if not user:
        text, keyboard = main_menu(None)

        await query.edit_message_text(
            text,
            reply_markup=keyboard
        )
        return

    # UNLINK

    if data == "unlink":
        await query.edit_message_text(
            "⚠️ تأكيد فك الربط\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            "هل أنت متأكد أنك تريد فك ربط حسابك؟\n\n"
            "سيتم حذف بيانات الربط المحلية.",
            reply_markup=K([
                [
                    B(
                        "✅ نعم، فك الربط",
                        callback_data="confirm_unlink"
                    )
                ],
                [
                    B("❌ إلغاء", callback_data="home")
                ]
            ])
        )
        return

    if data == "confirm_unlink":
        await asyncio.to_thread(
            unlink_user, tg_id
        )

        context.user_data.clear()

        await query.edit_message_text(
            "✅ تم فك ربط حسابك بنجاح.\n\n"
            "يمكنك إلغاء مفتاح الخدمة من Moodle أيضاً.",
            reply_markup=main_menu(None)[1]
        )
        return

    # NOTIFICATIONS

    if data in (
        "settings",
        "notify_on",
        "notify_off"
    ):
        if data != "settings":
            enabled = data == "notify_on"

            await asyncio.to_thread(
                set_notifications,
                tg_id,
                enabled
            )

            user["notifications"] = int(enabled)

        enabled = bool(user["notifications"])

        status = (
            "مفعلة ✅"
            if enabled
            else "متوقفة 🔕"
        )

        await query.edit_message_text(
            "🔔 إعدادات الإشعارات\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            f"الحالة: {status}\n\n"
            "سيتم تذكيرك بالمواعيد التالية:\n\n"
            "📝 تسليم الواجبات\n"
            "⏱ فتح الاختبارات\n"
            "📅 إغلاق الاختبارات\n\n"
            "التذكير خلال 24 ساعة قبل الموعد "
            "عندما تكون الاستضافة شغالة.",
            reply_markup=K([
                [
                    B(
                        "🔕 إيقاف الإشعارات"
                        if enabled
                        else "🔔 تفعيل الإشعارات",

                        callback_data=(
                            "notify_off"
                            if enabled
                            else "notify_on"
                        )
                    )
                ],
                back_button()
            ])
        )
        return

    # MOODLE DATA

    api = Moodle(user["token"])
    uid = user["moodle_id"]

    page = 0
    refresh = True

    if data.startswith("p:"):
        _, kind, number = data.split(":")
        page = int(number)
        refresh = False

    elif data.startswith("r:"):
        kind = data[2:]

    else:
        kind = data

    await query.edit_message_text(
        "⏳ جاري جلب البيانات من Moodle..."
    )

    cache = context.user_data.setdefault("cache", {})

    if len(cache) > 32:
        cache.clear()

    async def load(key, function):
        key = f"{uid}:{key}"

        if (
            refresh
            or key not in cache
            or time.monotonic() - cache[key][0] > 120
        ):
            result = await asyncio.to_thread(function)

            cache[key] = (
                time.monotonic(),
                result
            )

        return cache[key][1]

    # COURSES / GRADES MENU

    if kind in ("courses", "grades"):
        courses = await load(
            "courses",
            lambda: api.courses(uid)
        )

        prefix = (
            "c" if kind == "courses" else "g"
        )

        def formatter(course):
            return (
                cut(item_name(course), 150),
                B(
                    cut(item_name(course), 50),
                    callback_data=f"{prefix}_{course['id']}"
                )
            )

        text, keyboard = paginate(
            courses,
            page,
            kind,
            "📚 موادي" if kind == "courses"
            else "📊 اختر المادة",
            formatter
        )

    # COURSE CONTENT

    elif kind.startswith("c_"):
        course_id = int(kind[2:])

        courses = await asyncio.to_thread(
            api.courses, uid
        )

        if course_id not in {
            c["id"] for c in courses
        }:
            raise MoodleError(
                "المادة غير متاحة لحسابك."
            )

        sections = await load(
            kind,
            lambda: api.content(course_id)
        )

        modules = []

        for section in sections:
            if not section.get("uservisible", True):
                continue

            if not section.get("visible", 1):
                continue

            for module in section.get("modules", []):
                if not module.get("visible", 1):
                    continue

                if not module.get("uservisible", True):
                    continue

                modules.append({
                    **module,
                    "section": section.get("name", "")
                })

        def formatter(module):
            icons = {
                "resource": "📄",
                "url": "🔗",
                "assign": "📝",
                "quiz": "⏱",
                "folder": "📁",
                "page": "📖",
                "forum": "💬",
                "video": "🎥"
            }

            icon = icons.get(
                module.get("modname"), "📚"
            )

            name = cut(item_name(module), 120)
            url = module.get("url")

            line = (
                f"{icon} {name}\n"
                f"   📁 {cut(module['section'], 80)}"
            )

            button = (
                B(f"{icon} {cut(name, 45)}", url=url)
                if safe_url(url)
                else None
            )

            return line, button

        text, keyboard = paginate(
            modules,
            page,
            kind,
            "📖 المحاضرات ومحتوى المادة",
            formatter
        )

    # ASSIGNMENTS

    elif kind == "assign":
        assignments = await load(
            kind,
            lambda: api.assignments(uid)
        )

        assignments = sorted(
            assignments,
            key=lambda x: (
                bool(
                    x.get("duedate")
                    and x["duedate"] < time.time()
                ),
                x.get("duedate") or 10**12
            )
        )

        def formatter(item):
            deadline = item.get("duedate", 0)

            if not deadline:
                status = "⚪ بدون موعد محدد"

            elif deadline < time.time():
                status = "🔴 مر موعد التسليم"

            else:
                status = "🟢 موعد التسليم قادم"

            line = (
                f"{cut(item_name(item), 100)}\n"
                f"   📚 {cut(item['course_name'], 80)}\n"
                f"   📅 {format_date(deadline)}\n"
                f"   {status}"
            )

            button = B(
                "📋 " + cut(item_name(item), 42),
                callback_data=f"a_{item['id']}"
            )

            return line, button

        text, keyboard = paginate(
            assignments,
            page,
            kind,
            "📝 واجباتي",
            formatter
        )

    # ASSIGNMENT DETAILS

    elif kind.startswith("a_"):
        aid = int(kind[2:])

        assignments = await asyncio.to_thread(
            api.assignments, uid
        )

        item = next(
            (
                a for a in assignments
                if a["id"] == aid
            ),
            None
        )

        if not item:
            raise MoodleError("الواجب غير متاح.")

        try:
            submission = await asyncio.to_thread(
                api.submission, aid, uid
            )

            status = {
                "submitted": "✅ تم التسليم",
                "draft": "📝 مسودة",
                "new": "❌ لم يتم التسليم",
                "reopened": "🔄 أعيد فتح الواجب"
            }.get(
                submission,
                "⚪ الحالة غير متاحة"
            )

        except MoodleError:
            status = "⚠️ تعذر التحقق من حالة التسليم"

        text = (
            "📝 تفاصيل الواجب\n"
            "━━━━━━━━━━━━━━━━━\n\n"
            f"📌 {cut(item_name(item), 150)}\n\n"
            f"📚 المادة: {cut(item['course_name'])}\n\n"
            f"📅 موعد التسليم:\n"
            f"{format_date(item.get('duedate'))}\n\n"
            f"📊 الحالة: {status}"
        )

        buttons = []

        if item.get("cmid"):
            buttons.append([
                B(
                    "🌐 فتح الواجب",
                    url=(
                        f"{MOODLE}/mod/assign/view.php"
                        f"?id={int(item['cmid'])}"
                    )
                )
            ])

        buttons.append([
            B("↩ العودة للواجبات", callback_data="assign")
        ])

        buttons.append(back_button())

        keyboard = K(buttons)

    # QUIZZES

    elif kind == "quizzes":
        quizzes = await load(
            kind,
            lambda: api.quizzes(uid)
        )

        def formatter(item):
            now = time.time()

            opening = item.get("timeopen", 0)
            closing = item.get("timeclose", 0)

            if closing and closing < now:
                status = "🔴 انتهى الموعد"

            elif opening and opening > now:
                status = "🟡 لم يبدأ الموعد"

            else:
                status = "🟢 ضمن الموعد المحدد"

            line = (
                f"{cut(item_name(item))}\n"
                f"   📚 {cut(item['course_name'], 70)}\n"
                f"   🟢 الفتح: {format_date(opening)}\n"
                f"   🔴 الإغلاق: {format_date(closing)}\n"
                f"   {status}"
            )

            cmid = item.get("coursemodule")

            button = None

            if cmid:
                button = B(
                    "⏱ " + cut(item_name(item), 42),
                    url=(
                        f"{MOODLE}/mod/quiz/view.php"
                        f"?id={int(cmid)}"
                    )
                )

            return line, button

        text, keyboard = paginate(
            quizzes,
            page,
            kind,
            "⏱ اختباراتي",
            formatter
        )

    # GRADES

    elif kind.startswith("g_"):
        course_id = int(kind[2:])

        courses = await asyncio.to_thread(
            api.courses, uid
        )

        if course_id not in {
            c["id"] for c in courses
        }:
            raise MoodleError(
                "المادة غير متاحة لحسابك."
            )

        grades = await load(
            kind,
            lambda: api.grades(course_id, uid)
        )

        def formatter(item):
            name = cut(
                item.get("itemname") or "المجموع"
            )

            grade = cut(
                item.get("gradeformatted") or "—", 50
            )

            maximum = cut(
                item.get("grademaxformatted") or "—", 50
            )

            return (
                f"{name}\n"
                f"   📊 العلامة: {grade} / {maximum}",
                None
            )

        text, keyboard = paginate(
            grades,
            page,
            kind,
            "📊 علاماتي",
            formatter
        )

    # CALENDAR

    elif kind == "calendar":
        events, errors = await load(
            kind,
            lambda: get_events(api, uid)
        )

        events = [
            item for item in events
            if item["deadline"] >= time.time()
        ]

        def formatter(item):
            return (
                f"{item['type']}: {cut(item['name'])}\n"
                f"   📚 {cut(item['course'], 80)}\n"
                f"   📅 {format_date(item['deadline'])}",
                None
            )

        text, keyboard = paginate(
            events,
            page,
            kind,
            "📅 المواعيد القادمة",
            formatter
        )

        if errors:
            text += (
                "\n⚠️ تعذر جلب: "
                + "، ".join(errors)
            )

    else:
        text, keyboard = main_menu(user)

    await query.edit_message_text(
        text[:4000],
        reply_markup=keyboard
    )


# ==========================================
# AUTOMATIC REMINDERS
# ==========================================

async def check_reminders(
    context: ContextTypes.DEFAULT_TYPE
):
    subscribers = await asyncio.to_thread(
        get_subscribers
    )

    for tg_id in subscribers:
        try:
            async with user_lock(tg_id):
                user = await asyncio.to_thread(
                    get_user, tg_id
                )

                if not user:
                    continue

                if not user["notifications"]:
                    continue

                api = Moodle(user["token"])
                uid = user["moodle_id"]

                events, _ = await asyncio.to_thread(
                    get_events, api, uid
                )

                now = time.time()

                for event in events:
                    deadline = event["deadline"]

                    if not now < deadline <= now + 86400:
                        continue

                    already_sent = await asyncio.to_thread(
                        reminder_sent,
                        tg_id,
                        event["id"],
                        deadline
                    )

                    if already_sent:
                        continue

                    if event.get("assign_id"):
                        try:
                            status = await asyncio.to_thread(
                                api.submission,
                                event["assign_id"],
                                uid
                            )

                            if status == "submitted":
                                continue

                        except MoodleError:
                            pass

                    await context.bot.send_message(
                        chat_id=tg_id,
                        text=(
                            "🔔 تذكير من Azhar Plus\n"
                            "━━━━━━━━━━━━━━━━━\n\n"
                            f"📌 {event['type']}\n\n"
                            f"📝 {cut(event['name'], 150)}\n\n"
                            f"📚 {cut(event['course'])}\n\n"
                            f"📅 {format_date(deadline)}"
                        ),
                        reply_markup=K([
                            [
                                B(
                                    "🌐 فتح Moodle",
                                    url=MOODLE
                                )
                            ]
                        ])
                    )

                    await asyncio.to_thread(
                        save_reminder,
                        tg_id,
                        event["id"],
                        deadline
                    )

        except Exception as error:
            logging.warning(
                "Reminder error: %s",
                type(error).__name__
            )


# ==========================================
# WEB SERVER
# ==========================================

def run_web():
    port = int(
        os.environ.get("PORT", 10000)
    )

    serve(
        app_web,
        host="0.0.0.0",
        port=port
    )


# ==========================================
# START APPLICATION
# ==========================================

def main():
    global crypto

    if not TOKEN:
        raise RuntimeError(
            "TOKEN is missing from environment variables"
        )

    if not FERNET_KEY:
        raise RuntimeError(
            "FERNET_KEY is missing from environment variables"
        )

    # Compatible with Render generated secret

    encryption_key = urlsafe_b64encode(
        hashlib.sha256(
            FERNET_KEY.encode("utf-8")
        ).digest()
    )

    crypto = Fernet(encryption_key)

    if PUBLIC_URL:
        parsed = urlsplit(PUBLIC_URL)

        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError(
                "PUBLIC_BASE_URL must be an HTTPS origin"
            )

    init_database()

    threading.Thread(
        target=run_web,
        daemon=True
    ).start()

    application = (
        ApplicationBuilder()
        .token(TOKEN)
        .concurrent_updates(8)
        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start,
            filters=filters.ChatType.PRIVATE
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            button_handler,
            pattern=r"^[a-z_0-9:]+$"
        )
    )

    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE
            & filters.TEXT
            & ~filters.COMMAND,
            handle_message
        )
    )

    application.job_queue.run_repeating(
        check_reminders,
        interval=900,
        first=30
    )

    print("================================", flush=True)
    print("Azhar Plus 2.0 is running!", flush=True)
    print("Developed by Ali Shubeir", flush=True)
    print("================================", flush=True)

    application.run_polling(
        drop_pending_updates=True,
        allowed_updates=[
            "message",
            "callback_query"
        ]
    )


if __name__ == "__main__":
    main()
