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

def menu_for(user_data):
    if user_data.get("moodle_token"):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📚 موادي", callback_data="courses")],
            [InlineKeyboardButton("📝 واجباتي", callback_data="assignments")],
            [InlineKeyboardButton("🔓 فك الربط", callback_data="unlink")],
        ])
    else:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔗 ربط حسابي", callback_data="link")],
            [InlineKeyboardButton("❓ كيف اربط؟", callback_data="how")],
        ])

def back_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")]
    ])

def cancel_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ إلغاء والرجوع", callback_data="cancel_link")]
    ])

def retry_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 حاول تاني بنفس الرقم", callback_data="retry_password")],
        [InlineKeyboardButton("✏️ غيّر الرقم الجامعي", callback_data="link")],
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")],
    ])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("step", None)
    context.user_data.pop("username", None)
    if context.user_data.get("moodle_token"):
        text = "🎓 *أهلاً رجعت فيك*\n\nحسابك مربوط ✅\nاختر من القائمة 👇"
    else:
        text = (
            "🎓 *أهلاً فيك بـ Azhar Plus*\n\n"
            "بوتك لمتابعة مودل جامعة الأزهر - غزة\n\n"
            "🔒 *أمانك:*\n"
            "كلمة السر ما بتنحفظ أبداً، بتنحذف أول ما توصل.\n"
            "بنحفظ التوكن بس.\n\n"
            "👨‍💻 صنع بواسطة *علي شبير*"
        )
    await update.message.reply_text(text, reply_markup=menu_for(context.user_data), parse_mode="Markdown")

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "home":
        context.user_data.pop("step", None)
        context.user_data.pop("username", None)
        if context.user_data.get("moodle_token"):
            text = "🎓 *Azhar Plus*\n━━━━━━━━━━━━\n\nحسابك مربوط ✅\nاختر من القائمة 👇"
        else:
            text = "🎓 *Azhar Plus*\n━━━━━━━━━━━━\n\nلسا ما ربطت حسابك 👇"
        await query.edit_message_text(text, reply_markup=menu_for(context.user_data), parse_mode="Markdown")

    elif data == "how":
        await query.edit_message_text(
            "❓ *كيف تربط؟*\n━━━━━━━━━━━━\n\n"
            "1️⃣ اضغط ربط حسابي\n"
            "2️⃣ ابعت الرقم الجامعي\n"
            "3️⃣ ابعت كلمة السر\n\n"
            "🔒 كلمة السر بتنحذف فوراً وما بتنحفظ.\n"
            "💡 بعد الربط فيك تغيّر كلمة السر والبوت بيضل شغال.",
            reply_markup=back_menu(), parse_mode="Markdown"
        )

    elif data == "cancel_link":
        context.user_data.pop("step", None)
        context.user_data.pop("username", None)
        await query.edit_message_text(
            "❌ تم إلغاء الربط.\n\nرجعت للقائمة الرئيسية 👇",
            reply_markup=menu_for(context.user_data), parse_mode="Markdown"
        )

    elif data == "link":
        if context.user_data.get("moodle_token"):
            await query.edit_message_text("✅ انت رابط حسابك أصلاً.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
            return
        context.user_data["step"] = "wait_username"
        context.user_data.pop("username", None)
        await query.edit_message_text(
            "🔗 *ربط حسابي*\n━━━━━━━━━━━━\n\n"
            "ابعت *الرقم الجامعي* تبعك\n"
            "مثال: `202100123`\n\n"
            "🔒 كلمة السر ما بتنحفظ، بتنحذف فوراً.",
            reply_markup=cancel_menu(), parse_mode="Markdown"
        )

    elif data == "retry_password":
        if not context.user_data.get("username"):
            context.user_data["step"] = "wait_username"
            await query.edit_message_text("ابعت الرقم الجامعي تاني:", reply_markup=cancel_menu(), parse_mode="Markdown")
            return
        context.user_data["step"] = "wait_password"
        await query.edit_message_text(
            f"🔄 *حاول تاني*\n\nالرقم الجامعي: `{context.user_data.get('username')}`\n\nهلأ ابعت *كلمة السر* تاني، وتأكد انها صح.",
            reply_markup=cancel_menu(), parse_mode="Markdown"
        )

    elif data == "unlink":
        context.user_data.clear()
        await query.edit_message_text("✅ تم فك الربط، التوكن انحذف.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")

    elif data == "courses":
        if not context.user_data.get("moodle_token"):
            await query.edit_message_text("⚠️ لسا ما ربطت حسابك.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
            return
        await query.message.reply_text("⏳ جاري جلب موادك...")

    elif data == "assignments":
        if not context.user_data.get("moodle_token"):
            await query.edit_message_text("⚠️ لسا ما ربطت حسابك.", reply_markup=menu_for(context.user_data), parse_mode="Markdown")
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
            f"الرقم الجامعي: `{text}` ✅\n\nهلأ ابعت *كلمة السر* تبعت المودل\n\n🔒 رح تنحذف أول ما توصل، وما رح تنحفظ.",
            reply_markup=cancel_menu(), parse_mode="Markdown"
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
        error_msg = ""
        try:
            r = requests.post(
                MOODLE + "/login/token.php",
                data={"username": username, "password": password, "service": "moodle_mobile_app"},
                timeout=15
            )
            print("TOKEN RESPONSE:", r.text)
            data = r.json()
            token = data.get("token")
            if not token:
                error_msg = data.get("errorcode", "") + " - " + data.get("message", "")
            if token:
                r2 = requests.get(
                    MOODLE + "/webservice/rest/server.php",
                    params={"wstoken": token, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"},
                    timeout=15
                )
                fullname = r2.json().get("fullname", "")
        except Exception as e:
            error_msg = str(e)

        password = None
        context.user_data.pop("step", None)
        try:
            await wait_msg.delete()
        except:
            pass

        if token:
            context.user_data.pop("username", None)
            context.user_data["moodle_token"] = token
            await update.message.reply_text(
                f"✅ *تم الربط بنجاح*\n\nأهلاً {fullname}\n\n"
                "🔒 كلمة السر انحذفت وما انحفظت.\n"
                "💡 فيك هلأ تروح تغيّر كلمة السر بالمودل، والبوت بيضل شغال.",
                reply_markup=menu_for(context.user_data), parse_mode="Markdown"
            )
        else:
            context.user_data["step"] = "wait_password"
            await update.message.reply_text(
                f"❌ *ما زبط*\n\n"
                f"الرقم: `{username}`\n"
                f"السبب من المودل: `{error_msg}`\n\n"
                "شو بدك تعمل؟",
                reply_markup=retry_menu(), parse_mode="Markdown"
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
