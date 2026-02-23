import csv
import math
import operator
import os
import re
import sqlite3
from datetime import datetime, timedelta
from io import StringIO

from flask import Flask, request, session, redirect, url_for, render_template, Response

app = Flask(__name__)
app.secret_key = "change_this_to_a_random_secret"
DB_PATH = "attendance.db"

STUDENT_ID_RE = re.compile(r"^12.+", re.IGNORECASE)
COOLDOWN_SECONDS = 60 * 60

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def now_utc():
    return datetime.utcnow()

def now_iso():
    return now_utc().isoformat(timespec="seconds")

def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None

def init_db():
    con = db()
    cur = con.cursor()

    cur.execute(
        """
        create table if not exists users (
            id integer primary key autoincrement,
            role text not null,
            name text not null,
            passcode text not null,
            created_at text not null,
            last_login_at text,
            last_logout_at text,
            unique(role, name)
        )
        """
    )

    cur.execute(
        """
        create table if not exists teacher_settings (
            teacher_name text primary key,
            radius_m real not null,
            updated_at text not null
        )
        """
    )

    cur.execute(
        """
        create table if not exists locations (
            id integer primary key autoincrement,
            role text not null,
            name text not null,
            lat real not null,
            lon real not null,
            accuracy_m real,
            captured_at text not null
        )
        """
    )

    cur.execute(
        """
        create table if not exists attendance (
            id integer primary key autoincrement,
            student_name text not null,
            teacher_name text not null,
            status text not null,
            distance_m real not null,
            radius_m real not null,
            teacher_lat real not null,
            teacher_lon real not null,
            teacher_accuracy_m real,
            student_lat real not null,
            student_lon real not null,
            student_accuracy_m real,
            marked_at text not null
        )
        """
    )

    con.commit()
    con.close()

def haversine_m(lat1, lon1, lat2, lon2):
    sub = operator.sub
    mul = operator.mul
    r = 6371000.0

    lat1_r = math.radians(lat1)
    lon1_r = math.radians(lon1)
    lat2_r = math.radians(lat2)
    lon2_r = math.radians(lon2)

    dlat = sub(lat2_r, lat1_r)
    dlon = sub(lon2_r, lon1_r)

    s1 = math.sin(mul(dlat, 0.5))
    s2 = math.sin(mul(dlon, 0.5))

    a = (s1 * s1) + (math.cos(lat1_r) * math.cos(lat2_r) * (s2 * s2))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return r * c

def get_user(role, name):
    con = db()
    cur = con.cursor()
    cur.execute("select * from users where role = ? and name = ?", (role, name))
    row = cur.fetchone()
    con.close()
    return row

def update_user_timestamp(role, name, field, value_iso):
    con = db()
    cur = con.cursor()
    cur.execute(f"update users set {field} = ? where role = ? and name = ?", (value_iso, role, name))
    con.commit()
    con.close()

def remaining_seconds_until(iso_ts, seconds_window):
    t = parse_iso(iso_ts)
    if not t:
        return 0
    delta = (t + timedelta(seconds=seconds_window)) - now_utc()
    return max(0, int(delta.total_seconds()))

def get_teacher_radius(teacher_name):
    con = db()
    cur = con.cursor()
    cur.execute("select radius_m from teacher_settings where teacher_name = ?", (teacher_name,))
    row = cur.fetchone()
    con.close()
    if row is None:
        return 30.0
    return float(row["radius_m"])

def set_teacher_radius(teacher_name, radius_m):
    con = db()
    cur = con.cursor()
    cur.execute(
        """
        insert into teacher_settings(teacher_name, radius_m, updated_at)
        values(?, ?, ?)
        on conflict(teacher_name)
        do update set radius_m = excluded.radius_m, updated_at = excluded.updated_at
        """,
        (teacher_name, float(radius_m), now_iso())
    )
    con.commit()
    con.close()

