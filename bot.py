import os
import logging
import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ.get("TOKEN")
MOODLE = "http://moodle.alazhar.edu.ps"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
        [InlineKeyboardButton("❓ كيف اجيب التوكن", callback_data="how")],
        [InlineKeyboardButton("📚 موادي", callback_data="courses")],
    ]
    await update.message.reply_text(
        "اهلا فيك بـ Azhar Plus 🎓\n\n"
        "بوتك لمتابعة مودل جامعة الازهر - غزة\n\n"
        "عشان نبلش، لازم تربط حساب المودل تبعك.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "how":
        await query.message.reply_text(
            "كيف تجيب توكن المودل:\n\n"
            "1 - افتح موقع المودل moodle.alazhar.edu.ps\n"
            "2 - اضغط على اسمك فوق\n"
            "3 - اختار التفضيلات\n"
            "4 - اختار مفاتيح الامان\n"
            "5 - اضغط انشاء\n"
            "6 - انسخ التوكن وابعته هون"
        )
    elif query.data == "link":
        await query.message.reply_text("تمام، ابعتلي التوكن تبعك هلا 📩")
    elif query.data == "courses":
        token = context.user_data.get("moodle_token")
        if not token:
            await query.message.reply_text("لسا ما ربطت حسابك، اضغط ربط حسابي اول")
            return
        await query.message.reply_text("جاري جلب موادك...")

async def save_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = update.message.text.strip()
    if len(token) < 20:
        await update.message.reply_text("هاد مش توكن، التوكن بيكون طويل. اضغط /start وبعدين كيف اجيب التوكن")
        return
    try:
        r = requests.get(
            MOODLE + "/webservice/rest/server.php",
            params={"wstoken": token, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"},
            timeout=15
        )
        data = r.json()
    except Exception:
        await update.message.reply_text("المودل مش راضي يرد هلأ، جرب بعد شوي")
        return
    if "userid" in data:
        context.user_data["moodle_token"] = token
        await update.message.reply_text("تم الربط بنجاح ✅ اهلا " + str(data.get("fullname")))
    else:
        await update.message.reply_text("التوكن غلط ❌ تاكد انك نسخته كامل")

def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, save_token))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
