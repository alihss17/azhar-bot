import time
import hashlib
import threading

from datetime import datetime
from base64 import urlsafe_b64encode
from contextlib import contextmanager

import psycopg2

from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from cryptography.fernet import Fernet, InvalidToken

from config import Config


# ==========================================
# AZHAR PLUS
# DATABASE ENGINE
# ==========================================

_pool = None
_pool_lock = threading.Lock()

_pool_slots = threading.BoundedSemaphore(
    Config.DB_MAX_CONNECTIONS
)


# ==========================================
# CONNECTION POOL
# ==========================================

def init_pool():

    global _pool

    with _pool_lock:

        if _pool is None:

            if not Config.DATABASE_URL:

                raise RuntimeError(
                    "DATABASE_URL is missing"
                )

            _pool = ThreadedConnectionPool(
                minconn=Config.DB_MIN_CONNECTIONS,
                maxconn=Config.DB_MAX_CONNECTIONS,
                dsn=Config.DATABASE_URL,
                sslmode="require",
                connect_timeout=10,
                cursor_factory=RealDictCursor
            )

    return _pool


@contextmanager
def database():

    pool = init_pool()

    if not _pool_slots.acquire(timeout=15):

        raise RuntimeError(
            "Database connections are busy"
        )

    conn = None

    try:

        conn = pool.getconn()

        with conn:

            with conn.cursor() as cur:

                yield cur

    finally:

        try:

            if conn is not None:

                pool.putconn(
                    conn,
                    close=bool(conn.closed)
                )

        finally:

            _pool_slots.release()


# ==========================================
# ENCRYPTION
# ==========================================

def get_crypto():

    if not Config.FERNET_KEY:

        raise RuntimeError(
            "FERNET_KEY is missing"
        )

    key = urlsafe_b64encode(
        hashlib.sha256(
            Config.FERNET_KEY.encode("utf-8")
        ).digest()
    )

    return Fernet(key)


def encrypt_token(token):

    return get_crypto().encrypt(
        token.encode("utf-8")
    )


def decrypt_token(token):

    return get_crypto().decrypt(
        bytes(token)
    ).decode("utf-8")


# ==========================================
# INITIALIZE DATABASE
# ==========================================

