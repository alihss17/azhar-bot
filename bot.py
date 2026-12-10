import os, logging, requests, threading, re, html, json
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
TOKEN = os.environ.get("TOKEN")
MOODLE = "https://moodle.alazhar.edu.ps"
app_web = Flask(__name__)
@app_web.route("/")
def home():
    return "Azhar Plus Bot is Running!"
def run_web():
    port = int(os.environ.get("PORT", 10000))
    app_web.run(host="0.0.0.0", port=port)

def menu_for(u):
    if u.get("moodle_session"):
        return InlineKeyboardMarkup([[InlineKeyboardButton("📚 موادي", callback_data="courses")],[InlineKeyboardButton("📝 واجباتي", callback_data="assignments")],[InlineKeyboardButton("🔓 فك الربط", callback_data="unlink")]])
    else:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],[InlineKeyboardButton("❓ كيف اربط؟", callback_data="how")]])
def back_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]])
def cancel_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء والرجوع", callback_data="cancel_link")]])
def retry_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 حاول تاني بنفس الرقم", callback_data="retry_password")],[InlineKeyboardButton("✏️ غيّر الرقم الجامعي", callback_data="link")],[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]])

def home_text(user_data):
    if user_data.get("moodle_session"):
        name = user_data.get("fullname", "طالب")
        return f"🎓 *أهلاً وسهلاً بك، {name}*\n\nاختر من القائمة 👇"
    else:
        return "🎓 *Azhar Plus*\n\nلسا ما ربطت حسابك 👇"

def make_session(cookie_str):
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            k,v = part.split("=",1)
            s.cookies.set(k.strip(), v.strip())
    return s

def clean_text(t):
    t = html.unescape(t)
    t = re.sub(r'<[^>]+>', '', t)
    t = t.replace("&nbsp;", " ").strip()
    t = re.sub(r'\s+', ' ', t)
    return t

# ---------- موادي - بس موادك انت ----------
def get_courses(cookie_str):
    s = make_session(cookie_str)
    try:
        # 1. جيب sesskey من صفحة my
        r = s.get(MOODLE + "/my/", timeout=20)
        mkey = re.search(r'"sesskey":"([^"]+)"', r.text)
        sesskey = mkey.group(1) if mkey else ""
        # 2. استخدم API الرسمي تبع مودل: موادك المسجل فيها بس
        if sesskey:
            payload = [{"index":0,"methodname":"core_course_get_enrolled_courses_by_timeline_classification","args":{"offset":0,"limit":100,"classification":"all","sort":"fullname","customfieldname":"","customfieldvalue":""}}]
            ra = s.post(f"{MOODLE}/lib/ajax/service.php?sesskey={sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification", json=payload, timeout=20)
            try:
                j = ra.json()
                courses = []
                if j and len(j)>0 and "data" in j[0] and "courses" in j[0]["data"]:
                    for c in j[0]["data"]["courses"]:
                        # تجاهل موقع المودل نفسه
                        if c.get("id")==1: continue
                        courses.append({"id": str(c["id"]), "name": clean_text(c.get("fullname","")), "shortname": c.get("shortname","")})
                    if courses:
                        return courses, ""
            except:
                pass
        # 3. بديل: جيب بس من قسم My Courses بالصفحة - مش كل الروابط
        # بندور على بلوك My courses
        found = {}
        # قص الصفحة - خد بس الجزء اللي فيه My courses / course overview
        # لو ما لقينا، منرجع فاضي عشان ما نجيب مواد غلط
        idx = r.text.find("My courses")
        if idx==-1:
            idx = r.text.find("course-overview")
        part = r.text[idx:idx+200000] if idx!=-1 else ""
        for m in re.finditer(r'course/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', part, re.DOTALL):
            cid = m.group(1); name = clean_text(m.group(2))
            if len(name)<3: continue
            if name in ["My courses","موادي","Dashboard","Home"]: continue
            if cid not in found:
                found[cid]=name
        courses = [{"id":k,"name":v} for k,v in found.items()]
        return courses, ""
    except Exception as e:
        return [], str(e)

