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
from flask import Flask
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

logging.basicConfig(level=logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

TOKEN = os.environ.get("TOKEN")
MOODLE = "https://moodle.alazhar.edu.ps"
DB_PATH = os.environ.get("DB_PATH", "data/azhar.db")
FERNET_KEY = os.environ.get("FERNET_KEY")
TZ = ZoneInfo("Asia/Gaza")
PAGE_SIZE = 6

app_web = Flask(__name__)
crypto = None
locks = {}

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
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with database() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                moodle_id INTEGER NOT NULL,
                fullname TEXT NOT NULL,
                token BLOB NOT NULL,
                notifications INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS reminders (
                telegram_id INTEGER,
                event_id TEXT,
                deadline INTEGER,
                PRIMARY KEY (telegram_id, event_id, deadline)
            );
        """)

def get_user(tg_id):
    with database() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    if not row:
        return None
    user = dict(row)
    user["token"] = crypto.decrypt(user["token"]).decode()
    return user

def save_user_direct(tg_id, uid, fullname, token):
    with database() as conn:
        conn.execute("DELETE FROM reminders WHERE telegram_id=?", (tg_id,))
        conn.execute("INSERT OR REPLACE INTO users VALUES (?,?,?,?,0)", (tg_id, uid, fullname, crypto.encrypt(token.encode())))

def unlink_user(tg_id):
    with database() as conn:
        for table in ("users", "reminders"):
            conn.execute(f"DELETE FROM {table} WHERE telegram_id=?", (tg_id,))

def set_notifications(tg_id, enabled):
    with database() as conn:
        conn.execute("UPDATE users SET notifications=? WHERE telegram_id=?", (int(enabled), tg_id))

def get_subscribers():
    with database() as conn:
        return [row["telegram_id"] for row in conn.execute("SELECT telegram_id FROM users WHERE notifications=1")]

def reminder_sent(tg_id, event_id, deadline):
    with database() as conn:
        return conn.execute("SELECT 1 FROM reminders WHERE telegram_id=? AND event_id=? AND deadline=?", (tg_id, event_id, deadline)).fetchone() is not None

def save_reminder(tg_id, event_id, deadline):
    with database() as conn:
        conn.execute("INSERT OR IGNORE INTO reminders VALUES (?,?,?)", (tg_id, event_id, deadline))

class MoodleError(Exception):
    pass

class Moodle:
    def __init__(self, token):
        self.token = token

    @staticmethod
    def login_with_password(username, password):
        # هون بنجيب التوكن من مودل بالرقم وكلمة السر، وكلمة السر بتنحذف بعدها
        try:
            r = requests.post(MOODLE + "/login/token.php", data={"username": username, "password": password, "service": "moodle_mobile_app"}, timeout=20)
            j = r.json()
        except:
            raise MoodleError("تعذر الاتصال بمنصة الجامعة حالياً.")
        if "token" not in j:
            raise MoodleError("الرقم الجامعي أو كلمة السر غلط.")
        return j["token"]

    def call(self, function, **params):
        try:
            response = requests.post(MOODLE + "/webservice/rest/server.php", data={"wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json", **params}, timeout=(5, 20), allow_redirects=False)
            if response.status_code != 200:
                raise MoodleError("تعذر الاتصال بمنصة Moodle.")
            data = response.json()
        except (requests.RequestException, ValueError):
            raise MoodleError("تعذر الاتصال بمنصة الجامعة حالياً.")
        if isinstance(data, dict) and ("exception" in data or "errorcode" in data):
            error = data.get("errorcode", "")
            if error in ("invalidtoken", "expiredtoken", "invalidtokenip"):
                raise MoodleError("مفتاح الربط غير صالح أو منتهي.")
            raise MoodleError("هذه الخدمة غير متاحة لحسابك أو لم تفعلها الجامعة.")
        return data

    def identity(self):
        data = self.call("core_webservice_get_site_info")
        if not isinstance(data, dict) or not data.get("userid"):
            raise MoodleError("تعذر التحقق من الحساب.")
        return (int(data["userid"]), str(data.get("fullname") or "طالب"))

    def courses(self, uid):
        data = self.call("core_enrol_get_users_courses", userid=uid)
        if not isinstance(data, list):
            raise MoodleError("تعذر جلب المواد.")
        return [c for c in data if c.get("visible", 1) and c.get("id")]

    def content(self, course_id):
        data = self.call("core_course_get_contents", courseid=course_id)
        if not isinstance(data, list):
            raise MoodleError("تعذر جلب محتوى المادة.")
        return data

    def assignments(self, uid):
        courses = self.courses(uid)
        if not courses:
            return []
        params = {f"courseids[{i}]": c["id"] for i, c in enumerate(courses)}
        data = self.call("mod_assign_get_assignments", **params)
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
                results.append({**item, "course_name": course.get("fullname", "مادة")})
        return results

    def submission(self, aid, uid):
        data = self.call("mod_assign_get_submission_status", assignid=aid, userid=uid)
        if not isinstance(data, dict):
            raise MoodleError("تعذر جلب حالة التسليم.")
        attempt = data.get("lastattempt") or {}
        submission = attempt.get("submission") or attempt.get("teamsubmission") or {}
        return submission.get("status", "")

    def quizzes(self, uid):
        courses = self.courses(uid)
        if not courses:
            return []
        params = {f"courseids[{i}]": c["id"] for i, c in enumerate(courses)}
        data = self.call("mod_quiz_get_quizzes_by_courses", **params)
        if not isinstance(data, dict) or "quizzes" not in data:
            raise MoodleError("تعذر جلب الاختبارات.")
        names = {c["id"]: c.get("fullname", "مادة") for c in courses}
        return [{**q, "course_name": names[q["course"]]} for q in data["quizzes"] if q.get("course") in names]

    def grades(self, course_id, uid):
        data = self.call("gradereport_user_get_grade_items", courseid=course_id, userid=uid)
        if not isinstance(data, dict) or "usergrades" not in data:
            raise MoodleError("تعذر جلب العلامات.")
        results = []
        for user in data["usergrades"]:
            if int(user.get("userid", uid)) != uid:
                continue
            for item in user.get("gradeitems", []):
                if item.get("gradehidden") or item.get("gradehiddenbydate") or item.get("gradeishidden"):
                    continue
                results.append(item)
        return results

@app_web.route("/")
def home():
    return "Azhar Plus 2.0 is Running!"

def cut(text, size=100):
    return str(text or "")[:size]

def item_name(item):
    return str(item.get("fullname") or item.get("name") or "بدون اسم")

def format_date(timestamp):
    if not timestamp:
        return "غير محدد"
    try:
        return datetime.fromtimestamp(int(timestamp), TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM", "ص").replace("PM", "م")
    except:
        return "غير محدد"

def user_lock(tg_id):
    return locks.setdefault(tg_id, asyncio.Lock())

def back_button():
    return [B("🏠 القائمة الرئيسية", callback_data="home")]
def back_menu():
    return K([back_button()])

def safe_url(url):
    if not url:
        return False
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.hostname == urlsplit(MOODLE).hostname and not parsed.username and not parsed.password)

def main_menu(user):
    if not user:
        text = ("🎓 أهلاً بك في Azhar Plus\n━━━━━━━━━━━━━━━━━\n\nمساعدك الجامعي لمتابعة منصة مودل\nجامعة الأزهر - غزة\n\n📚 تابع موادك ومحاضراتك\n📝 تابع واجباتك وتسليماتك\n⏱ تابع اختباراتك\n📊 تابع علاماتك\n🔔 احصل على تذكيرات بالمواعيد\n\nاربط حسابك للبدء 👇\n\nخدمة طلابية غير رسمية\n👨‍💻 صنع بواسطة علي شبير")
        keyboard = K([[B("🔗 ربط حسابي", callback_data="link")],[B("❓ طريقة الربط", callback_data="help")]])
        return text, keyboard
    text = (f"🎓 أهلاً وسهلاً بك، {cut(user['fullname'])}\n━━━━━━━━━━━━━━━━━\nAZHAR PLUS • 2.0\n\n✅ حسابك الجامعي مرتبط\n\nماذا تريد أن تتابع اليوم؟ 👇")
    keyboard = K([[B("📚 موادي", callback_data="courses"), B("📝 واجباتي", callback_data="assign")],[B("⏱ اختباراتي", callback_data="quizzes"), B("📊 علاماتي", callback_data="grades")],[B("📅 المواعيد", callback_data="calendar"), B("🔔 الإشعارات", callback_data="settings")],[B("🌐 منصة Moodle", url=MOODLE)],[B("🔓 فك الربط", callback_data="unlink")]])
    return text, keyboard

def paginate(items, page, kind, title, formatter):
    max_page = max(0, (len(items) - 1) // PAGE_SIZE)
    page = min(max(page, 0), max_page)
    start_index = page * PAGE_SIZE
    rows = items[start_index:start_index + PAGE_SIZE]
    text = f"{title} ({len(items)})\n━━━━━━━━━━━━━━━━━\n\n"
    buttons = []
    for index, item in enumerate(rows, start_index + 1):
        line, button = formatter(item)
        text += f"{index}. {line}\n\n"
        if button:
            buttons.append([button])
    if not rows:
        text += "لا توجد بيانات متاحة حالياً.\n"
    text += f"\nالصفحة {page + 1} من {max_page + 1}"
    navigation = []
    if page > 0:
        navigation.append(B("◀ السابق", callback_data=f"p:{kind}:{page - 1}"))
    if page < max_page:
        navigation.append(B("التالي ▶", callback_data=f"p:{kind}:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    buttons.append([B("🔄 تحديث", callback_data=f"r:{kind}")])
    buttons.append(back_button())
    return text[:3900], K(buttons)

def get_events(api, uid):
    events = []
    errors = []
    try:
        for item in api.assignments(uid):
            deadline = item.get("duedate", 0)
            if deadline:
                events.append({"id": f"assign_{item['id']}", "name": item_name(item), "course": item["course_name"], "deadline": deadline, "type": "تسليم واجب", "assign_id": item["id"]})
    except MoodleError:
        errors.append("الواجبات")
    try:
        for item in api.quizzes(uid):
            for field, label in (("timeopen", "فتح اختبار"), ("timeclose", "إغلاق اختبار")):
                deadline = item.get(field, 0)
                if deadline:
                    events.append({"id": f"quiz_{item['id']}_{field}", "name": item_name(item), "course": item["course_name"], "deadline": deadline, "type": label})
    except MoodleError:
        errors.append("الاختبارات")
    return sorted(events, key=lambda x: x["deadline"]), errors

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id = update.effective_user.id
    try:
        async with user_lock(tg_id):
            user = await asyncio.to_thread(get_user, tg_id)
            text, keyboard = main_menu(user)
            await update.message.reply_text(text, reply_markup=keyboard)
    except Exception:
        await update.message.reply_text("⚠️ تعذر قراءة بيانات حسابك.")

# --- هون التعديل: الربط بالرقم وكلمة السر ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id = update.effective_user.id
    text = update.message.text.strip() if update.message.text else ""
    step = context.user_data.get("step")

    if step == "wait_username":
        context.user_data["username"] = text
        context.user_data["step"] = "wait_password"
        # احذف الرقم من الشات
        try: await update.message.delete()
        except: pass
        await update.message.reply_text(f"الرقم الجامعي: `{text}` ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل\n\n🔒 رح تنحذف أول ما توصل.", reply_markup=K([[B("❌ إلغاء", callback_data="cancel_link")]]), parse_mode="Markdown")
        return

    if step == "wait_password":
        username = context.user_data.get("username")
        password = text
        # احذف كلمة السر فوراً من الشات
        try: await update.message.delete()
        except: pass
        msg = await update.message.reply_text("⏳ جاري الربط...")
        try:
            token = await asyncio.to_thread(Moodle.login_with_password, username, password)
            password = None
            api = Moodle(token)
            uid, fullname = await asyncio.to_thread(api.identity)
            await asyncio.to_thread(api.courses, uid)
            await asyncio.to_thread(save_user_direct, tg_id, uid, fullname, token)
            context.user_data.clear()
            await msg.edit_text(f"🎓 أهلاً وسهلاً بك، {fullname}\n\n✅ تم ربط حسابك بنجاح!\n\n🔒 تم حذف كلمة السر، وما تم حفظه هو مفتاح الربط المشفر بس.", reply_markup=main_menu({"fullname": fullname})[1])
        except MoodleError as e:
            password = None
            context.user_data["step"] = "wait_password"
            await msg.edit_text(f"❌ ما زبط\n\nالسبب: {e}\n\nابعت كلمة السر تاني، أو اضغط إلغاء.", reply_markup=K([[B("❌ إلغاء", callback_data="cancel_link")]]))
        except Exception:
            await msg.edit_text("⚠️ حدث خطأ، حاول تاني.")
        return

    await update.message.reply_text("استخدم /start لفتح القائمة الرئيسية.\n\n🔒 لا ترسل كلمة مرورك إلا لما البوت يطلبها منك.")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not update.effective_chat or update.effective_chat.type != "private":
        await query.answer("استخدم البوت في محادثة خاصة.", show_alert=True)
        return
    await query.answer()
    tg_id = update.effective_user.id
    async with user_lock(tg_id):
        try:
            await dispatch(query, context, tg_id)
        except MoodleError as error:
            await query.edit_message_text(f"⚠️ {error}", reply_markup=back_menu())
        except Exception:
            logging.warning("Handler error")
            try:
                await query.edit_message_text("⚠️ حدث خطأ غير متوقع.\nحاول مرة أخرى.", reply_markup=back_menu())
            except: pass

async def dispatch(query, context, tg_id):
    data = query.data
    user = await asyncio.to_thread(get_user, tg_id)

    if data == "home":
        context.user_data.pop("step", None)
        text, keyboard = main_menu(user)
        await query.edit_message_text(text, reply_markup=keyboard)
        return

    if data == "cancel_link":
        context.user_data.clear()
        text, keyboard = main_menu(user)
        await query.edit_message_text(text, reply_markup=keyboard)
        return

    if data == "help":
        await query.edit_message_text("❓ طريقة ربط الحساب\n━━━━━━━━━━━━━━━━━\n\n1️⃣ اضغط ربط حسابي\n2️⃣ ابعت الرقم الجامعي\n3️⃣ ابعت كلمة السر\n\n🔒 كلمة السر بتنحذف فوراً من الشات، وما بتنحفظ.", reply_markup=K([[B("🌐 فتح Moodle", url=MOODLE)], back_button()]))
        return

    if data == "link":
        if user:
            await query.edit_message_text("✅ حسابك مرتبط بالفعل.", reply_markup=back_menu())
            return
        context.user_data["step"] = "wait_username"
        await query.edit_message_text("🔗 *ربط حسابي*\n\nابعت *الرقم الجامعي* تبعك", reply_markup=K([[B("❌ إلغاء", callback_data="cancel_link")]]), parse_mode="Markdown")
        return

    if not user:
        text, keyboard = main_menu(None)
        await query.edit_message_text(text, reply_markup=keyboard)
        return

    if data == "unlink":
        await query.edit_message_text("⚠️ تأكيد فك الربط\n━━━━━━━━━━━━━━━━━\n\nهل أنت متأكد أنك تريد فك ربط حسابك؟\n\nسيتم حذف بيانات الربط المحلية.", reply_markup=K([[B("✅ نعم، فك الربط", callback_data="confirm_unlink")],[B("❌ إلغاء", callback_data="home")]]))
        return

    if data == "confirm_unlink":
        await asyncio.to_thread(unlink_user, tg_id)
        context.user_data.clear()
        await query.edit_message_text("✅ تم فك ربط حسابك بنجاح.\n\nيمكنك إلغاء مفتاح الخدمة من Moodle أيضاً.", reply_markup=main_menu(None)[1])
        return

    if data in ("settings", "notify_on", "notify_off"):
        if data != "settings":
            enabled = data == "notify_on"
            await asyncio.to_thread(set_notifications, tg_id, enabled)
            user["notifications"] = int(enabled)
        enabled = bool(user["notifications"])
        status = "مفعلة ✅" if enabled else "متوقفة 🔕"
        await query.edit_message_text(f"🔔 إعدادات الإشعارات\n━━━━━━━━━━━━━━━━━\n\nالحالة: {status}\n\nسيتم تذكيرك بالمواعيد التالية:\n\n📝 تسليم الواجبات\n⏱ فتح الاختبارات\n📅 إغلاق الاختبارات", reply_markup=K([[B("🔕 إيقاف الإشعارات" if enabled else "🔔 تفعيل الإشعارات", callback_data=("notify_off" if enabled else "notify_on"))], back_button()]))
        return

    api = Moodle(user["token"])
    uid = user["moodle_id"]
    page = 0
    refresh = True
    if data.startswith("p:"):
        _, kind, number = data.split(":")
        page = int(number); refresh = False
    elif data.startswith("r:"):
        kind = data[2:]
    else:
        kind = data

    await query.edit_message_text("⏳ جاري جلب البيانات من Moodle...")
    cache = context.user_data.setdefault("cache", {})
    if len(cache) > 32:
        cache.clear()
    async def load(key, function):
        key = f"{uid}:{key}"
        if refresh or key not in cache or time.monotonic() - cache[key][0] > 120:
            result = await asyncio.to_thread(function)
            cache[key] = (time.monotonic(), result)
        return cache[key][1]

    if kind in ("courses", "grades"):
        courses = await load("courses", lambda: api.courses(uid))
        prefix = "c" if kind == "courses" else "g"
        def formatter(course):
            return (cut(item_name(course), 150), B(cut(item_name(course), 50), callback_data=f"{prefix}_{course['id']}"))
        text, keyboard = paginate(courses, page, kind, "📚 موادي" if kind == "courses" else "📊 اختر المادة", formatter)

    elif kind.startswith("c_"):
        course_id = int(kind[2:])
        courses = await asyncio.to_thread(api.courses, uid)
        if course_id not in {c["id"] for c in courses}:
            raise MoodleError("المادة غير متاحة لحسابك.")
        sections = await load(kind, lambda: api.content(course_id))
        modules = []
        for section in sections:
            if not section.get("uservisible", True) or not section.get("visible", 1):
                continue
            for module in section.get("modules", []):
                if not module.get("visible", 1) or not module.get("uservisible", True):
                    continue
                modules.append({**module, "section": section.get("name", "")})
        def formatter(module):
            icons = {"resource": "📄", "url": "🔗", "assign": "📝", "quiz": "⏱", "folder": "📁", "page": "📖", "forum": "💬", "video": "🎥"}
            icon = icons.get(module.get("modname"), "📚")
            name = cut(item_name(module), 120)
            url = module.get("url")
            line = f"{icon} {name}\n   📁 {cut(module['section'], 80)}"
            button = B(f"{icon} {cut(name, 45)}", url=url) if safe_url(url) else None
            return line, button
        text, keyboard = paginate(modules, page, kind, "📖 المحاضرات ومحتوى المادة", formatter)

    elif kind == "assign":
        assignments = await load(kind, lambda: api.assignments(uid))
        assignments = sorted(assignments, key=lambda x: (bool(x.get("duedate") and x["duedate"] < time.time()), x.get("duedate") or 10**12))
        def formatter(item):
            deadline = item.get("duedate", 0)
            if not deadline:
                status = "⚪ بدون موعد محدد"
            elif deadline < time.time():
                status = "🔴 مر موعد التسليم"
            else:
                status = "🟢 موعد التسليم قادم"
            line = f"{cut(item_name(item), 100)}\n   📚 {cut(item['course_name'], 80)}\n   📅 {format_date(deadline)}\n   {status}"
            button = B("📋 " + cut(item_name(item), 42), callback_data=f"a_{item['id']}")
            return line, button
        text, keyboard = paginate(assignments, page, kind, "📝 واجباتي", formatter)

    elif kind.startswith("a_"):
        aid = int(kind[2:])
        assignments = await asyncio.to_thread(api.assignments, uid)
        item = next((a for a in assignments if a["id"] == aid), None)
        if not item:
            raise MoodleError("الواجب غير متاح.")
        try:
            submission = await asyncio.to_thread(api.submission, aid, uid)
            status = {"submitted": "✅ تم التسليم", "draft": "📝 مسودة", "new": "❌ لم يتم التسليم", "reopened": "🔄 أعيد فتح الواجب"}.get(submission, "⚪ الحالة غير متاحة")
        except MoodleError:
            status = "⚠️ تعذر التحقق من حالة التسليم"
        text = f"📝 تفاصيل الواجب\n━━━━━━━━━━━━━━━━━\n\n📌 {cut(item_name(item), 150)}\n\n📚 المادة: {cut(item['course_name'])}\n\n📅 موعد التسليم:\n{format_date(item.get('duedate'))}\n\n📊 الحالة: {status}"
        buttons = []
        if item.get("cmid"):
            buttons.append([B("🌐 فتح الواجب", url=f"{MOODLE}/mod/assign/view.php?id={int(item['cmid'])}")])
        buttons.append([B("↩ العودة للواجبات", callback_data="assign")])
        buttons.append(back_button())
        keyboard = K(buttons)

    elif kind == "quizzes":
        quizzes = await load(kind, lambda: api.quizzes(uid))
        def formatter(item):
            now = time.time()
            opening = item.get("timeopen", 0); closing = item.get("timeclose", 0)
            if closing and closing < now:
                status = "🔴 انتهى الموعد"
            elif opening and opening > now:
                status = "🟡 لم يبدأ الموعد"
            else:
                status = "🟢 ضمن الموعد المحدد"
            line = f"{cut(item_name(item))}\n   📚 {cut(item['course_name'], 70)}\n   🟢 الفتح: {format_date(opening)}\n   🔴 الإغلاق: {format_date(closing)}\n   {status}"
            cmid = item.get("coursemodule")
            button = B("⏱ " + cut(item_name(item), 42), url=f"{MOODLE}/mod/quiz/view.php?id={int(cmid)}") if cmid else None
            return line, button
        text, keyboard = paginate(quizzes, page, kind, "⏱ اختباراتي", formatter)

    elif kind.startswith("g_"):
        course_id = int(kind[2:])
        courses = await asyncio.to_thread(api.courses, uid)
        if course_id not in {c["id"] for c in courses}:
            raise MoodleError("المادة غير متاحة لحسابك.")
        grades = await load(kind, lambda: api.grades(course_id, uid))
        def formatter(item):
            name = cut(item.get("itemname") or "المجموع")
            grade = cut(item.get("gradeformatted") or "—", 50)
            maximum = cut(item.get("grademaxformatted") or "—", 50)
            return (f"{name}\n   📊 العلامة: {grade} / {maximum}", None)
        text, keyboard = paginate(grades, page, kind, "📊 علاماتي", formatter)

    elif kind == "calendar":
        events, errors = await load(kind, lambda: get_events(api, uid))
        events = [item for item in events if item["deadline"] >= time.time()]
        def formatter(item):
            return (f"{item['type']}: {cut(item['name'])}\n   📚 {cut(item['course'], 80)}\n   📅 {format_date(item['deadline'])}", None)
        text, keyboard = paginate(events, page, kind, "📅 المواعيد القادمة", formatter)
        if errors:
            text += "\n⚠️ تعذر جلب: " + "، ".join(errors)
    else:
        text, keyboard = main_menu(user)

    await query.edit_message_text(text[:4000], reply_markup=keyboard)

async def check_reminders(context: ContextTypes.DEFAULT_TYPE):
    subscribers = await asyncio.to_thread(get_subscribers)
    for tg_id in subscribers:
        try:
            async with user_lock(tg_id):
                user = await asyncio.to_thread(get_user, tg_id)
                if not user or not user["notifications"]:
                    continue
                api = Moodle(user["token"]); uid = user["moodle_id"]
                events, _ = await asyncio.to_thread(get_events, api, uid)
                now = time.time()
                for event in events:
                    deadline = event["deadline"]
                    if not now < deadline <= now + 86400:
                        continue
                    already_sent = await asyncio.to_thread(reminder_sent, tg_id, event["id"], deadline)
                    if already_sent:
                        continue
                    if event.get("assign_id"):
                        try:
                            status = await asyncio.to_thread(api.submission, event["assign_id"], uid)
                            if status == "submitted":
                                continue
                        except MoodleError:
                            pass
                    await context.bot.send_message(chat_id=tg_id, text=f"🔔 تذكير من Azhar Plus\n━━━━━━━━━━━━━━━━━\n\n📌 {event['type']}\n\n📝 {cut(event['name'], 150)}\n\n📚 {cut(event['course'])}\n\n📅 {format_date(deadline)}", reply_markup=K([[B("🌐 فتح Moodle", url=MOODLE)]]))
                    await asyncio.to_thread(save_reminder, tg_id, event["id"], deadline)
        except Exception:
            logging.warning("Reminder error")

def run_web():
    port = int(os.environ.get("PORT", 10000))
    serve(app_web, host="0.0.0.0", port=port)

def main():
    global crypto
    if not TOKEN:
        raise RuntimeError("TOKEN is missing")
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY is missing")
    encryption_key = urlsafe_b64encode(hashlib.sha256(FERNET_KEY.encode("utf-8")).digest())
    crypto = Fernet(encryption_key)
    init_database()
    threading.Thread(target=run_web, daemon=True).start()
    application = ApplicationBuilder().token(TOKEN).concurrent_updates(8).build()
    application.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    application.add_handler(CallbackQueryHandler(button_handler, pattern=r"^[a-z_0-9:]+$"))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_message))
    application.job_queue.run_repeating(check_reminders, interval=900, first=30)
    print("Azhar Plus 2.0 is running!", flush=True)
    application.run_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])

if __name__ == "__main__":
    main()
