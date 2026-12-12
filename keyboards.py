from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K

from config import Config


# ==========================================
# AZHAR PLUS 2.1
# KEYBOARD & INTERFACE ENGINE
# ==========================================

VERSION = "2.1.0"

FEATURE_DEFAULTS = {
    "grades": True,
    "study": True,
    "planner": True,
    "flashcards": True,
    "analytics": True,
    "focus": True,
    "ai": True,
    "ai_chat": True,
    "ai_pdf": True,
    "ai_image": True,
    "ai_voice": True,
    "ai_lecture": True,
    "ai_summary": True,
    "ai_translate": True,
    "ai_flashcards": True,
    "ai_planner": True,
    "smart_exam": True,
    "exam_sos": True
}


# ==========================================
# GENERAL HELPERS
# ==========================================

def is_admin(tg_id):

    try:
        return int(tg_id) in Config.ADMIN_IDS

    except (ValueError, TypeError):
        return False


def button(text, data):

    return B(
        text=text,
        callback_data=data
    )


def url_button(text, url):

    return B(
        text=text,
        url=url
    )


def keyboard(rows):

    return K([
        row for row in rows if row
    ])


def feature_enabled(features, name):

    if features is None:

        return FEATURE_DEFAULTS.get(
            name, True
        )

    value = features.get(
        name,
        FEATURE_DEFAULTS.get(name, True)
    )

    if isinstance(value, str):

        return value.lower() in (
            "1",
            "true",
            "yes",
            "on"
        )

    return bool(value)


def ai_enabled(features=None):

    return bool(
        Config.AI_ENABLED
        and Config.AI_API_KEY
        and Config.AI_MODEL
        and feature_enabled(features, "ai")
    )


def ai_feature_enabled(features, name):

    return (
        ai_enabled(features)
        and feature_enabled(features, name)
    )


def short(value, limit=60):

    return str(
        value or ""
    ).strip()[:limit]


# ==========================================
# NAVIGATION BUTTONS
# ==========================================

def back_button():

    return [
        button(
            "🏠 الرئيسية",
            "home"
        )
    ]


def back_menu():

    return keyboard([
        back_button()
    ])


def back_to(text, data):

    return [
        button(text, data)
    ]


def cancel_kb():

    return keyboard([
        [
            button(
                "❌ إلغاء",
                "cancel_link"
            )
        ]
    ])


def session_expired_kb():

    return keyboard([
        [
            button(
                "🔄 إعادة ربط الحساب",
                "relink"
            )
        ],
        [
            button(
                "🎧 الدعم والمساعدة",
                "sup_menu"
            )
        ],
        back_button()
    ])


def support_button():

    return [
        button(
            "🎧 الدعم والمساعدة",
            "sup_menu"
        )
    ]


def study_back():

    return [
        [
            button(
                "↩ مركز الدراسة",
                "study"
            )
        ],
        back_button()
    ]


def ai_back():

    return [
        [
            button(
                "↩ Azhar Intelligence",
                "ai"
            )
        ],
        back_button()
    ]


def admin_back():

    return [
        [
            button(
                "↩ مركز التحكم",
                "admin"
            )
        ],
        back_button()
    ]


# ==========================================
# PAGINATION
# ==========================================

def pagination(page, maximum, prefix):

    row = []

    if page > 0:

        row.append(
            button(
                "◀ السابق",
                f"{prefix}{page - 1}"
            )
        )

    if page < maximum:

        row.append(
            button(
                "التالي ▶",
                f"{prefix}{page + 1}"
            )
        )

    return [row] if row else []


# ==========================================
# MAIN MENU
# ==========================================

