"""Compare Supabase's ID card functions (supabase/store_idcards.sql) with Django's schools/id_cards.py.

Run inside a Django environment whose database has store_pay with store_idcards.sql applied:
    python manage.py shell -c "exec(open('/tmp/parity_idcards.py').read())"

Each scenario builds its own data in a transaction that is rolled back, sends the same request to Django and to
Supabase as the same signed-in user, and compares the HTTP status, the answer and the rows afterwards.
Scenarios marked "django" must hand over (status 0) on the Supabase side.
PARITY_PART=1/4 runs every fourth scenario, so four runs side by side cover them all.
"""

import json
import os
import re
import time
import urllib.parse
import uuid
from datetime import date, timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import supabase_auth
from accounts.models import User
from schools.models import (City, Grade, IdCardRequest, IdCardRequestStudent, School, SchoolBranch, SchoolClass,
                            Student)

if "testserver" not in settings.ALLOWED_HOSTS:
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "testserver"]
settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, "DEFAULT_THROTTLE_CLASSES": []}

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DT_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+0[50]:[30]0")
REQNO_RE = re.compile(r"ID-\d{6}-[0-9A-F]{4,8}")
STAMP_RE = re.compile(r"\?v=\d+")
MISSING = "11111111-2222-4333-8444-555555555555"


class Rollback(Exception):
    pass


