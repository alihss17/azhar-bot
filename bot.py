import os, logging, requests, threading
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
TOKEN = os.environ.get("TOKEN")
MOODLE = "http://moodle.alazhar.edu.ps"

app_web = Flask(__name__)
@app_web.route("/")
def home(): return "Azhar Plus Bot is Running!"
def run_web():
    app_web.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
threading.Thread(target=run_web, daemon=True).start()

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
        [InlineKeyboardButton("📚 موادي", callback_data="courses")],
        [InlineKeyboardButton("📝 واجباتي", callback_data="assignments")],
    ])
def back_menu():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🎓 *أهلاً فيك بـ Azhar Plus*\n\nبوتك لمتابعة مودل جامعة الأزهر - غزة\n\n👨‍💻 صنع بواسطة *علي شبير*", reply_markup=main_menu(), parse_mode="Markdown")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if q.data == "home":
        await q.edit_message_text("🎓 *Azhar Plus*\n\nاختر من القائمة 👇", reply_markup=main_menu(), parse_mode="Markdown")
    elif q.data == "link":
        context.user_data["step"] = "wait_username"
        await q.edit_message_text(
            "🔗 *ربط حسابي*\n━━━━━━━━━━━━\n\n"
            "🔒 *أمانك:*\n"
            "• كلمة السر بتنحذف فوراً من الشات\n"
            "• ما بنخزن كلمة السر أبداً\n"
            "• بنخزن التوكن بس\n"
            "• بعد الربط فيك تغيّر كلمة السر والبوت بيضل شغال\n\n"
            "💡 *ما بتثق؟* غيّر كلمة السر لكلمة مؤقتة، اربط فيها، وبعدين رجع كلمة السر الأصلية.\n\n"
            "1️⃣ ابعت *الرقم الجامعي*:\nمثال: `202100123`",
            reply_markup=back_menu(), parse_mode="Markdown")
    elif q.data == "courses":
        if not context.user_data.get("token"):
            await q.edit_message_text("⚠️ لسا ما ربطت، اضغط ربط حسابي", reply_markup=back_menu()); return
        await q.message.reply_text("⏳ جاري جلب موادك...")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    step = context.user_data.get("step")

    # الخطوة 1: الرقم الجامعي
    if step == "wait_username":
        context.user_data["username"] = text
        context.user_data["step"] = "wait_password"
        try: await update.message.delete()
        except: pass
        await update.message.reply_text("2️⃣ ابعت *كلمة السر*:\n\n⚠️ رح تنحذف فوراً بعد ما نجيب التوكن، وما رح تنحفظ.", parse_mode="Markdown")
        return

    # الخطوة 2: كلمة السر - أهم جزء
    if step == "wait_password":
        username = context.user_data.get("username")
        password = text  # كلمة السر هون بالذاكرة بس، ثانية وحدة

        # 1. نحذف رسالة كلمة السر فوراً
        try: await update.message.delete()
        except: pass
        await update.message.reply_text("⏳ جاري الربط...")

        try:
            # 2. نجيب التوكن من المودل
            r = requests.get(MOODLE + "/login/token.php", params={"username": username, "password": password, "service": "moodle_mobile_app"}, timeout=15)
            data = r.json()
        except:
            await update.message.reply_text("المودل مش راضي يرد، جرب بعد شوي ⏳")
            # 3. نمسح كلمة السر من الذاكرة
            password = None
            context.user_data["step"] = None
            return

        # 4. نمسح كلمة السر من الذاكرة فوراً، قبل أي شي تاني
        password = None
        del password

        if "token" in data:
            context.user_data["token"] = data["token"]
            context.user_data["step"] = None
            # نجيب الاسم
            try:
                info = requests.get(MOODLE + "/webservice/rest/server.php", params={"wstoken": data["token"], "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"}, timeout=10).json()
                name = info.get("fullname", "")
            except: name = ""
            await update.message.reply_text(f"✅ *تم الربط بنجاح*\n\nأهلاً {name}\n\n🔒 كلمة السر انحذفت وما انحفظت.", reply_markup=main_menu(), parse_mode="Markdown")
        else:
            context.user_data["step"] = None
            await update.message.reply_text("❌ الرقم الجامعي أو كلمة السر غلط، اضغط ربط حسابي وحاول تاني", reply_markup=back_menu())
        return

def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
