import re
import time
import html
import json
import mimetypes
import hashlib
import requests

from datetime import datetime
from urllib.parse import (
    urljoin,
    urlsplit,
    parse_qs,
    unquote
)
from bs4 import BeautifulSoup
from config import Config


# ==========================================
# AZHAR PLUS 2.1
# MOODLE ENGINE
# ==========================================

MOODLE = Config.MOODLE_URL.rstrip("/")
HOST = urlsplit(MOODLE).hostname
TIMEOUT = Config.MOODLE_TIMEOUT


# ==========================================
# EXCEPTIONS
# ==========================================

class MoodleError(Exception):

    def __init__(self, message="", *, code=None):
        super().__init__(message)
        self.code = code


class SessionExpiredError(MoodleError):
    pass


class FileTooLargeError(MoodleError):
    pass


# ==========================================
# HELPERS
# ==========================================

def login_log(stage, status="OK"):
    print(
        f"[MOODLE LOGIN] {stage}: {status}",
        flush=True
    )


def clean_text(value):

    if not value:
        return ""

    soup = BeautifulSoup(
        str(value),
        "html.parser"
    )

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    return re.sub(
        r"\s+",
        " ",
        html.unescape(
            soup.get_text(" ", strip=True)
        )
    ).strip()


def safe_url(url):

    if not url or not isinstance(url, str):
        return False

    try:

        p = urlsplit(url)

        return (
            p.scheme == "https"
            and p.hostname == HOST
            and p.port in (443, None)
            and not p.username
            and not p.password
            and "\\" not in url
            and not any(ord(c) < 32 for c in url)
        )

    except (ValueError, TypeError):
        return False


def absolute_url(url):

    if not url:
        return ""

    result = urljoin(
        MOODLE + "/",
        html.unescape(str(url))
    )

    return result if safe_url(result) else ""


def safe_int(value, default=0):

    try:
        return int(value)

    except (TypeError, ValueError):
        return default


def stable_id(value):

    return int(
        hashlib.sha256(
            value.encode("utf-8")
        ).hexdigest()[:12],
        16
    )


def url_id(url):

    return safe_int(
        parse_qs(
            urlsplit(url).query
        ).get("id", [0])[0]
    )


def parse_date(value):

    value = clean_text(value)

    if not value:
        return 0

    if re.fullmatch(r"\d{10}", value):
        return int(value)

    try:

        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if "T" in value or ":" in value:

            if dt.tzinfo is None:
                dt = dt.replace(
                    tzinfo=Config.TIMEZONE
                )

            return int(dt.timestamp())

    except ValueError:
        pass

    value = re.sub(
        r"^(Monday|Tuesday|Wednesday|Thursday|"
        r"Friday|Saturday|Sunday),?\s*",
        "",
        value,
        flags=re.I
    )

    formats = [
        "%d %B %Y, %I:%M %p",
        "%d %B %Y, %H:%M",
        "%d %b %Y, %I:%M %p",
        "%d %B %Y %I:%M %p",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y - %I:%M %p",
        "%Y-%m-%d %H:%M:%S"
    ]

    for fmt in formats:

        try:

            dt = datetime.strptime(
                value, fmt
            ).replace(
                tzinfo=Config.TIMEZONE
            )

            return int(dt.timestamp())

        except ValueError:
            continue

    return 0


def date_from_node(node):

    if node is None:
        return 0

    nodes = [node]

    nodes.extend(
        node.select(
            "time, [data-timestamp], [data-time]"
        )
    )

    for item in nodes:

        for attr in (
            "datetime",
            "data-timestamp",
            "data-time"
        ):

            result = parse_date(
                item.get(attr, "")
            )

            if result:
                return result

    return parse_date(
        node.get_text(" ", strip=True)
    )


# ==========================================
# HTTP SESSION
# ==========================================

def make_session(cookie_str=""):

    session = requests.Session()

    session.headers.update({

        "User-Agent": "AzharPlus/2.1",

        "Accept-Language": "en-US,en;q=0.9",

        "Accept": (
            "text/html,application/xhtml+xml,"
            "application/xml;q=0.9,*/*;q=0.8"
        )
    })

    for part in str(cookie_str or "").split(";"):

        part = part.strip()

        if "=" not in part:
            continue

        name, value = part.split("=", 1)

        name = name.strip()
        value = value.strip()

        if not name or not value:
            continue

        session.cookies.set(
            name,
            value,
            domain=HOST,
            path="/",
            secure=True
        )

    return session


def secure_request(session, method, url, **kwargs):

    url = absolute_url(url)

    if not url:

        raise MoodleError(
            "تم رفض رابط خارج منصة الجامعة.",
            code="UNSAFE_URL"
        )

    kwargs.setdefault("timeout", TIMEOUT)

    method = method.upper()

    try:

        for _ in range(10):

            response = session.request(
                method,
                url,
                allow_redirects=False,
                **kwargs
            )

            status = response.status_code

            if status in (301, 302, 303, 307, 308):

                target = response.headers.get(
                    "Location", ""
                )

                new_url = urljoin(
                    response.url,
                    target
                )

                response.close()

                if not target or not safe_url(new_url):

                    raise MoodleError(
                        "تم رفض إعادة توجيه خارجية.",
                        code="EXTERNAL_REDIRECT"
                    )

                if status == 303 or (
                    status in (301, 302)
                    and method == "POST"
                ):

                    method = "GET"

                    kwargs.pop("data", None)
                    kwargs.pop("json", None)

                kwargs.pop("params", None)

                url = new_url

                continue

            if status == 401:

                response.close()

                raise SessionExpiredError(
                    "انتهت جلسة مودل.",
                    code="HTTP_401"
                )

            if status == 403:

                response.close()

                raise MoodleError(
                    "ليس لديك صلاحية للوصول.",
                    code="HTTP_403"
                )

            if status == 429:

                response.close()

                raise MoodleError(
                    "منصة الجامعة مشغولة حالياً.",
                    code="HTTP_429"
                )

            if status >= 400:

                response.close()

                raise MoodleError(
                    "تعذر الاتصال بمنصة الجامعة.",
                    code=f"HTTP_{status}"
                )

            return response

        raise MoodleError(
            "عدد عمليات إعادة التوجيه كبير.",
            code="REDIRECT_LIMIT"
        )

    except requests.exceptions.SSLError:

        raise MoodleError(
            "تعذر التحقق من الاتصال الآمن.",
            code="SSL_ERROR"
        ) from None

    except requests.Timeout:

        raise MoodleError(
            "انتهت مهلة الاتصال.",
            code="TIMEOUT"
        ) from None

    except requests.ConnectionError:

        raise MoodleError(
            "تعذر الاتصال بمنصة الجامعة.",
            code="CONNECTION_ERROR"
        ) from None

    except requests.RequestException:

        raise MoodleError(
            "حدث خطأ في الاتصال.",
            code="REQUEST_ERROR"
        ) from None


