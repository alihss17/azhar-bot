import os, requests, json
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters

TOKEN = os.environ.get("TOKEN")
MOODLE = "http://moodle.alazhar.edu.ps"
DATA_FILE = "users.json"

def load_users():
    try:
        with open(DATA_FILE) as f: return json.load(f)
    except: return {}

def save_users(u):
    with open(DATA_FILE, "w") as f: json.dump(u, f)

users = load_users()

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
        [InlineKeyboardButton("❓ كيف أجيب التوكن؟", callback_data="how")],
        [InlineKeyboardButton("📚 موادي", callback_data="courses")],
        [InlineKeyboardButton("📝 واجباتي", callback_data="assign")],
        [InlineKeyboardButton("❌ فك الربط", callback_data="unlink")],
    ])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "أهلا فيك بـ *Azhar Plus* 🎓\n"
        "بوتك لمتابعة مودل جامعة الأزهر - غزة\n\n"
        "شو بعمل؟\n"
        "✅ بنبهك أول ما تنزل محاضرة جديدة\n"
        "✅ بنبهك قبل تسليم الواجب\n"
        "✅ بجيبلك موادك وواجباتك بضغطة زر\n\n"
        "عشان نبلش، لازم تربط حساب المودل تبعك.",
        parse_mode="Markdown", reply_markup=main_menu()
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = str(q.from_user.id)

    if q.data == "how":
        await q.message.reply_text(
            "🔑 *كيف تجيب توكن المودل؟ اتبع هالخطوات:*\n\n"
            "1️⃣ افتح موقع المودل من المتصفح:\n"
            "`moodle.alazhar.edu.ps`\n"
            "وسجل دخول بحسابك الجامعي\n\n"
            "2️⃣ اضغط على صورتك / اسمك فوق على اليسار\n"
            "3️⃣ اختار *التفضيلات Preferences*\n"
            "4️⃣ انزل تحت واختار *مفاتيح الأمان Security Keys*\n"
            "5️⃣ اضغط *إنشاء / Create*\n"
            "6️⃣ انسخ التوكن الطويل اللي طلعلك\n\n"
            "7️⃣ ارجع هون على البوت وابعت التوكن هون بالرسائل 📩\n\n"
            "ملاحظة: التوكن خاص فيك، لا تبعته لحدا.",
            parse_mode="Markdown"
        )
    elif q.data == "link":
        await q.message.reply_text("تمام، ابعتلي التوكن تبعك هلأ 📩\nواذا ما بتعرف تجيبه اضغط /how")
    elif q.data == "courses":
        if uid not in users:
            await q.message.reply_text("لسا ما ربطت حسابك ❌\nاضغط /start وبعدين ربط حسابي")
            return
        r = requests.get(f"{MOODLE}/webservice/rest/server.php", params={"wstoken": users[uid], "wsfunction": "core_enrol_get_users_courses", "moodlewsrestformat