def get_latest_location(role, name):
    con = db()
    cur = con.cursor()
    cur.execute(
        """
        select lat, lon, accuracy_m, captured_at
        from locations
        where role = ? and name = ?
        order by id desc
        limit 1
        """,
        (role, name)
    )
    row = cur.fetchone()
    con.close()
    return row

def is_location_suspicious(lat, lon, accuracy_m):
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except Exception:
        return True

    if abs(lat_f) > 90 or abs(lon_f) > 180:
        return True

    if accuracy_m is not None:
        try:
            acc = float(accuracy_m)
            if acc <= 0:
                return True
        except Exception:
            return True

    if abs(lat_f) < 0.0005 and abs(lon_f) < 0.0005:
        if accuracy_m is None:
            return True
        try:
            if float(accuracy_m) > 500:
                return True
        except Exception:
            return True

    return False

def required_accuracy_threshold(radius_m):
    try:
        r = float(radius_m)
    except Exception:
        r = 30.0
    return max(60.0, min(250.0, r * 3.0))

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/signup/teacher", methods=["GET", "POST"])
def teacher_signup():
    if request.method == "GET":
        return render_template("teacher_signup.html")

    name = (request.form.get("name") or "").strip()
    passcode = (request.form.get("passcode") or "").strip()

    if len(name) < 2:
        return render_template("teacher_signup.html", error="Name is too short")
    if len(passcode) < 4:
        return render_template("teacher_signup.html", error="Password is too short")

    con = db()
    cur = con.cursor()
    try:
        cur.execute(
            "insert into users(role, name, passcode, created_at) values(?, ?, ?, ?)",
            ("teacher", name, passcode, now_iso())
        )
        con.commit()
    except sqlite3.IntegrityError:
        con.close()
        return render_template("teacher_signup.html", error="That teacher name already exists")
    con.close()

    set_teacher_radius(name, 30.0)
    return redirect(url_for("index"))

@app.route("/signup/student", methods=["GET", "POST"])
def student_signup():
    if request.method == "GET":
        return render_template("student_signup.html")

    email = (request.form.get("email") or "").strip()
    passcode = (request.form.get("passcode") or "").strip()

    if not STUDENT_ID_RE.match(email):
        return render_template("student_signup.html", error="Student id must start with 12")
    if len(passcode) < 4:
        return render_template("student_signup.html", error="Password is too short")

    con = db()
    cur = con.cursor()
    try:
        cur.execute(
            "insert into users(role, name, passcode, created_at) values(?, ?, ?, ?)",
            ("student", email, passcode, now_iso())
        )
        con.commit()
    except sqlite3.IntegrityError:
        con.close()
        return render_template("student_signup.html", error="That student id already exists")
    con.close()

    return redirect(url_for("index"))

@app.route("/login", methods=["POST"])
def login():
    role = (request.form.get("role") or "").strip()
    name = (request.form.get("name") or "").strip()
    passcode = (request.form.get("passcode") or "").strip()

    if role not in ("teacher", "student"):
        return render_template("index.html", error="Invalid role")

    if role == "student" and not STUDENT_ID_RE.match(name):
        return render_template("index.html", error="Student id must start with 12")

    user = get_user(role, name)
    if not user or user["passcode"] != passcode:
        return render_template("index.html", error="Login failed")

    if role == "student":
        remaining = remaining_seconds_until(user["last_logout_at"], COOLDOWN_SECONDS)
        if remaining > 0:
            mins = (remaining + 59) // 60
            return render_template("index.html", error=f"Cooldown active. Try again in about {mins} minutes")

    session["role"] = role
    session["name"] = name
    session["login_at"] = now_iso()

    update_user_timestamp(role, name, "last_login_at", now_iso())

    if role == "teacher":
        return redirect(url_for("teacher_page"))
    return redirect(url_for("student_page"))

