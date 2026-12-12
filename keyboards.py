from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K

from config import Config


# ==========================================
# AZHAR PLUS 2.0
# KEYBOARD & INTERFACE ENGINE
# ==========================================


def is_admin(tg_id):

    return (
        tg_id is not None
        and tg_id in Config.ADMIN_IDS
    )


def back_button():

    return [
        B(
            "🏠 القائمة الرئيسية",
            callback_data="home"
        )
    ]


def back_menu():

    return K([back_button()])


def cancel_kb():

    return K([
        [
            B(
                "❌ إلغاء",
                callback_data="cancel_link"
            )
        ]
    ])


def session_expired_kb():

    return K([
        [
            B(
                "🔄 إعادة ربط الحساب",
                callback_data="relink"
            )
        ],
        back_button()
    ])


# ==========================================
# MAIN MENU
# ==========================================

def main_menu(user=None, tg_id=None):

    if not user:

        text = (
            "🎓 AZHAR PLUS 2.0\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "أهلاً بك في مساعدك الجامعي الذكي!\n\n"
            "✨ تجربة جامعية مختلفة بالكامل.\n\n"
            "📚 متابعة المواد والمحاضرات\n"
            "📝 متابعة الواجبات والاختبارات\n"
            "🤖 مساعد بالذكاء الاصطناعي\n"
            "🧠 اختبارات تدريبية ذكية\n"
            "📅 تنظيم جدولك الدراسي\n"
            "📊 تحليل إنجازك الدراسي\n"
            "🔔 إشعارات وتذكيرات تلقائية\n\n"
            "اربط حسابك الجامعي للبدء 👇\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "جامعة الأزهر - غزة\n"
            "خدمة طلابية غير رسمية\n"
            "👨‍💻 تطوير: علي شبير"
        )

        rows = [
            [
                B(
                    "🔗 ربط حسابي",
                    callback_data="link"
                )
            ],
            [
                B(
                    "❓ كيف أبدأ؟",
                    callback_data="help"
                )
            ],
            [
                B(
                    "ℹ️ عن Azhar Plus",
                    callback_data="about"
                )
            ]
        ]

    else:

        name = str(
            user.get("fullname", "طالب")
        )

        text = (
            "🎓 AZHAR PLUS 2.0\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            f"أهلاً وسهلاً بك، {name} 👋\n\n"
            "✅ حسابك الجامعي مرتبط\n\n"
            "مساعدك الجامعي الذكي.\n"
            "كل ما تحتاجه للدراسة في مكان واحد.\n\n"
            "✨ ماذا تريد أن تنجز اليوم؟\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "AZHAR INTELLIGENCE"
        )

        rows = []

        if Config.AI_ENABLED:

            rows.append([
                B(
                    "✨ AZHAR AI",
                    callback_data="ai"
                )
            ])

        rows.extend([
            [
                B(
                    "📚 موادي",
                    callback_data="courses"
                ),
                B(
                    "📝 واجباتي",
                    callback_data="assign"
                )
            ],
            [
                B(
                    "⏱ اختباراتي",
                    callback_data="quizzes"
                ),
                B(
                    "📅 المواعيد",
                    callback_data="calendar"
                )
            ],
            [
                B(
                    "🧠 اختبر نفسك",
                    callback_data="smart_exam"
                ),
                B(
                    "🗓 جدولي الذكي",
                    callback_data="planner"
                )
            ],
            [
                B(
                    "📊 مستواي الدراسي",
                    callback_data="analytics"
                ),
                B(
                    "📖 بطاقات المراجعة",
                    callback_data="flashcards"
                )
            ],
            [
                B(
                    "🎯 وضع التركيز",
                    callback_data="focus"
                ),
                B(
                    "🚨 طوارئ الامتحان",
                    callback_data="exam_sos"
                )
            ],
            [
                B(
                    "🔔 الإشعارات",
                    callback_data="settings"
                ),
                B(
                    "⚙️ حسابي",
                    callback_data="account"
                )
            ],
            [
                B(
                    "🌐 منصة Moodle",
                    url=Config.MOODLE_URL
                )
            ]
        ])

    if is_admin(tg_id):

        rows.append([
            B(
                "🛡 لوحة تحكم المطور",
                callback_data="admin"
            )
        ])

    return text, K(rows)


# ==========================================
# ACCOUNT MENU
# ==========================================

def account_menu(user):

    name = user.get(
        "fullname",
        "غير معروف"
    )

    notifications = (
        "مفعلة ✅"
        if user.get("notifications")
        else "متوقفة 🔕"
    )

    text = (
        "⚙️ حسابي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 الاسم: {name}\n\n"
        "🔗 حالة الربط: مرتبط\n\n"
        f"🔔 الإشعارات: {notifications}\n\n"
        f"📱 الإصدار: {Config.APP_VERSION}"
    )

    return text, K([
        [
            B(
                "🔔 إعدادات الإشعارات",
                callback_data="settings"
            )
        ],
        [
            B(
                "📊 إحصائياتي",
                callback_data="analytics"
            )
        ],
        [
            B(
                "🔄 إعادة ربط الحساب",
                callback_data="relink"
            )
        ],
        [
            B(
                "🔓 فك الربط",
                callback_data="unlink"
            )
        ],
        [
            B(
                "🔒 الخصوصية والأمان",
                callback_data="privacy"
            )
        ],
        [
            B(
                "ℹ️ عن البوت",
                callback_data="about"
            )
        ],
        back_button()
    ])