# ==========================================
# LOGIN HELPERS
# ==========================================

def find_login_form(soup):

    for form in soup.select("form"):

        if (
            form.select_one('input[name="username"]')
            and form.select_one('input[name="password"]')
        ):

            return form

    return None


def get_session_cookies(session):

    cookies = {}

    for cookie in session.cookies:

        if cookie.is_expired():
            continue

        domain = (
            cookie.domain or ""
        ).lstrip(".").lower()

        if domain and not (
            HOST == domain
            or HOST.endswith("." + domain)
        ):
            continue

        if not cookie.value:
            continue

        if cookie.name.startswith("MoodleSession"):

            cookies[cookie.name] = cookie.value

    return cookies


def serialize_cookies(session):

    cookies = get_session_cookies(session)

    if not cookies:

        raise MoodleError(
            "لم يتم العثور على جلسة مودل.",
            code="SESSION_COOKIE_MISSING"
        )

    return "; ".join(
        f"{name}={value}"
        for name, value in cookies.items()
    )


def is_authenticated(soup):

    return bool(

        soup.select_one(
            'a[href*="/login/logout.php"]'
        )

        and not find_login_form(soup)
    )


# ==========================================
# USER ID EXTRACTION
# ==========================================

def extract_config_user_id(page):

    for match in re.finditer(
        r"\bM\.cfg\s*=\s*",
        page
    ):

        try:

            config, _ = json.JSONDecoder().raw_decode(
                page[match.end():].lstrip()
            )

            if isinstance(config, dict):

                uid = safe_int(
                    config.get("userid")
                    or config.get("userId")
                )

                if uid > 0:
                    return uid

        except (ValueError, TypeError):
            continue

    match = re.search(

        r'\bM\.cfg\.userid\s*=\s*["\']?(\d+)',

        page,

        re.I
    )

    if match:

        return safe_int(
            match.group(1)
        )

    return 0


def extract_own_profile(soup, base_url):

    selectors = (

        '.usermenu a[href], '

        '[data-region="usermenu"] a[href], '

        '#user-menu a[href], '

        '#user-action-menu a[href], '

        'a[data-title="profile,moodle"]'
    )

    for anchor in soup.select(selectors):

        href = anchor.get("href", "")

        url = urljoin(
            base_url,
            href
        )

        if not safe_url(url):
            continue

        if urlsplit(url).path not in (

            "/user/profile.php",

            "/user/view.php"
        ):
            continue

        uid = url_id(url)

        if uid > 0:

            return url, uid

    return "", 0


# ==========================================
# OWN EDIT PROFILE
# READ ONLY
# ==========================================

def read_own_edit_profile(session):

    login_log(
        "OWN_EDIT_PROFILE",
        "START"
    )

    with secure_request(
        session,
        "GET",
        "/user/edit.php"
    ) as response:

        page = response.text
        page_url = response.url

    Moodle._check_session(
        page,
        page_url
    )

    if urlsplit(page_url).path != "/user/edit.php":

        raise MoodleError(
            "صفحة الحساب غير متاحة.",
            code="USER_ID_NOT_FOUND"
        )

    soup = BeautifulSoup(
        page,
        "html.parser"
    )

    ids = set()

    for form in soup.select("form"):

        action = urljoin(
            page_url,
            form.get("action") or page_url
        )

        if not safe_url(action):
            continue

        if urlsplit(action).path != "/user/edit.php":
            continue

        field = form.select_one(
            'input[type="hidden"][name="id"]'
        )

        if field:

            uid = safe_int(
                field.get("value")
            )

            if uid > 0:
                ids.add(uid)

    if not ids:

        raise MoodleError(
            "تعذر استخراج معرف الطالب.",
            code="USER_ID_NOT_FOUND"
        )

    if len(ids) != 1:

        raise MoodleError(
            "تعذر مطابقة هوية الطالب.",
            code="IDENTITY_MISMATCH"
        )

    login_log(
        "OWN_EDIT_PROFILE",
        "ID_FOUND"
    )

    return next(iter(ids))


# ==========================================
# VERIFIED AUTHENTICATED IDENTITY
# ==========================================

