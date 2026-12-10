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
WEB_URL = "https://azhar-bot.onrender.com"

app_web = Flask(__name__)

@app_web.route("/")
def home():
    return "Azhar Plus Bot is Running!"

@app_web.route("/link")
def link_page():
    return """
    <!DOCTYPE html>
    <html lang="ar" dir="rtl">
    <head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>ربط حساب المودل - Azhar Plus</title>
    <style>
    body{font-family:Arial;background:#f0f2f5;display:flex;justify-content:center;padding:20px}
    .box{background:white;padding:25px;border-radius:15px;width:100%;max-width:380px;box-shadow:0 4px 15px rgba(0,0,0,0.1)}
    h2{text-align:center} input{width:100%;padding:12px;margin:8px 0;border:1px solid #ddd;border-radius:8px;box-sizing:border-box}
    button{width:100%;padding:12px;background:#2b7fff;color:white;border:none;border-radius:8px;font-size:16px}
    .note{background:#eef6ff;padding:10px;border-radius:8px;font-size:13px;margin-top:15px}
    #result{margin-top:15px;word-break:break-all}
    </style></head>
    <body><div class="box">
    <h2>🎓 ربط حساب المودل</h2>
    <p>سجل دخول بحساب المودل تبعك</p>
    <input id="u" placeholder="اسم المستخدم - مثال: 202100123">
    <input id="p" type="password" placeholder="كلمة السر">
    <button onclick="login()">ربط حسابي</button>
    <div id="result"></div>
    <div class="note">🔒 أمان: كلمة السر بتنبعت مباشرة لموقع الجامعة الرسمي moodle.alazhar.edu.ps، وما بتمر على سيرفر البوت أبداً. البوت بيوصله التوكن بس.</div>
    </div>
    <script>
    async function login(){
      const u=document.getElementById('u').value;
      const p=document.getElementById('p').value;
      document.getElementById('result').innerHTML='⏳ جاري الربط...';
      try{
        const res=await fetch('http://moodle.alazhar.edu.ps/login/token.php?username='+encodeURIComponent(u)+'&password='+encodeURIComponent(p)+'&service=moodle_mobile_app');
        const data=await res.json();
        if(data.token){
          document.getElementById('result').innerHTML='<b style="color:green">✅ تم الربط بنجاح!</b><br><br>انسخ التوكن هاد وابعته للبوت:<br><br><input id="tok" value="'+data.token+'" readonly onclick="this.select()"><br><button onclick="copyTok()">نسخ التوكن</button>';
        } else {
          document.getElementById('result').innerHTML='<b style="color:red">❌ اسم المستخدم أو كلمة السر غلط</b>';
        }
      }catch(e){ document.getElementById('result').innerHTML='❌ المودل مش راضي يرد، جرب بعد شوي'; }
    }
    function copyTok(){ document.getElementById('tok').select(); document.execCommand('copy'); alert('تم النسخ، روح الصقه بالبوت'); }
    </script></body></html>
    """

def run_web():
    port = int(os.environ.get("PORT", 10000))
    app_web.run(host="0.0.0.0", port=port)

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
        [InlineKeyboardButton("📚 موادي", callback_data="courses")],
        [InlineKeyboardButton("📝 واجباتي", callback_data="assignments")],
        [InlineKeyboardButton("❓ كيف اربط", callback_data="how")],
    ])

def back_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]
    ])

MAIN_TEXT = "🎓 *Azhar Plus*\n━━━━━━━━━━━━\n\nاختر من القائمة 👇"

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
            "❓ *كيف تربط حسابك؟*\n━━━━━━━━━━━━\n\n"
            "1️⃣ اضغط ربط حسابي\n"
            "2️⃣ بيفتحلك موقع الربط الرسمي\n"
            "3️⃣ سجل دخول بحساب المودل هناك\n"
            "4️⃣ انسخ التوكن وابعته هون\n\n"
            "🔒 كلمة السر بتنكتب بموقع الجامعة بس، ما بتوصل للبوت.",
            reply_markup=back_menu(), parse_mode="Markdown"
        )
    elif query.data == "link":
        await query.edit_message_text(
            "🔗 *ربط حسابي*\n━━━━━━━━━━━━\n\n"
            "اضغط الزر تحت، سجل دخول بموقع الجامعة، وانسخ التوكن وابعته هون.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🌐 فتح صفحة الربط الآمنة", url=WEB_URL + "/link")],
                [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]
            ]), parse_mode="Markdown"
        )
    elif query.data == "courses":
        if not context.user_data.get("moodle_token"):
            await query.edit_message_text("⚠️ *لسا ما ربطت حسابك*\n\nاضغط ربط حسابي أول.", reply_markup=back_menu(), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب موادك...")
    elif query.data == "assignments":
        if not context.user_data.get("moodle_token"):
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
        await update.message.reply_text("❌ هاد مش توكن، اضغط ربط حسابي وجيبه من صفحة الربط")
        return
    try:
        r = requests.get(MOODLE + "/webservice/rest/server.php", params={"wstoken": token, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"}, timeout=15)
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
