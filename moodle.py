import re
import time
import html
import mimetypes
import hashlib
import requests

from datetime import datetime
from urllib.parse import urljoin, urlsplit, parse_qs, unquote
from bs4 import BeautifulSoup

from config import Config


# ==========================================
# AZHAR PLUS 2.0
# MOODLE ENGINE
# ==========================================

MOODLE = Config.MOODLE_URL.rstrip("/")
HOST = urlsplit(MOODLE).hostname
TIMEOUT = Config.MOODLE_TIMEOUT


# ==========================================
# EXCEPTIONS
# ==========================================

class MoodleError(Exception):
    pass


class SessionExpiredError(MoodleError):
    pass


class FileTooLargeError(MoodleError):
    pass


# ==========================================
# HELPERS
# ==========================================

def clean_text(value):

    if not value:
        return ""

    soup = BeautifulSoup(
        str(value),
        "html.parser"
    )

    for tag in soup([
        "script",
        "style",
        "noscript"
    ]):
        tag.decompose()

    return re.sub(
        r"\s+",
        " ",
        html.unescape(
            soup.get_text(" ", strip=True)
        )
    ).strip()


def safe_url(url):

    if not url:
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
        r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s*",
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
                value,
                fmt
            ).replace(
                tzinfo=Config.TIMEZONE
            )

            return int(dt.timestamp())

        except ValueError:
            continue

    # Unknown date: never invent one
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
# SECURE HTTP SESSION
# ==========================================

def make_session(cookie_str=""):

    session = requests.Session()

    session.headers.update({
        "User-Agent": "AzharPlus/2.0",
        "Accept-Language": "en-US,en;q=0.9"
    })

    for part in cookie_str.split(";"):

        part = part.strip()

        if "=" not in part:
            continue

        name, value = part.split("=", 1)

        session.cookies.set(
            name.strip(),
            value.strip(),
            domain=HOST,
            path="/",
            secure=True
        )

    return session