def get_assignments(cookie_str, courses):
    s = make_session(cookie_str)
    all_assigns = []
    try:
        for c in courses:
            try:
                r = s.get(f"{MOODLE}/mod/assign/index.php?id={c['id']}", timeout=20)
                for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', r.text, re.DOTALL):
                    aname = clean_text(m.group(2))
                    if len(aname)<3: continue
                    if not any(a['cmid']==m.group(1) for a in all_assigns):
                        all_assigns.append({"course": c['name'], "name": aname, "course_id": c['id'], "cmid": m.group(1)})
                if not any(a['course_id']==c['id'] for a in all_assigns):
                    rc = s.get(f"{MOODLE}/course/view.php?id={c['id']}", timeout=20)
                    for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>.*?<span[^>]*class="instancename"[^>]*>(.*?)</span>', rc.text, re.DOTALL):
                        aname = clean_text(m.group(2))
                        if len(aname)<3: continue
                        if not any(a['cmid']==m.group(1) for a in all_assigns):
                            all_assigns.append({"course": c['name'], "name": aname, "course_id": c['id'], "cmid": m.group(1)})
            except:
                continue
        return all_assigns, ""
    except Exception as e:
        return [], str(e)

def try_web_login(username, password):
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    try:
        r = s.get(MOODLE + "/login/index.php", timeout=15)
        m = re.search(r'name="logintoken" value="([^"]+)"', r.text)
        logintoken = m.group(1) if m else ""
        r2 = s.post(MOODLE + "/login/index.php", data={"username": username, "password": password, "logintoken": logintoken}, timeout=15, allow_redirects=True)
        if "MoodleSession" in s.cookies.get_dict() and "login" not in r2.url:
            fullname = ""
            try:
                rp = s.get(MOODLE + "/user/profile.php", timeout=15)
                m1 = re.search(r'<div class="page-header-headings">.*?<h1[^>]*>([^<]+)</h1>', rp.text, re.DOTALL)
                if m1:
                    fullname = m1.group(1).strip()
                if not fullname:
                    m2 = re.search(r'class="usertext[^>]*>([^<]+)</', rp.text)
                    if m2:
                        fullname = m2.group(1).strip()
                bad_words = ["Blocks", "Dashboard", "لوحة", "My courses", "موادي", "Profile", "الملف", "My home"]
                if fullname in bad_words or len(fullname)<3:
                    fullname = ""
            except:
                pass
            if not fullname:
                fullname = username
            cookie_str = "; ".join([f"{k}={v}" for k,v in s.cookies.get_dict().items()])
            return cookie_str, fullname, ""
        else:
            return None, "", "invalidlogin - الرقم أو كلمة السر غلط"
    except Exception as e:
        return None, "", str(e)

# ---------- تسليم واجب ----------
def get_assign_details(cookie_str, cmid):
    s = make_session(cookie_str)
    try:
        r = s.get(f"{MOODLE}/mod/assign/view.php?id={cmid}", timeout=20)
        mkey = re.search(r'"sesskey":"([^"]+)"', r.text)
        sesskey = mkey.group(1) if mkey else ""
        # assign id
        mid = re.search(r'name="id" value="(\d+)"', r.text)
        assign_id = mid.group(1) if mid else ""
        # عنوان الواجب
        mtitle = re.search(r'<div class="page-header-headings">.*?<h1[^>]*>([^<]+)</h1>', r.text, re.DOTALL)
        title = clean_text(mtitle.group(1)) if mtitle else "واجب"
        # هل مسلم قبل؟
        is_submitted = "Submission status" in r.text and "Submitted for grading" in r.text
        # itemid تبع رفع الملفات - بندور عليه بصفحة التعديل
        itemid = ""
        # روح صفحة التعديل عشان نجيب itemid
        r2 = s.get(f"{MOODLE}/mod/assign/view.php?id={cmid}&action=editsubmission", timeout=20)
        mitem = re.search(r'name="files_filemanager"[^>]*value="(\d+)"', r2.text)
        if mitem:
            itemid = mitem.group(1)
        else:
            mitem2 = re.search(r'"itemid":(\d+)', r2.text)
            if mitem2:
                itemid = mitem2.group(1)
        # contextid
        mctx = re.search(r'"contextid":(\d+)', r2.text)
        contextid = mctx.group(1) if mctx else ""
        # sesskey من صفحة التعديل
        mkey2 = re.search(r'"sesskey":"([^"]+)"', r2.text)
        if mkey2:
            sesskey = mkey2.group(1)
        return {"sesskey": sesskey, "assign_id": assign_id, "title": title, "itemid": itemid, "contextid": contextid, "is_submitted": is_submitted, "edit_html": r2.text}
    except Exception as e:
        return {"error": str(e)}