def main_menu(
    user=None,
    tg_id=None,
    features=None
):

    rows = []

    if not user:

        text = (
            "🎓 Azhar Plus 2.1\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "أهلاً بك 👋\n\n"

            "اربط حسابك الجامعي للبدء."
        )

        rows.extend([
            [
                button(
                    "🔗 ربط حسابي",
                    "link"
                )
            ],
            [
                button(
                    "❓ المساعدة",
                    "help"
                ),
                button(
                    "ℹ️ عن البوت",
                    "about"
                )
            ],
            support_button()
        ])

    else:

        fullname = short(
            user.get("fullname") or "طالب",
            150
        )

        first_name = (
            fullname.split()[0]
            if fullname else "طالب"
        )

        text = (
            "🎓 Azhar Plus 2.1\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            f"أهلاً بك، {first_name} 👋"
        )

        if ai_enabled(features):

            rows.append([
                button(
                    "✨ AZHAR INTELLIGENCE",
                    "ai"
                )
            ])

        rows.append([
            button("📚 موادي", "courses"),
            button("📝 واجباتي", "assign")
        ])

        row = [
            button("📋 اختباراتي", "quizzes")
        ]

        if feature_enabled(features, "grades"):

            row.append(
                button("📊 علاماتي", "grades")
            )

        rows.append(row)

        row = [
            button("📅 التقويم", "calendar")
        ]

        if feature_enabled(features, "planner"):

            row.append(
                button(
                    "🗓 جدولي الدراسي",
                    "st_planner"
                )
            )

        rows.append(row)

        row = []

        if feature_enabled(features, "study"):

            row.append(
                button(
                    "📖 متابعة المحاضرات",
                    "study"
                )
            )

        if feature_enabled(features, "flashcards"):

            row.append(
                button(
                    "🧠 بطاقات المراجعة",
                    "st_cards"
                )
            )

        if row:
            rows.append(row)

        row = []

        if ai_feature_enabled(
            features,
            "smart_exam"
        ):

            row.append(
                button(
                    "🎯 اختبر نفسك",
                    "smart_exam"
                )
            )

        if ai_feature_enabled(
            features,
            "exam_sos"
        ):

            row.append(
                button(
                    "🚨 طوارئ الامتحان",
                    "exam_sos"
                )
            )

        if row:
            rows.append(row)

        row = []

        if feature_enabled(features, "analytics"):

            row.append(
                button(
                    "📈 إحصائياتي",
                    "analytics"
                )
            )

        if feature_enabled(features, "focus"):

            row.append(
                button(
                    "⏱ وضع التركيز",
                    "focus"
                )
            )

        if row:
            rows.append(row)

        rows.extend([
            [
                button(
                    "🔔 الإشعارات",
                    "settings"
                ),
                button(
                    "👤 حسابي",
                    "account"
                )
            ],
            [
                url_button(
                    "🌐 منصة Moodle",
                    Config.MOODLE_URL
                )
            ],
            support_button()
        ])

    if is_admin(tg_id):

        rows.append([
            button(
                "🛡 مركز التحكم",
                "admin"
            )
        ])

    return text, keyboard(rows)


# ==========================================
# ACCOUNT MENU
# ==========================================

def account_menu(user):

    name = short(
        user.get("fullname") or "غير معروف",
        150
    )

    number = short(
        user.get("university_number")
        or "غير متوفر",
        50
    )

    notifications = (
        "مفعلة ✅"
        if user.get("notifications")
        else "متوقفة 🔕"
    )

    text = (
        "👤 حسابي الجامعي\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        f"الاسم: {name}\n\n"

        f"🎓 الرقم الجامعي: {number}\n\n"

        "🔗 حالة الربط: مرتبط\n\n"

        f"🔔 الإشعارات: {notifications}\n\n"

        f"📱 الإصدار: {VERSION}"
    )

    return text, keyboard([
        [
            button(
                "🔔 إعدادات الإشعارات",
                "settings"
            )
        ],
        [
            button(
                "📊 إحصائياتي",
                "analytics"
            )
        ],
        [
            button(
                "🔄 إعادة ربط الحساب",
                "relink"
            )
        ],
        [
            button(
                "🔓 فك الربط",
                "unlink"
            )
        ],
        [
            button(
                "🔒 الخصوصية والأمان",
                "privacy"
            ),
            button(
                "ℹ️ عن البوت",
                "about"
            )
        ],
        support_button(),
        back_button()
    ])


# ==========================================
# AZHAR INTELLIGENCE
# ==========================================