@app.route("/logout")
def logout():
    role = session.get("role")
    name = session.get("name")
    login_at = session.get("login_at")

    if not role or not name:
        session.clear()
        return redirect(url_for("index"))

    if role == "student":
        login_time = parse_iso(login_at)
        if login_time:
            remaining = max(0, int((login_time + timedelta(seconds=COOLDOWN_SECONDS) - now_utc()).total_seconds()))
            if remaining > 0:
                mins = (remaining + 59) // 60
                teacher_name_last = session.get("teacher_name_last") or ""
                teacher_radius = get_teacher_radius(teacher_name_last) if teacher_name_last else 30.0
                return render_template(
                    "student.html",
                    name=name,
                    error=f"You can log out in about {mins} minutes",
                    teacher_name_last=teacher_name_last,
                    teacher_radius=teacher_radius,
                    remaining_logout_seconds=remaining
                )

        update_user_timestamp(role, name, "last_logout_at", now_iso())

    session.clear()
    return redirect(url_for("index"))

@app.route("/teacher")
def teacher_page():
    if session.get("role") != "teacher":
        return redirect(url_for("index"))
    teacher_name = session.get("name")
    radius = get_teacher_radius(teacher_name)
    last_loc = get_latest_location("teacher", teacher_name)
    return render_template("teacher.html", name=teacher_name, radius=radius, last_loc=last_loc)

@app.route("/student")
def student_page():
    if session.get("role") != "student":
        return redirect(url_for("index"))

    name = session.get("name")

    remaining_logout = 0
    login_time = parse_iso(session.get("login_at"))
    if login_time:
        remaining_logout = max(0, int((login_time + timedelta(seconds=COOLDOWN_SECONDS) - now_utc()).total_seconds()))

    teacher_name_last = session.get("teacher_name_last") or ""
    teacher_radius = get_teacher_radius(teacher_name_last) if teacher_name_last else 30.0

    return render_template(
        "student.html",
        name=name,
        remaining_logout_seconds=remaining_logout,
        teacher_name_last=teacher_name_last,
        teacher_radius=teacher_radius
    )

@app.route("/teacher/set_radius", methods=["POST"])
def teacher_set_radius():
    if session.get("role") != "teacher":
        return redirect(url_for("index"))

    teacher_name = session.get("name")
    radius_raw = (request.form.get("radius_m") or "").strip()

    try:
        radius_m = float(radius_raw)
    except Exception:
        radius_m = None

    if radius_m is None or radius_m < 5 or radius_m > 500:
        radius = get_teacher_radius(teacher_name)
        last_loc = get_latest_location("teacher", teacher_name)
        return render_template("teacher.html", name=teacher_name, radius=radius, last_loc=last_loc, error="Radius must be between 5 and 500 meters")

    set_teacher_radius(teacher_name, radius_m)
    return redirect(url_for("teacher_page"))

@app.route("/attendance_clear", methods=["POST"])
def attendance_clear():
    if session.get("role") != "teacher":
        return redirect(url_for("index"))

    teacher_name = session.get("name")

    con = db()
    cur = con.cursor()
    cur.execute("delete from attendance where teacher_name = ?", (teacher_name,))
    con.commit()
    con.close()

    return redirect(url_for("teacher_page"))