def init_database():

    get_crypto()

    with database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(20261212)"
        )

        # ==================================
        # MAIN TABLES
        # ==================================

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY,
                moodle_id BIGINT NOT NULL,
                fullname TEXT NOT NULL,
                token BYTEA NOT NULL,
                notifications INTEGER DEFAULT 1,
                university_number TEXT,
                telegram_username TEXT
            );

            CREATE TABLE IF NOT EXISTS reminders (
                telegram_id BIGINT,
                event_id TEXT,
                deadline BIGINT,
                PRIMARY KEY (
                    telegram_id,
                    event_id,
                    deadline
                )
            );

            CREATE TABLE IF NOT EXISTS seen_lectures (
                telegram_id BIGINT,
                course_id BIGINT,
                module_url TEXT,
                PRIMARY KEY (
                    telegram_id,
                    course_id,
                    module_url
                )
            );

            CREATE TABLE IF NOT EXISTS notifications_history (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT,
                title TEXT,
                body TEXT,
                created_at BIGINT
            );
        """)

        # ==================================
        # STUDENT TABLES
        # ==================================

        cur.execute("""
            CREATE TABLE IF NOT EXISTS student_settings (
                telegram_id BIGINT PRIMARY KEY
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                language TEXT DEFAULT 'ar',
                daily_study_minutes INTEGER DEFAULT 120,
                daily_briefing BOOLEAN DEFAULT TRUE,
                ai_style TEXT DEFAULT 'simple',
                created_at BIGINT DEFAULT
                    EXTRACT(EPOCH FROM NOW())::BIGINT
            );

            CREATE TABLE IF NOT EXISTS study_progress (
                telegram_id BIGINT
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                course_id BIGINT NOT NULL,
                module_key TEXT NOT NULL,
                completed BOOLEAN DEFAULT FALSE,
                updated_at BIGINT NOT NULL,
                PRIMARY KEY (
                    telegram_id,
                    course_id,
                    module_key
                )
            );

            CREATE TABLE IF NOT EXISTS study_sessions (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                course_id BIGINT,
                duration_minutes INTEGER NOT NULL
                    CHECK (duration_minutes > 0),
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS study_tasks (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                course_id BIGINT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                scheduled_at BIGINT,
                duration_minutes INTEGER DEFAULT 30,
                priority INTEGER DEFAULT 2,
                completed BOOLEAN DEFAULT FALSE,
                created_at BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ai_usage (
                telegram_id BIGINT
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                usage_date DATE NOT NULL,
                requests INTEGER DEFAULT 0,
                PRIMARY KEY (
                    telegram_id,
                    usage_date
                )
            );

            CREATE TABLE IF NOT EXISTS quiz_results (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                course_id BIGINT,
                title TEXT NOT NULL,
                total_questions INTEGER NOT NULL
                    CHECK (total_questions > 0),
                correct_answers INTEGER NOT NULL
                    CHECK (correct_answers >= 0),
                created_at BIGINT NOT NULL,
                CHECK (
                    correct_answers <= total_questions
                )
            );

            CREATE TABLE IF NOT EXISTS flashcards (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL
                    REFERENCES users(telegram_id)
                    ON DELETE CASCADE,
                course_id BIGINT,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                review_count INTEGER DEFAULT 0,
                interval_days INTEGER DEFAULT 1,
                next_review BIGINT NOT NULL,
                created_at BIGINT NOT NULL
            );
        """)

        # ==================================
        # PERFORMANCE INDEXES
        # ==================================

        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_azhar_notifications
            ON notifications_history (
                telegram_id,
                id DESC
            );

            CREATE INDEX IF NOT EXISTS idx_azhar_study_sessions
            ON study_sessions (
                telegram_id,
                created_at
            );

            CREATE INDEX IF NOT EXISTS idx_azhar_tasks
            ON study_tasks (
                telegram_id,
                completed,
                scheduled_at
            );

            CREATE INDEX IF NOT EXISTS idx_azhar_flashcards
            ON flashcards (
                telegram_id,
                next_review
            );

            CREATE INDEX IF NOT EXISTS idx_azhar_quizzes
            ON quiz_results (
                telegram_id,
                course_id
            );
        """)

        # ==================================
        # DEFAULT STUDENT SETTINGS
        # ==================================

        cur.execute("""
            INSERT INTO student_settings (
                telegram_id
            )

            SELECT telegram_id FROM users

            ON CONFLICT DO NOTHING
        """)

    # Initialize advanced account services
    # directly without redefining init_database.

    init_account_services()

    print(
        "Azhar Plus V2 database initialized!",
        flush=True
    )


# ==========================================
# UNIQUE UNIVERSITY ACCOUNT LINK
# ==========================================

def init_unique_moodle_link():

    with database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(20261212)"
        )

        cur.execute("""
            SELECT moodle_id

            FROM users

            GROUP BY moodle_id

            HAVING COUNT(*) > 1

            LIMIT 1
        """)

        if cur.fetchone():

            raise RuntimeError(
                "Duplicate Moodle accounts detected"
            )

        cur.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
                users_moodle_id_unique

            ON users (moodle_id)
        """)

    print(
        "Unique account linking initialized!",
        flush=True
    )


# ==========================================
# ACCOUNT SERVICES & SUPPORT TABLES
# ==========================================

def init_account_services():

    with database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(20261212)"
        )

        # ==================================
        # STUDENT IDENTITY
        # ==================================

        cur.execute("""
            ALTER TABLE users

            ADD COLUMN IF NOT EXISTS
                university_number TEXT;

            ALTER TABLE users

            ADD COLUMN IF NOT EXISTS
                telegram_username TEXT;

            CREATE INDEX IF NOT EXISTS
                users_university_number_idx

            ON users (university_number);

            CREATE INDEX IF NOT EXISTS
                users_telegram_username_idx

            ON users (LOWER(telegram_username));
        """)

        # ==================================
        # ACCOUNT RESTRICTIONS
        # ==================================

        cur.execute("""
            CREATE TABLE IF NOT EXISTS
            account_restrictions (

                scope TEXT NOT NULL,

                moodle_id BIGINT NOT NULL,

                telegram_id BIGINT NOT NULL,

                university_number TEXT,

                reason TEXT DEFAULT '',

                blocked_by BIGINT NOT NULL,

                notify_user BOOLEAN DEFAULT TRUE,

                created_at TIMESTAMPTZ
                    DEFAULT NOW(),

                expires_at TIMESTAMPTZ,

                PRIMARY KEY (
                    scope,
                    moodle_id,
                    telegram_id
                ),

                CHECK (
                    (
                        scope = 'moodle'
                        AND telegram_id = 0
                    )

                    OR

                    (
                        scope = 'pair'
                        AND telegram_id > 0
                    )
                )
            );

            CREATE OR REPLACE VIEW
            active_account_restrictions AS

            SELECT *

            FROM account_restrictions

            WHERE expires_at IS NULL

            OR expires_at > NOW();

            CREATE TABLE IF NOT EXISTS
            account_restriction_history (

                id BIGSERIAL PRIMARY KEY,

                scope TEXT NOT NULL,

                moodle_id BIGINT NOT NULL,

                telegram_id BIGINT NOT NULL,

                admin_id BIGINT NOT NULL,

                action TEXT NOT NULL,

                reason TEXT DEFAULT '',

                created_at TIMESTAMPTZ
                    DEFAULT NOW(),

                expires_at TIMESTAMPTZ
            );
        """)

        # ==================================
        # SUPPORT TICKETS
        # ==================================

        cur.execute("""
            CREATE TABLE IF NOT EXISTS
            support_tickets (

                id BIGSERIAL PRIMARY KEY,

                telegram_id BIGINT NOT NULL,

                telegram_username TEXT,

                telegram_name TEXT,

                moodle_id BIGINT,

                student_name TEXT,

                university_number TEXT,

                claimed_university_number TEXT,

                category TEXT NOT NULL,

                status TEXT NOT NULL
                    DEFAULT 'open',

                assigned_admin BIGINT,

                created_at TIMESTAMPTZ
                    DEFAULT NOW(),

                updated_at TIMESTAMPTZ
                    DEFAULT NOW(),

                closed_at TIMESTAMPTZ,

                CHECK (
                    status IN (
                        'open',
                        'processing',
                        'waiting_student',
                        'closed'
                    )
                )
            );

            CREATE TABLE IF NOT EXISTS
            support_messages (

                id BIGSERIAL PRIMARY KEY,

                ticket_id BIGINT NOT NULL

                    REFERENCES support_tickets(id)

                    ON DELETE CASCADE,

                sender_id BIGINT NOT NULL,

                sender_role TEXT NOT NULL,

                message_type TEXT NOT NULL
                    DEFAULT 'text',

                body TEXT DEFAULT '',

                file_id TEXT,

                created_at TIMESTAMPTZ
                    DEFAULT NOW(),

                CHECK (
                    sender_role IN (
                        'student',
                        'admin'
                    )
                )
            );
        """)

        # ==================================
        # SUPPORT PERFORMANCE INDEXES
        # ==================================

        cur.execute("""
            CREATE INDEX IF NOT EXISTS
                support_tickets_user_idx

            ON support_tickets (
                telegram_id,
                created_at DESC
            );

            CREATE INDEX IF NOT EXISTS
                support_tickets_status_idx

            ON support_tickets (
                status,
                updated_at DESC
            );

            CREATE INDEX IF NOT EXISTS
                support_messages_ticket_idx

            ON support_messages (
                ticket_id,
                id
            );

            CREATE INDEX IF NOT EXISTS
                account_restrictions_moodle_idx

            ON account_restrictions (
                moodle_id,
                telegram_id
            );

            CREATE INDEX IF NOT EXISTS
                account_restriction_history_idx

            ON account_restriction_history (
                moodle_id,
                id DESC
            );
        """)

    print(
        "Account services initialized!",
        flush=True
    )


# ==========================================
# CHECK ACCOUNT RESTRICTIONS
# ==========================================

def check_account_restriction(
    cur,
    telegram_id,
    moodle_id
):

    cur.execute("""
        SELECT *

        FROM active_account_restrictions

        WHERE moodle_id = %s

        AND (

            scope = 'moodle'

            OR (

                scope = 'pair'

                AND telegram_id = %s
            )
        )

        ORDER BY

            CASE

                WHEN scope = 'moodle'
                THEN 0

                ELSE 1

            END

        LIMIT 1
    """, (
        moodle_id,
        telegram_id
    ))

    row = cur.fetchone()

    return dict(row) if row else None


def get_account_restriction(
    telegram_id,
    moodle_id
):

    with database() as cur:

        return check_account_restriction(
            cur,
            telegram_id,
            moodle_id
        )


# ==========================================
# GET USER
# ==========================================

def get_user(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM users

            WHERE telegram_id = %s
        """, (tg_id,))

        row = cur.fetchone()

    if not row:

        return None

    user = dict(row)

    try:

        user["token"] = decrypt_token(
            user["token"]
        )

    except InvalidToken:

        raise RuntimeError(
            "Unable to decrypt Moodle session"
        ) from None

    return user


