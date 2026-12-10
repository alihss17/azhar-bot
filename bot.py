import os
import logging
import requests
import threading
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

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
        [InlineKeyboardButton("📚 موادي", callback_data="courses")],
        [InlineKeyboardButton("📝 واجباتي", callback_data="assignments")],
        [InlineKeyboardButton("🔓 فك الربط", callback_data="unlink")],
    ])

def back_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]
    ])

MAIN_TEXT = "🎓 *Azhar Plus*\n━━━━━━━━━━━━\n\nاختر من القائمة 👇"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "🎓 *أهلاً فيك بـ Azhar Plus*\n\n"
        "بوتك لمتابعة مودل جامعة الأزهر - غزة\n\n"
        "🔒 *أمانك:*\n"
        "كلمة السر ما بتنحفظ أبداً، بتنحذف أول ما توصل.\n"
        "بنحفظ التوكن بس.\n\n"
        "👨‍💻 صنع بواسطة *علي شبير*",
        reply_markup=main_menu(), parse_mode="Markdown"
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "home":
        await query.edit_message_text(MAIN_TEXT, reply_markup=main_menu(), parse_mode="Markdown")
    elif query.data == "link":
        context.user_data["step"] = "wait_username"
        await query.edit_message_text(
            "🔗 *ربط حسابي*\n━━━━━━━━━━━━\n\n"
            "ابعت *الرقم الجامعي* تبعك\n"
            "مثال: `202100123`\n\n"
            "🔒 كلمة السر ما بتنحفظ، بتنحذف فوراً.",
            reply_markup=back_menu(), parse_mode="Markdown"
        )
    elif query.data == "unlink":
        context.user_data.clear()
        await query.edit_message_text("✅ تم فك الربط، التوكن انحذف.", reply_markup=back_menu(), parse_mode="Markdown")
    elif query.data == "courses":
        if not context.user_data.get("moodle_token"):
            await query.edit_message_text("⚠️ لسا ما ربطت حسابك، اضغط ربط حسابي أول.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب موادك...")
    elif query.data == "assignments":
        if not context.user_data.get("moodle_token"):
            await query.edit_message_text("⚠️ لسا ما ربطت حسابك، اضغط ربط حسابي أول.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب واجباتك...")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    step = context.user_data.get("step")
    if not step:
        return

    if step == "wait_username":
        context.user_data["username"] = text
        context.user_data["step"] = "wait_password"
        try:
            await update.message.delete()
        except:
            pass
        await update.message.reply_text(
            "تمام ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل\n\n🔒 رح تنحذف أول ما توصل، وما رح تنحفظ.",
            parse_mode="Markdown"
        )
        return

    if step == "wait_password":
        username = context.user_data.get("username")
        password = text
        try:
            await update.message.delete()
        except:
            pass
        wait_msg = await update.message.reply_text("⏳ جاري الربط...")
        token = None
        fullname = ""
        try:
            r = requests.get(
                MOODLE + "/login/token.php",
                params={"username": username, "password": password, "service": "moodle_mobile_app"},
                timeout=15
            )
            data = r.json()
            token = data.get("token")
            if token:
                r2 = requests.get(
                    MOODLE + "/webservice/rest/server.php",
                    params={"wstoken": token, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"},
                    timeout=15
                )
                fullname = r2.json().get("fullname", "")
        except:
            token = None

        password = None
        context.user_data.pop("username", None)
        context.user_data.pop("step", None)
        try:
            await wait_msg.delete()
        except:
            pass

        if token:
            context.user_data["moodle_token"] = token
            await update.message.reply_text(
                f"✅ *تم الربط بنجاح*\n\nأهلاً {fullname}\n\n"
                "🔒 كلمة السر انحذفت وما انحفظت.\n"
                "💡 فيك هلأ تروح تغيّر كلمة السر بالمودل، والبوت بيضل شغال.",
                reply_markup=main_menu(), parse_mode="Markdown"
            )
        else:
            await update.message.reply_text(
                "❌ الرقم الجامعي أو كلمة السر غلط\n\nجرب تاني، اضغط ربط حسابي.",
                reply_markup=back_menu(), parse_mode="Markdown"
            )
        return

def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
