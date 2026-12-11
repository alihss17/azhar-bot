import os, time, asyncio, logging, hashlib, requests, threading, re, html
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
from cryptography.fernet import Fernet
from flask import Flask
from waitress import serve
import psycopg2
from psycopg2.extras import RealDictCursor
from telegram import Update
from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram.ext import ApplicationBuilder, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

TOKEN = os.environ.get("TOKEN")
MOODLE = "https://moodle.alazhar.edu.ps"
DATABASE_URL = os.environ.get("DATABASE_URL")
FERNET_KEY = os.environ.get("FERNET_KEY")
TZ = ZoneInfo("Asia/Gaza")
PAGE_SIZE = 6
app_web = Flask(__name__)
crypto = None
locks = {}

@contextmanager
def database():
    conn = psycopg2.connect(DATABASE_URL, sslmode="require", cursor_factory=RealDictCursor)
    try:
        with conn:
            with conn.cursor() as cur:
                yield cur
    finally:
        conn.close()

def init_database():
    with database() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (telegram_id BIGINT PRIMARY KEY, moodle_id BIGINT NOT NULL, fullname TEXT NOT NULL, token BYTEA NOT NULL, notifications INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS reminders (telegram_id BIGINT, event_id TEXT, deadline BIGINT, PRIMARY KEY (telegram_id, event_id, deadline));
            CREATE TABLE IF NOT EXISTS seen_lectures (telegram_id BIGINT, course_id BIGINT, module_url TEXT, PRIMARY KEY (telegram_id, course_id, module_url));
            CREATE TABLE IF NOT EXISTS notifications_history (id BIGSERIAL PRIMARY KEY, telegram_id BIGINT, title TEXT, body TEXT, created_at BIGINT);
        """)

def get_user(tg_id):
    with database() as cur:
        cur.execute("SELECT * FROM users WHERE telegram_id=%s", (tg_id,))
        row = cur.fetchone()
    if not row: return None
    user = dict(row)
    try: user["token"] = crypto.decrypt(bytes(user["token"])).decode()
    except: return None
    return user

def save_user_direct(tg_id, uid, fullname, cookie):
    with database() as cur:
        cur.execute("DELETE FROM reminders WHERE telegram_id=%s", (tg_id,))
        cur.execute("INSERT INTO users VALUES (%s,%s,%s,%s,1) ON CONFLICT (telegram_id) DO UPDATE SET moodle_id=EXCLUDED.moodle_id, fullname=EXCLUDED.fullname, token=EXCLUDED.token", (tg_id, uid, fullname, psycopg2.Binary(crypto.encrypt(cookie.encode()))))

def unlink_user(tg_id):
    with database() as cur:
        for t in ("users","reminders","seen_lectures","notifications_history"):
            cur.execute(f"DELETE FROM {t} WHERE telegram_id=%s", (tg_id,))
def set_notifications(tg_id, enabled):
    with database() as cur: cur.execute("UPDATE users SET notifications=%s WHERE telegram_id=%s", (int(enabled), tg_id))
def get_subscribers():
    with database() as cur:
        cur.execute("SELECT telegram_id FROM users WHERE notifications=1")
        return [r["telegram_id"] for r in cur.fetchall()]
def reminder_sent(tg_id, event_id, deadline):
    with database() as cur:
        cur.execute("SELECT 1 FROM reminders WHERE telegram_id=%s AND event_id=%s AND deadline=%s", (tg_id, event_id, deadline))
        return cur.fetchone() is not None
def save_reminder(tg_id, event_id, deadline):
    with database() as cur: cur.execute("INSERT INTO reminders VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (tg_id, event_id, deadline))
def is_lecture_seen(tg_id, course_id, url):
    with database() as cur:
        cur.execute("SELECT 1 FROM seen_lectures WHERE telegram_id=%s AND course_id=%s AND module_url=%s", (tg_id, course_id, url))
        return cur.fetchone() is not None
def save_lecture_seen(tg_id, course_id, url):
    with database() as cur: cur.execute("INSERT INTO seen_lectures VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (tg_id, course_id, url))
def save_notification(tg_id, title, body):
    with database() as cur:
        cur.execute("INSERT INTO notifications_history (telegram_id, title, body, created_at) VALUES (%s,%s,%s,%s)", (tg_id, title, body, int(time.time())))
        cur.execute("DELETE FROM notifications_history WHERE telegram_id=%s AND id NOT IN (SELECT id FROM notifications_history WHERE telegram_id=%s ORDER BY id DESC LIMIT 20)", (tg_id, tg_id))
def get_last_notifications(tg_id, limit=5):
    with database() as cur:
        cur.execute("SELECT * FROM notifications_history WHERE telegram_id=%s ORDER BY id DESC LIMIT %s", (tg_id, limit))
        return [dict(r) for r in cur.fetchall()]

class MoodleError(Exception): pass
class SessionExpiredError(MoodleError): pass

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
        except Exception as e:
            logging.warning(f"Login connection error: {e}")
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
        except Exception as e: logging.warning(f"Profile fetch error: {e}")
        cookie_str = "; ".join([f"{k}={v}" for k,v in s.cookies.get_dict().items()])
        return cookie_str, uid, fullname
    def _check_session(self, html_text):
        if 'name="username"' in html_text and 'name="password"' in html_text and 'logintoken' in html_text:
            raise SessionExpiredError("انتهت الجلسة.")
        if "You are not logged in" in html_text and 'name="username"' in html_text:
            raise SessionExpiredError("انتهت الجلسة.")
    def get_sesskey(self):
        if self._sesskey and time.time() - self._sesskey_time < 600:
            return self._sesskey
        s = make_session(self.cookie)
        r = s.get(MOODLE + "/my/", timeout=20)
        self._check_session(r.text)
        m = re.search(r'"sesskey":"([^"]+)"', r.text)
        if not m:
            if 'name="username"' in r.text:
                raise SessionExpiredError("انتهت الجلسة.")
            raise MoodleError("تعذر جلب البيانات من مودل، حاول تاني.")
        self._sesskey = m.group(1); self._sesskey_time = time.time()
        return self._sesskey
    def ajax(self, function, **params):
        sesskey = self.get_sesskey()
        s = make_session(self.cookie)
        payload = [{"index":0,"methodname":function,"args":params}]
        r = s.post(f"{MOODLE}/lib/ajax/service.php?sesskey={sesskey}&info={function}", json=payload, timeout=25)
        if "/login/index.php" in r.url: raise SessionExpiredError("انتهت الجلسة.")
        try: j = r.json()
        except: raise MoodleError("تعذر جلب البيانات من مودل.")
        if not j or "data" not in j[0]:
            if j and j[0].get("error"):
                err = str(j[0].get("error","")).lower()
                if "auth" in err or "login" in err or "session" in err:
                    raise SessionExpiredError("انتهت الجلسة.")
                raise MoodleError("تعذر جلب البيانات من مودل.")
            raise MoodleError("ajax_fail")
        return j[0]["data"]
    def courses(self, uid):
        try:
            data = self.ajax("core_course_get_enrolled_courses_by_timeline_classification", offset=0, limit=100, classification="all", sort="fullname", customfieldname="", customfieldvalue="")
            courses=[]
            for c in data.get("courses", []):
                if c.get("id")==1: continue
                courses.append({"id": c["id"], "fullname": clean_text(c.get("fullname","")), "shortname": c.get("shortname",""), "visible": 1})
            return courses
        except SessionExpiredError: raise
        except Exception as e: logging.warning(f"courses ajax failed: {e}")
        s = make_session(self.cookie)
        r = s.get(MOODLE + "/my/", timeout=20)
        self._check_session(r.text)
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
                out=[]
                for sec in data:
                    mods=[]
                    for mod in sec.get("modules", []):
                        if not mod.get("visible",1): continue
                        filename=""; mimetype=""; fileurl=""; real_time=mod.get("timemodified",0)
                        # الوقت الحقيقي من الملف نفسه، مش من الموديول، لأنه أدق
                        for cnt in mod.get("contents", []) or []:
                            if cnt.get("filename"):
                                filename=cnt.get("filename",""); mimetype=cnt.get("mimetype",""); fileurl=cnt.get("fileurl","")
                                # timemodified تبع الملف هو وقت الرفع الحقيقي
                                if cnt.get("timemodified"):
                                    real_time = cnt.get("timemodified")
                                break
                        mods.append({"id": mod.get("id",0), "name": clean_text(mod.get("name","")), "modname": mod.get("modname",""), "url": mod.get("url",""), "visible":1, "uservisible": True, "description": clean_text(mod.get("description",""))[:300], "timemodified": real_time, "filename": filename, "mimetype": mimetype, "fileurl": fileurl})
                    out.append({"id": sec.get("id",0), "name": clean_text(sec.get("name","")), "visible":1, "uservisible":True, "modules": mods})
                return out
        except SessionExpiredError: raise
        except Exception as e: logging.warning(f"content ajax failed course {course_id}: {e}")
        s = make_session(self.cookie)
        r = s.get(f"{MOODLE}/course/view.php?id={course_id}", timeout=20)
        self._check_session(r.text)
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
            elif "/label/" in url: modname="label"
            elif "/book/" in url: modname="book"
            else: modname="resource"
            # في الـ HTML ما في وقت، بنخليه 0 عشان ما نكذب ونقول اليوم
            mods.append({"id": abs(hash(url)) % 1000000, "name": name, "modname": modname, "url": url if url.startswith("http") else MOODLE+url, "visible":1, "uservisible": True, "description": "", "timemodified": 0, "filename": name, "mimetype": "", "fileurl": ""})
        seen=set(); uniq=[]
        for mm in mods:
            if mm["url"] not in seen:
                seen.add(mm["url"]); uniq.append(mm)
        return [{"id":0,"name":"المحتوى","visible":1,"uservisible":True,"modules":uniq}]
    def get_assign_details_from_page(self, cmid):
        s = make_session(self.cookie)
        try:
            r = s.get(f"{MOODLE}/mod/assign/view.php?id={cmid}", timeout=15)
            self._check_session(r.text)
            txt = r.text
            duedate = 0
            m = re.search(r'Due date</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
            if m:
                raw = clean_text(m.group(1))
                for fmt in ("%A, %d %B %Y, %I:%M %p", "%d %B %Y, %I:%M %p", "%d/%m/%Y", "%Y-%m-%d"):
                    try:
                        dt = datetime.strptime(raw, fmt).replace(tzinfo=TZ)
                        duedate = int(dt.timestamp())
                        break
                    except: pass
                if duedate==0:
                    m2 = re.search(r'(\d{2})/(\d{2})/(\d{4})', raw)
                    if m2:
                        try:
                            dt = datetime(int(m2.group(3)), int(m2.group(2)), int(m2.group(1)), tzinfo=TZ)
                            duedate = int(dt.timestamp())
                        except: pass
            if duedate==0:
                m3 = re.search(r'duedate[^0-9]{0,20}(\d{10})', txt)
                if m3: duedate = int(m3.group(1))
            status = "new"
            if "Submitted for grading" in txt: status = "submitted"
            elif "Submission status" in txt and "Draft" in txt: status = "draft"
            if "Submission status" in txt:
                mst = re.search(r'Submission status</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
                if mst:
                    stxt = clean_text(mst.group(1)).lower()
                    if "submitted" in stxt or "تم التسليم" in stxt: status = "submitted"
                    elif "draft" in stxt or "مسودة" in stxt: status = "draft"
                    elif "no submission" in stxt or "no attempt" in stxt or "لم يتم" in stxt: status = "new"
            return duedate, status
        except SessionExpiredError: raise
        except Exception as e: logging.warning(f"assign details error {cmid}: {e}"); return 0, "new"
    def assignments(self, uid):
        courses = self.courses(uid)
        if not courses: return []
        s = make_session(self.cookie)
        all_assigns=[]
        for c in courses:
            cid = c["id"]; cname = c.get("fullname","مادة")
            found_here=[]
            try:
                rc = s.get(f"{MOODLE}/course/view.php?id={cid}", timeout=20)
                self._check_session(rc.text)
                for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>.*?(?:<span[^>]*class="instancename"[^>]*>(.*?)</span>|>([^<]{3,120})</a>)', rc.text, re.DOTALL):
                    aname=clean_text(m.group(2) or m.group(3) or "")
                    if len(aname)<3: continue
                    cmid=int(m.group(1))
                    if any(x["cmid"]==cmid for x in found_here): continue
                    found_here.append({"id": cmid, "name": aname, "fullname": aname, "course_name": cname, "course": cid, "cmid": cmid, "duedate": 0, "status": "new", "visible":1})
            except SessionExpiredError: raise
            except Exception as e: logging.warning(f"assignments course {cid} error: {e}")
            if not found_here:
                try:
                    r = s.get(f"{MOODLE}/mod/assign/index.php?id={cid}", timeout=20)
                    self._check_session(r.text)
                    for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', r.text, re.DOTALL):
                        aname=clean_text(m.group(2))
                        if len(aname)<3: continue
                        cmid=int(m.group(1))
                        if any(x["cmid"]==cmid for x in found_here): continue
                        found_here.append({"id": cmid, "name": aname, "fullname": aname, "course_name": cname, "course": cid, "cmid": cmid, "duedate": 0, "status": "new", "visible":1})
                except SessionExpiredError: raise
                except Exception as e: logging.warning(f"assign index {cid} error: {e}")
            all_assigns.extend(found_here)
        seen=set(); uniq=[]
        for a in all_assigns:
            if a["cmid"] not in seen:
                seen.add(a["cmid"]); uniq.append(a)
        for a in uniq:
            duedate, status = self.get_assign_details_from_page(a["cmid"])
            a["duedate"] = duedate
            a["status"] = status
        return uniq
    def submission(self, aid, uid):
        duedate, status = self.get_assign_details_from_page(aid)
        return status
    def quizzes_for_course(self, course_id):
        s = make_session(self.cookie)
        results=[]
        try:
            rc = s.get(f"{MOODLE}/course/view.php?id={course_id}", timeout=20)
            self._check_session(rc.text)
            for m in re.finditer(r'href="[^"]*mod/quiz/view\.php\?id=(\d+)[^"]*"[^>]*>.*?(?:<span[^>]*class="instancename"[^>]*>(.*?)</span>|>([^<]{3,120})</a>)', rc.text, re.DOTALL):
                qname=clean_text(m.group(2) or m.group(3) or "")
                if len(qname)<3: continue
                cmid=int(m.group(1))
                if any(x["coursemodule"]==cmid for x in results): continue
                results.append({"id": cmid, "name": qname, "fullname": qname, "course": course_id, "coursemodule": cmid, "timeopen": 0, "timeclose": 0, "timecreated": 0})
        except SessionExpiredError: raise
        except Exception as e: logging.warning(f"quizzes course {course_id} error: {e}")
        for q in results:
            try:
                rq = s.get(f"{MOODLE}/mod/quiz/view.php?id={q['coursemodule']}", timeout=15)
                self._check_session(rq.text)
                txt = rq.text
                m_open = re.search(r'Opens</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
                m_close = re.search(r'Closes</td>\s*<td[^>]*>(.*?)</td>', txt, re.DOTALL)
                for m_obj, key in [(m_open,"timeopen"),(m_close,"timeclose")]:
                    if m_obj:
                        raw=clean_text(m_obj.group(1))
                        mts=re.search(r'(\d{10})', raw)
                        if mts: q[key]=int(mts.group(1))
                        else:
                            mdate=re.search(r'(\d{2})/(\d{2})/(\d{4})', raw)
                            if mdate:
                                try:
                                    dt=datetime(int(mdate.group(3)), int(mdate.group(2)), int(mdate.group(1)), tzinfo=TZ)
                                    q[key]=int(dt.timestamp())
                                except: pass
                now=time.time()
                if q.get("timeclose") and q["timeclose"] < now: q["status"]="ended"
                elif q.get("timeopen") and q["timeopen"] > now: q["status"]="not_started"
                elif q.get("timeopen") and q.get("timeclose"): q["status"]="open"
                else: q["status"]="available"
            except SessionExpiredError: raise
            except Exception as e: logging.warning(f"quiz details {q.get('coursemodule')} error: {e}")
        return results
    def quizzes(self, uid):
        courses = self.courses(uid)
        all_q=[]
        for c in courses:
            qs=self.quizzes_for_course(c["id"])
            for q in qs: q["course_name"]=c.get("fullname","مادة")
            all_q.extend(qs)
        return all_q

@app_web.route("/")
def home(): return "Azhar Plus is Running!"

def cut(text, size=100): return str(text or "")[:size]
def item_name(item): return str(item.get("fullname") or item.get("name") or "بدون اسم")
def format_date(ts):
    if not ts: return "غير معروف"
    try: return datetime.fromtimestamp(int(ts), TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM","ص").replace("PM","م")
    except: return "غير معروف"
def user_lock(tg_id): return locks.setdefault(tg_id, asyncio.Lock())
def back_button(): return [B("🏠 القائمة الرئيسية", callback_data="home")]
def back_menu(): return K([back_button()])
def safe_url(url):
    if not url: return False
    p=urlsplit(url); return (p.scheme=="https" and p.hostname==urlsplit(MOODLE).hostname and not p.username and not p.password)
def cancel_kb(): return K([[B("❌ إلغاء", callback_data="cancel_link")]])
def session_expired_kb(): return K([[B("🔄 إعادة ربط الحساب", callback_data="relink")],[B("🏠 القائمة الرئيسية", callback_data="home")]])

# دالة جديدة: الرسالة تنزل لتحت آخر اشي
async def show(query, text, kb=None):
    try:
        await query.message.delete()
    except: pass
    try:
        await query.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")
    except:
        try: await query.message.reply_text(text, reply_markup=kb)
        except: pass

def get_mod_type(mod):
    modname = (mod.get("modname") or "").lower()
    filename = (mod.get("filename") or "").lower()
    name = (mod.get("name") or "").lower()
    url = (mod.get("url") or "").lower()
    mimetype = (mod.get("mimetype") or "").lower()
    if modname == "assign": return "assign"
    if modname == "quiz": return "quiz"
    if modname == "forum":
        if any(x in name for x in ["announcement", "إعلان", "إعلانات", "أخبار", "news", "عام", "announcements"]): return "announcement"
        return "forum"
    if modname == "label": return "post"
    if modname == "folder": return "folder"
    if "video" in mimetype: return "video"
    if filename.endswith((".mp4",".mov",".mkv",".webm",".avi",".m4v")): return "video"
    if name.endswith((".mp4",".mov",".mkv",".webm")): return "video"
    if any(x in url for x in ["youtube.com","youtu.be","vimeo.com",".mp4",".mov",".webm"]): return "video"
    if modname == "url" and any(x in url for x in ["youtube","youtu","vimeo","zoom","meet"]): return "video"
    if "pdf" in mimetype: return "pdf"
    if filename.endswith(".pdf") or name.endswith(".pdf"): return "pdf"
    if any(x in mimetype for x in ["word","powerpoint","presentation","spreadsheet","excel"]): return "file"
    if filename.endswith((".docx",".doc",".pptx",".ppt",".xlsx",".xls",".zip",".rar")): return "file"
    if modname == "resource": return "file"
    if modname == "page": return "lecture"
    if modname == "url": return "link"
    if modname == "book": return "lecture"
    if modname == "choice": return "post"
    return "lecture"

def get_mod_info(mod):
    t = get_mod_type(mod)
    mapping = {
        "assign": ("📝", "واجب", "هذا واجب، اضغط لفتحه وتسليمه."),
        "quiz": ("⏱", "اختبار", "هذا اختبار، اضغط لفتحه."),
        "announcement": ("📢", "إعلان", "هذا إعلان من الدكتور، اضغط لقراءته."),
        "forum": ("💬", "منتدى", "هذا منتدى نقاش للمادة."),
        "post": ("📌", "منشور", "هذا منشور من الدكتور."),
        "folder": ("📁", "مجلد ملفات", "هذا مجلد فيه عدة ملفات."),
        "video": ("🎥", "فيديو توضيحي", "هذه محاضرة فيديو، اضغط لمشاهدتها."),
        "pdf": ("📄", "ملف PDF", "اضغط لفتح الملف وتحميله."),
        "file": ("📎", "ملف", "اضغط لفتح الملف وتحميله."),
        "lecture": ("📖", "محاضرة", "هذه محاضرة شرح، اضغط لفتحها."),
        "link": ("🔗", "رابط", "هذا رابط خارجي."),
    }
    return mapping.get(t, ("📚", "محتوى", "اضغط لفتح المحتوى"))

def is_pdf_mod(mod): return get_mod_type(mod) == "pdf"
def is_video_mod(mod): return get_mod_type(mod) == "video"
def is_file_mod(mod): return get_mod_type(mod) in ("pdf","file","folder")
def is_lecture_mod(mod): return get_mod_type(mod) in ("lecture","link","post","video")
def is_announcement_mod(mod): return get_mod_type(mod) in ("announcement","forum","post")

def main_menu(user):
    if not user:
        text=("🎓 *أهلاً بك في Azhar Plus*\n━━━━━━━━━━━━━━━━━\n\n*مساعدك الجامعي لمتابعة منصة مودل*\n*جامعة الأزهر - غزة*\n\nأهلاً فيك، هاد البوت معمول عشان يسهل عليك متابعة جامعتك من غير ما تضل فاتح المودل كل شوي\n\n*شو بيقدر يعملك؟*\n\n📚 *موادي*\nتابع موادك كلها، وافتح أي مادة وشوف:\n   • 📄 الملفات لحال - ملفات PDF\n   • 🎥 المحاضرات لحال - الباقي كله\n   • 📢 الإعلانات لحال\n\n📝 *واجباتي*\nتابع كل واجباتك، وشوف موعد التسليم، وحالة التسليم، وكم باقي عليه\n\n⏱ *اختباراتي*\nاختار المادة وشوف اختباراتها، موعد إضافتها، موعد الفتح، موعد الانتهاء، وحالتها\n\n📅 *المواعيد*\nكل المواعيد القادمة بمكان واحد، واجبات واختبارات\n\n🔔 *الإشعارات*\nمفعلة تلقائياً، أول ما الدكتور ينزل محاضرة جديدة أو يقرب موعد واجب، بيوصلك إشعار، وبتضغط عليه بيوديك على نفس المادة\n\nاربط حسابك للبدء 👇\n\nخدمة طلابية غير رسمية\n👨‍💻 صنع بواسطة *علي شبير*")
        return text, K([[B("🔗 ربط حسابي", callback_data="link")],[B("❓ طريقة الربط", callback_data="help")]])
    text=(f"🎓 *أهلاً وسهلاً بك، {escape_md(user['fullname'])}*\n━━━━━━━━━━━━━━━━━\n*AZHAR PLUS*\n\n✅ *حسابك الجامعي مرتبط بنجاح*\n\n*شو بتقدر تعمل هلقيت؟*\n\n📚 *موادي* - افتح موادك، واختار أي مادة وشوف الملفات لحال والمحاضرات لحال والإعلانات لحال\n\n📝 *واجباتي* - شوف كل واجباتك من كل المواد، موعد التسليم، وحالة التسليم\n\n⏱ *اختباراتي* - اختار المادة وشوف إذا إلها اختبارات ولا لأ، وموعدها وحالتها\n\n📅 *المواعيد* - كل المواعيد القادمة عندك بمكان واحد\n\n🔔 *الإشعارات* - مفعلة عندك، أول ما تنزل محاضرة جديدة بيوصلك إشعار وبتضغط عليه بيوديك على نفس المادة\n\n🌐 *منصة Moodle* - افتح موقع الجامعة مباشرة\n\n🔄 *إعادة ربط الحساب* - اذا مودل سجل خروجك بعد مدة، اربط من جديد من هون\n\n🔓 *فك الربط* - إذا بدك تفك حسابك بأي وقت\n\n*ماذا تريد أن تتابع اليوم؟* 👇")
    return text, K([[B("📚 موادي", callback_data="courses"), B("📝 واجباتي", callback_data="assign")],[B("⏱ اختباراتي", callback_data="quizzes")],[B("📅 المواعيد", callback_data="calendar"), B("🔔 الإشعارات", callback_data="settings")],[B("🌐 منصة Moodle", url=MOODLE)],[B("🔄 إعادة ربط الحساب", callback_data="relink")],[B("🔓 فك الربط", callback_data="unlink")]])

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
            if d: events.append({"id":f"assign_{item['id']}","name":item_name(item),"course":item["course_name"],"deadline":d,"type":"تسليم واجب","assign_id":item["id"],"course_id":item.get("course")})
    except SessionExpiredError: raise
    except MoodleError: errors.append("الواجبات")
    try:
        for item in api.quizzes(uid):
            for f,l in (("timeopen","فتح اختبار"),("timeclose","إغلاق اختبار")):
                d=item.get(f,0)
                if d: events.append({"id":f"quiz_{item['id']}_{f}","name":item_name(item),"course":item.get("course_name","مادة"),"deadline":d,"type":l,"course_id":item.get("course")})
    except SessionExpiredError: raise
    except MoodleError: errors.append("الاختبارات")
    return sorted(events, key=lambda x: x["deadline"]), errors

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id=update.effective_user.id
    try:
        user=await asyncio.to_thread(get_user, tg_id)
        text,kb=main_menu(user)
        await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown")
    except Exception as e: logging.warning(f"start error {tg_id}: {e}"); await update.message.reply_text("⚠️ تعذر قراءة بيانات حسابك.")

async def edit_prompt(context, chat_id, prompt_id, text, kb=None):
    if prompt_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=text, reply_markup=kb, parse_mode="Markdown")
            return True
        except Exception:
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=text, reply_markup=kb)
                return True
            except Exception as e: logging.warning(f"edit_prompt error: {e}")
    return False

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id=update.effective_user.id
    chat_id=update.message.chat_id
    text=update.message.text.strip() if update.message.text else ""
    step=context.user_data.get("step")
    prompt_id=context.user_data.get("prompt_id")
    if step=="wait_username":
        context.user_data["username"]=text; context.user_data["step"]="wait_password"
        try: await context.bot.delete_message(chat_id=chat_id, message_id=update.message.message_id)
        except Exception: pass
        ok=await edit_prompt(context, chat_id, prompt_id, f"🔗 *ربط حسابي*\n\n*الرقم الجامعي:* `{escape_md(text)}` ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل\n\n⚠️ *ملاحظة:* بعد ما تبعت كلمة السر، احذفها بايدك من الشات، لأن البوت ما بيقدر يحذف رسائلك.", cancel_kb())
        if not ok:
            msg=await update.message.reply_text("🔗 *ربط حسابي*\n\nهلأ ابعت *كلمة السر*.", reply_markup=cancel_kb(), parse_mode="Markdown")
            context.user_data["prompt_id"]=msg.message_id
        return
    if step=="wait_password":
        username=context.user_data.get("username"); password=text
        msg_id = update.message.message_id
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id)
            deleted = True
        except Exception as e:
            logging.warning(f"Cannot delete password msg: {e}")
            deleted = False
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
            try: await context.bot.delete_message(chat_id=chat_id, message_id=prompt_id)
            except Exception: pass
            welcome = f"🎓 *أهلاً وسهلاً بك، {escape_md(fullname)}*\n━━━━━━━━━━━━━━━━━\n\n✅ *تم ربط حسابك بنجاح!*\n\n"
            if not deleted:
                welcome += "⚠️ *مهم جداً:*\nاضغط مطولاً على رسالة كلمة السر اللي بعتها، واعمل *حذف للجميع*، لأن البوت ما بيقدر يحذف رسائلك.\n\n🔒 *نصيحة:* غير كلمة السر تبعت مودل هلقيت من موقع الجامعة، هيك بتكون في الأمان 100%.\n\n"
            welcome += "*ماذا تريد أن تتابع اليوم؟* 👇"
            await context.bot.send_message(chat_id=chat_id, text=welcome, reply_markup=main_menu({"fullname":fullname})[1], parse_mode="Markdown")
        except MoodleError as e:
            password=None; context.user_data["step"]="wait_password"
            await edit_prompt(context, chat_id, prompt_id, f"❌ *ما زبط*\n\n*السبب:* {escape_md(str(e))}\n\n⚠️ احذف رسالة كلمة السر اللي بعتها بايدك، وبعدين ابعت *كلمة السر* تاني.", cancel_kb())
        except Exception as e:
            logging.warning(f"login error {tg_id}: {e}")
            await edit_prompt(context, chat_id, prompt_id, "⚠️ حدث خطأ، حاول تاني.", cancel_kb())
        return
    await update.message.reply_text("استخدم /start لفتح القائمة الرئيسية.\n\n🔒 لا ترسل كلمة مرورك إلا لما البوت يطلبها منك.")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query=update.callback_query
    if not update.effective_chat or update.effective_chat.type!="private":
        await query.answer("استخدم البوت في محادثة خاصة.", show_alert=True); return
    await query.answer()
    tg_id=update.effective_user.id
    lock = user_lock(tg_id)
    try:
        await asyncio.wait_for(lock.acquire(), timeout=3)
    except asyncio.TimeoutError:
        try: await show(query, "⏳ البوت مشغول شوي، اضغط تاني بعد ثانية.", back_menu())
        except: pass
        return
    try:
        await dispatch(query, context, tg_id)
    except SessionExpiredError:
        try: await show(query, "⚠️ *انتهت جلسة مودل*\n━━━━━━━━━━━━━━━━━\n\nمنصة مودل عملت *تسجيل خروج تلقائي* بعد مدة، هاد اشي طبيعي من الجامعة عشان الأمان، مش مشكلة من البوت.\n\nاضغط تحت عشان ترجع تربط حسابك من جديد، بياخد منك 10 ثواني بس 👇", session_expired_kb())
        except Exception as e: logging.warning(f"session expired edit error: {e}")
    except MoodleError as e:
        try: await show(query, f"⚠️ {e}", back_menu())
        except Exception as e2: logging.warning(f"moodle error edit: {e2}")
    except Exception as e:
        logging.warning(f"button_handler error {tg_id}: {e}")
        try: await show(query, "⚠️ حدث خطأ غير متوقع.\nحاول مرة أخرى.", back_menu())
        except Exception: pass
    finally:
        try: lock.release()
        except: pass

async def download_file(query, context, tg_id, cid, mod_id):
    user = await asyncio.to_thread(get_user, tg_id)
    if not user:
        await show(query, "⚠️ اربط حسابك أولاً.", back_menu()); return
    mods_cache = context.user_data.get(f"mods_{cid}", [])
    if not mods_cache:
        api_tmp = Moodle(user["token"])
        try:
            sections = await asyncio.to_thread(api_tmp.content, cid)
            for sec in sections:
                for mod in sec.get("modules", []):
                    mods_cache.append({**mod, "section": sec.get("name","")})
            context.user_data[f"mods_{cid}"]=mods_cache
        except SessionExpiredError: raise
    mod = next((m for m in mods_cache if m.get("id")==mod_id), None)
    if not mod or not mod.get("url"):
        await show(query, "⚠️ ما لقيت رابط الملف.", back_menu()); return
    await show(query, "⏳ *جاري تنزيل الملف...*\n\nاستنى شوي، حسب حجم الملف.", None)
    try:
        s = make_session(user["token"])
        dl_url = mod.get("fileurl") or mod.get("url")
        r = await asyncio.to_thread(lambda: s.get(dl_url, timeout=60, allow_redirects=True))
        ct = r.headers.get("content-type","").lower()
        if "text/html" in ct or len(r.content) < 500:
            r2 = await asyncio.to_thread(lambda: s.get(mod["url"], timeout=60, allow_redirects=True))
            if len(r2.content) > len(r.content):
                r = r2; ct = r2.headers.get("content-type","").lower()
        if "login" in r.url or ("text/html" in ct and len(r.content) < 2000):
            raise SessionExpiredError("انتهت الجلسة.")
        filename = mod.get("filename") or mod.get("name","file")
        filename = re.sub(r'[\\/*?:"<>|]', '', str(filename))[:80].strip()
        if not filename: filename = "file"
        if "." not in filename:
            if "pdf" in ct: filename += ".pdf"
            elif "word" in ct: filename += ".docx"
            elif "powerpoint" in ct or "presentation" in ct: filename += ".pptx"
            elif "excel" in ct or "spreadsheet" in ct: filename += ".xlsx"
            elif "zip" in ct: filename += ".zip"
            else: filename += ".pdf"
        if len(r.content) > 48*1024*1024:
            await context.bot.send_message(chat_id=tg_id, text=f"⚠️ الملف كبير كتير ({len(r.content)//1024//1024}MB)، تليجرام ما بيقبل أكتر من 50MB.\n\nافتحه من المتصفح.", reply_markup=K([[B("🌐 فتح من المتصفح", url=mod["url"])], back_button()]))
            return
        await context.bot.send_document(chat_id=tg_id, document=r.content, filename=filename, caption=f"📄 *{escape_md(mod.get('name',''))}*\n\n📁 {escape_md(mod.get('section',''))}\n\n📅 وقت النزول: {format_date(mod.get('timemodified'))}", parse_mode="Markdown")
        await context.bot.send_message(chat_id=tg_id, text=f"✅ *تم تنزيل الملف*\n\n📄 {escape_md(mod.get('name',''))}\n\nبعتلك اياه فوق 👆", reply_markup=K([[B("↩ العودة", callback_data=f"file_{cid}_{mod_id}")], back_button()]), parse_mode="Markdown")
    except SessionExpiredError:
        raise
    except Exception as e:
        logging.warning(f"download error: {e}")
        await context.bot.send_message(chat_id=tg_id, text="⚠️ ما قدرت أنزل الملف، ممكن حجمه كبير أو الرابط خربان.\n\nجرب افتحه من الرابط مباشرة.", reply_markup=K([[B("🌐 فتح من المتصفح", url=mod["url"])], back_button()]))

async def dispatch(query, context, tg_id):
    data=query.data; user=await asyncio.to_thread(get_user, tg_id)
    if data=="home":
        context.user_data.pop("step",None); context.user_data.pop("prompt_id",None)
        text,kb=main_menu(user); await show(query, text, kb); return
    if data=="cancel_link":
        context.user_data.clear(); text,kb=main_menu(user); await show(query, text, kb); return
    if data=="help":
        await show(query, "❓ *طريقة ربط الحساب*\n━━━━━━━━━━━━━━━━━\n\n1️⃣ اضغط *ربط حسابي*\n2️⃣ ابعت *الرقم الجامعي*\n3️⃣ ابعت *كلمة السر*\n\n⚠️ بعد ما تبعت كلمة السر، احذفها بايدك من الشات، لأن البوت ما بيقدر يحذف رسائلك.\n\n🔒 نصيحة: غير كلمة السر بعد الربط من موقع الجامعة.\n\nℹ️ *ملاحظة:* مودل بيعمل تسجيل خروج تلقائي بعد مدة، فاذا طلب منك تربط من جديد، هاد طبيعي.", K([[B("🌐 فتح Moodle", url=MOODLE)], back_button()])); return
    if data=="link":
        if user:
            await show(query, "✅ حسابك مرتبط بالفعل.\n\nاذا مودل سجل خروجك، اضغط *إعادة ربط الحساب*.", K([[B("🔄 إعادة ربط الحساب", callback_data="relink")], back_button()])); return
        context.user_data["step"]="wait_username"
        context.user_data["prompt_id"]=query.message.message_id
        await show(query, "🔗 *ربط حسابي*\n\nابعت *الرقم الجامعي* تبعك", cancel_kb()); return
    if data=="relink":
        context.user_data["step"]="wait_username"
        context.user_data["prompt_id"]=query.message.message_id
        await show(query, "🔄 *إعادة ربط الحساب*\n━━━━━━━━━━━━━━━━━\n\nℹ️ *ليش طلبت منك تربط من جديد؟*\n\nمنصة مودل بتعمل *تسجيل خروج تلقائي* بعد مدة من التسجيل، عشان الأمان.\nهاد اشي طبيعي من الجامعة، مش مشكلة من البوت.\n\nكل ما تخلص الجلسة، رح نطلب منك تربط من جديد، وبتضل بياناتك محفوظة.\n\nابعت *الرقم الجامعي* تبعك 👇", cancel_kb()); return
    if not user:
        text,kb=main_menu(None); await show(query, text, kb); return
    if data=="unlink":
        await show(query, "⚠️ *تأكيد فك الربط*\n━━━━━━━━━━━━━━━━━\n\nهل أنت متأكد أنك تريد فك ربط حسابك؟\n\nسيتم حذف بيانات الربط.", K([[B("✅ نعم، فك الربط", callback_data="confirm_unlink")],[B("❌ إلغاء", callback_data="home")]])); return
    if data=="confirm_unlink":
        await asyncio.to_thread(unlink_user, tg_id); context.user_data.clear()
        await context.bot.send_message(chat_id=tg_id, text="✅ *تم فك الربط بنجاح.*", parse_mode="Markdown")
        await asyncio.sleep(1)
        text,kb=main_menu(None)
        await context.bot.send_message(chat_id=tg_id, text=text, reply_markup=kb, parse_mode="Markdown")
        return
    if data in ("settings","notify_on","notify_off"):
        if data!="settings":
            en=data=="notify_on"; await asyncio.to_thread(set_notifications, tg_id, en); user["notifications"]=int(en)
        en=bool(user["notifications"]); st="مفعلة ✅" if en else "متوقفة 🔕"
        last = await asyncio.to_thread(get_last_notifications, tg_id, 5)
        text = f"🔔 *إعدادات الإشعارات*\n━━━━━━━━━━━━━━━━━\n\n*الحالة:* {st}\n\nسيتم تذكيرك بالمواعيد التالية:\n\n📖 محاضرة جديدة\n🎥 فيديو جديد\n📢 إعلان جديد\n📝 تسليم الواجبات\n⏱ فتح الاختبارات\n📅 إغلاق الاختبارات\n\n❌ *ما بنبعت على ملفات PDF وملفات عادية*\n\n━━━━━━━━━━━━━━━━━\n\n*📩 آخر الإشعارات:*\n\n"
        if not last:
            text += "لا توجد إشعارات بعد.\nلما تنزل محاضرة جديدة أو يقرب موعد واجب، رح يوصلك هون."
        else:
            for n in last:
                d = format_date(n["created_at"])
                text += f"• *{escape_md(n['title'])}*\n  {escape_md(n['body'])[:120]}\n  📅 {d}\n\n"
        await show(query, text[:4000], K([[B("🔕 إيقاف الإشعارات" if en else "🔔 تفعيل الإشعارات", callback_data=("notify_off" if en else "notify_on"))], back_button()])); return
    api=Moodle(user["token"]); uid=user["moodle_id"]; page=0; refresh=True
    if data.startswith("p:"):
        _,kind,num=data.split(":"); page=int(num); refresh=False
    elif data.startswith("r:"): kind=data[2:]
    else: kind=data

    if data.startswith("dl_"):
        _, cid_str, mod_id_str = data.split("_")
        await download_file(query, context, tg_id, int(cid_str), int(mod_id_str))
        return

    if data.startswith("file_"):
        try:
            _, cid_str, mod_id_str = data.split("_")
            cid=int(cid_str); mod_id=int(mod_id_str)
            mods_cache = context.user_data.get(f"mods_{cid}", [])
            if not mods_cache:
                sections = await asyncio.to_thread(api.content, cid)
                mods_cache=[]
                for sec in sections:
                    for mod in sec.get("modules", []):
                        mods_cache.append({**mod, "section": sec.get("name","")})
                context.user_data[f"mods_{cid}"]=mods_cache
            last_type = context.user_data.get(f"last_type_{cid}", "all")
            mod = next((m for m in mods_cache if m.get("id")==mod_id), None)
            if not mod: mod = next((m for m in mods_cache if str(m.get("id"))==mod_id_str), None)
            if mod:
                icon, typ, extra = get_mod_info(mod)
                name = escape_md(mod.get("name","")); sec = escape_md(mod.get("section","")); url = mod.get("url",""); desc = escape_md(mod.get("description",""))
                text = f"{icon} *تفاصيل*\n━━━━━━━━━━━━━━━━━\n\n📌 *الاسم:* {name}\n\n📁 *القسم:* {sec}\n\n*النوع:* {icon} {typ}\n\n"
                if mod.get("timemodified"):
                    text += f"📅 *وقت النزول:*\n{format_date(mod.get('timemodified'))}\n\n"
                else:
                    text += f"📅 *وقت النزول:*\nغير معروف\n\n"
                if desc: text += f"📝 *الوصف:*\n{desc}\n\n"
                if get_mod_type(mod)=="video": text += f"🎥 *يوجد فيديو توضيحي لهذا المحتوى*\n\n"
                text += f"{extra}\n\n🔗 *الرابط:*\n{escape_md(url)}"
                btns=[]
                if safe_url(url): btns.append([B(f"{icon} فتح {typ}", url=url)])
                if get_mod_type(mod)=="video": btns.append([B("🎥 فتح الفيديو التوضيحي", url=url)])
                if get_mod_type(mod) in ("pdf","file","lecture","video","folder"):
                    btns.append([B("⬇️ تنزيل الملف", callback_data=f"dl_{cid}_{mod.get('id')}")])
                if last_type=="files": btns.append([B("↩ العودة للملفات", callback_data=f"files_{cid}")])
                elif last_type=="lect": btns.append([B("↩ العودة للمحاضرات", callback_data=f"lect_{cid}")])
                elif last_type=="videos": btns.append([B("↩ العودة للفيديوهات", callback_data=f"videos_{cid}")])
                elif last_type=="announce": btns.append([B("↩ العودة للإعلانات", callback_data=f"announce_{cid}")])
                elif last_type=="assign_course": btns.append([B("↩ العودة لواجبات المادة", callback_data=f"assign_course_{cid}")])
                else: btns.append([B("↩ العودة", callback_data=f"c_{cid}")])
                btns.append(back_button())
                await show(query, text, K(btns))
                return
        except SessionExpiredError: raise
        except Exception as e:
            logging.warning(f"file detail error {data}: {e}")
            await show(query, "⚠️ تعذر فتح تفاصيل الملف.", back_menu())
            return

    if data=="quizzes":
        courses = await asyncio.to_thread(api.courses, uid)
        def fmt(c): return (f"*{escape_md(item_name(c))}*\n   اضغط لعرض اختبارات المادة", B(escape_md(item_name(c))[:50], callback_data=f"qcourse_{c['id']}"))
        text,kb=paginate(courses, page, "quizzes", "⏱ اختباراتي - اختر المادة", fmt)
        await show(query, text, kb); return
    if data.startswith("qcourse_"):
        qcid=int(data.replace("qcourse_",""))
        courses = await asyncio.to_thread(api.courses, uid)
        cname = next((c.get("fullname","مادة") for c in courses if c["id"]==qcid), "مادة")
        quizzes = await asyncio.to_thread(api.quizzes_for_course, qcid)
        if not quizzes:
            await show(query, f"⏱ *اختبارات المادة*\n━━━━━━━━━━━━━━━━━\n\n📚 *المادة:* {escape_md(cname)}\n\nلا توجد اختبارات لهذه المادة حالياً.", K([[B("↩ العودة للمادة", callback_data=f"c_{qcid}")],[B("↩ العودة لاختباراتي", callback_data="quizzes")], back_button()])); return
        text=f"⏱ *اختبارات المادة* ({len(quizzes)})\n━━━━━━━━━━━━━━━━━\n\n📚 *المادة:* {escape_md(cname)}\n\n"
        btns=[]
        for i,q in enumerate(quizzes,1):
            qname=escape_md(q.get("name","")); st=q.get("status","available"); st_txt={"ended":"🔴 انتهى","not_started":"🟡 لم يبدأ","open":"🟢 شغال الآن","available":"⚪ متاح"}.get(st,"⚪ متاح")
            text+=f"{i}. *{qname}*\n   🟢 *الفتح:* {format_date(q.get('timeopen'))}\n   🔴 *الانتهاء:* {format_date(q.get('timeclose'))}\n   *الحالة:* {st_txt}\n\n"
            if q.get("coursemodule"): btns.append([B(f"⏱ {escape_md(q.get('name',''))[:45]}", url=f"{MOODLE}/mod/quiz/view.php?id={int(q['coursemodule'])}")])
        btns.append([B("↩ العودة للمادة", callback_data=f"c_{qcid}")])
        btns.append([B("↩ العودة لاختباراتي", callback_data="quizzes")])
        btns.append(back_button())
        await show(query, text[:4000], K(btns)); return

    await show(query, "⏳ جاري جلب البيانات من Moodle...", None)
    cache=context.user_data.setdefault("cache", {})
    if len(cache)>32: cache.clear()
    async def load(key, fn):
        k=f"{uid}:{key}"
        if refresh or k not in cache or time.monotonic()-cache[k][0]>120:
            res=await asyncio.to_thread(fn); cache[k]=(time.monotonic(), res)
        return cache[k][1]
    def get_mods(sections):
        mods=[]
        for sec in sections:
            if not sec.get("uservisible",True) or not sec.get("visible",1): continue
            for mod in sec.get("modules",[]):
                if not mod.get("visible",1) or not mod.get("uservisible",True): continue
                mods.append({**mod,"section":sec.get("name","")})
        return mods
    if kind in ("courses",):
        courses=await load("courses", lambda: api.courses(uid))
        def fmt(c): return (f"*{escape_md(item_name(c))}*", B(escape_md(item_name(c))[:50], callback_data=f"c_{c['id']}"))
        text,kb=paginate(courses, page, kind, "📚 موادي", fmt)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("c_"):
        cid=int(kind[2:])
        courses=await asyncio.to_thread(api.courses, uid)
        cinfo = next((c for c in courses if c["id"]==cid), None)
        cname = escape_md(cinfo.get("fullname","مادة")) if cinfo else "مادة"
        sections=await load(kind, lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        files=[m for m in mods if is_file_mod(m)]
        lects=[m for m in mods if is_lecture_mod(m)]
        assigns=[m for m in mods if get_mod_type(m)=="assign"]
        quizzes=[m for m in mods if get_mod_type(m)=="quiz"]
        videos=[m for m in mods if is_video_mod(m)]
        announces=[m for m in mods if is_announcement_mod(m)]
        text=f"📚 *{cname}*\n━━━━━━━━━━━━━━━━━\n\n*اختر ما تريد عرضه:*\n\n📄 *الملفات* ({len(files)})\nملفات PDF و وورد وباور بوينت\n\n🎥 *المحاضرات* ({len(lects)})\nصفحات شرح وروابط وفيديوهات\n\n📢 *الإعلانات* ({len(announces)})\nإعلانات ومنشورات الدكتور\n\n📝 *واجبات المادة* ({len(assigns)})\nواجبات هاي المادة بس\n\n⏱ *اختبارات المادة* ({len(quizzes)})\nاختبارات هاي المادة بس\n\n🎬 *الفيديوهات* ({len(videos)})\nفيديوهات توضيحية بس"
        kb=K([[B(f"📄 الملفات ({len(files)})", callback_data=f"files_{cid}")],[B(f"🎥 المحاضرات ({len(lects)})", callback_data=f"lect_{cid}")],[B(f"📢 الإعلانات ({len(announces)})", callback_data=f"announce_{cid}")],[B(f"📝 واجبات المادة ({len(assigns)})", callback_data=f"assign_course_{cid}")],[B(f"⏱ اختبارات المادة ({len(quizzes)})", callback_data=f"qcourse_{cid}")],[B(f"🎬 الفيديوهات ({len(videos)})", callback_data=f"videos_{cid}")],[B("↩ العودة لموادي", callback_data="courses")], back_button()])
        await context.bot.send_message(chat_id=tg_id, text=text, reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("announce_"):
        cid=int(kind.replace("announce_","")); context.user_data[f"last_type_{cid}"]="announce"
        sections=await load(f"c_{cid}", lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        items=[m for m in mods if is_announcement_mod(m)]
        max_page=max(0,(len(items)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=items[start:start+PAGE_SIZE]
        text=f"*📢 إعلانات المادة* ({len(items)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
        for pos, mod in enumerate(rows):
            icon, typ, _ = get_mod_info(mod)
            name=escape_md(mod.get("name","")); text+=f"{start+pos+1}. {icon} *{name}*\n   *النوع:* {typ}\n   📁 {escape_md(mod.get('section',''))}\n"
            if mod.get("timemodified"): text+=f"   📅 {format_date(mod.get('timemodified'))}\n"
            if mod.get("description"): text+=f"   📝 {escape_md(mod.get('description'))[:100]}\n"
            text+=f"\n"; buttons.append([B(f"{icon} {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{mod.get('id')}")])
        if not rows: text+="لا توجد إعلانات لهذه المادة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:announce_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:announce_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:announce_{cid}")]); buttons.append([B("↩ العودة", callback_data=f"c_{cid}")]); buttons.append(back_button()); kb=K(buttons)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("assign_course_"):
        cid=int(kind.replace("assign_course_","")); context.user_data[f"last_type_{cid}"]="assign_course"
        sections=await load(f"c_{cid}", lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        assigns=[m for m in mods if get_mod_type(m)=="assign"]
        max_page=max(0,(len(assigns)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=assigns[start:start+PAGE_SIZE]
        text=f"*📝 واجبات المادة* ({len(assigns)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
        for pos, mod in enumerate(rows):
            name=escape_md(mod.get("name","")); text+=f"{start+pos+1}. 📝 *{name}*\n   📁 {escape_md(mod.get('section',''))}\n\n"; buttons.append([B(f"📝 {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{mod.get('id')}")])
        if not rows: text+="لا توجد واجبات لهذه المادة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:assign_course_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:assign_course_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:assign_course_{cid}")]); buttons.append([B("↩ العودة", callback_data=f"c_{cid}")]); buttons.append(back_button()); kb=K(buttons)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("videos_"):
        cid=int(kind.replace("videos_","")); context.user_data[f"last_type_{cid}"]="videos"
        sections=await load(f"c_{cid}", lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        videos=[m for m in mods if is_video_mod(m)]
        max_page=max(0,(len(videos)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=videos[start:start+PAGE_SIZE]
        text=f"*🎬 الفيديوهات* ({len(videos)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
        for pos, mod in enumerate(rows):
            name=escape_md(mod.get("name","")); text+=f"{start+pos+1}. 🎥 *{name}*\n   📁 {escape_md(mod.get('section',''))}\n   🎥 *فيديو توضيحي*\n\n"; buttons.append([B(f"🎥 {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{mod.get('id')}")])
        if not rows: text+="لا توجد فيديوهات لهذه المادة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:videos_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:videos_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:videos_{cid}")]); buttons.append([B("↩ العودة", callback_data=f"c_{cid}")]); buttons.append(back_button()); kb=K(buttons)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("files_"):
        cid=int(kind.replace("files_","")); context.user_data[f"last_type_{cid}"]="files"
        sections=await load(f"c_{cid}", lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        files=[m for m in mods if is_file_mod(m)]
        max_page=max(0,(len(files)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=files[start:start+PAGE_SIZE]
        text=f"*📄 الملفات* ({len(files)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
        for pos, mod in enumerate(rows):
            icon, typ, _ = get_mod_info(mod)
            name=escape_md(mod.get("name","")); text+=f"{start+pos+1}. {icon} *{name}*\n   *النوع:* {typ}\n   📁 {escape_md(mod.get('section',''))}\n\n"; buttons.append([B(f"{icon} {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{mod.get('id')}")])
        if not rows: text+="لا توجد ملفات لهذه المادة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:files_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:files_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:files_{cid}")]); buttons.append([B("↩ العودة", callback_data=f"c_{cid}")]); buttons.append(back_button()); kb=K(buttons)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("lect_"):
        cid=int(kind.replace("lect_","")); context.user_data[f"last_type_{cid}"]="lect"
        sections=await load(f"c_{cid}", lambda: api.content(cid)); mods=get_mods(sections)
        context.user_data[f"mods_{cid}"]=mods
        lects=[m for m in mods if is_lecture_mod(m)]
        max_page=max(0,(len(lects)-1)//PAGE_SIZE); page2=min(max(page,0),max_page); start=page2*PAGE_SIZE; rows=lects[start:start+PAGE_SIZE]
        text=f"*🎥 المحاضرات* ({len(lects)})\n━━━━━━━━━━━━━━━━━\n\n"; buttons=[]
        for pos, mod in enumerate(rows):
            icon, typ, _ = get_mod_info(mod)
            name=escape_md(mod.get("name","")); text+=f"{start+pos+1}. {icon} *{name}*\n   *النوع:* {typ}\n   📁 {escape_md(mod.get('section',''))}\n"
            if mod.get("timemodified"): text+=f"   📅 {format_date(mod.get('timemodified'))}\n"
            text+=f"\n"; buttons.append([B(f"{icon} {escape_md(mod.get('name',''))[:45]}", callback_data=f"file_{cid}_{mod.get('id')}")])
        if not rows: text+="لا توجد محاضرات لهذه المادة حالياً.\n"
        text+=f"\n*الصفحة {page2+1} من {max_page+1}*"
        nav=[]
        if page2>0: nav.append(B("◀ السابق", callback_data=f"p:lect_{cid}:{page2-1}"))
        if page2<max_page: nav.append(B("التالي ▶", callback_data=f"p:lect_{cid}:{page2+1}"))
        if nav: buttons.append(nav)
        buttons.append([B("🔄 تحديث", callback_data=f"r:lect_{cid}")]); buttons.append([B("↩ العودة", callback_data=f"c_{cid}")]); buttons.append(back_button()); kb=K(buttons)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind=="assign":
        assigns=await load(kind, lambda: api.assignments(uid)); assigns=sorted(assigns, key=lambda x: (x.get("duedate") or 10**12)); context.user_data["assigns_cache"]=assigns
        def fmt(item):
            d=item.get("duedate",0); st_raw=item.get("status","new"); st_map={"submitted":"✅ تم التسليم","draft":"📝 مسودة","new":"❌ لم يتم التسليم"}; st=st_map.get(st_raw,"⚪ غير معروف")
            if d and d < time.time() and st_raw!="submitted": st+="\n   🔴 انتهى موعد التسليم"
            line=f"*{escape_md(item_name(item))}*\n   📚 *المادة:* {escape_md(item['course_name'])}\n   📅 *موعد التسليم:* {format_date(d)}\n   📊 *حالة التسليم:* {st}"
            return line, B("📋 "+escape_md(item_name(item))[:42], callback_data=f"a_{item['id']}")
        text,kb=paginate(assigns, page, kind, "📝 واجباتي", fmt)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    elif kind.startswith("a_"):
        aid=int(kind[2:]); assigns=context.user_data.get("assigns_cache") or await asyncio.to_thread(api.assignments, uid); item=next((a for a in assigns if a["id"]==aid),None)
        if not item:
            assigns2=await asyncio.to_thread(api.assignments, uid); item=next((a for a in assigns2 if a["id"]==aid),None)
        if not item: raise MoodleError("الواجب غير متاح.")
        d=item.get("duedate",0); st_raw=item.get("status","new"); st_map={"submitted":"✅ تم التسليم","draft":"📝 مسودة","new":"❌ لم يتم التسليم"}; st=st_map.get(st_raw,"⚪ الحالة غير متاحة")
        text=f"📝 *تفاصيل الواجب*\n━━━━━━━━━━━━━━━━━\n\n📌 *{escape_md(item_name(item))}*\n\n📚 *المادة:* {escape_md(item['course_name'])}\n\n📅 *موعد التسليم:*\n{format_date(d)}\n\n📊 *حالة التسليم:* {st}"
        if d and d < time.time() and st_raw!="submitted": text+=f"\n\n🔴 *انتهى موعد التسليم*"
        elif d:
            diff = d - time.time()
            if diff>0:
                days=int(diff//86400); hours=int((diff%86400)//3600)
                text+=f"\n\n⏳ *المتبقي:* {days} يوم و {hours} ساعة"
        btns=[]
        if item.get("cmid"): btns.append([B("🌐 فتح الواجب", url=f"{MOODLE}/mod/assign/view.php?id={int(item['cmid'])}")])
        if item.get("course"): btns.append([B("↩ العودة لواجبات المادة", callback_data=f"assign_course_{item['course']}")])
        btns.append([B("↩ العودة للواجبات", callback_data="assign")]); btns.append(back_button()); kb=K(btns)
        await show(query, text, kb); return
    elif kind=="calendar":
        events,errors=await load(kind, lambda: get_events(api, uid)); events=[e for e in events if e["deadline"]>=time.time()]
        def fmt(item): return (f"*{escape_md(item['type'])}:* {escape_md(item['name'])}\n   📚 *المادة:* {escape_md(item['course'])}\n   📅 *الموعد:* {format_date(item['deadline'])}", None)
        text,kb=paginate(events, page, kind, "📅 المواعيد القادمة", fmt)
        if errors: text+="\n⚠️ تعذر جلب: "+"، ".join(errors)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return
    else:
        text,kb=main_menu(user)
        await context.bot.send_message(chat_id=tg_id, text=text[:4000], reply_markup=kb, parse_mode="Markdown"); return

async def check_reminders(context: ContextTypes.DEFAULT_TYPE):
    subs=await asyncio.to_thread(get_subscribers)
    for tg_id in subs:
        try:
            user=await asyncio.to_thread(get_user, tg_id)
            if not user or not user["notifications"]: continue
            api=Moodle(user["token"]); uid=user["moodle_id"]
            with database() as cur:
                cur.execute("SELECT COUNT(*) as c FROM seen_lectures WHERE telegram_id=%s", (tg_id,))
                total_seen = cur.fetchone()["c"]
            is_first_run = (total_seen == 0)
            sent_this_run = set()
            try:
                courses = await asyncio.to_thread(api.courses, uid)
            except SessionExpiredError:
                try:
                    last = await asyncio.to_thread(get_last_notifications, tg_id, 1)
                    if not last or "انتهت جلسة" not in last[0].get("title",""):
                        await context.bot.send_message(chat_id=tg_id, text="⚠️ *انتهت جلسة مودل*\n━━━━━━━━━━━━━━━━━\n\nمنصة مودل عملت *تسجيل خروج تلقائي* بعد مدة، هاد اشي طبيعي من الجامعة عشان الأمان.\n\nاضغط *إعادة ربط الحساب* عشان ترجع الإشعارات تشتغل 👇", reply_markup=session_expired_kb(), parse_mode="Markdown")
                        await asyncio.to_thread(save_notification, tg_id, "انتهت جلسة مودل", "مودل عمل تسجيل خروج تلقائي")
                except Exception as e: logging.warning(f"session expired notify error {tg_id}: {e}")
                continue
            try:
                for c in courses:
                    try:
                        sections = await asyncio.to_thread(api.content, c["id"])
                        for sec in sections:
                            for mod in sec.get("modules", []):
                                url = mod.get("url","")
                                if not url: continue
                                mod_type = get_mod_type(mod)
                                if mod_type in ("pdf","file","folder"):
                                    already = await asyncio.to_thread(is_lecture_seen, tg_id, c["id"], url)
                                    if not already:
                                        await asyncio.to_thread(save_lecture_seen, tg_id, c["id"], url)
                                    continue
                                if mod_type in ("assign","quiz"):
                                    already = await asyncio.to_thread(is_lecture_seen, tg_id, c["id"], url)
                                    if not already:
                                        await asyncio.to_thread(save_lecture_seen, tg_id, c["id"], url)
                                    continue
                                key = f"{c['id']}_{url}_{mod.get('name','')}"
                                if key in sent_this_run: continue
                                already = await asyncio.to_thread(is_lecture_seen, tg_id, c["id"], url)
                                if not already:
                                    upload_time = mod.get("timemodified", 0)
                                    # اذا ما في وقت حقيقي، أو الوقت قديم أكتر من يومين، ما تبعت
                                    # وما نكذب ونقول اليوم
                                    if not upload_time or upload_time < time.time() - 172800:
                                        await asyncio.to_thread(save_lecture_seen, tg_id, c["id"], url)
                                        continue
                                    if is_first_run:
                                        await asyncio.to_thread(save_lecture_seen, tg_id, c["id"], url)
                                        continue
                                    sent_this_run.add(key)
                                    now_text = datetime.now(TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM","ص").replace("PM","م")
                                    upload_text = format_date(upload_time)
                                    icon, typ, _ = get_mod_info(mod)
                                    await context.bot.send_message(chat_id=tg_id, text=f"🔔 *{typ} جديد نزل*\n━━━━━━━━━━━━━━━━━\n\n📚 *المادة:* {escape_md(c.get('fullname','مادة'))}\n\n{icon} *{typ}:* {escape_md(mod.get('name',''))}\n\n📅 *وقت النزول الحقيقي:*\n{upload_text}\n\n🕐 *وصلتك الساعة:*\n{now_text}", reply_markup=K([[B("📚 فتح نفس المادة", callback_data=f"c_{c['id']}")],[B("🏠 القائمة الرئيسية", callback_data="home")]]), parse_mode="Markdown")
                                    await asyncio.to_thread(save_lecture_seen, tg_id, c["id"], url)
                                    await asyncio.to_thread(save_notification, tg_id, f"{typ} جديد نزل", f"{c.get('fullname','مادة')} - {mod.get('name','')}")
                    except SessionExpiredError: raise
                    except Exception as e: logging.warning(f"check course {c.get('id')} error {tg_id}: {e}"); continue
            except SessionExpiredError:
                continue
            except Exception as e: logging.warning(f"check courses error {tg_id}: {e}"); continue
            try: events,_=await asyncio.to_thread(get_events, api, uid)
            except SessionExpiredError: continue
            except Exception as e: logging.warning(f"check events error {tg_id}: {e}"); continue
            now=time.time()
            for ev in events:
                d=ev["deadline"]
                if not now<d<=now+86400: continue
                if await asyncio.to_thread(reminder_sent, tg_id, ev["id"], d): continue
                if is_first_run:
                    await asyncio.to_thread(save_reminder, tg_id, ev["id"], d)
                    continue
                if ev.get("assign_id"):
                    try:
                        st=await asyncio.to_thread(api.submission, ev["assign_id"], uid)
                        if st=="submitted": continue
                    except SessionExpiredError: break
                    except MoodleError: pass
                btns=[]
                if ev.get("assign_id"): btns.append([B("📝 فتح نفس الواجب", callback_data=f"a_{ev['assign_id']}")])
                if ev.get("course_id"): btns.append([B("📚 فتح نفس المادة", callback_data=f"c_{ev['course_id']}")])
                btns.append([B("🏠 القائمة الرئيسية", callback_data="home")])
                try:
                    now_text = datetime.now(TZ).strftime("%d/%m/%Y - %I:%M %p").replace("AM","ص").replace("PM","م")
                    await context.bot.send_message(chat_id=tg_id, text=f"🔔 *تذكير من Azhar Plus*\n━━━━━━━━━━━━━━━━━\n\n📌 *{escape_md(ev['type'])}*\n\n📝 {escape_md(ev['name'])}\n\n📚 *المادة:* {escape_md(ev['course'])}\n\n📅 *الموعد:* {format_date(d)}\n\n🕐 *وصلتك الساعة:*\n{now_text}", reply_markup=K(btns), parse_mode="Markdown")
                    await asyncio.to_thread(save_notification, tg_id, f"تذكير: {ev['type']}", f"{ev['name']} - {ev['course']}")
                    await asyncio.to_thread(save_reminder, tg_id, ev["id"], d)
                except Exception as e: logging.warning(f"reminder send error {tg_id}: {e}")
        except Exception as e: logging.warning(f"Reminder error {tg_id}: {e}")

def run_web():
    serve(app_web, host="0.0.0.0", port=int(os.environ.get("PORT",10000)))

def main():
    global crypto
    if not TOKEN: raise RuntimeError("TOKEN is missing")
    if not FERNET_KEY: raise RuntimeError("FERNET_KEY is missing")
    if not DATABASE_URL: raise RuntimeError("DATABASE_URL is missing")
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