# ==========================================
# SAVE USER
# ==========================================

def save_user_direct(
    tg_id,
    uid,
    fullname,
    cookie
):

    tg_id = int(tg_id)

    uid = int(uid)

    if uid <= 0:

        raise ValueError(
            "Invalid Moodle user ID"
        )

    encrypted = psycopg2.Binary(
        encrypt_token(cookie)
    )

    with database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(%s::BIGINT)",
            (tg_id,)
        )

        cur.execute("""
            SELECT moodle_id

            FROM users

            WHERE telegram_id = %s

            FOR UPDATE
        """, (tg_id,))

        old_user = cur.fetchone()

        # Prevent data mixing when changing
        # the linked university account.

        if (
            old_user

            and old_user["moodle_id"] != uid
        ):

            _delete_user_data(
                cur,
                tg_id
            )

        cur.execute("""
            INSERT INTO users (

                telegram_id,

                moodle_id,

                fullname,

                token,

                notifications
            )

            VALUES (
                %s, %s, %s, %s, 1
            )

            ON CONFLICT (telegram_id)

            DO UPDATE SET

                moodle_id = EXCLUDED.moodle_id,

                fullname = EXCLUDED.fullname,

                token = EXCLUDED.token

        """, (
            tg_id,
            uid,
            fullname,
            encrypted
        ))

        cur.execute("""
            INSERT INTO student_settings (
                telegram_id
            )

            VALUES (%s)

            ON CONFLICT DO NOTHING
        """, (tg_id,))