def resolve_identity(session, username=""):

    ids = set()

    login_log(
        "VERIFY_DASHBOARD",
        "START"
    )

    with secure_request(
        session,
        "GET",
        "/my/"
    ) as response:

        dashboard = response.text

        dashboard_url = response.url

    Moodle._check_session(
        dashboard,
        dashboard_url
    )

    dashboard_soup = BeautifulSoup(
        dashboard,
        "html.parser"
    )

    authenticated = is_authenticated(
        dashboard_soup
    )

    login_log(
        "VERIFY_DASHBOARD",
        "OK"
    )

    uid = extract_config_user_id(dashboard)

    if uid > 0:
        ids.add(uid)

    _, uid = extract_own_profile(
        dashboard_soup,
        dashboard_url
    )

    if uid > 0:
        ids.add(uid)

    profile_soup = None

    login_log(
        "VERIFY_PROFILE",
        "START"
    )

    try:

        with secure_request(
            session,
            "GET",
            "/user/profile.php"
        ) as response:

            profile = response.text

            profile_url = response.url

        Moodle._check_session(
            profile,
            profile_url
        )

        if urlsplit(profile_url).path in (

            "/user/profile.php",

            "/user/view.php"
        ):

            profile_soup = BeautifulSoup(
                profile,
                "html.parser"
            )

            authenticated = (

                authenticated

                or is_authenticated(profile_soup)
            )

            uid = extract_config_user_id(profile)

            if uid > 0:
                ids.add(uid)

            _, uid = extract_own_profile(

                profile_soup,

                profile_url
            )

            if uid > 0:
                ids.add(uid)

            uid = url_id(profile_url)

            if uid > 0:
                ids.add(uid)

        else:

            login_log(
                "VERIFY_PROFILE",
                "PROFILE_UNAVAILABLE"
            )

    except SessionExpiredError:
        raise

    except MoodleError as error:

        if error.code not in (

            "HTTP_403",

            "HTTP_404",

            "MOODLE_PAGE_ERROR"
        ):
            raise

        login_log(
            "VERIFY_PROFILE",
            error.code or "UNAVAILABLE"
        )

    if not authenticated:

        raise MoodleError(
            "تعذر تأكيد تسجيل الدخول.",
            code="AUTH_NOT_VERIFIED"
        )

    if len(ids) > 1:

        raise MoodleError(
            "تعذر مطابقة هوية الطالب.",
            code="IDENTITY_MISMATCH"
        )

    # Continue to the alternative method even
    # if the profile page is unavailable.

    if not ids:

        login_log(
            "IDENTITY",
            "USING_EDIT_PROFILE"
        )

        uid = read_own_edit_profile(
            session
        )

        ids.add(uid)

    if len(ids) != 1:

        raise MoodleError(
            "تعذر التحقق من هوية الحساب.",
            code="USER_ID_NOT_FOUND"
        )

    uid = next(iter(ids))

    fullname = ""

    if profile_soup is not None:

        header = profile_soup.select_one(

            ".page-header-headings h1, "

            "#page-header h1, "

            "header h1"
        )

        if header:

            fullname = clean_text(
                header.get_text(" ", strip=True)
            )[:250]

    if not fullname:

        name_node = dashboard_soup.select_one(

            ".usermenu .usertext, "

            '[data-region="usermenu"] .usertext'
        )

        if name_node:

            fullname = clean_text(
                name_node.get_text(
                    " ",
                    strip=True
                )
            )[:250]

    fullname = fullname or username or "طالب"

    login_log(
        "VERIFY_PROFILE",
        "ID_FOUND"
    )

    return uid, fullname


# ==========================================
# MAIN MOODLE CLASS
# ==========================================

