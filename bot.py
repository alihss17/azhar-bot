import os, time, asyncio, logging, sqlite3, hashlib, requests, threading, re, html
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
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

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
        with conn: yield conn
    finally: conn.close()

def init_database():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with database() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (telegram_id INTEGER PRIMARY KEY, moodle_id INTEGER NOT NULL, fullname TEXT NOT NULL, token BLOB NOT NULL, notifications INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS reminders (telegram_id INTEGER, event_id TEXT, deadline INTEGER, PRIMARY KEY (telegram_id, event_id, deadline));
        """)

def get_user(tg_id):
    with database() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    if not row: return None
    user = dict(row)
    user["token"] = crypto.decrypt(user["token"]).decode()
    return user

def save_user_direct(tg_id, uid, fullname, cookie):
    with database() as conn:
        conn.execute("DELETE FROM reminders WHERE telegram_id=?", (tg_id,))
        conn.execute("INSERT OR REPLACE INTO users VALUES (?,?,?,?,0)", (tg_id, uid, fullname, crypto.encrypt(cookie.encode())))

def unlink_user(tg_id):
    with database() as conn:
        for t in ("users","reminders"): conn.execute(f"DELETE FROM {t} WHERE telegram_id=?", (tg_id,))
def set_notifications(tg_id, enabled):
    with database() as conn: conn.execute("UPDATE users SET notifications=? WHERE telegram_id=?", (int(enabled), tg_id))
def get_subscribers():
    with database() as conn: return [r["telegram_id"] for r in conn.execute("SELECT telegram_id FROM users WHERE notifications=1")]
def reminder_sent(tg_id, event_id, deadline):
    with database() as conn: return conn.execute("SELECT 1 FROM reminders WHERE telegram_id=? AND event_id=? AND deadline=?", (tg_id, event_id, deadline)).fetchone() is not None
def save_reminder(tg_id, event_id, deadline):
    with database() as conn: conn.execute("INSERT OR IGNORE INTO reminders VALUES (?,?,?)", (tg_id, event_id, deadline))

class MoodleError(Exception): pass

def make_session(cookie_str):
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    for part in cookie_str.split(";"):
        part=part.strip()
        if "=" in part:
            k,v=part.split("=",1); s.cookies.set(k.strip(), v.strip())
    return s

def clean_text(t):
    t=html.unescape(t); t=re.sub(r'<[^>]+>','',t); t=t.replace("&nbsp;"," ").strip(); t=re.sub(r'\s+',' ',t); return t

class Moodle:
    def __init__(self, cookie):
        self.cookie = cookie
        self._sesskey = None
        self._sesskey_time = 0

    @staticmethod
    def login_with_password(username, password):
        s = requests.Session(); s.headers.update({"User-Agent":"Mozilla/5.0"})
        try:
            r = s.get(MOODLE + "/login/index.php", timeout=15)
            m = re.search(r'name="logintoken" value="([^"]+)"', r.text)
            logintoken = m.group(1) if m else ""
            r2 = s.post(MOODLE + "/login/index.php", data={"username":username,"password":password,"logintoken":logintoken}, timeout=15, allow_redirects=True)
        except:
            raise MoodleError("تعذر الاتصال بمنصة الجامعة حالياً.")
        if "MoodleSession" not in s.cookies.get_dict() or "login" in r2.url:
            raise MoodleError("الرقم الجامعي أو كلمة المرور غير صحيحة.")
        fullname = username; uid = 0
        try:
            rp = s.get(MOODLE + "/user/profile.php", timeout=15)
            m1 = re.search(r'<div class="page-header-headings">.*?<h1[^>]*>([^<]+)</h1>', rp.text, re.DOTALL)
            if m1: fullname = clean_text(m1.group(1))
            m2 = re.search(r'/user/profile\.php\?id=(\d+)', rp.text)
            if m2: uid = int(m2.group(1))
            if not uid:
                rmy = s.get(MOODLE + "/my/", timeout=15)
                m3 = re.search(r'"userid":(\d+)', rmy.text)
                if m3: uid = int(m3.group(1))
        except: pass
        cookie_str = "; ".join([f"{k}={v}" for k,v in s.cookies.get_dict().items()])
        return cookie_str, uid, fullname

    def get_sesskey(self):
        if self._sesskey and time.time() - self._sesskey_time < 600:
            return self._sesskey
        s = make_session(self.cookie)
        r = s.get(MOODLE + "/my/", timeout=20)
        m = re.search(r'"sesskey":"([^"]+)"', r.text)
        if not m:
            raise MoodleError("انتهت الجلسة، يرجى فك الربط وإعادة الربط.")
        self._sesskey = m.group(1); self._sesskey_time = time.time()
        return self._sesskey

    def call(self, function, **params):
        try:
            sesskey = self.get_sesskey()
            s = make_session(self.cookie)
            payload = [{"index":0,"methodname":function,"args":params}]
            r = s.post(f"{MOODLE}/lib/ajax/service.php?sesskey={sesskey}&info={function}", json=payload, timeout=25)
            j = r.json()
        except MoodleError: raise
        except Exception:
            raise MoodleError("تعذر الاتصال بمنصة الجامعة حالياً.")
        if not j or "data" not in j[0]:
            raise MoodleError("هذه الخدمة غير متاحة لحسابك.")
        return j[0]["data"]

    def courses(self, uid):
        data = self.call("core_enrol_get_users_courses", userid=uid)
        if not isinstance(data, list): raise MoodleError("تعذر جلب المواد.")
        return [c for c in data if c.get("visible",1) and c.get("id")]
    def content(self, course_id):
        data = self.call("core_course_get_contents", courseid=course_id)
        if not isinstance(data, list): raise MoodleError("تعذر جلب محتوى المادة.")
        return data
    def assignments(self, uid):
        courses = self.courses(uid)
        if not courses: return []
        params = {f"courseids[{i}]": c["id"] for i,c in enumerate(courses)}
        data = self.call("mod_assign_get_assignments", **params)
        if not isinstance(data, dict) or "courses" not in data: raise MoodleError("تعذر جلب الواجبات.")
        allowed = {c["id"] for c in courses}
        results=[]
        for course in data["courses"]:
            if course["id"] not in allowed: continue
            for item in course.get("assignments",[]):
                if not item.get("visible",1): continue
                results.append({**item, "course_name": course.get("fullname","مادة")})
        return results
    def submission(self, aid, uid):
        data = self.call("mod_assign_get_submission_status", assignid=aid, userid=uid)
        if not isinstance(data, dict): raise MoodleError("تعذر جلب حالة التسليم.")
        attempt = data.get("lastattempt") or {}
        sub = attempt.get("submission") or attempt.get("teamsubmission") or {}
        return sub.get("status","")
    def quizzes(self, uid):
        courses = self.courses(uid)
        if not courses: return []
        params = {f"courseids[{i}]": c["id"] for i,c in enumerate(courses)}
        data = self.call("mod_quiz_get_quizzes_by_courses", **params)
        if not isinstance(data, dict) or "quizzes" not in data: raise MoodleError("تعذر جلب الاختبارات.")
        names = {c["id"]: c.get("fullname","مادة") for c in courses}
        return [{**q, "course_name": names[q["course"]]} for q in data["quizzes"] if q.get("course") in names]
    def grades(self, course_id, uid):
        data = self.call("gradereport_user_get_grade_items", courseid=course_id, userid=uid)
        if not isinstance(data, dict) or "usergrades" not in data: raise MoodleError("تعذر جلب العلامات.")
        results=[]
        for user in data["usergrades"]:
            if int(user.get("userid", uid)) != uid: continue
            for item in user.get("gradeitems",[]):
                if item.get("gradehidden") or item.get("gradehiddenbydate") or item.get("gradeishidden"): continue
                results.append(item)
        return results

@app_web.route("/")
def home(): return "Azhar Plus is Running!"

def cut(text, size=100): return str(text or "")[:size]
def item_name(item): return str(item.get("fullname") or item.get("name") or "بدون اسم")
def format_date(ts):
    if not ts: return "غير محدد"
    try: return datetime.fromtimestamp(int(ts), TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM","ص").replace("PM","م")
    except: return "غير محدد"
def user_lock(tg_id): return locks.setdefault(tg_id, asyncio.Lock())
def back_button(): return [B("القائمة الرئيسية", callback_data="home")]
def back_menu(): return K([back_button()])
def safe_url(url):
    if not url: return False
    p=urlsplit(url); return (p.scheme=="https" and p.hostname==urlsplit(MOODLE).hostname and not p.username and not p.password)
def cancel_kb(): return K([[B("إلغاء", callback_data="cancel_link")]])

def main_menu(user):
    if not user:
        text=("أهلاً بك في Azhar Plus\n━━━━━━━━━━━━━━━━━\n\nمساعدك الجامعي لمتابعة منصة مودل\nجامعة الأزهر - غزة\n\nموادك ومحاضراتك\nواجباتك وتسليماتك\nاختباراتك\nعلاماتك\nتذكيرات بالمواعيد\n\nقم بربط حسابك للبدء\n\nخدمة طلابية غير رسمية\nتطوير: علي شبير")
        return text, K([[B("ربط حسابي", callback_data="link")],[B("طريقة الربط", callback_data="help")]])
    text=(f"أهلاً وسهلاً بك، {cut(user['fullname'])}\n━━━━━━━━━━━━━━━━━\nAZHAR PLUS\n\nحسابك الجامعي مرتبط\n\nماذا تريد أن تتابع اليوم؟")
    return text, K([[B("موادي", callback_data="courses"), B("واجباتي", callback_data="assign")],[B("اختباراتي", callback_data="quizzes"), B("علاماتي", callback_data="grades")],[B("المواعيد", callback_data="calendar"), B("الإشعارات", callback_data="settings")],[B("منصة Moodle", url=MOODLE)],[B("فك الربط", callback_data="unlink")]])

def paginate(items, page, kind, title, formatter):
    max_page=max(0,(len(items)-1)//PAGE_SIZE); page=min(max(page,0),max_page); start=page*PAGE_SIZE; rows=items[start:start+PAGE_SIZE]
    text=f"{title} ({len(items)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
    for idx,item in enumerate(rows, start+1):
        line,btn=formatter(item); text+=f"{idx}. {line}\n\n"
        if btn: buttons.append([btn])
    if not rows: text+="لا توجد بيانات متاحة حالياً.\n"
    text+=f"\nالصفحة {page+1} من {max_page+1}"
    nav=[]
    if page>0: nav.append(B("السابق", callback_data=f"p:{kind}:{page-1}"))
    if page<max_page: nav.append(B("التالي", callback_data=f"p:{kind}:{page+1}"))
    if nav: buttons.append(nav)
    buttons.append([B("تحديث", callback_data=f"r:{kind}")]); buttons.append(back_button())
    return text[:3900], K(buttons)

def get_events(api, uid):
    events=[]; errors=[]
    try:
        for item in api.assignments(uid):
            d=item.get("duedate",0)
            if d: events.append({"id":f"assign_{item['id']}","name":item_name(item),"course":item["course_name"],"deadline":d,"type":"تسليم واجب","assign_id":item["id"]})
    except MoodleError: errors.append("الواجبات")
    try:
        for item in api.quizzes(uid):
            for f,l in (("timeopen","فتح اختبار"),("timeclose","إغلاق اختبار")):
                d=item.get(f,0)
                if d: events.append({"id":f"quiz_{item['id']}_{f}","name":item_name(item),"course":item["course_name"],"deadline":d,"type":l})
    except MoodleError: errors.append("الاختبارات")
    return sorted(events, key=lambda x: x["deadline"]), errors

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id=update.effective_user.id
    try:
        async with user_lock(tg_id):
            user=await asyncio.to_thread(get_user, tg_id)
            text,kb=main_menu(user)
            await update.message.reply_text(text, reply_markup=kb)
    except: await update.message.reply_text("تعذر قراءة بيانات حسابك.")

# مساعد لتعديل نفس الرسالة
async def edit_prompt(context, chat_id, prompt_id, text, kb=None):
    if prompt_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=text, reply_markup=kb)
            return True
        except: pass
    return False

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id=update.effective_user.id
    chat_id=update.message.chat_id
    text=update.message.text.strip() if update.message.text else ""
    step=context.user_data.get("step")
    prompt_id=context.user_data.get("prompt_id")

    if step=="wait_username":
        context.user_data["username"]=text; context.user_data["step"]="wait_password"
        try: await update.message.delete()
        except: pass
        # تعديل نفس الرسالة، مش رسالة جديدة
        ok=await edit_prompt(context, chat_id, prompt_id, f"ربط حسابي\n\nالرقم الجامعي: {text}\n\nيرجى إدخال كلمة المرور.", cancel_kb())
        if not ok:
            msg=await update.message.reply_text("ربط حسابي\n\nيرجى إدخال كلمة المرور.", reply_markup=cancel_kb())
            context.user_data["prompt_id"]=msg.message_id
        return

    if step=="wait_password":
        username=context.user_data.get("username"); password=text
        # حذف رسالة كلمة المرور فوراً من المحادثة
        try: await update.message.delete()
        except: pass
        # تعديل نفس الرسالة إلى جاري الربط
        await edit_prompt(context, chat_id, prompt_id, "جارٍ ربط الحساب، يرجى الانتظار...", None)
        try:
            cookie, uid, fullname = await asyncio.to_thread(Moodle.login_with_password, username, password)
            # حذف كلمة المرور من الذاكرة فوراً
            password=None
            username=None
            context.user_data.pop("username", None)
            if uid==0:
                s=make_session(cookie); r=s.get(MOODLE+"/my/", timeout=15)
                m=re.search(r'"userid":(\d+)', r.text)
                uid=int(m.group(1)) if m else 0
            await asyncio.to_thread(save_user_direct, tg_id, uid, fullname, cookie)
            context.user_data.pop("step", None)
            context.user_data.pop("prompt_id", None)
            # تعديل نفس الرسالة إلى نجاح
            await edit_prompt(context, chat_id, prompt_id, f"أهلاً وسهلاً بك، {fullname}\n\nتم ربط حسابك بنجاح.", main_menu({"fullname":fullname})[1])
        except MoodleError as e:
            password=None
            context.user_data["step"]="wait_password"
            await edit_prompt(context, chat_id, prompt_id, f"تعذر ربط الحساب.\n\nالسبب: {e}\n\nيرجى إدخال كلمة المرور مرة أخرى.", cancel_kb())
        except Exception:
            await edit_prompt(context, chat_id, prompt_id, "حدث خطأ، يرجى المحاولة مرة أخرى.", cancel_kb())
        return
    await update.message.reply_text("استخدم /start لفتح القائمة الرئيسية.")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query=update.callback_query
    if not update.effective_chat or update.effective_chat.type!="private":
        await query.answer("استخدم البوت في محادثة خاصة.", show_alert=True); return
    await query.answer()
    tg_id=update.effective_user.id
    async with user_lock(tg_id):
        try: await dispatch(query, context, tg_id)
        except MoodleError as e: await query.edit_message_text(f"{e}", reply_markup=back_menu())
        except Exception:
            try: await query.edit_message_text("حدث خطأ غير متوقع. حاول مرة أخرى.", reply_markup=back_menu())
            except: pass

async def dispatch(query, context, tg_id):
    data=query.data; user=await asyncio.to_thread(get_user, tg_id)
    if data=="home":
        context.user_data.pop("step",None); context.user_data.pop("prompt_id",None)
        text,kb=main_menu(user); await query.edit_message_text(text, reply_markup=kb); return
    if data=="cancel_link":
        context.user_data.clear(); text,kb=main_menu(user); await query.edit_message_text(text, reply_markup=kb); return
    if data=="help":
        await query.edit_message_text("طريقة ربط الحساب\n━━━━━━━━━━━━━━━━━\n\n1. اضغط ربط حسابي\n2. أدخل الرقم الجامعي\n3. أدخل كلمة المرور", reply_markup=K([[B("فتح Moodle", url=MOODLE)], back_button()])); return
    if data=="link":
        if user: await query.edit_message_text("حسابك مرتبط بالفعل.", reply_markup=back_menu()); return
        context.user_data["step"]="wait_username"
        context.user_data["prompt_id"]=query.message.message_id
        await query.edit_message_text("ربط حسابي\n\nيرجى إدخال الرقم الجامعي.", reply_markup=cancel_kb()); return
    if not user:
        text,kb=main_menu(None); await query.edit_message_text(text, reply_markup=kb); return
    if data=="unlink":
        await query.edit_message_text("تأكيد فك الربط\n━━━━━━━━━━━━━━━━━\n\nهل أنت متأكد من فك ربط حسابك؟", reply_markup=K([[B("نعم، فك الربط", callback_data="confirm_unlink")],[B("إلغاء", callback_data="home")]])); return
    if data=="confirm_unlink":
        await asyncio.to_thread(unlink_user, tg_id); context.user_data.clear()
        # رسالة النجاح تظهر 5 ثواني ثم القائمة الرئيسية
        await query.edit_message_text("تم فك الربط بنجاح.")
        await asyncio.sleep(5)
        text,kb=main_menu(None)
        await query.edit_message_text(text, reply_markup=kb)
        return
    if data in ("settings","notify_on","notify_off"):
        if data!="settings":
            en=data=="notify_on"; await asyncio.to_thread(set_notifications, tg_id, en); user["notifications"]=int(en)
        en=bool(user["notifications"]); st="مفعلة" if en else "متوقفة"
        await query.edit_message_text(f"إعدادات الإشعارات\n━━━━━━━━━━━━━━━━━\n\nالحالة: {st}\n\nسيتم تذكيرك بالمواعيد التالية:\n\nتسليم الواجبات\nفتح الاختبارات\nإغلاق الاختبارات", reply_markup=K([[B("إيقاف الإشعارات" if en else "تفعيل الإشعارات", callback_data=("notify_off" if en else "notify_on"))], back_button()])); return
    api=Moodle(user["token"]); uid=user["moodle_id"]; page=0; refresh=True
    if data.startswith("p:"):
        _,kind,num=data.split(":"); page=int(num); refresh=False
    elif data.startswith("r:"): kind=data[2:]
    else: kind=data
    await query.edit_message_text("جارٍ جلب البيانات من Moodle...")
    cache=context.user_data.setdefault("cache", {})
    if len(cache)>32: cache.clear()
    async def load(key, fn):
        k=f"{uid}:{key}"
        if refresh or k not in cache or time.monotonic()-cache[k][0]>120:
            res=await asyncio.to_thread(fn); cache[k]=(time.monotonic(), res)
        return cache[k][1]
    if kind in ("courses","grades"):
        courses=await load("courses", lambda: api.courses(uid)); prefix="c" if kind=="courses" else "g"
        def fmt(c): return (cut(item_name(c),150), B(cut(item_name(c),50), callback_data=f"{prefix}_{c['id']}"))
        text,kb=paginate(courses, page, kind, "موادي" if kind=="courses" else "اختر المادة", fmt)
    elif kind.startswith("c_"):
        cid=int(kind[2:]); courses=await asyncio.to_thread(api.courses, uid)
        if cid not in {c["id"] for c in courses}: raise MoodleError("المادة غير متاحة لحسابك.")
        sections=await load(kind, lambda: api.content(cid)); mods=[]
        for sec in sections:
            if not sec.get("uservisible",True) or not sec.get("visible",1): continue
            for mod in sec.get("modules",[]):
                if not mod.get("visible",1) or not mod.get("uservisible",True): continue
                mods.append({**mod,"section":sec.get("name","")})
        def fmt(mod):
            icons={"resource":"ملف","url":"رابط","assign":"واجب","quiz":"اختبار","folder":"مجلد","page":"صفحة","forum":"منتدى","video":"فيديو"}
            ic=icons.get(mod.get("modname"),"مادة"); name=cut(item_name(mod),120); url=mod.get("url")
            line=f"{ic}: {name}\n   {cut(mod['section'],80)}"; btn=B(f"{ic}: {cut(name,45)}", url=url) if safe_url(url) else None
            return line,btn
        text,kb=paginate(mods, page, kind, "المحاضرات ومحتوى المادة", fmt)
    elif kind=="assign":
        assigns=await load(kind, lambda: api.assignments(uid)); assigns=sorted(assigns, key=lambda x: (bool(x.get("duedate") and x["duedate"]<time.time()), x.get("duedate") or 10**12))
        def fmt(item):
            d=item.get("duedate",0)
            st="بدون موعد محدد" if not d else ("انتهى موعد التسليم" if d<time.time() else "موعد التسليم قادم")
            line=f"{cut(item_name(item),100)}\n   المادة: {cut(item['course_name'],80)}\n   موعد التسليم: {format_date(d)}\n   الحالة: {st}"
            return line, B(cut(item_name(item),42), callback_data=f"a_{item['id']}")
        text,kb=paginate(assigns, page, kind, "واجباتي", fmt)
    elif kind.startswith("a_"):
        aid=int(kind[2:]); assigns=await asyncio.to_thread(api.assignments, uid); item=next((a for a in assigns if a["id"]==aid),None)
        if not item: raise MoodleError("الواجب غير متاح.")
        try:
            sub=await asyncio.to_thread(api.submission, aid, uid); st={"submitted":"تم التسليم","draft":"مسودة","new":"لم يتم التسليم","reopened":"أعيد فتح الواجب"}.get(sub,"الحالة غير متاحة")
        except MoodleError: st="تعذر التحقق من حالة التسليم"
        text=f"تفاصيل الواجب\n━━━━━━━━━━━━━━━━━\n\n{cut(item_name(item),150)}\n\nالمادة: {cut(item['course_name'])}\n\nموعد التسليم:\n{format_date(item.get('duedate'))}\n\nالحالة: {st}"
        btns=[]
        if item.get("cmid"): btns.append([B("فتح الواجب", url=f"{MOODLE}/mod/assign/view.php?id={int(item['cmid'])}")])
        btns.append([B("العودة للواجبات", callback_data="assign")]); btns.append(back_button()); kb=K(btns)
    elif kind=="quizzes":
        quizzes=await load(kind, lambda: api.quizzes(uid))
        def fmt(item):
            now=time.time(); op=item.get("timeopen",0); cl=item.get("timeclose",0)
            st="انتهى الموعد" if cl and cl<now else ("لم يبدأ الموعد" if op and op>now else "ضمن الموعد المحدد")
            line=f"{cut(item_name(item))}\n   المادة: {cut(item['course_name'],70)}\n   الفتح: {format_date(op)}\n   الإغلاق: {format_date(cl)}\n   الحالة: {st}"
            cmid=item.get("coursemodule"); btn=B(cut(item_name(item),42), url=f"{MOODLE}/mod/quiz/view.php?id={int(cmid)}") if cmid else None
            return line,btn
        text,kb=paginate(quizzes, page, kind, "اختباراتي", fmt)
    elif kind.startswith("g_"):
        cid=int(kind[2:]); courses=await asyncio.to_thread(api.courses, uid)
        if cid not in {c["id"] for c in courses}: raise MoodleError("المادة غير متاحة لحسابك.")
        grades=await load(kind, lambda: api.grades(cid, uid))
        def fmt(item):
            return (f"{cut(item.get('itemname') or 'المجموع')}\n   العلامة: {cut(item.get('gradeformatted') or '—',50)} / {cut(item.get('grademaxformatted') or '—',50)}", None)
        text,kb=paginate(grades, page, kind, "علاماتي", fmt)
    elif kind=="calendar":
        events,errors=await load(kind, lambda: get_events(api, uid)); events=[e for e in events if e["deadline"]>=time.time()]
        def fmt(item): return (f"{item['type']}: {cut(item['name'])}\n   المادة: {cut(item['course'],80)}\n   الموعد: {format_date(item['deadline'])}", None)
        text,kb=paginate(events, page, kind, "المواعيد القادمة", fmt)
        if errors: text+="\nتعذر جلب: "+"، ".join(errors)
    else: text,kb=main_menu(user)
    await query.edit_message_text(text[:4000], reply_markup=kb)

async def check_reminders(context: ContextTypes.DEFAULT_TYPE):
    subs=await asyncio.to_thread(get_subscribers)
    for tg_id in subs:
        try:
            async with user_lock(tg_id):
                user=await asyncio.to_thread(get_user, tg_id)
                if not user or not user["notifications"]: continue
                api=Moodle(user["token"]); uid=user["moodle_id"]; events,_=await asyncio.to_thread(get_events, api, uid); now=time.time()
                for ev in events:
                    d=ev["deadline"]
                    if not now<d<=now+86400: continue
                    if await asyncio.to_thread(reminder_sent, tg_id, ev["id"], d): continue
                    if ev.get("assign_id"):
                        try:
                            st=await asyncio.to_thread(api.submission, ev["assign_id"], uid)
                            if st=="submitted": continue
                        except MoodleError: pass
                    await context.bot.send_message(chat_id=tg_id, text=f"تذكير من Azhar Plus\n━━━━━━━━━━━━━━━━━\n\n{ev['type']}\n\n{cut(ev['name'],150)}\n\nالمادة: {cut(ev['course'])}\n\nالموعد: {format_date(d)}", reply_markup=K([[B("فتح Moodle", url=MOODLE)]]))
                    await asyncio.to_thread(save_reminder, tg_id, ev["id"], d)
        except: logging.warning("Reminder error")

def run_web():
    serve(app_web, host="0.0.0.0", port=int(os.environ.get("PORT",10000)))

def main():
    global crypto
    if not TOKEN: raise RuntimeError("TOKEN is missing")
    if not FERNET_KEY: raise RuntimeError("FERNET_KEY is missing")
    crypto=Fernet(urlsafe_b64encode(hashlib.sha256(FERNET_KEY.encode("utf-8")).digest()))
    init_database()
    threading.Thread(target=run_web, daemon=True).start()
    app=ApplicationBuilder().token(TOKEN).concurrent_updates(8).build()
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(button_handler, pattern=r"^[a-z_0-9:]+$"))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_message))
    app.job_queue.run_repeating(check_reminders, interval=900, first=30)
    print("Azhar Plus is running!", flush=True)
    app.run_polling(drop_pending_updates=True, allowed_updates=["message","callback_query"])

if __name__=="__main__": main()