# ==========================================
# DELETE LINKED USER DATA
# ==========================================

def _delete_user_data(cur, tg_id):

    cur.execute("""
        DELETE FROM reminders

        WHERE telegram_id = %s
    """, (tg_id,))

    cur.execute("""
        DELETE FROM seen_lectures

        WHERE telegram_id = %s
    """, (tg_id,))

    cur.execute("""
        DELETE FROM notifications_history

        WHERE telegram_id = %s
    """, (tg_id,))

    cur.execute("""
        DELETE FROM users

        WHERE telegram_id = %s
    """, (tg_id,))


# ==========================================
# UNLINK ACCOUNT
# ==========================================

def unlink_user(tg_id):

    tg_id = int(tg_id)

    with database() as cur:

        cur.execute(
            "SELECT pg_advisory_xact_lock(%s::BIGINT)",
            (tg_id,)
        )

        _delete_user_data(
            cur,
            tg_id
        )


# ==========================================
# COUNT LINKED USERS
# ==========================================

def count_users():

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM users
        """)

        return cur.fetchone()["total"]


# ==========================================
# NOTIFICATION SETTINGS
# ==========================================

def set_notifications(
    tg_id,
    enabled
):

    with database() as cur:

        cur.execute("""
            UPDATE users

            SET notifications = %s

            WHERE telegram_id = %s
        """, (
            int(enabled),
            tg_id
        ))


def get_subscribers():

    with database() as cur:

        cur.execute("""
            SELECT telegram_id

            FROM users

            WHERE notifications = 1
        """)

        return [
            row["telegram_id"]
            for row in cur.fetchall()
        ]


# ==========================================
# DEADLINE REMINDERS
# ==========================================

def reminder_sent(
    tg_id,
    event_id,
    deadline
):

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM reminders

            WHERE telegram_id = %s

            AND event_id = %s

            AND deadline = %s
        """, (
            tg_id,
            event_id,
            deadline
        ))

        return cur.fetchone() is not None


