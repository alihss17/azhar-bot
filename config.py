import os
from zoneinfo import ZoneInfo


class Config:

    # Project Information
    APP_NAME = "Azhar Plus"
    APP_VERSION = "2.0.0"
    DEVELOPER = "Ali Shubair"
    UNIVERSITY = "Al-Azhar University - Gaza"

    # Telegram
    TOKEN = os.getenv("TOKEN")

    # Moodle
    MOODLE_URL = "https://moodle.alazhar.edu.ps"
    MOODLE_TIMEOUT = 25

    # Database
    DATABASE_URL = os.getenv("DATABASE_URL")
    DB_MIN_CONNECTIONS = 1
    DB_MAX_CONNECTIONS = 8

    # Security
    FERNET_KEY = os.getenv("FERNET_KEY")

    # Server
    HOST = "0.0.0.0"
    PORT = int(os.getenv("PORT", "10000"))

    # Time
    TIMEZONE = ZoneInfo("Asia/Gaza")

    # Performance
    PAGE_SIZE = 6
    CACHE_TTL = 300
    MAX_CONCURRENT_UPDATES = 8

    # Notifications
    NOTIFICATION_INTERVAL = 900

    # Files
    MAX_FILE_SIZE = 48 * 1024 * 1024
    MAX_AI_FILE_SIZE = 10 * 1024 * 1024

    # Artificial Intelligence
    AI_ENABLED = os.getenv(
        "AI_ENABLED", "false"
    ).lower() == "true"

    AI_API_KEY = os.getenv("AI_API_KEY")
    AI_MODEL = os.getenv("AI_MODEL", "")
    AI_DAILY_LIMIT = 20
    AI_TIMEOUT = 60

    # Administration
    ADMIN_IDS = [
        int(x.strip())
        for x in os.getenv("ADMIN_IDS", "").split(",")
        if x.strip().isdigit()
    ]

    @classmethod
    def validate(cls):
        required = {
            "TOKEN": cls.TOKEN,
            "DATABASE_URL": cls.DATABASE_URL,
            "FERNET_KEY": cls.FERNET_KEY,
        }

        missing = [
            name for name, value in required.items()
            if not value
        ]

        if missing:
            raise RuntimeError(
                "Missing environment variables: "
                + ", ".join(missing)
            )

        if cls.AI_ENABLED:
            if not cls.AI_API_KEY or not cls.AI_MODEL:
                raise RuntimeError(
                    "AI configuration is incomplete."
                )

        return True