# ==========================================
# AZHAR AI MENU
# ==========================================

def ai_menu():

    text = (
        "✨ AZHAR INTELLIGENCE\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "مرحباً بك في مساعدك الجامعي الذكي!\n\n"
        "اختر الطريقة التي تريد أن أساعدك بها.\n\n"
        "💡 تعلّم، افهم، راجع، واختبر نفسك."
    )

    return text, K([
        [
            B(
                "💬 تحدث مع الذكاء الاصطناعي",
                callback_data="ai_chat"
            )
        ],
        [
            B(
                "📄 تحليل ملف PDF",
                callback_data="ai_pdf"
            ),
            B(
                "📷 تحليل صورة",
                callback_data="ai_image"
            )
        ],
        [
            B(
                "📚 شرح محاضرة",
                callback_data="ai_lecture"
            ),
            B(
                "📝 تلخيص محاضرة",
                callback_data="ai_summary"
            )
        ],
        [
            B(
                "🌐 ترجمة المحتوى",
                callback_data="ai_translate"
            ),
            B(
                "🎙 مساعد صوتي",
                callback_data="ai_voice"
            )
        ],
        [
            B(
                "🧠 إنشاء اختبار ذكي",
                callback_data="smart_exam"
            )
        ],
        [
            B(
                "🚨 طوارئ الامتحان",
                callback_data="exam_sos"
            )
        ],
        [
            B(
                "📊 استخدامي للذكاء الاصطناعي",
                callback_data="ai_usage"
            )
        ],
        back_button()
    ])


# ==========================================
# COURSE MENU
# ==========================================

def course_menu(course_id, counts=None):

    counts = counts or {}

    cid = int(course_id)

    files = counts.get("files", 0)
    lectures = counts.get("lectures", 0)
    videos = counts.get("videos", 0)
    assignments = counts.get("assignments", 0)
    quizzes = counts.get("quizzes", 0)
    announcements = counts.get("announcements", 0)

    rows = [
        [
            B(
                f"📄 الملفات ({files})",
                callback_data=f"files_{cid}"
            ),
            B(
                f"🎥 المحاضرات ({lectures})",
                callback_data=f"lect_{cid}"
            )
        ],
        [
            B(
                f"🎬 الفيديوهات ({videos})",
                callback_data=f"videos_{cid}"
            ),
            B(
                f"📢 الإعلانات ({announcements})",
                callback_data=f"announce_{cid}"
            )
        ],
        [
            B(
                f"📝 الواجبات ({assignments})",
                callback_data=f"assign_course_{cid}"
            ),
            B(
                f"⏱ الاختبارات ({quizzes})",
                callback_data=f"qcourse_{cid}"
            )
        ]
    ]

    if Config.AI_ENABLED:

        rows.append([
            B(
                "✨ مساعد المادة الذكي",
                callback_data=f"ai_course_{cid}"
            )
        ])

    rows.extend([
        [
            B(
                "📊 تقدمي في المادة",
                callback_data=f"progress_{cid}"
            )
        ],
        [
            B(
                "↩ العودة لموادي",
                callback_data="courses"
            )
        ],
        back_button()
    ])

    return K(rows)


# ==========================================
# SMART EXAM MENU
# ==========================================

def exam_menu():

    return K([
        [
            B(
                "🧠 إنشاء اختبار جديد",
                callback_data="exam_create"
            )
        ],
        [
            B(
                "🎯 اختبر نقاط ضعفك",
                callback_data="exam_weakness"
            )
        ],
        [
            B(
                "⏱ محاكاة امتحان",
                callback_data="exam_simulation"
            )
        ],
        [
            B(
                "📊 نتائج اختباراتي",
                callback_data="exam_results"
            )
        ],
        back_button()
    ])


# ==========================================
# SMART PLANNER
# ==========================================

def planner_menu():

    return K([
        [
            B(
                "✨ إنشاء جدول ذكي",
                callback_data="planner_create"
            )
        ],
        [
            B(
                "📅 خطة اليوم",
                callback_data="planner_today"
            ),
            B(
                "🗓 خطة الأسبوع",
                callback_data="planner_week"
            )
        ],
        [
            B(
                "➕ إضافة مهمة",
                callback_data="planner_add"
            )
        ],
        [
            B(
                "🔄 إعادة تنظيم الجدول",
                callback_data="planner_rebuild"
            )
        ],
        [
            B(
                "⚙️ إعدادات الدراسة",
                callback_data="planner_settings"
            )
        ],
        back_button()
    ])