def submit_assignment(cookie_str, cmid, file_path, file_name):
    s = make_session(cookie_str)
    try:
        det = get_assign_details(cookie_str, cmid)
        if "error" in det:
            return False, det["error"]
        sesskey = det["sesskey"]; itemid = det["itemid"]; contextid = det["contextid"]
        if not itemid or not sesskey:
            return False, "ما قدرت أفتح صفحة التسليم - جرب سلمه من المودل مباشرة"
        # 1. ارفع الملف لمودل
        with open(file_path, "rb") as f:
            files = {"repo_upload_file": (file_name, f)}
            data = {"repo_id": "4", "sesskey": sesskey, "client_id": "assign_filemanager", "itemid": itemid, "ctx_id": contextid, "savepath": "/", "title": file_name, "license": "allrightsreserved"}
            # جرب endpoint الرفع
            ru = s.post(f"{MOODLE}/repository/repository_ajax.php?action=upload", data=data, files=files, timeout=60)
            # لو فشل، جرب الطريقة التانية
            if ru.status_code != 200:
                return False, f"فشل رفع الملف - كود {ru.status_code} - جرب من المودل"
            try:
                jr = ru.json()
                if "error" in jr:
                    return False, f"مودل رفض الملف: {jr.get('error')}"
            except:
                pass
        # 2. احفظ التسليم
        # بنبعت فورم التعديل مع الملف
        # بنجيب الفورم من صفحة التعديل
        r2 = s.get(f"{MOODLE}/mod/assign/view.php?id={cmid}&action=editsubmission", timeout=20)
        # ناخد كل الحقول المخفية
        form = {}
        for m in re.finditer(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', r2.text):
            form[m.group(1)] = html.unescape(m.group(2))
        form["files_filemanager"] = itemid
        form["submitbutton"] = "Save changes"
        form["action"] = "savesubmission"
        form["id"] = cmid
        form["sesskey"] = sesskey
        r3 = s.post(f"{MOODLE}/mod/assign/view.php", data=form, timeout=30, allow_redirects=True)
        if r3.status_code == 200:
            return True, "تم التسليم ✅"
        else:
            return False, f"فشل الحفظ - كود {r3.status_code}"
    except Exception as e:
        return False, str(e)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("step", None); context.user_data.pop("username", None); context.user_data.pop("prompt_id", None)
    if context.user_data.get("moodle_session"):
        text = home_text(context.user_data)
    else:
        text = "🎓 *أهلاً فيك بـ Azhar Plus*\n\nبوتك لمتابعة مودل جامعة الأزهر - غزة\n\n🔒 كلمة السر ما بتنحفظ، بتنحذف أول ما توصل.\n👨‍💻 صنع بواسطة *علي شبير*"
    await update.message.reply_text(text, reply_markup=menu_for(context.user_data), parse_mode="Markdown")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query; await query.answer(); data = query.data
    step = context.user_data.get("step")
    if step in ["wait_username", "wait_password"] and data not in ["cancel_link", "home", "retry_password", "link"]:
        await query.answer("خلص الربط أول، أو اضغط إلغاء ❌", show_alert=True)
        return
    # لو بستنى ملف واجب، امنع باقي الازرار
    if context.user_data.get("step") == "wait_file" and data not in ["cancel_submit", "home"]:
        await query.answer("ابعت الملف أول، أو اضغط إلغاء ❌", show_alert=True)
        return
    if data == "home":
        context.user_data.pop("step", None); context.user_data.pop("username", None); context.user_data.pop("prompt_id", None); context.user_data.pop("submit_cmid", None)
        await query.edit_message_text(home_text(context.user_data), reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "how":
        await query.edit_message_text("❓ *كيف تربط؟*\n1️⃣ اضغط ربط حسابي\n2️⃣ ابعت الرقم الجامعي\n3️⃣ ابعت كلمة السر\n\n🔒 كلمة السر بتنحذف فوراً.", reply_markup=back_menu(), parse_mode="Markdown")
    elif data == "cancel_link":
        context.user_data.pop("step", None); context.user_data.pop("username", None); context.user_data.pop("prompt_id", None)
        await query.edit_message_text(home_text(context.user_data), reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "cancel_submit":
        context.user_data.pop("step", None); context.user_data.pop("submit_cmid", None); context.user_data.pop("submit_name", None)
        await query.edit_message_text(home_text(context.user_data), reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "link":
        if context.user_data.get("moodle_session"):
            await query.edit_message_text("✅ انت رابط أصلاً.", reply_markup=menu_for(context.user_data), parse_mode="Markdown"); return
        context.user_data["step"] = "wait_username"; context.user_data.pop("username", None)
        context.user_data["prompt_id"] = query.message.message_id
        await query.edit_message_text("🔗 *ربط حسابي*\n\nابعت *الرقم الجامعي* تبعك", reply_markup=cancel_menu(), parse_mode="Markdown")
    elif data == "retry_password":
        context.user_data["step"] = "wait_password"
        await query.edit_message_text(f"🔄 حاول تاني\nالرقم: `{context.user_data.get('username')}`\n\nابعت كلمة السر تاني.", reply_markup=cancel_menu(), parse_mode="Markdown")
        context.user_data["prompt_id"] = query.message.message_id
    elif data == "unlink":
        confirm_menu = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ نعم، فك الربط", callback_data="confirm_unlink")],
            [InlineKeyboardButton("❌ لا، إلغاء", callback_data="cancel_unlink")],
        ])
        await query.edit_message_text("⚠️ *تأكيد فك الربط*\n\nهل أنت متأكد أنك تريد فك ربط حسابك؟\n\nبعد الفك، رح تحتاج تربط من جديد عشان تشوف موادك وواجباتك.", reply_markup=confirm_menu, parse_mode="Markdown")
    elif data == "confirm_unlink":
        context.user_data.clear()
        await query.edit_message_text("✅ *تم فك الربط بنجاح*\n\nتم حذف جلسة الربط.\nفيك تربط حسابك من جديد بأي وقت.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "cancel_unlink":
        await query.edit_message_text(home_text(context.user_data), reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "courses":
        await query.edit_message_text("⏳ جاري جلب موادك...", reply_markup=back_menu(), parse_mode="Markdown")
        cookie = context.user_data.get("moodle_session")
        courses, err = get_courses(cookie)
        if not courses:
            await query.edit_message_text(f"❌ ما لقيت مواد مسجل فيها.\n\nتأكد انك مسجل بمواد هاد الفصل.\nالسبب: {err}", reply_markup=back_menu(), parse_mode="Markdown"); return
        context.user_data["courses_cache"] = courses
        text = f"📚 *موادي* ({len(courses)})\n\n"
        for i, c in enumerate(courses, 1):
            safe = c['name'].replace("*","").replace("_","").replace("[","").replace("]","")
            text += f"{i}. {safe}\n"
        if len(text) > 4000: text = text[:4000] + "\n..."
        await query.edit_message_text(text, reply_markup=back_menu(), parse_mode="Markdown")
    elif data == "assignments":
        await query.edit_message_text("⏳ جاري جلب واجباتك...", reply_markup=back_menu(), parse_mode="Markdown")
        cookie = context.user_data.get("moodle_session")
        courses = context.user_data.get("courses_cache")
        if not courses:
            courses, _ = get_courses(cookie); context.user_data["courses_cache"] = courses
        assigns, err = get_assignments(cookie, courses)
        if not assigns:
            await query.edit_message_text("📝 *واجباتي*\n\n✅ ما عليك واجبات حالياً.", reply_markup=back_menu(), parse_mode="Markdown"); return
        context.user_data["assigns_cache"] = assigns
        text = f"📝 *واجباتي* ({len(assigns)})\n\n"
        kb = []
        for i, a in enumerate(assigns, 1):
            safe_c = a['course'].replace("*","").replace("_","")[:30]
            safe_n = a['name'].replace("*","").replace("_","")[:50]
            text += f"{i}. {safe_n}\n   📚 {safe_c}\n\n"
            kb.append([InlineKeyboardButton(f"📤 سلم: {safe_n[:30]}", callback_data=f"submit_{a['cmid']}")])
        kb.append([InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")])
        if len(text) > 4000: text = text[:4000] + "\n..."
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")
    elif data.startswith("submit_"):
        cmid = data.replace("submit_", "")
        assigns = context.user_data.get("assigns_cache", [])
        a = next((x for x in assigns if x['cmid']==cmid), None)
        aname = a['name'] if a else "الواجب"
        acourse = a['course'] if a else ""
        context.user_data["step"] = "wait_file"
        context.user_data["submit_cmid"] = cmid
        context.user_data["submit_name"] = aname
        context.user_data["prompt_id"] = query.message.message_id
        await query.edit_message_text(f"📤 *تسليم واجب*\n\n📝 {aname}\n📚 {acourse}\n\nابعت الملف هلقيت (PDF / Word / صورة)\n\n⚠️ تأكد انه الملف الصح، لأنه رح يتسلم على المودل.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ إلغاء التسليم", callback_data="cancel_submit")]]), parse_mode="Markdown")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip() if update.message.text else ""
    step = context.user_data.get("step")
    # لو بستنى ملف واجب، النص مش مهم - لازم ملف
    if step == "wait_file" and not update.message.document and not update.message.photo:
        await update.message.reply_text("❌ ابعت ملف، مش نص.\nابعت PDF أو Word أو صورة.")
        return
    if not step: return
    chat_id = update.message.chat_id; prompt_id = context.user_data.get("prompt_id")
    if step == "wait_username":
        context.user_data["username"] = text; context.user_data["step"] = "wait_password"
        try: await update.message.delete()
        except: pass
        if prompt_id:
            try:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=f"الرقم الجامعي: `{text}` ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل\n\n🔒 رح تنحذف أول ما توصل.", reply_markup=cancel_menu(), parse_mode="Markdown"); return
            except: pass
        msg = await update.message.reply_text(f"الرقم: `{text}` ✅\n\nهلأ ابعت كلمة السر", reply_markup=cancel_menu(), parse_mode="Markdown")
        context.user_data["prompt_id"] = msg.message_id; return
    if step == "wait_password":
        username = context.user_data.get("username"); password = text
        try: await update.message.delete()
        except: pass
        if prompt_id:
            try: await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text="⏳ جاري الربط...", parse_mode="Markdown")
            except: pass
        cookie_str, fullname, error_msg = try_web_login(username, password)
        password = None; context.user_data.pop("step", None)
        if cookie_str:
            context.user_data.pop("username", None); context.user_data["moodle_session"] = cookie_str; context.user_data["fullname"] = fullname; context.user_data.pop("prompt_id", None)
            success_text = f"🎓 *أهلاً وسهلاً بك، {fullname}*\n\nتم ربط حسابك في منصة مودل بنجاح ✅\n\n━━━━━━━━━━━━\n\n🔒 *تنبيه أمان:*\nتم حذف كلمة السر الخاصة بك بشكل نهائي، ولم يتم تخزينها لدينا.\n\nما تم حفظه هو جلسة الربط فقط، ويمكنك تغيير كلمة السر في أي وقت دون أن يتأثر الربط."
            if prompt_id:
                try: await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=success_text, reply_markup=menu_for(context.user_data), parse_mode="Markdown"); return
                except: pass
            await update.message.reply_text(success_text, reply_markup=menu_for(context.user_data), parse_mode="Markdown")
        else:
            context.user_data["step"] = "wait_password"
            if prompt_id:
                try: await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text=f"❌ *ما زبط*\n\nالرقم: `{username}`\nالسبب: `{error_msg}`\n\nشو بدك تعمل؟", reply_markup=retry_menu(), parse_mode="Markdown"); return
                except: pass
            msg = await update.message.reply_text(f"❌ ما زبط\nالسبب: `{error_msg}`", reply_markup=retry_menu(), parse_mode="Markdown")
            context.user_data["prompt_id"] = msg.message_id
        return