def save_reminder(
    tg_id,
    event_id,
    deadline
):

    with database() as cur:

        cur.execute("""
            INSERT INTO reminders (

                telegram_id,

                event_id,

                deadline
            )

            VALUES (
                %s, %s, %s
            )

            ON CONFLICT DO NOTHING
        """, (
            tg_id,
            event_id,
            deadline
        ))


# ==========================================
# LECTURE NOTIFICATIONS
# ==========================================

def is_lecture_seen(
    tg_id,
    course_id,
    url
):

    with database() as cur:

        cur.execute("""
            SELECT 1

            FROM seen_lectures

            WHERE telegram_id = %s

            AND course_id = %s

            AND module_url = %s
        """, (
            tg_id,
            course_id,
            url
        ))

        return cur.fetchone() is not None


def save_lecture_seen(
    tg_id,
    course_id,
    url
):

    with database() as cur:

        cur.execute("""
            INSERT INTO seen_lectures (

                telegram_id,

                course_id,

                module_url
            )

            VALUES (
                %s, %s, %s
            )

            ON CONFLICT DO NOTHING
        """, (
            tg_id,
            course_id,
            url
        ))


# ==========================================
# NOTIFICATION HISTORY
# ==========================================

def save_notification(
    tg_id,
    title,
    body
):

    with database() as cur:

        cur.execute("""
            INSERT INTO notifications_history (

                telegram_id,

                title,

                body,

                created_at
            )

            VALUES (
                %s, %s, %s, %s
            )
        """, (
            tg_id,
            title,
            body,
            int(time.time())
        ))

        cur.execute("""
            DELETE FROM notifications_history

            WHERE telegram_id = %s

            AND id NOT IN (

                SELECT id

                FROM notifications_history

                WHERE telegram_id = %s

                ORDER BY id DESC

                LIMIT 20
            )
        """, (
            tg_id,
            tg_id
        ))


def get_last_notifications(
    tg_id,
    limit=5
):

    limit = max(
        1,
        min(int(limit), 20)
    )

    with database() as cur:

        cur.execute("""
            SELECT *

            FROM notifications_history

            WHERE telegram_id = %s

            ORDER BY id DESC

            LIMIT %s
        """, (
            tg_id,
            limit
        ))

        return [
            dict(row)
            for row in cur.fetchall()
        ]


# ==========================================
# STUDY PROGRESS
# ==========================================

def set_lecture_completed(
    tg_id,
    course_id,
    module_key,
    completed=True
):

    with database() as cur:

        cur.execute("""
            INSERT INTO study_progress (

                telegram_id,

                course_id,

                module_key,

                completed,

                updated_at
            )

            VALUES (
                %s, %s, %s, %s, %s
            )

            ON CONFLICT (

                telegram_id,

                course_id,

                module_key
            )

            DO UPDATE SET

                completed = EXCLUDED.completed,

                updated_at = EXCLUDED.updated_at

        """, (
            tg_id,
            course_id,
            str(module_key),
            bool(completed),
            int(time.time())
        ))