# ==========================================
# FOCUS MODE
# ==========================================

def focus_menu():

    return K([
        [
            B(
                "⏱ 25 دقيقة",
                callback_data="focus_25"
            ),
            B(
                "⏱ 50 دقيقة",
                callback_data="focus_50"
            )
        ],
        [
            B(
                "⏱ 90 دقيقة",
                callback_data="focus_90"
            ),
            B(
                "⚙️ مدة مخصصة",
                callback_data="focus_custom"
            )
        ],
        [
            B(
                "📊 سجل جلساتي",
                callback_data="focus_history"
            )
        ],
        back_button()
    ])


# ==========================================
# ADMIN DASHBOARD
# ==========================================

def admin_menu(tg_id):

    if not is_admin(tg_id):

        return (
            "⛔ ليس لديك صلاحية الإدارة.",
            back_menu()
        )

    text = (
        "🛡 AZHAR ADMIN\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "مرحباً بك في مركز التحكم.\n\n"
        "👑 الصلاحية: إدارة النظام\n\n"
        "من هنا يمكنك إدارة المستخدمين "
        "والإعلانات والذكاء الاصطناعي "
        "ومتابعة حالة البوت.\n\n"
        f"📱 الإصدار: {Config.APP_VERSION}\n\n"
        "اختر العملية المطلوبة 👇"
    )

    return text, K([
        [
            B(
                "📢 إرسال رسالة عامة",
                callback_data="admin_broadcast"
            )
        ],
        [
            B(
                "📨 مراسلة طالب",
                callback_data="admin_message"
            ),
            B(
                "👥 مراسلة مجموعة",
                callback_data="admin_group"
            )
        ],
        [
            B(
                "👤 إدارة المستخدمين",
                callback_data="admin_users"
            ),
            B(
                "🔎 البحث عن طالب",
                callback_data="admin_search"
            )
        ],
        [
            B(
                "📊 إحصائيات البوت",
                callback_data="admin_stats"
            )
        ],
        [
            B(
                "✨ إدارة الذكاء الاصطناعي",
                callback_data="admin_ai"
            )
        ],
        [
            B(
                "⚙️ إدارة الخصائص",
                callback_data="admin_features"
            )
        ],
        [
            B(
                "🛠 وضع الصيانة",
                callback_data="admin_maintenance"
            ),
            B(
                "⚡ حالة النظام",
                callback_data="admin_status"
            )
        ],
        [
            B(
                "📋 سجل الإعلانات",
                callback_data="admin_history"
            )
        ],
        [
            B(
                "⚠️ سجل الأخطاء",
                callback_data="admin_errors"
            )
        ],
        back_button()
    ])


# ==========================================
# ADMIN BROADCAST TYPES
# ==========================================

def broadcast_menu(tg_id):

    if not is_admin(tg_id):

        return back_menu()

    return K([
        [
            B(
                "👥 جميع الطلاب",
                callback_data="admin_send_all"
            )
        ],
        [
            B(
                "👤 طالب محدد",
                callback_data="admin_send_one"
            )
        ],
        [
            B(
                "🎯 طلاب محددون",
                callback_data="admin_send_selected"
            )
        ],
        [
            B(
                "📚 طلاب مادة محددة",
                callback_data="admin_send_course"
            )
        ],
        [
            B(
                "↩ لوحة التحكم",
                callback_data="admin"
            )
        ]
    ])


# ==========================================
# BROADCAST CONFIRMATION
# ==========================================

def broadcast_confirm_kb(tg_id):

    if not is_admin(tg_id):

        return back_menu()

    return K([
        [
            B(
                "✅ تأكيد الإرسال",
                callback_data="admin_confirm_send"
            )
        ],
        [
            B(
                "✏️ تعديل الرسالة",
                callback_data="admin_edit_message"
            )
        ],
        [
            B(
                "❌ إلغاء الإرسال",
                callback_data="admin_cancel_send"
            )
        ]
    ])


# ==========================================
# USER MANAGEMENT
# ==========================================

def admin_user_menu(tg_id, target_id):

    if not is_admin(tg_id):

        return back_menu()

    target = int(target_id)

    return K([
        [
            B(
                "📨 إرسال رسالة",
                callback_data=f"admin_msg_{target}"
            )
        ],
        [
            B(
                "📊 نشاط الطالب",
                callback_data=f"admin_info_{target}"
            )
        ],
        [
            B(
                "🚫 حظر المستخدم",
                callback_data=f"admin_block_{target}"
            ),
            B(
                "✅ إلغاء الحظر",
                callback_data=f"admin_unblock_{target}"
            )
        ],
        [
            B(
                "↩ إدارة المستخدمين",
                callback_data="admin_users"
            )
        ],
        [
            B(
                "🛡 لوحة التحكم",
                callback_data="admin"
            )
        ]
    ])