def fixture():
    tag = uuid.uuid4().hex[:6].upper()
    past = timezone.now() - timedelta(hours=3)
    city = City.objects.create(name=f"Parity City {tag}", code=f"PC{tag}", state="Gujarat", active=True)
    far_city = City.objects.create(name=f"Parity Far {tag}", code=f"PF{tag}", state="Gujarat", active=True)
    school = School.objects.create(name=f"Parity Alpha {tag}", code=f"PA{tag}", city=city)
    far = School.objects.create(name=f"Parity Beta {tag}", code=f"PB{tag}", city=far_city)
    quiet = School.objects.create(name=f"Parity Gamma {tag}", code=f"PG{tag}", city=city)
    north = SchoolBranch.objects.create(school=school, city=city, name="North")
    south = SchoolBranch.objects.create(school=school, city=city, name="")

    def user(name, role, **kw):
        return User.objects.create(username=f"parity_{name}_{tag.lower()}", role=role, phone="9800000000",
                                   first_name=name.title(), last_name="Tester", **kw)

    users = {
        "boss": user("boss", "BOSS"), "office": user("office", "ID_OFFICE"),
        "admin": user("admin", "ADMIN", city=city), "far_admin": user("fadmin", "ADMIN", city=far_city),
        "school_admin": user("sadmin", "SCHOOL_ADMIN", school=school, city=city),
        "teacher": user("teacher", "TEACHER", school=school, city=city),
        "branch_teacher": user("bteacher", "TEACHER", school=school, city=city, branch=north),
        "all_teacher": user("ateacher", "TEACHER", all_schools_access=True),
        "far_teacher": user("fteacher", "TEACHER", school=far, city=far_city),
        "parent": user("parent", "PARENT"),
    }
    User.objects.filter(pk=users["teacher"].pk).update(first_name="", last_name="")
    users["teacher"].refresh_from_db()
    grade6 = Grade.objects.filter(name="Class 6").first()

    def kid(name, gr, cls="1", sec="A", sch=None, branch=None, photo="", active=True, **kw):
        s = Student.objects.create(name=name, gr_number=f"{gr}{tag}", class_name=cls, section=sec,
                                   school=sch or school, city=(sch or school).city, branch=branch, active=active,
                                   blood_group="B+", father_or_guardian_name=f"Father of {name}", roster_phone="9811111111",
                                   address="12, Ring Road, \"Surat\"", date_of_birth=date(2015, 4, 3), **kw)
        if photo:
            Student.objects.filter(pk=s.pk).update(photo=photo)
        return s

    kids = {
        "aarav": kid("Aarav", "GR1", photo="student-photos/a.jpg"),
        "bina": kid("Bina", "GR2"),
        "chirag": kid("Chirag", "GR3", sec="B"),
        "dev": kid("Dev", "GR4", cls="Class 1", sec="a"),
        "esha": kid("Esha", "GR5", cls="6", branch=north, gender="FEMALE"),
        "farhan": kid("Farhan", "GR6", cls="6", branch=south),
        "gita": kid("Gita", "GR7", active=False),
        "hari": kid("Hari", "GR8", sch=far),
        "isha": kid("Isha", "GR9"),
        "jay": kid("Jay", "GR10", cls="2"),
    }
    if grade6:
        Student.objects.filter(pk=kids["esha"].pk).update(grade=grade6)
    classes = {
        "1A": SchoolClass.objects.create(school=school, class_name="1", section="A"),
        "1B": SchoolClass.objects.create(school=school, class_name="1", section="B"),
        "6A": SchoolClass.objects.create(school=school, branch=north, class_name="6", section="A"),
        "3C": SchoolClass.objects.create(school=school, class_name="3", section="C", active=False),
        "4D": SchoolClass.objects.create(school=school, class_name="4", section="D"),
        "far": SchoolClass.objects.create(school=far, class_name="1", section="A"),
    }

    def request(sch, students, status="NEW", minutes=0, branch=None, number=None):
        r = IdCardRequest.objects.create(request_number=number or f"ID-261201-{uuid.uuid4().hex[:4].upper()}",
                                         school=sch, branch=branch, city=sch.city, sent_by=users["teacher"],
                                         sent_by_name="Old Teacher", note="Old note", status=status,
                                         student_count=len(students))
        for s in students:
            IdCardRequestStudent.objects.create(request=r, student=s, details={
                "name": s.name, "gr_number": s.gr_number, "class_name": s.class_name, "section": s.section,
                "gender": s.gender, "date_of_birth": "2015-04-03", "blood_group": "B+",
                "father_or_guardian_name": f"Father, \"{s.name}\"", "phone": "9811111111",
                "address": "Line one\nLine two", "has_photo": bool(s.photo)})
        IdCardRequest.objects.filter(pk=r.pk).update(created_at=past + timedelta(minutes=minutes),
                                                    updated_at=past + timedelta(minutes=minutes))
        r.refresh_from_db()
        return r

    reqs = {
        "old": request(school, [kids["isha"]], status="CANCELLED", minutes=1),
        "a": request(school, [kids["aarav"], kids["bina"]], minutes=5, number=f"ID-261201-A{tag[:3]}"),
        "far": request(far, [kids["hari"]], status="PRINTING", minutes=6),
        "branch": request(school, [kids["esha"]], minutes=7, branch=north),
    }
    Student.objects.filter(pk__in=[kids["aarav"].pk, kids["bina"].pk, kids["hari"].pk, kids["esha"].pk]).update(
        id_card_sent_at=past + timedelta(minutes=5))
    # A newer request also carries Aarav: cancelling "a" must keep him sent.
    reqs["newer"] = request(school, [kids["aarav"]], minutes=9)
    Student.objects.filter(pk__in=[k.pk for k in kids.values()]).update(updated_at=past)
    for o in [*kids.values(), *classes.values(), *reqs.values()]:
        o.refresh_from_db()
    names = {}
    for group, objs in (("user", users), ("kid", kids), ("class", classes), ("req", reqs)):
        for k, o in objs.items():
            names[str(o.id)] = f"<{group}:{k}>"
    for k, o in (("school", school), ("far", far), ("quiet", quiet), ("city", city), ("far_city", far_city),
                 ("north", north), ("south", south)):
        names[str(o.id)] = f"<{k}>"
    if grade6:
        names[str(grade6.id)] = "<grade6>"
    names[tag] = "<tag>"
    names[tag.lower()] = "<tag>"
    names[tag[:3]] = "<t3>"
    return {"users": users, "kids": kids, "classes": classes, "reqs": reqs, "school": school, "far": far,
            "quiet": quiet, "north": north, "south": south, "names": names}


def norm(value, names):
    text = json.dumps(value, sort_keys=True, default=str) if not isinstance(value, str) else value
    for k in sorted(names, key=len, reverse=True):
        text = text.replace(k, names[k])
    text = DT_RE.sub(lambda m: re.sub(r"\d", "d", m.group(0)), text)
    text = REQNO_RE.sub("<reqno>", text)
    text = STAMP_RE.sub("?v=<n>", text)
    # Django looks for the card design while sending; Supabase leaves that to the every-minute intake job.
    text = text.replace('"print_status": "NEEDS_TEMPLATE", "print_status_label": "Missing template"',
                        '"print_status": "INTAKE", "print_status_label": "Received, getting ready"')
    seen = {}
    text = UUID_RE.sub(lambda m: seen.setdefault(m.group(0), f"<new:{len(seen)}>"), text)
    return text


