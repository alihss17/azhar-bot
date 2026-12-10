import os
import logging
import requests
import threading
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO)
TOKEN = os.environ.get("TOKEN")
MOODLE = "http://moodle.alazhar.edu.ps"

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
        [InlineKeyboardButton("❓ كيف اجيب التوكن", callback_data="how")],
    ])

def back_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]
    ])

MAIN_TEXT = (
    "🎓 *Azhar Plus*\n"
    "━━━━━━━━━━━━\n\n"
    "اختر من القائمة 👇"
)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎓 *أهلاً فيك بـ Azhar Plus*\n\n"
        "بوتك لمتابعة مودل جامعة الأزهر - غزة\n\n"
        "👨‍💻 صنع بواسطة *علي شبير*",
        reply_markup=main_menu(), parse_mode="Markdown"
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "home":
        await query.edit_message_text(MAIN_TEXT, reply_markup=main_menu(), parse_mode="Markdown")
    elif query.data == "how":
        await query.edit_message_text(
            "❓ *كيف تجيب التوكن؟*\n"
            "━━━━━━━━━━━━\n\n"
            "1️⃣ افتح موقع المودل\n"
            "2️⃣ اضغط على اسمك فوق\n"
            "3️⃣ التفضيلات\n"
            "4️⃣ مفاتيح الأمان\n"
            "5️⃣ انشاء مفتاح جديد\n"
            "6️⃣ انسخ التوكن وابعته هون\n\n"
            "⚠️ التوكن سري، ما تبعته لحدا",
            reply_markup=back_menu(), parse_mode="Markdown"
        )
    elif query.data == "link":
        await query.edit_message_text(
            "🔗 *ربط حسابي*\n"
            "━━━━━━━━━━━━\n\n"
            "ابعتلي التوكن تبعك هلا 📩\n"
            "رح ينحذف تلقائي أول ما يوصلي، أمان إلك.",
            reply_markup=back_menu(), parse_mode="Markdown"
        )
    elif query.data == "courses":
        token = context.user_data.get("moodle_token")
        if not token:
            await query.edit_message_text("⚠️ *لسا ما ربطت حسابك*\n\nاضغط ربط حسابي أول.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب موادك...")
    elif query.data == "assignments":
        token = context.user_data.get("moodle_token")
        if not token:
            await query.edit_message_text("⚠️ *لسا ما ربطت حسابك*\n\nاضغط ربط حسابي أول.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب واجباتك...")

async def save_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = update.message.text.strip()
    try:
        await update.message.delete()
    except:
        pass
    if len(token) < 20:
        await update.message.reply_text("❌ هاد مش توكن، التوكن بيكون طويل.\nاضغط /start وبعدين كيف اجيب التوكن")
        return
    try:
        r = requests.get(
            MOODLE + "/webservice/rest/server.php",
            params={"wstoken": token, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"},
            timeout=15
        )
        data = r.json()
    except Exception:
        await update.message.reply_text("المودل مش راضي يرد هلأ، جرب بعد شوي ⏳")
        return
    if "userid" in data:
        context.user_data["moodle_token"] = token
        await update.message.reply_text(f"✅ *تم الربط بنجاح*\n\nأهلاً {data.get('fullname')}", reply_markup=main_menu(), parse_mode="Markdown")
    else:
        await update.message.reply_text("❌ التوكن غلط، تأكد انك نسخته كامل")

def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, save_token))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