async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("step") != "wait_file":
        return
    cmid = context.user_data.get("submit_cmid")
    aname = context.user_data.get("submit_name", "الواجب")
    prompt_id = context.user_data.get("prompt_id")
    chat_id = update.message.chat_id
    # جيب الملف
    file_obj = None; file_name = "file"
    if update.message.document:
        file_obj = update.message.document
        file_name = file_obj.file_name or "assignment.pdf"
    elif update.message.photo:
        file_obj = update.message.photo[-1]
        file_name = "photo.jpg"
    if not file_obj:
        return
    if prompt_id:
        try: await context.bot.edit_message_text(chat_id=chat_id, message_id=prompt_id, text="⏳ جاري رفع الملف وتسليمه على المودل...", parse_mode="Markdown")
        except: pass
    try:
        tg_file = await file_obj.get_file()
        local_path = f"/tmp/{chat_id}_{file_name}"
        await tg_file.download_to_drive(local_path)
        cookie = context.user_data.get("moodle_session")
        ok, msg = submit_assignment(cookie, cmid, local_path, file_name)
        context.user_data.pop("step", None); context.user_data.pop("submit_cmid", None); context.user_data.pop("submit_name", None); context.user_data.pop("prompt_id", None)
        try: os.remove(local_path)
        except: pass
        if ok:
            await context.bot.send_message(chat_id=chat_id, text=f"✅ *تم تسليم الواجب بنجاح!*\n\n📝 {aname}\n📁 الملف: {file_name}\n\nافتح المودل وتأكد انه وصل.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
        else:
            await context.bot.send_message(chat_id=chat_id, text=f"❌ *فشل التسليم*\n\n📝 {aname}\nالسبب: {msg}\n\nجرب تسلمه من المودل مباشرة، أو جرب ملف تاني.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    except Exception as e:
        context.user_data.pop("step", None)
        await context.bot.send_message(chat_id=chat_id, text=f"❌ صار خطأ: {e}", reply_markup=menu_for(context.user_data))

def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start)); app.add_handler(CallbackQueryHandler(button_handler)); app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)); app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_file))
    app.run_polling(drop_pending_updates=True)
if __name__ == "__main__":
    main()