def state(fx):
    school_ids = [fx["school"].id, fx["far"].id, fx["quiet"].id]
    raw = {
        "requests": ([r.request_number[:10] if r.request_number.startswith("ID-") else "", str(r.school_id),
                            str(r.branch_id), str(r.city_id), r.sent_by_name, r.note, r.status, r.office_note,
                            r.student_count, str(r.sent_by_id)]
                           for r in IdCardRequest.objects.filter(school_id__in=school_ids)),
        "rows": ([str(x.request.school_id), x.request.status, str(x.student_id),
                        json.dumps(x.details, sort_keys=True)]
                       for x in IdCardRequestStudent.objects.filter(request__school_id__in=school_ids)),
        "sent": ([s.name, s.id_card_sent_at is not None]
                       for s in Student.objects.filter(school_id__in=school_ids)),
        "classes": ([str(c.school_id), str(c.branch_id), c.class_name, c.section, c.active, str(c.created_by_id)]
                          for c in SchoolClass.objects.filter(school_id__in=school_ids)),
    }
    return json.dumps({k: sorted(norm(row, fx["names"]) for row in rows) for k, rows in raw.items()}, sort_keys=True)


def claims(user):
    return json.dumps({"sub": str(user.id), "iat": int(time.time()), "role": "authenticated",
                       "app_metadata": supabase_auth.app_metadata(user)})


def fill(v, fx):
    if isinstance(v, str) and v.startswith("@"):
        group, _, key = v[1:].partition(":")
        if not key:
            return str(fx[group].id)
        return str(fx[group][key].id)
    if isinstance(v, list):
        return [fill(x, fx) for x in v]
    if isinstance(v, dict):
        return {k: fill(x, fx) for k, x in v.items()}
    return v


def sb_call(fn, args):
    placeholders = ", ".join("%s::jsonb" if isinstance(a, (dict, list)) else "%s" for a in args)
    values = [json.dumps(a) if isinstance(a, (dict, list)) else a for a in args]
    with connection.cursor() as cur:
        cur.execute(f"select store_pay.{fn}({placeholders})", values)
        r = cur.fetchone()[0]
    return r if isinstance(r, dict) else json.loads(r)


def supabase(method, path, query, body, user, fx):
    """The Worker's routing, then the function."""
    with connection.cursor() as cur:
        cur.execute("select set_config('request.jwt.claims', %s, true)", [claims(user)])
    base = "http://testserver" + path + (("?" + query) if query else "")
    q = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))  # as the Worker reads URLSearchParams
    page, size = q.pop("page", ""), q.pop("page_size", "")
    m = re.match(r"^/api/id-card-requests/(?:([0-9a-f-]{36})/(?:(status|csv)/)?)?$", path)
    if m:
        rid, sub = m.group(1), m.group(2)
        if method == "get" and not rid:
            return sb_call("idcard_list", [q, base, page, size])
        if method == "get" and sub == "csv":
            return sb_call("idcard_csv", [rid])
        if method == "get":
            return sb_call("idcard_get", [rid])
        if method == "post" and not rid:
            return sb_call("idcard_send", [body])
        if method == "post" and sub == "status":
            return sb_call("idcard_set_status", [rid, body])
    m = re.match(r"^/api/id-office/schools/(?:([0-9a-f-]{36})/)?$", path)
    if m:
        return sb_call("office_schools", [m.group(1) or "", q, base, page, size])
    m = re.match(r"^/api/id-office/classes/(?:([0-9a-f-]{36})/)?$", path)
    if m:
        if method == "get":
            return sb_call("office_classes", [q])
        if method == "post":
            return sb_call("office_class_add", [body])
        return sb_call("office_class_remove", [m.group(1)])
    if path == "/api/students/":
        return sb_call("student_list", [q, base, page, size])
    raise ValueError(path)