@app.route("/submit_location", methods=["POST"])
def submit_location():
    role = session.get("role")
    name = session.get("name")
    if role not in ("teacher", "student") or not name:
        return {"ok": False, "message": "Not logged in"}, 401

    data = request.get_json(silent=True) or {}
    lat = data.get("lat")
    lon = data.get("lon")
    accuracy_m = data.get("accuracy_m")

    if lat is None or lon is None:
        return {"ok": False, "message": "Missing latitude or longitude"}, 400

    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except Exception:
        return {"ok": False, "message": "Invalid latitude or longitude"}, 400

    acc_f = None
    if accuracy_m is not None:
        try:
            acc_f = float(accuracy_m)
        except Exception:
            acc_f = None

    if is_location_suspicious(lat_f, lon_f, acc_f):
        return {"ok": False, "message": "Location looks invalid. Turn on GPS and try again."}, 400

    con = db()
    cur = con.cursor()
    cur.execute(
        "insert into locations(role, name, lat, lon, accuracy_m, captured_at) values(?, ?, ?, ?, ?, ?)",
        (role, name, lat_f, lon_f, acc_f, now_iso())
    )
    con.commit()
    con.close()

    if role == "teacher":
        return {
            "ok": True,
            "message": "Teacher location saved",
            "teacher_lat": lat_f,
            "teacher_lon": lon_f,
            "teacher_accuracy_m": acc_f
        }

    teacher_name = (data.get("teacher_name") or "").strip()
    if not teacher_name:
        return {"ok": False, "message": "Enter the teacher name"}, 400

    session["teacher_name_last"] = teacher_name

    teacher_loc = get_latest_location("teacher", teacher_name)
    if teacher_loc is None:
        return {"ok": False, "message": "Teacher has not shared location yet"}, 400

    teacher_lat = float(teacher_loc["lat"])
    teacher_lon = float(teacher_loc["lon"])
    teacher_acc = teacher_loc["accuracy_m"]
    teacher_acc_f = float(teacher_acc) if teacher_acc is not None else None

    radius_m = get_teacher_radius(teacher_name)
    threshold = required_accuracy_threshold(radius_m)

    if acc_f is not None and acc_f > threshold:
        return {"ok": False, "message": f"Your GPS is not accurate enough. Accuracy is {acc_f:.0f} meters. Move near a window and try again."}, 400

    if teacher_acc_f is not None and teacher_acc_f > threshold:
        return {"ok": False, "message": f"Teacher GPS is not accurate enough. Ask teacher to share location again."}, 400

    dist = haversine_m(lat_f, lon_f, teacher_lat, teacher_lon)

    if dist > 25000000:
        return {"ok": False, "message": "Location mismatch detected. Turn off VPN and try again."}, 400

    status = "present" if dist <= radius_m else "absent"

    con = db()
    cur = con.cursor()
    cur.execute(
        """
        insert into attendance(
            student_name, teacher_name, status, distance_m, radius_m,
            teacher_lat, teacher_lon, teacher_accuracy_m,
            student_lat, student_lon, student_accuracy_m,
            marked_at
        ) values(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            name, teacher_name, status, float(dist), float(radius_m),
            teacher_lat, teacher_lon, teacher_acc_f,
            lat_f, lon_f, acc_f,
            now_iso()
        )
    )
    con.commit()
    con.close()

    return {
        "ok": True,
        "status": status,
        "distance_m": dist,
        "radius_m": radius_m,
        "teacher_captured_at": teacher_loc["captured_at"],
        "teacher_lat": teacher_lat,
        "teacher_lon": teacher_lon,
        "teacher_accuracy_m": teacher_acc_f,
        "student_lat": lat_f,
        "student_lon": lon_f,
        "student_accuracy_m": acc_f,
        "accuracy_threshold_m": threshold
    }

@app.route("/attendance_csv")
def attendance_csv():
    if session.get("role") != "teacher":
        return redirect(url_for("index"))

    teacher_name = session.get("name")

    con = db()
    cur = con.cursor()
    cur.execute(
        """
        select student_name, status, distance_m, radius_m, marked_at,
               student_lat, student_lon, student_accuracy_m
        from attendance
        where teacher_name = ?
        order by id desc
        """,
        (teacher_name,)
    )
    rows = cur.fetchall()
    con.close()

    out = StringIO()
    w = csv.writer(out)
    w.writerow(["student_name", "status", "distance_m", "radius_m", "marked_at", "student_lat", "student_lon", "student_accuracy_m"])
    for r in rows:
        w.writerow([
            r["student_name"],
            r["status"],
            f"{r['distance_m']:.2f}",
            f"{r['radius_m']:.2f}",
            r["marked_at"],
            f"{r['student_lat']:.6f}",
            f"{r['student_lon']:.6f}",
            "" if r["student_accuracy_m"] is None else f"{float(r['student_accuracy_m']):.0f}"
        ])

    csv_text = out.getvalue()
    return Response(
        csv_text,
        mimetype="text_csv",
        headers={"Content_Disposition": "attachment; filename=attendance.csv"}
    )

if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)