def ai_menu(
    features=None,
    capabilities=None
):

    if not ai_enabled(features):

        return (
            "✨ AZHAR INTELLIGENCE\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "الخدمة غير مفعلة حالياً.",
            back_menu()
        )

    if capabilities is None:

        from ai_engine import capabilities as get_caps

        capabilities = get_caps()

    rows = []

    text = (
        "✨ AZHAR INTELLIGENCE\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "مساعدك الجامعي الذكي.\n\n"

        "اختر الخدمة التي تريد استخدامها."
    )

    if ai_feature_enabled(features, "ai_chat"):

        rows.append([
            button(
                "💬 المحادثة الذكية",
                "ai_chat"
            )
        ])

    row = []

    if ai_feature_enabled(features, "ai_pdf"):

        row.append(
            button(
                "📄 تحليل PDF",
                "ai_pdf"
            )
        )

    if (
        capabilities.get("vision")
        and ai_feature_enabled(features, "ai_image")
    ):

        row.append(
            button(
                "📷 تحليل الصور",
                "ai_image"
            )
        )

    if row:
        rows.append(row)

    row = []

    if ai_feature_enabled(features, "ai_lecture"):

        row.append(
            button(
                "📚 شرح المحاضرات",
                "ai_lecture"
            )
        )

    if ai_feature_enabled(features, "ai_summary"):

        row.append(
            button(
                "📝 التلخيص",
                "ai_summary"
            )
        )

    if row:
        rows.append(row)

    row = []

    if ai_feature_enabled(features, "ai_translate"):

        row.append(
            button(
                "🌐 الترجمة",
                "ai_translate"
            )
        )

    if (
        capabilities.get("audio")
        and ai_feature_enabled(features, "ai_voice")
    ):

        row.append(
            button(
                "🎙 المساعد الصوتي",
                "ai_voice"
            )
        )

    if row:
        rows.append(row)

    if ai_feature_enabled(features, "smart_exam"):

        rows.append([
            button(
                "🎯 إنشاء اختبار ذكي",
                "smart_exam"
            )
        ])

    if (
        feature_enabled(features, "flashcards")
        and ai_feature_enabled(features, "ai_flashcards")
    ):

        rows.append([
            button(
                "🧠 إنشاء بطاقات بالذكاء الاصطناعي",
                "ai_flashcards"
            )
        ])

    if (
        feature_enabled(features, "planner")
        and ai_feature_enabled(features, "ai_planner")
    ):

        rows.append([
            button(
                "🗓 مساعد التخطيط الدراسي",
                "ai_planner"
            )
        ])

    if ai_feature_enabled(features, "exam_sos"):

        rows.append([
            button(
                "🚨 طوارئ الامتحان",
                "exam_sos"
            )
        ])

    rows.extend([
        [
            button(
                "📊 استخدامي اليومي",
                "ai_usage"
            )
        ],
        [
            button(
                "🔒 خصوصية الذكاء الاصطناعي",
                "ai_privacy"
            )
        ],
        back_button()
    ])

    return text, keyboard(rows)


# ==========================================
# AI CONSENT
# ==========================================

def ai_consent_menu():

    text = (
        "🔒 خصوصية Azhar Intelligence\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "تعتمد الخدمة على مزود Groq "
        "لمعالجة المحتوى بالذكاء الاصطناعي.\n\n"

        "قد يتم إرسال النصوص أو محتوى الملفات "
        "أو الصور أو التسجيلات التي تختارها "
        "إلى مزود الخدمة لمعالجتها.\n\n"

        "لا ترسل كلمات مرور أو بيانات حساسة "
        "أو معلومات شخصية غير ضرورية.\n\n"

        "لا يتم إرسال بيانات ربط حسابك الجامعي "
        "أو مفاتيح الوصول إلى نموذج الذكاء الاصطناعي.\n\n"

        "هل توافق على معالجة المحتوى؟"
    )

    return text, keyboard([
        [
            button(
                "✅ أوافق على المعالجة",
                "ai_consent_yes"
            )
        ],
        [
            button(
                "❌ لا أوافق",
                "ai_consent_no"
            )
        ],
        back_button()
    ])


# ==========================================
# AI INPUT MODES
# ==========================================