def run(method, who, path, query, body, engine):
    out = {}
    try:
        with transaction.atomic():
            fx = fixture()
            user = fx["users"][who]
            path_f = re.sub(r"@[a-z_]+(:[a-z0-9_A-Z]+)?", lambda m: fill(m.group(0), fx), path)
            query_f = re.sub(r"@[a-z_]+(:[a-z0-9_A-Z]+)?", lambda m: fill(m.group(0), fx), query)
            data = fill(body, fx)
            if engine == "django":
                c = APIClient()
                c.force_authenticate(user)
                url = path_f + (("?" + query_f) if query_f else "")
                res = getattr(c, method)(url, data, format="json") if method in ("post", "patch") else getattr(c, method)(url)
                ctype = res.get("Content-Type", "")
                if ctype.startswith("text/csv"):
                    answer = [res.status_code, {"filename": res["Content-Disposition"].split('filename="')[1].rstrip('"'),
                                                "text": res.content.decode("utf-8")}]
                else:
                    answer = [res.status_code, json.loads(res.content) if res.content else None]
            else:
                r = supabase(method, path_f, query_f, data, user, fx)
                answer = [r["status"], r["body"]]
            out = {"answer": norm(answer, fx["names"]), "state": state(fx)}
            raise Rollback
    except Rollback:
        pass
    return out