def secure_request(session, method, url, **kwargs):

    url = absolute_url(url)

    if not url:
        raise MoodleError(
            "تم رفض رابط خارج منصة الجامعة."
        )

    kwargs.setdefault("timeout", TIMEOUT)

    method = method.upper()

    try:

        for _ in range(6):

            response = session.request(
                method,
                url,
                allow_redirects=False,
                **kwargs
            )

            if response.status_code in (
                301, 302, 303, 307, 308
            ):

                target = response.headers.get(
                    "Location",
                    ""
                )

                new_url = urljoin(
                    response.url,
                    target
                )

                status = response.status_code
                response.close()

                if not target or not safe_url(new_url):
                    raise MoodleError(
                        "تم رفض إعادة توجيه خارجية."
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

            if response.status_code == 401:

                response.close()

                raise SessionExpiredError(
                    "انتهت جلسة مودل."
                )

            if response.status_code == 403:

                response.close()

                raise MoodleError(
                    "ليس لديك صلاحية للوصول للمحتوى."
                )

            if response.status_code == 429:

                response.close()

                raise MoodleError(
                    "منصة الجامعة مشغولة حالياً."
                )

            try:
                response.raise_for_status()
            except requests.HTTPError:
                response.close()
                raise

            return response

        raise MoodleError(
            "عدد عمليات إعادة التوجيه كبير."
        )

    except requests.Timeout:

        raise MoodleError(
            "انتهت مهلة الاتصال بمنصة الجامعة."
        ) from None

    except requests.RequestException:

        raise MoodleError(
            "تعذر الاتصال بمنصة الجامعة."
        ) from None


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
                "انتهت جلسة مودل."
            )

        soup = BeautifulSoup(
            page,
            "html.parser"
        )

        if (
            soup.select_one('input[name="username"]')
            and soup.select_one('input[name="password"]')
        ):

            raise SessionExpiredError(
                "انتهت جلسة مودل."
            )

        error = soup.select_one(
            "#region-main .alert-danger, "
            "#region-main .errormessage"
        )

        if error:

            raise MoodleError(
                "تعذر الوصول للمحتوى المطلوب."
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

        with make_session() as session:

            with secure_request(
                session,
                "GET",
                "/login/index.php"
            ) as response:

                soup = BeautifulSoup(
                    response.text,
                    "html.parser"
                )

            token_input = soup.select_one(
                'input[name="logintoken"]'
            )

            payload = {
                "username": username,
                "password": password
            }

            if token_input:

                payload["logintoken"] = (
                    token_input.get("value", "")
                )

            try:

                with secure_request(
                    session,
                    "POST",
                    "/login/index.php",
                    data=payload
                ) as response:

                    try:

                        Moodle._check_session(
                            response.text,
                            response.url
                        )

                    except SessionExpiredError:

                        raise MoodleError(
                            "تعذر تسجيل الدخول. تحقق من بياناتك."
                        ) from None

            finally:

                payload.clear()
                password = None

            cookies = session.cookies.get_dict(
                domain=HOST
            )

            if not cookies.get("MoodleSession"):

                cookies = session.cookies.get_dict()

            if not cookies.get("MoodleSession"):

                raise MoodleError(
                    "لم يتم إنشاء جلسة مودل."
                )

            with secure_request(
                session,
                "GET",
                "/my/"
            ) as response:

                dashboard = response.text

                Moodle._check_session(
                    dashboard,
                    response.url
                )

            uid = 0
            fullname = username

            match = re.search(
                r'["\']?userid["\']?\s*:\s*["\']?(\d+)',
                dashboard
            )

            if match:
                uid = int(match.group(1))

            with secure_request(
                session,
                "GET",
                "/user/profile.php"
            ) as response:

                profile = response.text

                Moodle._check_session(
                    profile,
                    response.url
                )

                soup = BeautifulSoup(
                    profile,
                    "html.parser"
                )

                header = soup.select_one(
                    ".page-header-headings h1, "
                    "header h1"
                )

                if header:

                    fullname = clean_text(
                        header.get_text(" ", strip=True)
                    )

                if not uid:

                    uid = url_id(response.url)

                if not uid:

                    match = re.search(
                        r'["\']?userid["\']?\s*:\s*["\']?(\d+)',
                        profile
                    )

                    if match:
                        uid = int(match.group(1))

            if uid <= 0:

                raise MoodleError(
                    "تعذر التحقق من هوية الحساب الجامعي."
                )

            cookies = session.cookies.get_dict()

            cookie_str = "; ".join(
                f"{name}={value}"
                for name, value in cookies.items()
            )

            return cookie_str, uid, fullname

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
            json=payload
        ) as response:

            if "/login/" in urlsplit(
                response.url
            ).path:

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

                rows = data.get("courses", [])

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
                        "progress": course.get(
                            "progress"
                        )
                    }

                if len(rows) < 100:

                    return list(
                        courses.values()
                    )

                offset += len(rows)

            raise MoodleError(
                "تعذر استكمال قائمة المواد."
            )

        except SessionExpiredError:
            raise

        except MoodleError:
            pass

        # HTML fallback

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

            page_text = clean_text(
                root.get_text(" ", strip=True)
            ).lower()

            if any(
                phrase in page_text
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

                for mod in section.get(
                    "modules",
                    []
                ):

                    if not mod.get("visible", 1):
                        continue

                    if not mod.get("uservisible", True):
                        continue

                    url = absolute_url(
                        mod.get("url")
                    )

                    files = []

                    for item in mod.get(
                        "contents",
                        []
                    ) or []:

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
                            ] + [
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

        return self._content_from_html(course_id)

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
                name_node.get_text(
                    " ",
                    strip=True
                )
            )

            if len(name) < 2:
                continue

            mid = url_id(url)

            if not mid:
                mid = stable_id(url)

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
            "modules": list(
                modules.values()
            )
        }]

    # ======================================
    # ALL COURSE MODULES
    # ======================================

    def get_modules(self, course_id):

        modules = []

        for section in self.content(course_id):

            for mod in section.get(
                "modules",
                []
            ):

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

                due_date = date_from_node(
                    cells[1]
                )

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
                    "course_name": course[
                        "fullname"
                    ],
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

        _, status = (
            self.get_assign_details_from_page(aid)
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
                        node.get_text(
                            " ",
                            strip=True
                        )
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
                    "course_name": course[
                        "fullname"
                    ]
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
    # SECURE FILE DOWNLOAD
    # ======================================

    def download_file(
        self,
        module,
        max_size=None
    ):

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

                if "/login/" in urlsplit(
                    response.url
                ).path:

                    raise SessionExpiredError(
                        "انتهت جلسة مودل."
                    )

                content_type = (
                    response.headers.get(
                        "Content-Type",
                        ""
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

                head = bytes(data[:256]).lstrip().lower()

                if head.startswith((
                    b"<html",
                    b"<!doctype html"
                )):

                    continue

                filename = (
                    module.get("filename")
                    or unquote(
                        urlsplit(
                            response.url
                        ).path.split("/")[-1]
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
                        ) or ".bin"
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