def get_completed_lectures(
    tg_id,
    course_id
):

    with database() as cur:

        cur.execute("""
            SELECT module_key

            FROM study_progress

            WHERE telegram_id = %s

            AND course_id = %s

            AND completed = TRUE
        """, (
            tg_id,
            course_id
        ))

        return [
            row["module_key"]
            for row in cur.fetchall()
        ]


# ==========================================
# STUDY SESSIONS
# ==========================================

def save_study_session(
    tg_id,
    course_id,
    duration_minutes
):

    duration_minutes = int(
        duration_minutes
    )

    if duration_minutes <= 0:

        raise ValueError(
            "Invalid duration"
        )

    with database() as cur:

        cur.execute("""
            INSERT INTO study_sessions (

                telegram_id,

                course_id,

                duration_minutes,

                created_at
            )

            VALUES (
                %s, %s, %s, %s
            )
        """, (
            tg_id,
            course_id,
            duration_minutes,
            int(time.time())
        ))


# ==========================================
# AI USAGE LIMITS
# ==========================================

def get_ai_usage(tg_id):

    today = datetime.now(
        Config.TIMEZONE
    ).date()

    with database() as cur:

        cur.execute("""
            SELECT requests

            FROM ai_usage

            WHERE telegram_id = %s

            AND usage_date = %s
        """, (
            tg_id,
            today
        ))

        row = cur.fetchone()

        return (
            row["requests"]
            if row else 0
        )


def reserve_ai_request(tg_id):

    limit = Config.AI_DAILY_LIMIT

    if limit <= 0:

        return False

    today = datetime.now(
        Config.TIMEZONE
    ).date()

    with database() as cur:

        cur.execute("""
            INSERT INTO ai_usage (

                telegram_id,

                usage_date,

                requests
            )

            VALUES (
                %s, %s, 1
            )

            ON CONFLICT (

                telegram_id,

                usage_date
            )

            DO UPDATE SET

                requests = ai_usage.requests + 1

            WHERE ai_usage.requests < %s

            RETURNING requests
        """, (
            tg_id,
            today,
            limit
        ))

        return cur.fetchone() is not None


# ==========================================
# SMART QUIZ RESULTS
# ==========================================

def save_quiz_result(
    tg_id,
    course_id,
    title,
    total,
    correct
):

    with database() as cur:

        cur.execute("""
            INSERT INTO quiz_results (

                telegram_id,

                course_id,

                title,

                total_questions,

                correct_answers,

                created_at
            )

            VALUES (
                %s, %s, %s, %s, %s, %s
            )
        """, (
            tg_id,
            course_id,
            title,
            total,
            correct,
            int(time.time())
        ))


# ==========================================
# STUDENT ANALYTICS
# ==========================================

def get_student_stats(tg_id):

    with database() as cur:

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM study_progress

            WHERE telegram_id = %s

            AND completed = TRUE
        """, (tg_id,))

        completed = cur.fetchone()["total"]

        cur.execute("""
            SELECT COALESCE(
                SUM(duration_minutes), 0
            ) AS total

            FROM study_sessions

            WHERE telegram_id = %s
        """, (tg_id,))

        minutes = cur.fetchone()["total"]

        cur.execute("""
            SELECT

                COUNT(*) AS exams,

                COALESCE(
                    SUM(total_questions), 0
                ) AS questions,

                COALESCE(
                    SUM(correct_answers), 0
                ) AS correct

            FROM quiz_results

            WHERE telegram_id = %s
        """, (tg_id,))

        quizzes = cur.fetchone()

        cur.execute("""
            SELECT COUNT(*) AS total

            FROM study_tasks

            WHERE telegram_id = %s

            AND completed = FALSE
        """, (tg_id,))

        pending_tasks = cur.fetchone()["total"]

    questions = quizzes["questions"]

    accuracy = (

        round(
            quizzes["correct"] / questions * 100,
            1
        )

        if questions else None
    )

    return {

        "completed_lectures": completed,

        "study_minutes": minutes,

        "study_hours": round(
            minutes / 60, 1
        ),

        "quiz_count": quizzes["exams"],

        "quiz_accuracy": accuracy,

        "pending_tasks": pending_tasks
}
