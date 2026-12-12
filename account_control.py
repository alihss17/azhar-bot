import time

from config import Config
from database import (
    database,
    check_account_restriction
)

from keyboards import is_admin


# ==========================================
# AZHAR ACCOUNT CONTROL
# ==========================================

SCOPES = {
    "moodle": "حظر الحساب الجامعي",
    "pair": "حظر الربط بين الحسابين"
}

MAX_DURATION = 3650 * 86400

PAGE_SIZE = 10


# ==========================================
# ADMIN SECURITY
# ==========================================

def require_admin(admin_id):

    if not is_admin(admin_id):

        raise PermissionError(
            "Administrator access required"
        )


# ==========================================
# SAVE VERIFIED STUDENT IDENTITY
# ==========================================

def save_identity(
    telegram_id,
    moodle_id,
    university_number,
    telegram_username=None
):

    with database() as cur:

        cur.execute("""
            UPDATE users

            SET university_number = %s,

                telegram_username = %s

            WHERE telegram_id = %s

            AND moodle_id = %s
        """, (
            str(university_number).strip(),
            telegram_username,
            telegram_id,
            moodle_id
        ))

        return cur.rowcount > 0


def update_telegram_username(
    telegram_id,
    username
):

    with database() as cur:

        cur.execute("""
            UPDATE users

            SET telegram_username = %s

            WHERE telegram_id = %s

            AND telegram_username
                IS DISTINCT FROM %s
        """, (
            username,
            telegram_id,
            username
        ))


# ==========================================
# ADVANCED STUDENT SEARCH
# ==========================================

def search_students(
    admin_id,
    search="",
    page=0
):

    require_admin(admin_id)

    search = str(
        search or ""
    ).strip()[:100]

    username = search.lstrip("@")

    pattern = f"%{search}%"

    page = max(0, int(page))

    conditions = """
        (
            u.fullname ILIKE %s

            OR u.university_number = %s

            OR CAST(u.telegram_id AS TEXT) = %s

            OR LOWER(u.telegram_username)
                = LOWER(%s)
        )
    """

    params = (
        pattern,
        search,
        search,
        username
    )

    with database() as cur:

        cur.execute(f"""
            SELECT COUNT(*) AS total

            FROM users u

            WHERE {conditions}
        """, params)

        total = cur.fetchone()["total"]

        max_page = max(
            0,
            (total - 1) // PAGE_SIZE
        )

        page = min(page, max_page)

        cur.execute(f"""
            SELECT

                u.telegram_id,

                u.moodle_id,

                u.fullname,

                u.university_number,

                u.telegram_username,

                u.notifications,

                EXISTS (
                    SELECT 1

                    FROM active_admin_blocks b

                    WHERE b.telegram_id =
                        u.telegram_id

                ) AS telegram_blocked,

                EXISTS (
                    SELECT 1

                    FROM active_account_restrictions r

                    WHERE r.moodle_id =
                        u.moodle_id

                    AND r.scope = 'moodle'

                ) AS moodle_blocked,

                EXISTS (
                    SELECT 1

                    FROM active_account_restrictions r

                    WHERE r.moodle_id =
                        u.moodle_id

                    AND r.telegram_id =
                        u.telegram_id

                    AND r.scope = 'pair'

                ) AS pair_blocked

            FROM users u

            WHERE {conditions}

            ORDER BY
                u.fullname,
                u.telegram_id

            LIMIT %s

            OFFSET %s
        """, params + (
            PAGE_SIZE,
            page * PAGE_SIZE
        ))

        students = [
            dict(row)
            for row in cur.fetchall()
        ]

    return (
        students,
        total,
        page,
        max_page
    )


# ==========================================
# GET STUDENT INFORMATION
# ==========================================

