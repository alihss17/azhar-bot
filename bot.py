import os, logging, requests, threading, re, html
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

def get_courses(cookie_str):
    s = make_session(cookie_str)
    try:
        r = s.get(MOODLE + "/my/", timeout=20)
        # كل المواد بيكون رابطها course/view.php?id=XXX
        found = {}
        for m in re.finditer(r'href="([^"]*course/view\.php\?id=(\d+)[^"]*)"[^>]*>(.*?)</a>', r.text, re.DOTALL):
            cid = m.group(2)
            name = clean_text(m.group(3))
            # فلتر - تجاهل روابط مش مواد
            if len(name) < 3: continue
            if name in ["My courses", "موادي", "Dashboard", "Home"]: continue
            if cid not in found:
                found[cid] = name
        # لو ما لقينا من my/ جرب course/index.php
        if not found:
            r2 = s.get(MOODLE + "/course/index.php", timeout=20)
            for m in re.finditer(r'href="([^"]*course/view\.php\?id=(\d+)[^"]*)"[^>]*>(.*?)</a>', r2.text, re.DOTALL):
                cid = m.group(2)
                name = clean_text(m.group(3))
                if len(name) < 3: continue
                if cid not in found:
                    found[cid] = name
        courses = [{"id": k, "name": v} for k,v in found.items()]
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
                # كل واجب بيكون بسطر بالجدول - رابط mod/assign/view.php
                for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>(.*?)</a>', r.text, re.DOTALL):
                    aname = clean_text(m.group(2))
                    if len(aname) < 3: continue
                    # حاول جيب تاريخ التسليم من نفس السطر
                    # بندور على تاريخ قريب من الاسم بالصفحة
                    all_assigns.append({"course": c['name'], "name": aname, "course_id": c['id'], "cmid": m.group(1)})
                # لو فش واجبات بصفحة index، جرب صفحة المادة نفسها
                if not any(a['course_id']==c['id'] for a in all_assigns):
                    rc = s.get(f"{MOODLE}/course/view.php?id={c['id']}", timeout=20)
                    for m in re.finditer(r'href="[^"]*mod/assign/view\.php\?id=(\d+)[^"]*"[^>]*>.*?<span[^>]*class="instancename"[^>]*>(.*?)</span>', rc.text, re.DOTALL):
                        aname = clean_text(m.group(2))
                        if len(aname) < 3: continue
                        if not any(a['cmid']==m.group(1) for a in all_assigns):
                            all_assigns.append({"course": c['name'], "name": aname, "course_id": c['id'], "cmid": m.group(1)})
            except:
                continue
        # شيل التكرار
        seen = set(); uniq=[]
        for a in all_assigns:
            key = a['cmid']
            if key not in seen:
                seen.add(key); uniq.append(a)
        return uniq, ""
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
                if fullname in bad_words or len(fullname) < 3:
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
    if data == "home":
        context.user_data.pop("step", None); context.user_data.pop("username", None); context.user_data.pop("prompt_id", None)
        await query.edit_message_text(home_text(context.user_data), reply_markup=menu_for(context.user_data), parse_mode="Markdown")
    elif data == "how":
        await query.edit_message_text("❓ *كيف تربط؟*\n1️⃣ اضغط ربط حسابي\n2️⃣ ابعت الرقم الجامعي\n3️⃣ ابعت كلمة السر\n\n🔒 كلمة السر بتنحذف فوراً.", reply_markup=back_menu(), parse_mode="Markdown")
    elif data == "cancel_link":
        context.user_data.pop("step", None); context.user_data.pop("username", None); context.user_data.pop("prompt_id", None)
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
        await query.edit_message_text(
            "⚠️ *تأكيد فك الربط*\n\nهل أنت متأكد أنك تريد فك ربط حسابك؟\n\nبعد الفك، رح تحتاج تربط من جديد عشان تشوف موادك وواجباتك.",
            reply_markup=confirm_menu, parse_mode="Markdown"
        )
    elif data == "confirm_unlink":
        context.user_data.clear()
        await query.edit_message_text(
            "✅ *تم فك الربط بنجاح*\n\nتم حذف جلسة الربط.\nفيك تربط حسابك من جديد بأي وقت.",
            reply_markup=menu_for(context.user_data), parse_mode="Markdown"
        )
    elif data == "cancel_unlink":
        await query.edit_message_text(
            home_text(context.user_data),
            reply_markup=menu_for(context.user_data), parse_mode="Markdown"
        )
    elif data == "courses":
        await query.edit_message_text("⏳ جاري جلب موادك...", reply_markup=back_menu(), parse_mode="Markdown")
        cookie = context.user_data.get("moodle_session")
        courses, err = get_courses(cookie)
        if not courses:
            await query.edit_message_text(f"❌ ما لقيت مواد.\nالسبب: {err}\n\nجرب فك الربط واربط من جديد.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        # خزن المواد عشان واجباتي تستخدمها
        context.user_data["courses_cache"] = courses
        text = f"📚 *موادي* ({len(courses)})\n\n"
        for i, c in enumerate(courses, 1):
            # اهرب من علامات ماركداون
            safe = c['name'].replace("*","").replace("_","").replace("[","").replace("]","")
            text += f"{i}. {safe}\n"
        # لو الرسالة طويلة، قصها
        if len(text) > 4000:
            text = text[:4000] + "\n..."
        await query.edit_message_text(text, reply_markup=back_menu(), parse_mode="Markdown")
    elif data == "assignments":
        await query.edit_message_text("⏳ جاري جلب واجباتك من كل المواد...", reply_markup=back_menu(), parse_mode="Markdown")
        cookie = context.user_data.get("moodle_session")
        courses = context.user_data.get("courses_cache")
        if not courses:
            courses, _ = get_courses(cookie)
            context.user_data["courses_cache"] = courses
        assigns, err = get_assignments(cookie, courses)
        if not assigns:
            await query.edit_message_text("📝 *واجباتي*\n\n✅ ما عليك واجبات حالياً، أو ما لقيت واجبات بموادك.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        text = f"📝 *واجباتي* ({len(assigns)})\n\n"
        for a in assigns:
            safe_c = a['course'].replace("*","").replace("_","")[:30]
            safe_n = a['name'].replace("*","").replace("_","")[:60]
            text += f"• {safe_n}\n  📚 {safe_c}\n\n"
        if len(text) > 4000:
            text = text[:4000] + "\n..."
        await query.edit_message_text(text, reply_markup=back_menu(), parse_mode="Markdown")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip(); step = context.user_data.get("step")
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

def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start)); app.add_handler(CallbackQueryHandler(button_handler)); app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=True)
if __name__ == "__main__":
    main()