SEND = "/api/id-card-requests/"
REQ = "/api/id-card-requests/@reqs:a/"
CASES = {
    # ---- list ----
    "list: boss": ("get", "boss", SEND, "", None),
    "list: office": ("get", "office", SEND, "", None),
    "list: admin of the city": ("get", "admin", SEND, "", None),
    "list: admin of the far city": ("get", "far_admin", SEND, "", None),
    "list: school admin": ("get", "school_admin", SEND, "", None),
    "list: teacher": ("get", "teacher", SEND, "", None),
    "list: branch teacher": ("get", "branch_teacher", SEND, "", None),
    "list: every-school teacher": ("get", "all_teacher", SEND, "", None),
    "list: office, one school": ("get", "office", SEND, "school=@school", None),
    "list: office, one branch": ("get", "office", SEND, "branch=@north", None),
    "list: office, status in small letters": ("get", "office", SEND, "status=new", None),
    "list: office, search by number": ("get", "office", SEND, "search=@reqs:a", None),
    "list: office, search by school name": ("get", "office", SEND, "search=parity%20beta", None),
    "list: office, search with a percent sign": ("get", "office", SEND, "search=%25", None),
    "list: office, page 2 of 1-row pages": ("get", "office", SEND, "school=@school&page=2&page_size=1", None),
    "list: office, a page too far": ("get", "office", SEND, "school=@school&page=9", None),
    "list: parent": ("django", "get", "parent", SEND, "", None),
    # ---- one request ----
    "get: office": ("get", "office", REQ, "", None),
    "get: teacher of the school": ("get", "teacher", REQ, "", None),
    "get: branch teacher, own branch request": ("get", "branch_teacher", "/api/id-card-requests/@reqs:branch/", "", None),
    "get: branch teacher, school request": ("django", "get", "branch_teacher", REQ, "", None),
    "get: far teacher": ("django", "get", "far_teacher", REQ, "", None),
    "get: missing": ("django", "get", "office", f"/api/id-card-requests/{MISSING}/", "", None),
    "get: parent": ("django", "get", "parent", REQ, "", None),
    # ---- send ----
    "send: teacher, two children": ("post", "teacher", SEND, "", {"student_ids": ["@kids:chirag", "@kids:dev"], "note": "  ID Card Needed  "}),
    "send: teacher, no note": ("post", "teacher", SEND, "", {"student_ids": ["@kids:farhan"]}),
    "send: teacher, same child twice": ("post", "teacher", SEND, "", {"student_ids": ["@kids:dev", "@kids:dev"]}),
    "send: teacher, already sent": ("post", "teacher", SEND, "", {"student_ids": ["@kids:aarav", "@kids:chirag", "@kids:bina"]}),
    "send: teacher, other school's child": ("post", "teacher", SEND, "", {"student_ids": ["@kids:chirag", "@kids:hari"]}),
    "send: teacher, removed child": ("post", "teacher", SEND, "", {"student_ids": ["@kids:gita"]}),
    "send: teacher, unknown id": ("post", "teacher", SEND, "", {"student_ids": [MISSING]}),
    "send: branch teacher, own branch": ("post", "branch_teacher", SEND, "", {"student_ids": ["@kids:esha"]}),
    "send: branch teacher, another branch": ("post", "branch_teacher", SEND, "", {"student_ids": ["@kids:farhan"]}),
    "send: school admin": ("post", "school_admin", SEND, "", {"student_ids": ["@kids:jay", "@kids:isha"]}),
    "send: every-school teacher, two schools": ("post", "all_teacher", SEND, "", {"student_ids": ["@kids:jay", "@kids:hari"]}),
    "send: boss": ("post", "boss", SEND, "", {"student_ids": ["@kids:jay"], "note": ""}),
    "send: teacher, extra field ignored": ("post", "teacher", SEND, "", {"student_ids": ["@kids:jay"], "x": 1}),
    "send: office": ("django", "post", "office", SEND, "", {"student_ids": ["@kids:jay"]}),
    "send: admin": ("django", "post", "admin", SEND, "", {"student_ids": ["@kids:jay"]}),
    "send: parent": ("django", "post", "parent", SEND, "", {"student_ids": ["@kids:jay"]}),
    "send: empty list": ("django", "post", "teacher", SEND, "", {"student_ids": []}),
    "send: not a list": ("django", "post", "teacher", SEND, "", {"student_ids": "@kids:jay"}),
    "send: upper-case id": ("django", "post", "teacher", SEND, "", {"student_ids": ["X"]}),
    "send: note too long": ("django", "post", "teacher", SEND, "", {"student_ids": ["@kids:jay"], "note": "x" * 1001}),
    "send: note null": ("django", "post", "teacher", SEND, "", {"student_ids": ["@kids:jay"], "note": None}),
    # ---- status ----
    "status: office starts printing": ("post", "office", REQ + "status/", "", {"status": "PRINTING", "office_note": " Batch 4 "}),
    "status: office delivers, keeps note": ("post", "office", "/api/id-card-requests/@reqs:far/status/", "", {"status": "DELIVERED"}),
    "status: office cancels (newer request keeps Aarav)": ("post", "office", REQ + "status/", "", {"status": "CANCELLED"}),
    "status: boss cancels the branch request": ("post", "boss", "/api/id-card-requests/@reqs:branch/status/", "", {"status": "CANCELLED", "office_note": ""}),
    "status: teacher": ("post", "teacher", REQ + "status/", "", {"status": "PRINTING"}),
    "status: admin": ("post", "admin", REQ + "status/", "", {"status": "PRINTING"}),
    "status: small letters": ("django", "post", "office", REQ + "status/", "", {"status": "printing"}),
    "status: missing request": ("django", "post", "office", f"/api/id-card-requests/{MISSING}/status/", "", {"status": "NEW"}),
    "status: parent": ("django", "post", "parent", REQ + "status/", "", {"status": "NEW"}),
    # ---- csv ----
    "csv: office": ("get", "office", REQ + "csv/", "", None),
    "csv: teacher": ("get", "teacher", REQ + "csv/", "", None),
    "csv: far teacher": ("django", "get", "far_teacher", REQ + "csv/", "", None),
    # ---- office schools ----
    "schools: office": ("get", "office", "/api/id-office/schools/", "search=parity", None),
    "schools: boss, with new requests": ("get", "boss", "/api/id-office/schools/", "search=parity&has_new=1", None),
    "schools: office, search by city": ("get", "office", "/api/id-office/schools/", "search=parity%20far", None),
    "schools: office, page 2": ("get", "office", "/api/id-office/schools/", "search=parity&page=2&page_size=2", None),
    "schools: office, a page too far": ("get", "office", "/api/id-office/schools/", "search=parity&page=5", None),
    "schools: one school": ("get", "office", "/api/id-office/schools/@school/", "", None),
    "schools: missing school": ("django", "get", "office", f"/api/id-office/schools/{MISSING}/", "", None),
    "schools: teacher": ("django", "get", "teacher", "/api/id-office/schools/", "", None),
    # ---- office classes ----
    "classes: school": ("get", "office", "/api/id-office/classes/", "school=@school", None),
    "classes: one branch": ("get", "office", "/api/id-office/classes/", "school=@school&branch=@north", None),
    "classes: no school": ("get", "office", "/api/id-office/classes/", "", None),
    "classes: teacher": ("django", "get", "teacher", "/api/id-office/classes/", "school=@school", None),
    "add: two divisions as text": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": " 5 ", "sections": "a, b"}),
    "add: list with repeats": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "7", "sections": ["c", "C", " d "]}),
    "add: existing and removed": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "3", "sections": ["C"]}),
    "add: already there": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "1", "sections": "A B"}),
    "add: no divisions given": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "8"}),
    "add: into a branch": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "branch": "@north", "class_name": "6", "sections": ["A", "B"]}),
    "add: empty branch": ("post", "boss", "/api/id-office/classes/", "", {"school": "@school", "branch": "", "class_name": "9", "sections": ["A"]}),
    "add: no class": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "  ", "sections": ["A"]}),
    "add: only commas": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "5", "sections": " , "}),
    "add: too many": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "5", "sections": [chr(65 + i) * 2 for i in range(27)]}),
    "add: long names cut": ("post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": "X" * 40, "sections": ["Y" * 25]}),
    "add: other school's branch": ("django", "post", "office", "/api/id-office/classes/", "", {"school": "@far", "branch": "@north", "class_name": "1"}),
    "add: missing school": ("django", "post", "office", "/api/id-office/classes/", "", {"school": MISSING, "class_name": "1"}),
    "add: number class": ("django", "post", "office", "/api/id-office/classes/", "", {"school": "@school", "class_name": 5}),
    "add: teacher": ("django", "post", "teacher", "/api/id-office/classes/", "", {"school": "@school", "class_name": "5"}),
    "remove: empty class": ("delete", "office", "/api/id-office/classes/@classes:4D/", "", None),
    "remove: class with students": ("delete", "office", "/api/id-office/classes/@classes:1A/", "", None),
    "remove: branch class with students": ("delete", "office", "/api/id-office/classes/@classes:6A/", "", None),
    "remove: already removed": ("django", "delete", "office", "/api/id-office/classes/@classes:3C/", "", None),
    "remove: teacher": ("django", "delete", "teacher", "/api/id-office/classes/@classes:4D/", "", None),
    # ---- the Sent marker on the student list ----
    "students: teacher, all": ("get", "teacher", "/api/students/", "id_card=all", None),
    "students: teacher, sent": ("get", "teacher", "/api/students/", "id_card=sent", None),
    "students: teacher, not sent": ("get", "teacher", "/api/students/", "id_card=not_sent", None),
    "students: branch teacher, not sent": ("get", "branch_teacher", "/api/students/", "id_card=not_sent", None),
    "students: boss, one school, sent": ("get", "boss", "/api/students/", "school=@school&id_card=sent", None),
}


