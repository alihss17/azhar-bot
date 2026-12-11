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

def escape_md(t):
    # اهرب من حروف الماركداون عشان ما يخرب الخط العريض
    return str(t or "").replace("*","").replace("_","").replace("[","").replace("]","").replace("`","")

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
            raise MoodleError("الرقم الجامعي أو كلمة السر غلط.")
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
            raise MoodleError("انتهت الجلسة، فك الربط واربط من جديد.")
        self._sesskey = m.group(1); self._sesskey_time = time.time()
        return self._sesskey
    def ajax(self, function, **params):
        sesskey = self.get_sesskey()
        s = make_session(self.cookie)
        payload = [{"index":0,"methodname":function,"args":params}]
        r = s.post(f"{MOODLE}/lib/ajax/service.php?sesskey={sesskey}&info={function}", json=payload, timeout=25)
        j = r.json()
        if not j or "data" not in j[0]:
            raise MoodleError("ajax_fail")
        return j[0]["data"]
    def courses(self, uid):
        try:
            data = self.ajax("core_course_get_enrolled_courses_by_timeline_classification", offset=0, limit=100, classification="all", sort="fullname", customfieldname="", customfieldvalue="")
            courses=[]
            for c in data.get("courses", []):
                if c.get("id")==1: continue
                courses.append({"id": c["id"], "fullname": clean_text(c.get("fullname","")), "shortname": c.get("shortname",""), "visible": 1})
            if courses:
                return courses
        except: pass
        s = make_session(self.cookie)
        r = s.get(MOODLE + "/my/", timeout=20)
        found={}
        idx = r.text.find("My courses")
        part = r.text[idx:idx+200000] if idx!=-1 else r.text
        for m in re.finditer(r'course/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', part, re.DOTALL):
            cid=m.group(1); name=clean_text(m.group(2))
            if len(name)<3: continue
            if name in ["My courses","موادي","Dashboard","Home"]: continue
            if cid not in found: found[cid]=name
        return [{"id": int(k), "fullname": v, "visible":1} for k,v in found.items()]

    def content(self, course_id):
        try:
            data = self.ajax("core_course_get_contents", courseid=course_id)
            if isinstance(data, list) and data:
                # نظف البيانات
                out=[]
                for sec in data:
                    mods=[]
                    for mod in sec.get("modules", []):
                        if not mod.get("visible",1): continue
                        mods.append({"id": mod.get("id",0), "name": clean_text(mod.get("name","")), "modname": mod.get("modname",""), "url": mod.get("url",""), "visible":1, "uservisible": True, "description": clean_text(mod.get("description",""))[:200]})
                    out.append({"id": sec.get("id",0), "name": clean_text(sec.get("name","")), "visible":1, "uservisible":True, "modules": mods})
                return out
        except: pass
        s = make_session(self.cookie)
        r = s.get(f"{MOODLE}/course/view.php?id={course_id}", timeout=20)
        mods=[]
        for m in re.finditer(r'href="([^"]*(?:mod|resource)[^"]*)"[^>]*>.*?(?:<span[^>]*class="instancename"[^>]*>(.*?)</span>|>([^<]{3,100})</a>)', r.text, re.DOTALL):
            url=m.group(1); name=clean_text(m.group(2) or m.group(3) or "")
            if len(name)<3: continue
            if "course/view" in url: continue
            modname="resource"
            if "/assign/" in url: modname="assign"
            elif "/quiz/" in url: modname="quiz"
            elif "/url/" in url: modname="url"
            elif "/forum/" in url: modname="forum"
            elif "/folder/" in url: modname="folder"
            elif "/page/" in url: modname="page"
            elif "/label/" in url: continue
            mods.append({"id": len(mods)+1, "name": name, "modname": modname, "url": url if url.startswith("http") else MOODLE+url, "visible":1, "uservisible": True, "description": ""})
        seen=set(); uniq=[]
        for mm in mods:
            if mm["url"] not in seen:
                seen.add(mm["url"]); uniq.append(mm)
        return [{"id":0,"name":"المحتوى","visible":1,"uservisible":True,"modules":uniq}]

    def get_assign_details_from_page(self, cmid):
        # جيب موعد التسليم + حالة التسليم من صفحة الواجب نفسها
        s = make_session(self.cookie)
        try:
            r = s.get(f"{MOODLE}/mod/assign/view.php?id={cmid}", timeout=15)
            txt = r.text
            duedate = 0
            # 1. حاول من جدول Submission status
            # مودل بيحط Due date بهاد الشكل: Friday, 12 December 2026, 11:59 PM
            # بندور على أي تاريخ بعد كلمة Due date
            m = re.search(r'Due date</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
            if m:
                raw = clean_text(m.group(1))
                # جرب صيغ مختلفة
                for fmt in ("%A, %d %B %Y, %I:%M %p", "%d %B %Y, %I:%M %p", "%d/%m/%Y", "%Y-%m-%d"):
                    try:
                        # حول اسم الشهر الانجليزي
                        dt = datetime.strptime(raw, fmt)
                        duedate = int(dt.timestamp())
                        break
                    except: pass
                if duedate==0:
                    # جرب نجيب timestamp من data
                    m2 = re.search(r'(\d{2})/(\d{2})/(\d{4})', raw)
                    if m2:
                        try:
                            dt = datetime(int(m2.group(3)), int(m2.group(2)), int(m2.group(1)))
                            duedate = int(dt.timestamp())
                        except: pass
            if duedate==0:
                m3 = re.search(r'duedate[^0-9]{0,20}(\d{10})', txt)
                if m3: duedate = int(m3.group(1))
            # حالة التسليم
            status = "new"
            if "Submitted for grading" in txt:
                status = "submitted"
            elif "Submission status" in txt and "Draft" in txt:
                status = "draft"
            elif "No submission" in txt or "No attempt" in txt or "لم يتم التسليم" in txt:
                status = "new"
            # لو فيه Submission status table وفيه Submitted
            if "Submission status" in txt:
                mst = re.search(r'Submission status</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
                if mst:
                    stxt = clean_text(mst.group(1)).lower()
                    if "submitted" in stxt or "تم التسليم" in stxt:
                        status = "submitted"
                    elif "draft" in stxt or "مسودة" in stxt:
                        status = "draft"
                    elif "no submission" in stxt or "no attempt" in stxt or "لم يتم" in stxt:
                        status = "new"
            return duedate, status
        except:
            return 0, "new"

    def assignments(self, uid):
        courses = self.courses(uid)
        if not courses: return []
        s = make_session(self.cookie)
        all_assigns=[]
        for c in courses:
            cid = c["id"]; cname = c.get("fullname","مادة")
            found_here=[]
            # الطريقة الأصح: من صفحة المادة نفسها، مش من index، عشان نجيب كل المواد
            try:
                rc = s.get(f"{MOODLE}/course/view.php?id={cid}", timeout=20)
                for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>.*?(?:<span[^>]*class="instancename"[^>]*>(.*?)</span>|>([^<]{3,120})</a>)', rc.text, re.DOTALL):
                    aname=clean_text(m.group(2) or m.group(3) or "")
                    if len(aname)<3: continue
                    if aname in ["Assignment","الواجب"]: continue
                    cmid=int(m.group(1))
                    if any(x["cmid"]==cmid for x in found_here): continue
                    found_here.append({"id": cmid, "name": aname, "fullname": aname, "course_name": cname, "course": cid, "cmid": cmid, "duedate": 0, "status": "new", "visible":1})
            except: pass
            # لو ما لقينا من صفحة المادة، جرب index
            if not found_here:
                try:
                    r = s.get(f"{MOODLE}/mod/assign/index.php?id={cid}", timeout=20)
                    for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', r.text, re.DOTALL):
                        aname=clean_text(m.group(2))
                        if len(aname)<3: continue
                        cmid=int(m.group(1))
                        if any(x["cmid"]==cmid for x in found_here): continue
                        found_here.append({"id": cmid, "name": aname, "fullname": aname, "course_name": cname, "course": cid, "cmid": cmid, "duedate": 0, "status": "new", "visible":1})
                except: pass
            all_assigns.extend(found_here)
        # شيل التكرار
        seen=set(); uniq=[]
        for a in all_assigns:
            if a["cmid"] not in seen:
                seen.add(a["cmid"]); uniq.append(a)
        # جيب موعد التسليم + الحالة لكل واجب
        for a in uniq:
            duedate, status = self.get_assign_details_from_page(a["cmid"])
            a["duedate"] = duedate
            a["status"] = status
        return uniq

    def submission(self, aid, uid):
        duedate, status = self.get_assign_details_from_page(aid)
        return status

    def quizzes(self, uid):
        courses = self.courses(uid)
        if not courses: return []
        s = make_session(self.cookie)
        results=[]
        for c in courses:
            cid=c["id"]; cname=c.get("fullname","مادة")
            try:
                rc = s.get(f"{MOODLE}/course/view.php?id={cid}", timeout=20)
                for m in re.finditer(r'href="[^"]*mod/quiz/view\.php\?id=(\d+)[^"]*"[^>]*>.*?(?:<span[^>]*class="instancename"[^>]*>(.*?)</span>|>([^<]{3,120})</a>)', rc.text, re.DOTALL):
                    qname=clean_text(m.group(2) or m.group(3) or "")
                    if len(qname)<3: continue
                    cmid=int(m.group(1))
                    if any(x["coursemodule"]==cmid for x in results): continue
                    results.append({"id": cmid, "name": qname, "fullname": qname, "course": cid, "course_name": cname, "coursemodule": cmid, "timeopen": 0, "timeclose": 0})
            except: continue
        return results

    def grades(self, course_id, uid):
        s = make_session(self.cookie)
        try:
            r = s.get(f"{MOODLE}/grade/report/user/index.php?id={course_id}", timeout=20)
            results=[]
            for m in re.finditer(r'class="gradeitemheader"[^>]*>(.*?)</td>.*?(?:class="grade"[^>]*>(.*?)</td>.*?class="range"[^>]*>(.*?)</td>)?', r.text, re.DOTALL):
                name=clean_text(m.group(1))
                if len(name)<2: continue
                if name in ["Grade item","عنصر التقدير","Category","الفئة"]: continue
                grade=clean_text(m.group(2) or "") if m.group(2) else "—"
                maxg=clean_text(m.group(3) or "") if m.group(3) else "—"
                grade=re.sub(r'<[^>]+>','',grade).strip()
                if not grade: grade="—"
                results.append({"itemname": name, "gradeformatted": grade, "grademaxformatted": maxg})
            if results:
                return results
        except: pass
        return []

@app_web.route("/")
def home(): return "Azhar Plus is Running!"

def cut(text, size=100): return str(text or "")[:size]
def item_name(item): return str(item.get("fullname") or item.get("name") or "بدون اسم")
def format_date(ts):
    if not ts: return "غير محدد"
    try: return datetime.fromtimestamp(int(ts), TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM","ص").replace("PM","م")
    except: return "غير محدد"
def user_lock(tg_id): return locks.setdefault(tg_id, asyncio.Lock())
def back_button(): return [B("🏠 القائمة الرئيسية", callback_data="home")]
def back_menu(): return K([back_button()])
def safe_url(url):
    if not url: return False
    p=urlsplit(url); return (p.scheme=="https" and p.hostname==urlsplit(MOODLE).hostname and not p.username and not p.password)
def cancel_kb(): return K([[B("❌ إلغاء", callback_data="cancel_link")]])

def main_menu(user):
    if not user:
        text=("🎓 *أهلاً بك في Azhar Plus*\n━━━━━━━━━━━━━━━━━\n\nمساعدك الجامعي لمتابعة منصة مودل\n*جامعة الأزهر - غزة*\n\n📚 تابع *موادك* ومحاضراتك\n📝 تابع *واجباتك* وتسليماتك\n⏱ تابع *اختباراتك*\n📊 تابع *علاماتك*\n🔔 احصل على *تذكيرات* بالمواعيد\n\nاربط حسابك للبدء 👇\n\nخدمة طلابية غير رسمية\n👨‍💻 صنع بواسطة *علي شبير*")
        return text, K([[B("🔗 ربط حسابي", callback_data="link")],[B("❓ طريقة الربط", callback_data="help")]])
    text=(f"🎓 *أهلاً وسهلاً بك، {escape_md(user['fullname'])}*\n━━━━━━━━━━━━━━━━━\n*AZHAR PLUS • 2.0*\n\n✅ حسابك الجامعي مرتبط\n\n*ماذا تريد أن تتابع اليوم؟* 👇")
    return text, K([[B("📚 موادي", callback_data="courses"), B("📝 واجباتي", callback_data="assign")],[B("⏱ اختباراتي", callback_data="quizzes"), B("📊 علاماتي", callback_data="grades")],[B("📅 المواعيد", callback_data="calendar"), B("🔔 الإشعارات", callback_data="settings")],[B("🌐 منصة Moodle", url=MOODLE)],[B("🔓 فك الربط", callback_data="unlink")]])

def paginate(items, page, kind, title, formatter):
    max_page=max(0,(len(items)-1)//PAGE_SIZE); page=min(max(page,0),max_page); start=page*PAGE_SIZE; rows=items[start:start+PAGE_SIZE]
    text=f"*{escape_md(title)}* ({len(items)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
    for idx,item in enumerate(rows, start+1):
        line,btn=formatter(item); text+=f"{idx}. {line}\n\n"
        if btn: buttons.append([btn])
    if not rows: text+="لا توجد بيانات متاحة حالياً.\n"
    text+=f"\n*الصفحة {page+1} من {max_page+1}*"
    nav=[]
    if page>0: nav.append(B("◀ السابق", callback_data=f"p:{kind}:{page-1}"))
    if page<max_page: nav.append(B("التالي ▶", callback_data=f"p:{kind}:{page+1}"))
    if nav: buttons.append(nav)
    buttons.append([B("🔄 تحديث", callback_data=f"r:{kind}")]); buttons.append(back_button())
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
            await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")
    except: await update.message.reply_text("⚠️ تعذر قراءة بيانات حسابك.")

async def edit_prompt(context, chat_id, prompt_id, text, kb=None):
    if prompt_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=text, reply_markup=kb, parse_mode="Markdown")
            return True
        except:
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
        ok=await edit_prompt(context, chat_id, prompt_id, f"🔗 *ربط حسابي*\n\n*الرقم الجامعي:* `{escape_md(text)}` ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل", cancel_kb())
        if not ok:
            msg=await update.message.reply_text("🔗 *ربط حسابي*\n\nهلأ ابعت *كلمة السر*.", reply_markup=cancel_kb(), parse_mode="Markdown")
            context.user_data["prompt_id"]=msg.message_id
        return
    if step=="wait_password":
        username=context.user_data.get("username"); password=text
        try: await update.message.delete()
        except: pass
        await edit_prompt(context, chat_id, prompt_id, "🗑️ *تم حذف رسالة كلمة المرور* ✅", None)
        await asyncio.sleep(1)
        await edit_prompt(context, chat_id, prompt_id, "⏳ *جاري الربط...*", None)
        try:
            cookie, uid, fullname = await asyncio.to_thread(Moodle.login_with_password, username, password)
            password=None; username=None
            context.user_data.pop("username", None)
            if uid==0:
                s=make_session(cookie); r=s.get(MOODLE+"/my/", timeout=15)
                m=re.search(r'"userid":(\d+)', r.text)
                uid=int(m.group(1)) if m else 0
            await asyncio.to_thread(save_user_direct, tg_id, uid, fullname, cookie)
            context.user_data.pop("step", None); context.user_data.pop("prompt_id", None)
            await edit_prompt(context, chat_id, prompt_id, f"🎓 *أهلاً وسهلاً بك، {escape_md(fullname)}*\n\n✅ *تم ربط حسابك بنجاح!*", main_menu({"fullname":fullname})[1])
        except MoodleError as e:
            password=None; context.user_data["step"]="wait_password"
            await edit_prompt(context, chat_id, prompt_id, f"❌ *ما زبط*\n\n*السبب:* {escape_md(str(e))}\n\nابعت *كلمة السر* تاني.", cancel_kb())
        except Exception:
            await edit_prompt(context, chat_id, prompt_id, "⚠️ حدث خطأ، حاول تاني.", cancel_kb())
        return
    await update.message.reply_text("استخدم /start لفتح القائمة الرئيسية.\n\n🔒 لا ترسل كلمة مرورك إلا لما البوت يطلبها منك.")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query=update.callback_query
    if not update.effective_chat or update.effective_chat.type!="private":
        await query.answer("استخدم البوت في محادثة خاصة.", show_alert=True); return
    await query.answer()
    tg_id=update.effective_user.id
    async with user_lock(tg_id):
        try: await dispatch(query, context, tg_id)
        except MoodleError as e: await query.edit_message_text(f"⚠️ {e}", reply_markup=back_menu())
        except Exception:
            try: await query.edit_message_text("⚠️ حدث خطأ غير متوقع.\nحاول مرة أخرى.", reply_markup=back_menu())
            except: pass

async def dispatch(query, context, tg_id):
    data=query.data; user=await asyncio.to_thread(get_user, tg_id)
    if data=="home":
        context.user_data.pop("step",None); context.user_data.pop("prompt_id",None)
        text,kb=main_menu(user); await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown"); return
    if data=="cancel_link":
        context.user_data.clear(); text,kb=main_menu(user); await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown"); return
    if data=="help":
        await query.edit_message_text("❓ *طريقة ربط الحساب*\n━━━━━━━━━━━━━━━━━\n\n1️⃣ اضغط *ربط حسابي*\n2️⃣ ابعت *الرقم الجامعي*\n3️⃣ ابعت *كلمة السر*\n\n🔒 كلمة السر بتنحذف فوراً.", reply_markup=K([[B("🌐 فتح Moodle", url=MOODLE)], back_button()]), parse_mode="Markdown"); return
    if data=="link":
        if user: await query.edit_message_text("✅ حسابك مرتبط بالفعل.", reply_markup=back_menu()); return
        context.user_data["step"]="wait_username"
        context.user_data["prompt_id"]=query.message.message_id
        await query.edit_message_text("🔗 *ربط حسابي*\n\nابعت *الرقم الجامعي* تبعك", reply_markup=cancel_kb(), parse_mode="Markdown"); return
    if not user:
        text,kb=main_menu(None); await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown"); return
    if data=="unlink":
        await query.edit_message_text("⚠️ *تأكيد فك الربط*\n━━━━━━━━━━━━━━━━━\n\nهل أنت متأكد أنك تريد فك ربط حسابك؟\n\nسيتم حذف بيانات الربط.", reply_markup=K([[B("✅ نعم، فك الربط", callback_data="confirm_unlink")],[B("❌ إلغاء", callback_data="home")]]), parse_mode="Markdown"); return
    if data=="confirm_unlink":
        await asyncio.to_thread(unlink_user, tg_id); context.user_data.clear()
        await query.edit_message_text("✅ *تم فك الربط بنجاح.*", parse_mode="Markdown")
        await asyncio.sleep(5)
        text,kb=main_menu(None)
        await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown")
        return
    if data in ("settings","notify_on","notify_off"):
        if data!="settings":
            en=data=="notify_on"; await asyncio.to_thread(set_notifications, tg_id, en); user["notifications"]=int(en)
        en=bool(user["notifications"]); st="مفعلة ✅" if en else "متوقفة 🔕"
        await query.edit_message_text(f"🔔 *إعدادات الإشعارات*\n━━━━━━━━━━━━━━━━━\n\n*الحالة:* {st}\n\nسيتم تذكيرك بالمواعيد التالية:\n\n📝 تسليم الواجبات\n⏱ فتح الاختبارات\n📅 إغلاق الاختبارات", reply_markup=K([[B("🔕 إيقاف الإشعارات" if en else "🔔 تفعيل الإشعارات", callback_data=("notify_off" if en else "notify_on"))], back_button()]), parse_mode="Markdown"); return
    api=Moodle(user["token"]); uid=user["moodle_id"]; page=0; refresh=True
    if data.startswith("p:"):
        _,kind,num=data.split(":"); page=int(num); refresh=False
    elif data.startswith("r:"): kind=data[2:]
    else: kind=data

    # ---------- تفاصيل ملف / محاضرة ----------
    if data.startswith("file_"):
        # file_<course_id>_<index>
        try:
            _, cid_str, idx_str = data.split("_")
            cid=int(cid_str); idx=int(idx_str)
            mods_cache = context.user_data.get(f"mods_{cid}", [])
            if not mods_cache:
                # جيبهم من جديد
                sections = await asyncio.to_thread(api.content, cid)
                mods_cache=[]
                for sec in sections:
                    for mod in sec.get("modules", []):
                        mods_cache.append({**mod, "section": sec.get("name","")})
                context.user_data[f"mods_{cid}"]=mods_cache
            if idx < len(mods_cache):
                mod = mods_cache[idx]
                name = escape_md(mod.get("name",""))
                sec = escape_md(mod.get("section",""))
                modname = mod.get("modname","")
                url = mod.get("url","")
                desc = escape_md(mod.get("description",""))
                # نوع الملف
                if modname=="resource":
                    typ="📄 ملف / محاضرة"
                    extra="اضغط الزر بالأسفل لفتح الملف وتحميله."
                elif modname in ["url"]:
                    typ="🔗 رابط"
                    extra="هذا رابط خارجي للمحاضرة."
                elif "video" in str(modname).lower() or "youtube" in url.lower() or "youtu" in url.lower() or "vimeo" in url.lower():
                    typ="🎥 فيديو توضيحي"
                    extra="هذه المحاضرة فيها فيديو توضيحي، اضغط لفتحه."
                elif modname=="quiz":
                    typ="⏱ اختبار"
                    extra="هذا اختبار، اضغط لفتحه."
                elif modname=="assign":
                    typ="📝 واجب"
                    extra="هذا واجب، اضغط لفتحه."
                elif modname=="forum":
                    typ="💬 منتدى"
                    extra="هذا منتدى النقاش للمادة."
                elif modname=="folder":
                    typ="📁 مجلد ملفات"
                    extra="هذا مجلد فيه عدة ملفات للمحاضرة."
                elif modname=="page":
                    typ="📖 صفحة"
                    extra="هذه صفحة شرح للمحاضرة."
                else:
                    typ="📚 محتوى"
                    extra="اضغط لفتح المحتوى."
                # هل فيه فيديو؟ بندور بالوصف والرابط
                has_video = "youtube" in url.lower() or "youtu" in url.lower() or "vimeo" in url.lower() or "video" in str(modname).lower()
                text = f"📄 *تفاصيل المحاضرة*\n━━━━━━━━━━━━━━━━━\n\n📌 *الاسم:* {name}\n\n📁 *القسم:* {sec}\n\n*النوع:* {typ}\n\n"
                if desc:
                    text += f"📝 *الوصف:*\n{desc}\n\n"
                if has_video:
                    text += f"🎥 *يوجد فيديو توضيحي لهذه المحاضرة*\n\n"
                text += f"{extra}\n\n🔗 *رابط المحاضرة:*\n{escape_md(url)}"
                btns=[]
                if safe_url(url):
                    btns.append([B("📂 فتح الملف / المحاضرة", url=url)])
                if has_video:
                    btns.append([B("🎥 فتح الفيديو التوضيحي", url=url)])
                btns.append([B("↩ العودة للمحاضرات", callback_data=f"c_{cid}")])
                btns.append(back_button())
                await query.edit_message_text(text, reply_markup=K(btns), parse_mode="Markdown")
                return
        except Exception as e:
            await query.edit_message_text("⚠️ تعذر فتح تفاصيل الملف.", reply_markup=back_menu())
            return

    await query.edit_message_text("⏳ جاري جلب البيانات من Moodle...")
    cache=context.user_data.setdefault("cache", {})
    if len(cache)>32: cache.clear()
    async def load(key, fn):
        k=f"{uid}:{key}"
        if refresh or k not in cache or time.monotonic()-cache[k][0]>120:
            res=await asyncio.to_thread(fn); cache[k]=(time.monotonic(), res)
        return cache[k][1]
    if kind in ("courses","grades"):
        courses=await load("courses", lambda: api.courses(uid)); prefix="c" if kind=="courses" else "g"
        def fmt(c): return (f"*{escape_md(item_name(c))}*", B(escape_md(item_name(c))[:50], callback_data=f"{prefix}_{c['id']}"))
        text,kb=paginate(courses, page, kind, "📚 موادي" if kind=="courses" else "📊 اختر المادة", fmt)
    elif kind.startswith("c_"):
        cid=int(kind[2:]); courses=await asyncio.to_thread(api.courses, uid)
        if cid not in {c["id"] for c in courses}: raise MoodleError("المادة غير متاحة لحسابك.")
        sections=await load(kind, lambda: api.content(cid)); mods=[]
        for sec in sections:
            if not sec.get("uservisible",True) or not sec.get("visible",1): continue
            for mod in sec.get("modules",[]):
                if not mod.get("visible",1) or not mod.get("uservisible",True): continue
                mods.append({**mod,"section":sec.get("name","")})
        context.user_data[f"mods_{cid}"]=mods
        def fmt_with_idx(item_idx_mod):
            # paginate بيبعت item واحد، بنحتاج الـ index الحقيقي
            return None
        # بناء يدوي عشان نحفظ الـ index
        max_page=max(0,(len(mods)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=mods[start:start+PAGE_SIZE]
        text=f"*📖 المحاضرات ومحتوى المادة* ({len(mods)})\n━━━━━━━━━━━━━━━━━\n\n"
        buttons=[]
        for idx, mod in enumerate(rows, start+1):
            global_idx = start + (idx-start-1)
            # الصح: global index = start + position
            real_idx = start + (idx - start - 1) if False else (start + rows.index(mod))
            icons={"resource":"📄","url":"🔗","assign":"📝","quiz":"⏱","folder":"📁","page":"📖","forum":"💬","video":"🎥"}
            ic=icons.get(mod.get("modname"),"📚"); name=escape_md(mod.get("name",""))
            text+=f"{idx}. {ic} *{name}*\n   📁 {escape_md(mod.get('section',''))}\n\n"
            buttons.append([B(f"{ic} {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{real_idx}")])
        if not rows: text+="لا توجد بيانات متاحة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:c_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:c_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:c_{cid}")]); buttons.append(back_button())
        kb=K(buttons)
        await query.edit_message_text(text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind=="assign":
        assigns=await load(kind, lambda: api.assignments(uid))
        # ترتيب: اللي موعده قريب أول
        assigns=sorted(assigns, key=lambda x: (x.get("duedate") or 10**12))
        context.user_data["assigns_cache"]=assigns
        def fmt(item):
            d=item.get("duedate",0)
            st_raw=item.get("status","new")
            st_map={"submitted":"✅ تم التسليم","draft":"📝 مسودة","new":"❌ لم يتم التسليم"}
            st=st_map.get(st_raw,"⚪ غير معروف")
            if d and d < time.time() and st_raw!="submitted":
                st+="\n   🔴 انتهى موعد التسليم"
            line=f"*{escape_md(item_name(item))}*\n   📚 *المادة:* {escape_md(item['course_name'])}\n   📅 *موعد التسليم:* {format_date(d)}\n   📊 *حالة التسليم:* {st}"
            return line, B("📋 "+escape_md(item_name(item))[:42], callback_data=f"a_{item['id']}")
        text,kb=paginate(assigns, page, kind, "📝 واجباتي", fmt)
    elif kind.startswith("a_"):
        aid=int(kind[2:]); assigns=context.user_data.get("assigns_cache") or await asyncio.to_thread(api.assignments, uid); item=next((a for a in assigns if a["id"]==aid),None)
        if not item:
            # جرب جيبه من جديد
            assigns2=await asyncio.to_thread(api.assignments, uid); item=next((a for a in assigns2 if a["id"]==aid),None)
        if not item: raise MoodleError("الواجب غير متاح.")
        d=item.get("duedate",0); st_raw=item.get("status","new")
        st_map={"submitted":"✅ تم التسليم","draft":"📝 مسودة","new":"❌ لم يتم التسليم"}
        st=st_map.get(st_raw,"⚪ الحالة غير متاحة")
        text=f"📝 *تفاصيل الواجب*\n━━━━━━━━━━━━━━━━━\n\n📌 *{escape_md(item_name(item))}*\n\n📚 *المادة:* {escape_md(item['course_name'])}\n\n📅 *موعد التسليم:*\n{format_date(d)}\n\n📊 *حالة التسليم:* {st}"
        if d and d < time.time() and st_raw!="submitted":
            text+=f"\n\n🔴 *انتهى موعد التسليم*"
        elif d:
            # كم باقي
            diff = d - time.time()
            if diff>0:
                days=int(diff//86400); hours=int((diff%86400)//3600)
                text+=f"\n\n⏳ *المتبقي:* {days} يوم و {hours} ساعة"
        btns=[]
        if item.get("cmid"): btns.append([B("🌐 فتح الواجب", url=f"{MOODLE}/mod/assign/view.php?id={int(item['cmid'])}")])
        btns.append([B("↩ العودة للواجبات", callback_data="assign")]); btns.append(back_button()); kb=K(btns)
        await query.edit_message_text(text, reply_markup=kb, parse_mode="Markdown"); return
    elif kind=="quizzes":
        quizzes=await load(kind, lambda: api.quizzes(uid))
        def fmt(item):
            now=time.time(); op=item.get("timeopen",0); cl=item.get("timeclose",0)
            st="🔴 انتهى الموعد" if cl and cl<now else ("🟡 لم يبدأ الموعد" if op and op>now else "🟢 ضمن الموعد المحدد")
            line=f"*{escape_md(item_name(item))}*\n   📚 *المادة:* {escape_md(item['course_name'])}\n   🟢 *الفتح:* {format_date(op)}\n   🔴 *الإغلاق:* {format_date(cl)}\n   {st}"
            cmid=item.get("coursemodule"); btn=B("⏱ "+escape_md(item_name(item))[:42], url=f"{MOODLE}/mod/quiz/view.php?id={int(cmid)}") if cmid else None
            return line,btn
        text,kb=paginate(quizzes, page, kind, "⏱ اختباراتي", fmt)
    elif kind.startswith("g_"):
        cid=int(kind[2:]); courses=await asyncio.to_thread(api.courses, uid)
        if cid not in {c["id"] for c in courses}: raise MoodleError("المادة غير متاحة لحسابك.")
        grades=await load(kind, lambda: api.grades(cid, uid))
        def fmt(item):
            return (f"*{escape_md(item.get('itemname') or 'المجموع')}*\n   📊 *العلامة:* {escape_md(item.get('gradeformatted') or '—')} / {escape_md(item.get('grademaxformatted') or '—')}", None)
        text,kb=paginate(grades, page, kind, "📊 علاماتي", fmt)
    elif kind=="calendar":
        events,errors=await load(kind, lambda: get_events(api, uid)); events=[e for e in events if e["deadline"]>=time.time()]
        def fmt(item): return (f"*{escape_md(item['type'])}:* {escape_md(item['name'])}\n   📚 *المادة:* {escape_md(item['course'])}\n   📅 *الموعد:* {format_date(item['deadline'])}", None)
        text,kb=paginate(events, page, kind, "📅 المواعيد القادمة", fmt)
        if errors: text+="\n⚠️ تعذر جلب: "+"، ".join(errors)
    else: text,kb=main_menu(user)
    await query.edit_message_text(text[:4000], reply_markup=kb, parse_mode="Markdown")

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
                    await context.bot.send_message(chat_id=tg_id, text=f"🔔 *تذكير من Azhar Plus*\n━━━━━━━━━━━━━━━━━\n\n📌 *{escape_md(ev['type'])}*\n\n📝 {escape_md(ev['name'])}\n\n📚 *المادة:* {escape_md(ev['course'])}\n\n📅 *الموعد:* {format_date(d)}", reply_markup=K([[B("🌐 فتح Moodle", url=MOODLE)]]), parse_mode="Markdown")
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