def get_student(
    admin_id,
    telegram_id
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT

                telegram_id,

                moodle_id,

                fullname,

                university_number,

                telegram_username,

                notifications

            FROM users

            WHERE telegram_id = %s
        """, (telegram_id,))

        row = cur.fetchone()

        return dict(row) if row else None


# ==========================================
# CHECK EXISTING ACCOUNT RESTRICTIONS
# ==========================================

def get_current_restriction(
    telegram_id
):

    with database() as cur:

        cur.execute("""
            SELECT moodle_id

            FROM users

            WHERE telegram_id = %s
        """, (telegram_id,))

        user = cur.fetchone()

        if not user:
            return None

        return check_account_restriction(
            cur,
            telegram_id,
            user["moodle_id"]
        )


# ==========================================
# APPLY ACCOUNT RESTRICTION
# ==========================================

def apply_restriction(
    admin_id,
    scope,
    moodle_id,
    telegram_id=0,
    university_number=None,
    duration=None,
    reason="",
    notify=True
):

    require_admin(admin_id)

    if scope not in SCOPES:

        raise ValueError(
            "نوع الحظر غير صالح."
        )

    moodle_id = int(moodle_id)

    if moodle_id <= 0:

        raise ValueError(
            "الحساب الجامعي غير صالح."
        )

    if scope == "moodle":

        telegram_id = 0

    else:

        telegram_id = int(telegram_id)

        if telegram_id <= 0:

            raise ValueError(
                "حساب تيليجرام غير صالح."
            )

        if is_admin(telegram_id):

            raise ValueError(
                "لا يمكن حظر حساب الإدارة."
            )

    if duration is not None:

        duration = int(duration)

        if not 1 <= duration <= MAX_DURATION:

            raise ValueError(
                "مدة الحظر غير صالحة."
            )

    reason = str(
        reason or ""
    ).strip()[:1000]

    with database() as cur:

        cur.execute("""
            SELECT telegram_id

            FROM users

            WHERE moodle_id = %s
        """, (moodle_id,))

        linked = cur.fetchall()

        if any(
            is_admin(row["telegram_id"])
            for row in linked
            if scope == "moodle"
            or row["telegram_id"] == telegram_id
        ):

            raise ValueError(
                "لا يمكن حظر حساب الإدارة."
            )

        cur.execute("""
            INSERT INTO account_restrictions (

                scope,

                moodle_id,

                telegram_id,

                university_number,

                reason,

                blocked_by,

                notify_user,

                expires_at

            )

            VALUES (

                %s, %s, %s, %s,

                %s, %s, %s,

                CASE

                    WHEN %s::BIGINT IS NULL

                    THEN NULL

                    ELSE NOW() + (
                        %s::BIGINT
                        * INTERVAL '1 second'
                    )

                END
            )

            ON CONFLICT (
                scope,
                moodle_id,
                telegram_id
            )

            DO UPDATE SET

                university_number =
                    COALESCE(
                        EXCLUDED.university_number,
                        account_restrictions.university_number
                    ),

                reason = EXCLUDED.reason,

                blocked_by = EXCLUDED.blocked_by,

                notify_user = EXCLUDED.notify_user,

                expires_at = EXCLUDED.expires_at,

                created_at = NOW()

            RETURNING *
        """, (
            scope,
            moodle_id,
            telegram_id,
            university_number,
            reason,
            admin_id,
            notify,
            duration,
            duration
        ))

        restriction = dict(
            cur.fetchone()
        )

        cur.execute("""
            INSERT INTO account_restriction_history (

                scope,

                moodle_id,

                telegram_id,

                admin_id,

                action,

                reason,

                expires_at
            )

            VALUES (
                %s, %s, %s, %s,
                'blocked', %s, %s
            )
        """, (
            scope,
            moodle_id,
            telegram_id,
            admin_id,
            reason,
            restriction["expires_at"]
        ))

    return restriction


# ==========================================
# REMOVE ACCOUNT RESTRICTION
# ==========================================

def remove_restriction(
    admin_id,
    scope,
    moodle_id,
    telegram_id=0
):

    require_admin(admin_id)

    if scope not in SCOPES:

        raise ValueError(
            "نوع الحظر غير صالح."
        )

    if scope == "moodle":

        telegram_id = 0

    with database() as cur:

        cur.execute("""
            DELETE FROM account_restrictions

            WHERE scope = %s

            AND moodle_id = %s

            AND telegram_id = %s

            RETURNING *
        """, (
            scope,
            moodle_id,
            telegram_id
        ))

        removed = cur.fetchone()

        if not removed:
            return False

        cur.execute("""
            INSERT INTO account_restriction_history (

                scope,

                moodle_id,

                telegram_id,

                admin_id,

                action,

                reason,

                expires_at
            )

            VALUES (
                %s, %s, %s, %s,
                'unblocked', %s, %s
            )
        """, (
            scope,
            moodle_id,
            telegram_id,
            admin_id,
            removed["reason"],
            removed["expires_at"]
        ))

    return True


# ==========================================
# ACTIVE RESTRICTIONS
# ==========================================

def get_active_restrictions(
    admin_id,
    moodle_id=None,
    telegram_id=None
):

    require_admin(admin_id)

    conditions = []

    params = []

    if moodle_id is not None:

        conditions.append(
            "moodle_id = %s"
        )

        params.append(moodle_id)

    if telegram_id is not None:

        conditions.append(
            "telegram_id = %s"
        )

        params.append(telegram_id)

    where = (
        " WHERE " + " AND ".join(conditions)
        if conditions
        else ""
    )

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM active_account_restrictions
        """ + where + """
            ORDER BY created_at DESC

            LIMIT 100
        """, tuple(params))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


# ==========================================
# RESTRICTION HISTORY
# ==========================================

def get_restriction_history(
    admin_id,
    moodle_id
):

    require_admin(admin_id)

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM account_restriction_history

            WHERE moodle_id = %s

            ORDER BY id DESC

            LIMIT 30
        """, (moodle_id,))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


# ==========================================
# FORMAT RESTRICTION DURATION
# ==========================================

def format_remaining(expires_at):

    if expires_at is None:

        return "دائم"

    seconds = max(
        0,
        int(
            expires_at.timestamp()
            - time.time()
        )
    )

    days, seconds = divmod(
        seconds, 86400
    )

    hours, seconds = divmod(
        seconds, 3600
    )

    minutes, seconds = divmod(
        seconds, 60
    )

    parts = []

    if days:
        parts.append(f"{days} يوم")

    if hours:
        parts.append(f"{hours} ساعة")

    if minutes:
        parts.append(f"{minutes} دقيقة")

    if seconds:
        parts.append(f"{seconds} ثانية")

    return " و".join(parts) or "انتهى"


# ==========================================
# STUDENT RESTRICTION MESSAGE
# ==========================================

def restriction_text(restriction):

    scope = restriction["scope"]

    if scope == "pair":

        text = (
            "⛔ تعذر ربط الحساب\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "لا يمكنك ربط هذا الحساب الجامعي "
            "بحساب تيليجرام الحالي."
        )

    else:

        text = (
            "⛔ الحساب الجامعي محظور\n"
            "━━━━━━━━━━━━━━━━━━\n\n"

            "تم تقييد استخدام حسابك الجامعي "
            "في البوت."
        )

    text += (
        "\n\n⏳ مدة الحظر: "
        + format_remaining(
            restriction["expires_at"]
        )
    )

    if restriction.get("reason"):

        text += (
            "\n\nالسبب: "
            + restriction["reason"]
        )

    text += (
        "\n\nيمكنك التواصل مع الدعم "
        "لتقديم اعتراض."
    )

    return text