def ai_source_menu(mode):

    allowed = {
        "exam",
        "flashcards",
        "lecture",
        "summary",
        "translate",
        "sos"
    }

    if mode not in allowed:

        raise ValueError(
            "Unsupported AI source mode"
        )

    return keyboard([
        [
            button(
                "✍️ إرسال نص",
                f"ai_source_{mode}_text"
            )
        ],
        [
            button(
                "📄 رفع ملف PDF",
                f"ai_source_{mode}_pdf"
            )
        ],
        [
            button(
                "📚 اختيار محتوى من موادي",
                f"ai_source_{mode}_course"
            )
        ],
        *ai_back()
    ])


def ai_result_menu():

    return keyboard([
        [
            button(
                "✨ سؤال أو طلب جديد",
                "ai"
            )
        ],
        back_button()
    ])


# ==========================================
# COURSE MENU
# ==========================================

def course_menu(
    course_id,
    counts=None,
    features=None
):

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
            button(
                f"📄 الملفات ({files})",
                f"files_{cid}"
            ),
            button(
                f"📚 المحاضرات ({lectures})",
                f"lect_{cid}"
            )
        ],
        [
            button(
                f"🎬 الفيديوهات ({videos})",
                f"videos_{cid}"
            ),
            button(
                f"📢 الإعلانات ({announcements})",
                f"announce_{cid}"
            )
        ],
        [
            button(
                f"📝 الواجبات ({assignments})",
                f"assign_course_{cid}"
            ),
            button(
                f"📋 الاختبارات ({quizzes})",
                f"qcourse_{cid}"
            )
        ]
    ]

    row = []

    if feature_enabled(features, "grades"):

        row.append(
            button(
                "📊 علامات المادة",
                f"grades_course_{cid}"
            )
        )

    if feature_enabled(features, "study"):

        row.append(
            button(
                "📈 تقدمي في المادة",
                f"progress_{cid}"
            )
        )

    if row:
        rows.append(row)

    if ai_enabled(features):

        rows.append([
            button(
                "✨ مساعد المادة الذكي",
                f"ai_course_{cid}"
            )
        ])

    rows.extend([
        [
            button(
                "↩ العودة لموادي",
                "courses"
            )
        ],
        back_button()
    ])

    return keyboard(rows)


# ==========================================
# COURSE AI MENU
# ==========================================

def course_ai_menu(course_id):

    cid = int(course_id)

    return keyboard([
        [
            button(
                "📚 شرح محتوى المادة",
                f"ai_courseact_{cid}_lecture"
            )
        ],
        [
            button(
                "📝 تلخيص المحتوى",
                f"ai_courseact_{cid}_summary"
            )
        ],
        [
            button(
                "🧠 إنشاء بطاقات مراجعة",
                f"ai_courseact_{cid}_flashcards"
            )
        ],
        [
            button(
                "🎯 إنشاء اختبار تدريبي",
                f"ai_courseact_{cid}_exam"
            )
        ],
        [
            button(
                "↩ العودة للمادة",
                f"c_{cid}"
            )
        ],
        back_button()
    ])


# ==========================================
# GRADES MENU
# ==========================================

def grades_menu(
    courses,
    page=0,
    page_size=6
):

    courses = list(courses or [])

    page_size = max(
        1, min(int(page_size), 10)
    )

    maximum = max(
        0,
        (len(courses) - 1) // page_size
    )

    page = min(
        max(0, int(page)),
        maximum
    )

    rows = []

    start = page * page_size

    for item in courses[start:start + page_size]:

        cid = int(
            item.get("course_id")
            or item["id"]
        )

        name = short(
            item.get("course_name")
            or item.get("fullname")
            or "مادة",
            40
        )

        grade = item.get("grade")

        grade_text = (
            "—" if grade is None
            else short(grade, 15)
        )

        rows.append([
            button(
                f"📊 {name} | {grade_text}",
                f"grades_course_{cid}"
            )
        ])

    rows.extend(
        pagination(
            page,
            maximum,
            "grades_page_"
        )
    )

    rows.extend([
        [
            button(
                "🔄 تحديث العلامات",
                "grades_refresh"
            )
        ],
        back_button()
    ])

    return keyboard(rows)