def main():
    failures = 0
    part, parts = (int(n) for n in os.environ.get("PARITY_PART", "1/1").split("/"))
    cases = dict(list(CASES.items())[part - 1::parts])
    for name, spec in cases.items():
        must_hand_over = spec[0] == "django"
        method, who, path, query, body = spec[1:] if must_hand_over else spec
        dj = run(method, who, path, query, body, "django")
        sb = run(method, who, path, query, body, "supabase")
        if must_hand_over:
            ok = sb.get("answer", "").startswith("[0,")
            print(("ok   " if ok else "FAIL ") + f"{name} (Django {dj['answer'][:40]}, Supabase must hand over)")
            if not ok:
                print("   supabase:", sb.get("answer", "")[:600])
        else:
            ok = dj == sb
            print(("ok   " if ok else "FAIL ") + name)
            if not ok:
                for k in ("answer", "state"):
                    if dj.get(k) != sb.get(k):
                        a, b = dj.get(k, ""), sb.get(k, "")
                        i = next((n for n in range(min(len(a), len(b))) if a[n] != b[n]), min(len(a), len(b)))
                        print(f"   {k} differs at {i}:\n     django:   ...{a[max(0, i - 200):i + 300]}\n"
                              f"     supabase: ...{b[max(0, i - 200):i + 300]}")
        failures += 0 if ok else 1
    print(f"\n{len(cases) - failures}/{len(cases)} match")


main()
