import os, logging, requests, threading, re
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
        # ارجع للقائمة الرئيسية مباشرة
        await query.edit_message_text(
            home_text(context.user_data),
            reply_markup=menu_for(context.user_data), parse_mode="Markdown"
        )
    elif data in ["courses", "assignments"]:
        await query.edit_message_text("⏳ جاري جلب... (رح نكملها بعد ما الربط يزبط)", reply_markup=back_menu(), parse_mode="Markdown")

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