class Moodle:

    def __init__(self, cookie):

        self.cookie = cookie

        self.session = make_session(cookie)

        self._sesskey = None

        self._sesskey_time = 0

        self._cache = {}


    def close(self):

        self.session.close()


    def __enter__(self):

        return self


    def __exit__(self, *args):

        self.close()


    # ======================================
    # SESSION VALIDATION
    # ======================================

    @staticmethod
    def _check_session(page, url=""):

        if "/login/index.php" in urlsplit(url).path:

            raise SessionExpiredError(
                "انتهت جلسة مودل.",
                code="LOGIN_REDIRECT"
            )

        soup = BeautifulSoup(
            page,
            "html.parser"
        )

        if find_login_form(soup):

            raise SessionExpiredError(
                "انتهت جلسة مودل.",
                code="LOGIN_FORM"
            )

        error = soup.select_one(

            "#region-main .alert-danger, "

            "#region-main .errormessage"
        )

        if error:

            raise MoodleError(
                "تعذر الوصول للمحتوى المطلوب.",
                code="MOODLE_PAGE_ERROR"
            )


    def get_page(self, path):

        with secure_request(
            self.session,
            "GET",
            path
        ) as response:

            page = response.text

            self._check_session(
                page,
                response.url
            )

            return page


    def get_soup(self, path):

        return BeautifulSoup(
            self.get_page(path),
            "html.parser"
        )


    # ======================================
    # CACHE
    # ======================================

    def _cached(self, key, loader, ttl=120):

        item = self._cache.get(key)

        if item:

            created, result = item

            if time.monotonic() - created < ttl:

                return result

        result = loader()

        if len(self._cache) >= 50:

            self._cache.clear()

        self._cache[key] = (

            time.monotonic(),

            result
        )

        return result


    def clear_cache(self):

        self._cache.clear()


    # ======================================
    # LOGIN
    # ======================================

    @staticmethod
    def login_with_password(username, password):

        stage = "VALIDATE_INPUT"

        payload = {}

        username = str(
            username or ""
        ).strip()

        if not username or not password:

            raise MoodleError(
                "بيانات الدخول غير مكتملة.",
                code="EMPTY_CREDENTIALS"
            )

        try:

            with make_session() as session:

                stage = "OPEN_LOGIN_PAGE"

                login_log(stage, "START")

                with secure_request(

                    session,

                    "GET",

                    "/login/index.php"

                ) as response:

                    login_url = response.url

                    soup = BeautifulSoup(

                        response.text,

                        "html.parser"
                    )

                login_log(stage)

                stage = "FIND_LOGIN_FORM"

                form = find_login_form(soup)

                if form is None:

                    raise MoodleError(
                        "تعذر العثور على نموذج الدخول.",
                        code="FORM_NOT_FOUND"
                    )

                action = urljoin(

                    login_url,

                    form.get("action") or login_url
                )

                if not safe_url(action):

                    raise MoodleError(
                        "عنوان تسجيل الدخول غير صالح.",
                        code="UNSAFE_LOGIN_ACTION"
                    )

                if form.get(
                    "method", "get"
                ).lower() != "post":

                    raise MoodleError(
                        "نموذج الدخول غير مدعوم.",
                        code="UNSUPPORTED_LOGIN_FORM"
                    )

                login_log(stage)

                stage = "READ_LOGIN_TOKEN"

                for field in form.select(
                    'input[type="hidden"][name]'
                ):

                    if field.has_attr("disabled"):
                        continue

                    payload[field["name"]] = (
                        field.get("value", "")
                    )

                login_log(

                    stage,

                    "FOUND"
                    if payload.get("logintoken")
                    else "NOT_PRESENT"
                )

                payload["username"] = username

                payload["password"] = password

                stage = "SUBMIT_LOGIN"

                login_log(stage, "START")

                try:

                    with secure_request(

                        session,

                        "POST",

                        action,

                        data=payload,

                        headers={

                            "Referer": login_url,

                            "Origin": MOODLE
                        }

                    ) as response:

                        result = BeautifulSoup(

                            response.text,

                            "html.parser"
                        )

                        if find_login_form(result):

                            raise MoodleError(
                                "لم يقبل مودل تسجيل الدخول.",
                                code="LOGIN_FORM_RETURNED"
                            )

                finally:

                    payload.clear()

                    password = None

                login_log(stage)

                stage = "VERIFY_IDENTITY"

                uid, fullname = resolve_identity(

                    session,

                    username
                )

                login_log(stage)

                stage = "FINAL_SESSION"

                cookie_str = serialize_cookies(
                    session
                )

                login_log(stage)

                stage = "RESTORE_SESSION"

                with make_session(cookie_str) as restored:

                    restored_uid, _ = resolve_identity(

                        restored,

                        username
                    )

                    if restored_uid != uid:

                        raise MoodleError(
                            "تعذر مطابقة الجلسة.",
                            code="RESTORE_FAILED"
                        )

                    cookie_str = serialize_cookies(
                        restored
                    )

                login_log(stage)

                login_log("LOGIN", "SUCCESS")

                return cookie_str, uid, fullname

        except MoodleError as error:

            login_log(

                stage,

                error.code or type(error).__name__
            )

            raise

        except Exception as error:

            login_log(
                stage,
                type(error).__name__
            )

            raise MoodleError(
                "حدث خطأ أثناء تسجيل الدخول.",
                code="LOGIN_INTERNAL_ERROR"
            ) from None

        finally:

            payload.clear()

            password = None


    # ======================================
    # MOODLE AJAX
    # ======================================

    def get_sesskey(self):

        if (

            self._sesskey

            and time.monotonic()
            - self._sesskey_time < 600
        ):

            return self._sesskey

        page = self.get_page("/my/")

        match = re.search(

            r'["\']?sesskey["\']?\s*:\s*["\']([^"\']+)["\']',

            page
        )

        if not match:

            raise MoodleError(
                "تعذر تهيئة الاتصال الداخلي بمودل."
            )

        self._sesskey = match.group(1)

        self._sesskey_time = time.monotonic()

        return self._sesskey


    def ajax(self, function, **params):

        allowed_functions = {

            "core_course_get_enrolled_courses_by_timeline_classification",

            "core_course_get_contents"
        }

        if function not in allowed_functions:

            raise MoodleError(
                "عملية غير مسموح بها."
            )

        payload = [{

            "index": 0,

            "methodname": function,

            "args": params
        }]

        with secure_request(

            self.session,

            "POST",

            "/lib/ajax/service.php",

            params={

                "sesskey": self.get_sesskey(),

                "info": function
            },

            json=payload,

            headers={

                "X-Requested-With": "XMLHttpRequest",

                "Accept": "application/json"
            }

        ) as response:

            if "/login/" in urlsplit(response.url).path:

                raise SessionExpiredError(
                    "انتهت جلسة مودل."
                )

            try:

                result = response.json()

            except ValueError:

                self._check_session(

                    response.text,

                    response.url
                )

                raise MoodleError(
                    "رد غير متوقع من مودل."
                ) from None

        if not isinstance(result, list) or not result:

            raise MoodleError(
                "رد غير متوقع من مودل."
            )

        item = result[0]

        if not isinstance(item, dict):

            raise MoodleError(
                "رد غير متوقع من مودل."
            )

        if item.get("error"):

            error = str(
                item.get("exception", "")
            ).lower()

            if any(

                word in error

                for word in (

                    "requirelogin",

                    "invalidsesskey",

                    "notloggedin"
                )
            ):

                raise SessionExpiredError(
                    "انتهت جلسة مودل."
                )

            raise MoodleError(
                "وظيفة مودل غير متاحة."
            )

        if "data" not in item:

            raise MoodleError(
                "بيانات مودل غير متاحة."
            )

        return item["data"]


    # ======================================
    # COURSES
    # ======================================

    def courses(self, uid=None):

        return self._cached(
            "courses",
            self._load_courses
        )


    def _load_courses(self):

        try:

            courses = {}

            offset = 0

            for _ in range(20):

                data = self.ajax(

                    "core_course_get_enrolled_courses_by_timeline_classification",

                    offset=offset,

                    limit=100,

                    classification="all",

                    sort="fullname",

                    customfieldname="",

                    customfieldvalue=""
                )

                if not isinstance(data, dict):

                    raise MoodleError(
                        "بيانات المواد غير متاحة."
                    )

                rows = data.get("courses", [])

                if not isinstance(rows, list):

                    raise MoodleError(
                        "قائمة المواد غير متاحة."
                    )

                for course in rows:

                    cid = safe_int(
                        course.get("id")
                    )

                    if cid <= 1:
                        continue

                    if not course.get("visible", 1):
                        continue

                    courses[cid] = {

                        "id": cid,

                        "fullname": clean_text(
                            course.get("fullname")
                        ),

                        "shortname": clean_text(
                            course.get("shortname")
                        ),

                        "visible": 1,

                        "progress": course.get("progress")
                    }

                if len(rows) < 100:

                    return list(courses.values())

                offset += len(rows)

            raise MoodleError(
                "تعذر استكمال قائمة المواد."
            )

        except SessionExpiredError:
            raise

        except MoodleError:
            pass

        for path in (

            "/my/courses.php",

            "/my/"
        ):

            try:

                soup = self.get_soup(path)

            except SessionExpiredError:
                raise

            except MoodleError:
                continue

            found = {}

            root = soup.select_one(

                '[data-region="course-view-content"], '

                "#region-main"
            )

            if not root:
                continue

            for anchor in root.select(
                'a[href*="course/view.php?id="]'
            ):

                url = absolute_url(
                    anchor.get("href")
                )

                cid = url_id(url)

                name = clean_text(
                    anchor.get_text(" ", strip=True)
                )

                if cid <= 1 or len(name) < 3:
                    continue

                if name.lower() in (

                    "home",

                    "dashboard",

                    "my courses",

                    "موادي"
                ):
                    continue

                found.setdefault(

                    cid,

                    {

                        "id": cid,

                        "fullname": name,

                        "visible": 1
                    }
                )

            if found:

                return list(found.values())

            text = clean_text(
                root.get_text(" ", strip=True)
            ).lower()

            if any(

                phrase in text

                for phrase in (

                    "no courses",

                    "no enrolled courses",

                    "لا توجد مقررات",

                    "لا توجد مواد"
                )
            ):

                return []

        raise MoodleError(
            "تعذر استخراج قائمة المواد."
        )


    # ======================================
    # COURSE CONTENT
    # ======================================

    def content(self, course_id):

        course_id = int(course_id)

        if course_id <= 1:

            raise MoodleError(
                "المادة غير صالحة."
            )

        return self._cached(

            f"content:{course_id}",

            lambda: self._load_content(course_id)
        )


    def _load_content(self, course_id):

        try:

            data = self.ajax(

                "core_course_get_contents",

                courseid=course_id
            )

            if not isinstance(data, list):

                raise MoodleError(
                    "محتوى غير متوقع."
                )

            result = []

            for section in data:

                if not section.get("visible", 1):
                    continue

                if not section.get("uservisible", True):
                    continue

                modules = []

                for mod in section.get("modules", []):

                    if not mod.get("visible", 1):
                        continue

                    if not mod.get("uservisible", True):
                        continue

                    url = absolute_url(
                        mod.get("url")
                    )

                    files = []

                    for item in mod.get("contents", []) or []:

                        file_url = absolute_url(
                            item.get("fileurl")
                        )

                        if not file_url:
                            continue

                        files.append({

                            "filename": item.get(
                                "filename", ""
                            ),

                            "fileurl": file_url,

                            "filesize": safe_int(
                                item.get("filesize")
                            ),

                            "mimetype": item.get(
                                "mimetype", ""
                            ),

                            "timemodified": safe_int(
                                item.get("timemodified")
                            )
                        })

                    first = files[0] if files else {}

                    mid = safe_int(
                        mod.get("id")
                    )

                    if not mid:
                        continue

                    modules.append({

                        "id": mid,

                        "module_key": str(mid),

                        "name": clean_text(
                            mod.get("name")
                        ),

                        "modname": mod.get(
                            "modname", ""
                        ),

                        "url": url,

                        "description": clean_text(
                            mod.get("description")
                        )[:10000],

                        "visible": 1,

                        "uservisible": True,

                        "timemodified": max(

                            [
                                safe_int(
                                    mod.get("timemodified")
                                )
                            ]

                            + [

                                f["timemodified"]

                                for f in files
                            ]
                        ),

                        "filename": first.get(
                            "filename", ""
                        ),

                        "fileurl": first.get(
                            "fileurl", ""
                        ),

                        "mimetype": first.get(
                            "mimetype", ""
                        ),

                        "files": files
                    })

                result.append({

                    "id": safe_int(
                        section.get("id")
                    ),

                    "name": clean_text(
                        section.get("name")
                    ),

                    "visible": 1,

                    "uservisible": True,

                    "modules": modules
                })

            return result

        except SessionExpiredError:
            raise

        except MoodleError:
            pass

        return self._content_from_html(
            course_id
        )


    def _content_from_html(self, course_id):

        soup = self.get_soup(
            f"/course/view.php?id={course_id}"
        )

        root = soup.select_one(
            ".course-content"
        )

        if root is None:

            raise MoodleError(
                "تعذر قراءة محتوى المادة."
            )

        for hidden in root.select(

            ".activity.hidden, "

            ".activity.dimmed, "

            "[data-region='activity-information']"
        ):

            hidden.decompose()

        modules = {}

        for anchor in root.select(
            'a[href*="/mod/"]'
        ):

            url = absolute_url(
                anchor.get("href")
            )

            if not url:
                continue

            path = urlsplit(url).path

            match = re.search(
                r"/mod/([a-z_]+)/view\.php$",
                path
            )

            if not match:
                continue

            modname = match.group(1)

            name_node = anchor.select_one(
                ".instancename, .activityname"
            )

            if name_node is None:

                name_node = anchor

            for hidden in name_node.select(
                ".accesshide, .sr-only"
            ):

                hidden.decompose()

            name = clean_text(
                name_node.get_text(" ", strip=True)
            )

            if len(name) < 2:
                continue

            mid = url_id(url) or stable_id(url)

            modules.setdefault(

                url,

                {

                    "id": mid,

                    "module_key": str(mid),

                    "name": name,

                    "modname": modname,

                    "url": url,

                    "visible": 1,

                    "uservisible": True,

                    "description": "",

                    "timemodified": 0,

                    "filename": name,

                    "mimetype": "",

                    "fileurl": "",

                    "files": []
                }
            )

        return [{

            "id": 0,

            "name": "محتوى المادة",

            "visible": 1,

            "uservisible": True,

            "modules": list(modules.values())
        }]


    def get_modules(self, course_id):

        modules = []

        for section in self.content(course_id):

            for mod in section.get("modules", []):

                modules.append({

                    **mod,

                    "course_id": course_id,

                    "section": section.get(
                        "name", ""
                    )
                })

        return modules


    # ======================================
    # ASSIGNMENTS
    # ======================================

    def get_assign_details_from_page(self, cmid):

        soup = self.get_soup(
            f"/mod/assign/view.php?id={int(cmid)}"
        )

        due_date = 0

        status = "unknown"

        for row in soup.select("tr"):

            cells = row.find_all(

                ["th", "td"],

                recursive=False
            )

            if len(cells) < 2:
                continue

            label = clean_text(
                cells[0].get_text(" ", strip=True)
            ).lower()

            value = clean_text(
                cells[1].get_text(" ", strip=True)
            ).lower()

            if any(

                key in label

                for key in (

                    "due date",

                    "موعد التسليم",

                    "تاريخ التسليم"
                )
            ):

                due_date = date_from_node(cells[1])

            if any(

                key in label

                for key in (

                    "submission status",

                    "حالة التسليم"
                )
            ):

                if any(

                    key in value

                    for key in (

                        "not submitted",

                        "no submission",

                        "no attempt",

                        "لم يتم"
                    )
                ):

                    status = "new"

                elif any(

                    key in value

                    for key in (

                        "draft",

                        "مسودة"
                    )
                ):

                    status = "draft"

                elif any(

                    key in value

                    for key in (

                        "submitted",

                        "تم التسليم"
                    )
                ):

                    status = "submitted"

        return due_date, status


    def assignments(self, uid=None):

        return self._cached(

            "assignments",

            lambda: self._load_assignments(uid)
        )


    def _load_assignments(self, uid):

        assignments = []

        for course in self.courses(uid):

            cid = course["id"]

            for mod in self.get_modules(cid):

                if mod.get("modname") != "assign":
                    continue

                cmid = mod["id"]

                try:

                    due, status = (
                        self.get_assign_details_from_page(
                            cmid
                        )
                    )

                except SessionExpiredError:
                    raise

                except MoodleError:

                    due = 0

                    status = "unknown"

                assignments.append({

                    "id": cmid,

                    "cmid": cmid,

                    "name": mod["name"],

                    "fullname": mod["name"],

                    "course": cid,

                    "course_name": course["fullname"],

                    "duedate": due,

                    "status": status,

                    "url": mod["url"],

                    "visible": 1
                })

        return sorted(

            assignments,

            key=lambda item: (
                item["duedate"] or 10**12
            )
        )


    def submission(self, aid, uid=None):

        _, status = self.get_assign_details_from_page(
            aid
        )

        return status


    # ======================================
    # QUIZZES
    # ======================================

    def quizzes_for_course(self, course_id):

        return self._cached(

            f"quizzes:{course_id}",

            lambda: self._load_quizzes(course_id)
        )


    def _load_quizzes(self, course_id):

        results = []

        for mod in self.get_modules(course_id):

            if mod.get("modname") != "quiz":
                continue

            cmid = mod["id"]

            quiz = {

                "id": cmid,

                "coursemodule": cmid,

                "name": mod["name"],

                "fullname": mod["name"],

                "course": course_id,

                "timeopen": 0,

                "timeclose": 0,

                "timecreated": 0,

                "status": "unknown",

                "url": mod["url"]
            }

            try:

                soup = self.get_soup(
                    f"/mod/quiz/view.php?id={cmid}"
                )

                for node in soup.select(

                    "tr, .activity-dates > div, "

                    ".quizinfo p"
                ):

                    text = clean_text(
                        node.get_text(" ", strip=True)
                    )

                    match = re.match(

                        r"^(Opens?|Opened|Closes?|Closed|"
                        r"يفتح|يغلق|تاريخ الفتح|تاريخ الإغلاق)"
                        r"\s*:?\s*(.+)$",

                        text,

                        re.I
                    )

                    if not match:
                        continue

                    label = match.group(1).lower()

                    date = date_from_node(node)

                    if not date:

                        date = parse_date(
                            match.group(2)
                        )

                    if any(

                        key in label

                        for key in (

                            "open",

                            "فتح",

                            "يفتح"
                        )
                    ):

                        quiz["timeopen"] = date

                    else:

                        quiz["timeclose"] = date

                now = time.time()

                if (

                    quiz["timeclose"]

                    and quiz["timeclose"] <= now
                ):

                    quiz["status"] = "ended"

                elif (

                    quiz["timeopen"]

                    and quiz["timeopen"] > now
                ):

                    quiz["status"] = "not_started"

                elif (

                    quiz["timeopen"]

                    and quiz["timeclose"]

                    and quiz["timeopen"]
                    <= now < quiz["timeclose"]
                ):

                    quiz["status"] = "open"

            except SessionExpiredError:
                raise

            except MoodleError:
                pass

            results.append(quiz)

        return results


    def quizzes(self, uid=None):

        result = []

        for course in self.courses(uid):

            for quiz in self.quizzes_for_course(
                course["id"]
            ):

                result.append({

                    **quiz,

                    "course_name": course["fullname"]
                })

        return result


    # ======================================
    # SMART CALENDAR
    # ======================================

    def events(self, uid=None):

        events = []

        for item in self.assignments(uid):

            if item["status"] == "submitted":
                continue

            if not item["duedate"]:
                continue

            events.append({

                "id": f"assign_{item['id']}",

                "name": item["name"],

                "course": item["course_name"],

                "course_id": item["course"],

                "assign_id": item["id"],

                "deadline": item["duedate"],

                "type": "تسليم واجب"
            })

        for quiz in self.quizzes(uid):

            for key, label in (

                ("timeopen", "فتح اختبار"),

                ("timeclose", "إغلاق اختبار")
            ):

                if not quiz.get(key):
                    continue

                events.append({

                    "id": f"quiz_{quiz['id']}_{key}",

                    "name": quiz["name"],

                    "course": quiz["course_name"],

                    "course_id": quiz["course"],

                    "deadline": quiz[key],

                    "type": label
                })

        return sorted(

            events,

            key=lambda event: event["deadline"]
        )


    # ======================================
    # GRADES ENGINE - NEW V2.1
    # ======================================

    def _verified_user_id(self, uid=None):

        actual_uid = self._cached(

            "verified_identity",

            lambda: resolve_identity(
                self.session
            )[0],

            ttl=60
        )

        if uid is not None:

            if safe_int(uid) != actual_uid:

                raise MoodleError(
                    "هوية الحساب غير متطابقة.",
                    code="IDENTITY_MISMATCH"
                )

        return actual_uid


    @staticmethod
    def _grade_cell(row, column, header_ids):

        aliases = {

            "itemname": (

                "itemname",

                "gradeitem",

                "item_name"
            ),

            "grade": ("grade",),

            "range": ("range",),

            "percentage": ("percentage",),

            "weight": ("weight",),

            "feedback": ("feedback",)
        }

        names = aliases.get(
            column,
            (column,)
        )

        for cell in row.find_all(
            ["td", "th"],
            recursive=False
        ):

            classes = set(
                cell.get("class", [])
            )

            headers = cell.get(
                "headers", []
            )

            if isinstance(headers, str):

                headers = headers.split()

            for name in names:

                if (

                    name in classes

                    or f"column-{name}" in classes

                    or f"column_{name}" in classes

                    or name in headers
                ):

                    return cell

            if set(headers).intersection(
                header_ids.get(column, set())
            ):

                return cell

        return None


    @staticmethod
    def _grade_text(cell):

        if cell is None:
            return ""

        if (

            cell.has_attr("hidden")

            or cell.get("aria-hidden") == "true"

            or "hidden" in cell.get("class", [])

            or "dimmed_text" in cell.get("class", [])
        ):

            return ""

        return clean_text(
            cell.get_text(" ", strip=True)
        )


    def grades_for_course(self, course_id, uid=None):

        course_id = safe_int(course_id)

        if course_id <= 1:

            raise MoodleError(
                "المادة غير صالحة.",
                code="INVALID_COURSE"
            )

        actual_uid = self._verified_user_id(uid)

        courses = self.courses(actual_uid)

        course = next(

            (

                item

                for item in courses

                if safe_int(item.get("id")) == course_id
            ),

            None
        )

        if not course:

            raise MoodleError(
                "المادة غير موجودة ضمن مواد الطالب.",
                code="COURSE_NOT_ENROLLED"
            )

        return self._cached(

            f"grades:{actual_uid}:{course_id}",

            lambda: self._load_course_grades(

                course,

                actual_uid
            ),

            ttl=60
        )


    def _load_course_grades(self, course, uid):

        cid = safe_int(course["id"])

        path = (
            "/grade/report/user/index.php"
            f"?id={cid}&userid={uid}"
        )

        with secure_request(

            self.session,

            "GET",

            path

        ) as response:

            page = response.text

            response_url = response.url

        self._check_session(
            page,
            response_url
        )

        parsed = urlsplit(response_url)

        if parsed.path != "/grade/report/user/index.php":

            raise MoodleError(
                "تقرير العلامات غير متاح.",
                code="GRADES_UNAVAILABLE"
            )

        parameters = parse_qs(parsed.query)

        returned_uid = safe_int(

            parameters.get(
                "userid", [uid]
            )[0]
        )

        if returned_uid != uid:

            raise MoodleError(
                "هوية تقرير العلامات غير متطابقة.",
                code="IDENTITY_MISMATCH"
            )

        returned_cid = safe_int(

            parameters.get(
                "id", [cid]
            )[0]
        )

        if returned_cid != cid:

            raise MoodleError(
                "تقرير المادة غير متطابق.",
                code="INVALID_COURSE"
            )

        soup = BeautifulSoup(
            page,
            "html.parser"
        )

        tables = soup.select(

            "table.user-grade, "

            "table.generaltable.user-grade"
        )

        # Do not guess when the report layout
        # is different or shows multiple users.

        if len(tables) != 1:

            raise MoodleError(
                "تعذر قراءة تقرير علامات الطالب.",
                code="GRADE_TABLE_NOT_FOUND"
            )

        table = tables[0]

        header_ids = {}

        labels = {

            "itemname": (

                "grade item",

                "item name",

                "عنصر التقدير",

                "عنصر العلامة",

                "بند التقدير"
            ),

            "grade": (

                "grade",

                "العلامة",

                "التقدير",

                "الدرجة"
            ),

            "range": (

                "range",

                "المدى",

                "النطاق"
            ),

            "percentage": (

                "percentage",

                "النسبة المئوية"
            ),

            "weight": (

                "weight",

                "الوزن"
            ),

            "feedback": (

                "feedback",

                "التغذية الراجعة",

                "ملاحظات"
            )
        }

        for header in table.select("thead th"):

            label = clean_text(

                header.get_text(" ", strip=True)

            ).lower()

            header_id = header.get("id")

            if not header_id:
                continue

            for key, aliases in labels.items():

                if label in aliases:

                    header_ids.setdefault(

                        key,

                        set()

                    ).add(header_id)

        items = []

        total = None

        recognized_rows = 0

        for row in table.select("tbody tr"):

            classes = set(
                row.get("class", [])
            )

            if (

                row.has_attr("hidden")

                or row.get("aria-hidden") == "true"

                or "hidden" in classes

                or "dimmed_text" in classes
            ):
                continue

            name_cell = self._grade_cell(

                row,

                "itemname",

                header_ids
            )

            if name_cell is None:

                name_cell = row.select_one(
                    'th[scope="row"]'
                )

            grade_cell = self._grade_cell(

                row,

                "grade",

                header_ids
            )

            if name_cell is None or grade_cell is None:
                continue

            recognized_rows += 1

            name = self._grade_text(name_cell)

            grade = self._grade_text(grade_cell)

            if not name:
                continue

            if not grade or grade in (
                "-",
                "–",
                "—"
            ):

                grade = None

            range_text = self._grade_text(

                self._grade_cell(

                    row,

                    "range",

                    header_ids
                )
            )

            percentage = self._grade_text(

                self._grade_cell(

                    row,

                    "percentage",

                    header_ids
                )
            )

            weight = self._grade_text(

                self._grade_cell(

                    row,

                    "weight",

                    header_ids
                )
            )

            feedback = self._grade_text(

                self._grade_cell(

                    row,

                    "feedback",

                    header_ids
                )
            )

            item_type = "activity"

            normalized_name = name.lower()

            if any(

                normalized_name == label

                or normalized_name.startswith(
                    label + " "
                )

                for label in (

                    "course total",

                    "إجمالي المقرر",

                    "مجموع المقرر",

                    "مجموع المادة",

                    "إجمالي المادة"
                )
            ):

                item_type = "course_total"

            elif any(

                normalized_name.startswith(label)

                for label in (

                    "category total",

                    "إجمالي الفئة",

                    "مجموع الفئة"
                )
            ):

                item_type = "category_total"

            item = {

                "name": name,

                "grade": grade,

                "range": range_text,

                "percentage": percentage,

                "weight": weight,

                "feedback": feedback[:4000],

                "type": item_type,

                "graded": grade is not None
            }

            if item_type == "course_total":

                total = item

            items.append(item)

        if recognized_rows == 0:

            raise MoodleError(
                "صيغة جدول العلامات غير مدعومة.",
                code="GRADE_LAYOUT_UNSUPPORTED"
            )

        return {

            "id": cid,

            "course_id": cid,

            "course_name": course["fullname"],

            "fullname": course["fullname"],

            "grade": total.get("grade") if total else None,

            "percentage": (
                total.get("percentage")
                if total else ""
            ),

            "range": (
                total.get("range")
                if total else ""
            ),

            "total": total,

            "items": items,

            "graded_count": sum(

                1

                for item in items

                if item["graded"]
                and item["type"] == "activity"
            ),

            "available": True,

            "url": absolute_url(path)
        }


    def grades(self, uid=None):

        actual_uid = self._verified_user_id(uid)

        result = []

        for course in self.courses(actual_uid):

            cid = course["id"]

            try:

                report = self.grades_for_course(

                    cid,

                    actual_uid
                )

                result.append(report)

            except SessionExpiredError:
                raise

            except MoodleError as error:

                if error.code in (

                    "IDENTITY_MISMATCH",

                    "INVALID_COURSE"
                ):
                    raise

                result.append({

                    "id": cid,

                    "course_id": cid,

                    "course_name": course["fullname"],

                    "fullname": course["fullname"],

                    "grade": None,

                    "percentage": "",

                    "range": "",

                    "total": None,

                    "items": [],

                    "graded_count": 0,

                    "available": False,

                    "error": (
                        error.code or "GRADES_UNAVAILABLE"
                    )
                })

        return result


    def grade_overview(self, uid=None):

        return [

            {

                "id": report["id"],

                "course_id": report["course_id"],

                "course_name": report["course_name"],

                "fullname": report["fullname"],

                "grade": report.get("grade"),

                "percentage": report.get("percentage"),

                "range": report.get("range"),

                "graded_count": report.get(
                    "graded_count", 0
                ),

                "available": report.get(
                    "available", False
                )
            }

            for report in self.grades(uid)
        ]


    def get_grades(self, uid=None):

        return self.grades(uid)


    # ======================================
    # FILE DOWNLOAD
    # ======================================

    def download_file(self, module, max_size=None):

        limit = (

            max_size

            if max_size is not None

            else Config.MAX_FILE_SIZE
        )

        if limit <= 0:

            raise MoodleError(
                "حد حجم الملف غير صالح."
            )

        if module.get("modname") not in (

            "resource",

            "folder"
        ):

            raise MoodleError(
                "هذا المحتوى ليس ملفاً مباشراً."
            )

        candidates = []

        for url in (

            module.get("fileurl"),

            module.get("url")
        ):

            if safe_url(url) and url not in candidates:

                candidates.append(url)

        for url in candidates:

            with secure_request(

                self.session,

                "GET",

                url,

                stream=True,

                timeout=(10, 60)

            ) as response:

                if "/login/" in urlsplit(response.url).path:

                    raise SessionExpiredError(
                        "انتهت جلسة مودل."
                    )

                content_type = (

                    response.headers.get(
                        "Content-Type", ""
                    )

                    .split(";")[0]

                    .lower()
                )

                if content_type in (

                    "text/html",

                    "application/xhtml+xml"
                ):
                    continue

                size = safe_int(
                    response.headers.get(
                        "Content-Length"
                    )
                )

                if size > limit:

                    raise FileTooLargeError(
                        "حجم الملف أكبر من الحد المسموح."
                    )

                data = bytearray()

                try:

                    for chunk in response.iter_content(
                        chunk_size=65536
                    ):

                        if not chunk:
                            continue

                        if len(data) + len(chunk) > limit:

                            raise FileTooLargeError(
                                "حجم الملف أكبر من الحد المسموح."
                            )

                        data.extend(chunk)

                except requests.RequestException:

                    raise MoodleError(
                        "انقطع اتصال تنزيل الملف."
                    ) from None

                if not data:
                    continue

                head = bytes(
                    data[:256]
                ).lstrip().lower()

                if head.startswith((

                    b"<html",

                    b"<!doctype html"
                )):
                    continue

                filename = (

                    module.get("filename")

                    or unquote(
                        urlsplit(response.url)
                        .path.split("/")[-1]
                    )

                    or "document"
                )

                filename = re.sub(

                    r'[\\/*?:"<>|\x00-\x1f]',

                    "_",

                    filename
                )[:120]

                if "." not in filename:

                    filename += (

                        mimetypes.guess_extension(
                            content_type
                        )

                        or ".bin"
                    )

                return {

                    "filename": filename,

                    "content_type": content_type,

                    "size": len(data),

                    "data": bytes(data)
                }

        raise MoodleError(
            "تعذر تنزيل الملف مباشرة."
        )


    # ======================================
    # AI PAGE CONTENT
    # ======================================

    def get_page_content(self, module):

        if module.get("modname") not in (

            "page",

            "book"
        ):

            raise MoodleError(
                "هذا النوع يحتاج إلى معالجة مختلفة."
            )

        url = module.get("url")

        if not safe_url(url):

            raise MoodleError(
                "رابط المحتوى غير صالح."
            )

        soup = self.get_soup(url)

        content = soup.select_one(

            ".book_content, "

            ".resourcecontent, "

            ".mod_introbox, "

            "#region-main"
        )

        if content is None:

            raise MoodleError(
                "لم يتم العثور على نص المحاضرة."
            )

        for node in content.select(

            "script, style, nav, "

            "button, form, footer"
        ):

            node.decompose()

        text = content.get_text(

            "\n",

            strip=True
        )

        text = re.sub(

            r"\n{3,}",

            "\n\n",

            text
        )

        if not text.strip():

            raise MoodleError(
                "المحاضرة لا تحتوي على نص قابل للقراءة."
            )

        return {

            "title": module.get(
                "name",
                "محاضرة"
            ),

            "url": url,

            "text": text[:100000]
        }


# ==========================================
# AZHAR PLUS 2.1
# END OF MOODLE ENGINE
# ==========================================