def grade_course_menu(
    course_id,
    page=0,
    maximum=0
):

    cid = int(course_id)

    rows = pagination(
        page,
        maximum,
        f"grades_detail_{cid}_"
    )

    rows.extend([
        [
            button(
                "🔄 تحديث",
                f"grades_course_{cid}"
            )
        ],
        [
            button(
                "↩ جميع العلامات",
                "grades"
            ),
            button(
                "📚 فتح المادة",
                f"c_{cid}"
            )
        ],
        back_button()
    ])

    return keyboard(rows)


# ==========================================
# SMART EXAM MENU
# ==========================================

def exam_menu():

    return keyboard([
        [
            button(
                "🧠 إنشاء اختبار جديد",
                "exam_create"
            )
        ],
        [
            button(
                "🎯 مراجعة نقاط الضعف",
                "exam_weakness"
            )
        ],
        [
            button(
                "⏱ محاكاة امتحان",
                "exam_simulation"
            )
        ],
        [
            button(
                "📊 نتائج اختباراتي",
                "st_results_0"
            )
        ],
        *ai_back()
    ])


def exam_count_menu():

    return keyboard([
        [
            button("5 أسئلة", "exam_count_5"),
            button("10 أسئلة", "exam_count_10")
        ],
        [
            button("15 سؤالاً", "exam_count_15"),
            button("20 سؤالاً", "exam_count_20")
        ],
        [
            button(
                "↩ العودة",
                "smart_exam"
            )
        ]
    ])


def exam_difficulty_menu():

    return keyboard([
        [
            button("🟢 سهلة", "exam_level_easy"),
            button("🟡 متوسطة", "exam_level_medium")
        ],
        [
            button("🔴 صعبة", "exam_level_hard"),
            button("🎲 متنوعة", "exam_level_mixed")
        ],
        [
            button(
                "❌ إلغاء",
                "smart_exam"
            )
        ]
    ])


def exam_question_menu(
    attempt_key,
    question_index,
    options=None
):

    key = str(attempt_key)

    index = int(question_index)

    labels = ["A", "B", "C", "D"]

    rows = []

    for choice, label in enumerate(labels):

        text = f"اختيار {label}"

        if options and len(options) == 4:

            text = (
                f"{label}. "
                f"{short(options[choice], 40)}"
            )

        rows.append([
            button(
                text,
                f"exam_answer_{key}_{index}_{choice}"
            )
        ])

    rows.append([
        button(
            "❌ إلغاء الاختبار",
            "exam_cancel_ask"
        )
    ])

    return keyboard(rows)


def exam_result_menu():

    return keyboard([
        [
            button(
                "📖 مراجعة الإجابات",
                "exam_review_0"
            )
        ],
        [
            button(
                "🎯 نقاط الضعف",
                "exam_weakness"
            )
        ],
        [
            button(
                "🔄 اختبار جديد",
                "exam_create"
            )
        ],
        [
            button(
                "📊 سجل النتائج",
                "st_results_0"
            )
        ],
        back_button()
    ])


# ==========================================
# EXAM SOS
# ==========================================

def exam_sos_menu():

    return keyboard([
        [
            button(
                "⏱ 30 دقيقة",
                "ai_sos_time_30"
            ),
            button(
                "⏱ ساعة",
                "ai_sos_time_60"
            )
        ],
        [
            button(
                "⏱ ساعتان",
                "ai_sos_time_120"
            ),
            button(
                "⏱ 3 ساعات",
                "ai_sos_time_180"
            )
        ],
        [
            button(
                "⚙️ مدة مخصصة",
                "ai_sos_time_custom"
            )
        ],
        *ai_back()
    ])


# ==========================================
# STUDY PLANNER
# ==========================================

def planner_menu():

    return keyboard([
        [
            button(
                "✨ إنشاء جدول تلقائي",
                "st_plan_create"
            )
        ],
        [
            button(
                "📅 خطة اليوم",
                "st_tasks_today_0"
            ),
            button(
                "🗓 خطة الأسبوع",
                "st_tasks_week_0"
            )
        ],
        [
            button(
                "📋 جميع المهام",
                "st_tasks_all_0"
            )
        ],
        [
            button(
                "➕ إضافة مهمة",
                "st_task_add"
            )
        ],
        [
            button(
                "🔄 إعادة تنظيم الجدول",
                "st_plan_rebuild"
            )
        ],
        [
            button(
                "⚙️ إعدادات الدراسة",
                "st_plan_settings"
            )
        ],
        *study_back()
    ])


# ==========================================
# FLASHCARDS
# ==========================================

def flashcards_menu(features=None):

    rows = [
        [
            button(
                "🚀 ابدأ المراجعة",
                "st_cards_review"
            )
        ],
        [
            button(
                "➕ إنشاء بطاقة",
                "st_card_add"
            )
        ],
        [
            button(
                "📚 جميع البطاقات",
                "st_cards_all_0"
            )
        ]
    ]

    if ai_feature_enabled(
        features,
        "ai_flashcards"
    ):

        rows.append([
            button(
                "✨ إنشاء بطاقات ذكية",
                "ai_flashcards"
            )
        ])

    rows.extend(study_back())

    return keyboard(rows)


# ==========================================
# FOCUS MODE
# ==========================================

def focus_menu():

    return keyboard([
        [
            button(
                "⏱ 25 دقيقة",
                "focus_25"
            ),
            button(
                "⏱ 50 دقيقة",
                "focus_50"
            )
        ],
        [
            button(
                "⏱ 90 دقيقة",
                "focus_90"
            ),
            button(
                "⚙️ مدة مخصصة",
                "focus_custom"
            )
        ],
        [
            button(
                "📊 سجل جلساتي",
                "focus_history"
            )
        ],
        *study_back()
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
        "🛡 AZHAR CONTROL CENTER\n"
        "━━━━━━━━━━━━━━━━━━\n\n"

        "مرحباً بك في مركز التحكم.\n\n"

        "👑 الصلاحية: إدارة النظام\n\n"

        f"📱 الإصدار: {VERSION}\n\n"

        "اختر العملية المطلوبة."
    )

    return text, keyboard([
        [
            button(
                "👥 إدارة المستخدمين",
                "admin_users"
            ),
            button(
                "🔎 البحث",
                "admin_search"
            )
        ],
        [
            button(
                "🎧 مركز الدعم",
                "asup_menu"
            )
        ],
        [
            button(
                "📢 مركز المراسلات",
                "admin_broadcast"
            )
        ],
        [
            button(
                "🚫 إدارة الحظر",
                "mod_ac_list_0"
            )
        ],
        [
            button(
                "📊 الإحصائيات",
                "admin_stats"
            ),
            button(
                "📈 نشاط المستخدمين",
                "admin_activity"
            )
        ],
        [
            button(
                "✨ إدارة الذكاء الاصطناعي",
                "admin_ai"
            )
        ],
        [
            button(
                "⚙️ إدارة الخصائص",
                "admin_features"
            )
        ],
        [
            button(
                "📋 سجل المراسلات",
                "admin_history"
            )
        ],
        [
            button(
                "🛠 وضع الصيانة",
                "admin_maintenance"
            ),
            button(
                "⚡ حالة النظام",
                "admin_status"
            )
        ],
        [
            button(
                "⚠️ سجل الأخطاء",
                "admin_errors"
            )
        ],
        back_button()
    ])


# ==========================================
# ADMIN FEATURES
# ==========================================

FEATURE_LABELS = {
    "grades": "📊 العلامات الجامعية",
    "study": "📚 متابعة الدراسة",
    "planner": "🗓 المخطط الدراسي",
    "flashcards": "🧠 بطاقات المراجعة",
    "analytics": "📈 الإحصائيات",
    "focus": "⏱ جلسات التركيز",
    "ai": "✨ الذكاء الاصطناعي",
    "ai_chat": "💬 المحادثة الذكية",
    "ai_pdf": "📄 تحليل PDF",
    "ai_image": "📷 تحليل الصور",
    "ai_voice": "🎙 المساعد الصوتي",
    "ai_lecture": "📚 شرح المحاضرات",
    "ai_summary": "📝 التلخيص",
    "ai_translate": "🌐 الترجمة",
    "ai_flashcards": "🧠 توليد البطاقات",
    "ai_planner": "🗓 التخطيط بالذكاء الاصطناعي",
    "smart_exam": "🎯 الاختبارات الذكية",
    "exam_sos": "🚨 طوارئ الامتحان"
}


def admin_features_menu(
    tg_id,
    features,
    page=0,
    radar=True
):

    if not is_admin(tg_id):

        return back_menu()

    items = list(
        FEATURE_LABELS.items()
    )

    page_size = 8

    maximum = max(
        0,
        (len(items) - 1) // page_size
    )

    page = min(
        max(0, int(page)),
        maximum
    )

    start = page * page_size

    rows = []

    for key, label in items[
        start:start + page_size
    ]:

        enabled = feature_enabled(
            features,
            key
        )

        icon = "🟢" if enabled else "🔴"

        rows.append([
            button(
                f"{icon} {label}",
                f"admin_feature_toggle_{key}"
            )
        ])

    if page == 0:

        rows.append([
            button(
                (
                    "🟢 رادار مودل"
                    if radar
                    else "🔴 رادار مودل"
                ),
                "admin_radar_toggle"
            )
        ])

    rows.extend(
        pagination(
            page,
            maximum,
            "admin_features_page_"
        )
    )

    rows.extend(admin_back())

    return keyboard(rows)


# ==========================================
# BROADCAST MENU
# ==========================================

def broadcast_menu(tg_id):

    if not is_admin(tg_id):

        return back_menu()

    return keyboard([
        [
            button(
                "👥 جميع الطلاب",
                "bc_all"
            )
        ],
        [
            button(
                "🟢 النشطون آخر 5 دقائق",
                "bc_active5"
            )
        ],
        [
            button(
                "🕒 النشطون آخر 24 ساعة",
                "bc_active24"
            )
        ],
        [
            button(
                "👤 طالب محدد",
                "bc_one"
            ),
            button(
                "🎯 طلاب محددون",
                "bc_selected"
            )
        ],
        [
            button(
                "📚 طلاب مادة محددة",
                "bc_courses"
            )
        ],
        [
            button(
                "📋 سجل المراسلات",
                "bc_history"
            )
        ],
        [
            button(
                "↩ مركز التحكم",
                "bc_admin"
            )
        ]
    ])


def broadcast_confirm_kb(
    tg_id,
    confirmation_key=None
):

    if not is_admin(tg_id):

        return back_menu()

    rows = []

    if confirmation_key:

        rows.append([
            button(
                "✅ تأكيد الإرسال",
                f"bc_confirm_{confirmation_key}"
            )
        ])

    else:

        rows.append([
            button(
                "👁 مراجعة الرسالة",
                "bc_preview"
            )
        ])

    rows.extend([
        [
            button(
                "✏️ تعديل الرسالة",
                "bc_edit"
            )
        ],
        [
            button(
                "❌ إلغاء",
                "bc_menu"
            )
        ]
    ])

    return keyboard(rows)


# ==========================================
# USER MANAGEMENT
# ==========================================

def admin_user_menu(
    tg_id,
    target_id
):

    if not is_admin(tg_id):

        return back_menu()

    target = int(target_id)

    return keyboard([
        [
            button(
                "📨 إرسال رسالة",
                f"admin_msg_{target}"
            )
        ],
        [
            button(
                "📊 بيانات الطالب",
                f"admin_info_{target}"
            )
        ],
        [
            button(
                "🎧 طلبات الدعم",
                f"admin_ac_tickets_{target}"
            )
        ],
        [
            button(
                "🚫 حظر المستخدم",
                f"admin_block_{target}"
            ),
            button(
                "✅ إلغاء الحظر",
                f"admin_unblock_{target}"
            )
        ],
        [
            button(
                "🔓 فك الربط الإداري",
                f"admin_ac_unlink_{target}"
            )
        ],
        [
            button(
                "↩ إدارة المستخدمين",
                "admin_users"
            )
        ],
        *admin_back()
    ])


# ==========================================
# AZHAR PLUS 2.1
# END OF KEYBOARD ENGINE
# ==========================================
