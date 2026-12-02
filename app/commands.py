from datetime import timezone

from flask import Blueprint, abort, render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_user, logout_user, login_required, current_user

from app.models import (
    AuditEvent, CommandRequest, User, Satellite, GroundStation, TelemetryReading,
    CommandLog, Subscriber, LegacyAccessLog, db, utcnow
)

from app.simulator import COMMANDS, execute_command

from app.auth import getAuthorizedRoute, record_audit_event

from show_data import fmt
from app.csrf import command_csrf_token, require_command_csrf

commands_bp = Blueprint("commands", __name__)
commands_bp.add_app_template_global(command_csrf_token)

SENIOR_ROLES = {"senior", "admin"}
OPERATOR_ROLES = {"midlevel", "senior", "admin"}
ALL_OPERATOR_ROLES = {"junior", "midlevel", "senior", "admin"}

REVIEWABLE_REQUIRED_ROLES = {
    "midlevel": {"midlevel"},
    "senior": {"midlevel", "senior"},
    "admin": {"midlevel", "senior", "admin"},
}

COMMAND_POLICY = {
    "critical": {
        "direct": set(),
        "request": SENIOR_ROLES,
        "required_role": "senior",
    },
    "high": {
        "direct": SENIOR_ROLES,
        "request": {"midlevel"},
        "required_role": "senior",
    },
    "medium": {
        "direct": OPERATOR_ROLES,
        "request": {"junior"},
        "required_role": "midlevel",
    },
    "low": {
        "direct": ALL_OPERATOR_ROLES,
        "request": set(),
        "required_role": None,
    },
}


def get_command_access(command_type, role):
    policy = COMMAND_POLICY[COMMANDS[command_type]["risk"]]

    if role in policy["direct"]:
        return "direct"
    if role in policy["request"]:
        return "request"

    return "denied"



def submit_command(satellite, command_type, parameter=None):
    access = get_command_access(command_type, current_user.permissions)

    if access == "denied":
        abort(403)

    policy = COMMAND_POLICY[COMMANDS[command_type]["risk"]]

    # Commands that require approval are saved as pending.
    if access == "request":
        item = CommandRequest(
            satellite_id=satellite.id,
            requested_by_id=current_user.id,
            command_type=command_type,
            parameter=parameter,
            status="pending",
            required_role=policy["required_role"],
        )

        db.session.add(item)
        db.session.commit()

        flash(f"Request #{item.id} submitted for review.", "success")

    # Commands that don't require approval execute immediately.
    else:
        try:
            result = execute_command(
                satellite,
                command_type,
                parameter=parameter,
                user_id=current_user.id,
            )

            item = CommandRequest(
                satellite_id=satellite.id,
                requested_by_id=current_user.id,
                command_type=command_type,
                parameter=parameter,
                status="approved",
                required_role="none",
                reviewed_by_id=current_user.id,
                reviewed_at=utcnow(),
                review_reason="Automatically authorized; no approval required.",
            )

            db.session.add(item)
            db.session.commit()

            flash(f"Command executed successfully: {result}", "success")

        except Exception:
            db.session.rollback()
            raise

    return redirect(url_for("commands.command_requests"))


"""
Command request system
"""
@commands_bp.route("/command_requests", methods=["GET"])
@login_required
def command_requests():
    print("COMMAND REQUESTS DEBUG")
    role = current_user.permissions
    mine = (
        CommandRequest.query
        .filter_by(requested_by_id=current_user.id)
        .order_by(CommandRequest.created_at.desc(), CommandRequest.id.desc())
        .all()
    )

    executed = (
        CommandLog.query
        .filter_by(user_id=current_user.id, status="executed")
        .order_by(CommandLog.timestamp.desc(), CommandLog.id.desc())
        .all()
    )

    inbox = (
        CommandRequest.query
        .filter(
            CommandRequest.status == "pending",
            CommandRequest.required_role.in_(REVIEWABLE_REQUIRED_ROLES.get(role, ())),
            CommandRequest.requested_by_id != current_user.id,
        )
        .order_by(CommandRequest.created_at, CommandRequest.id)
        .all()
    )

    approved = (
        CommandRequest.query
        .filter(
            CommandRequest.status == "approved",
            (CommandRequest.requested_by_id == current_user.id)
            | (CommandRequest.reviewed_by_id == current_user.id),
        )
        .order_by(CommandRequest.reviewed_at.desc(), CommandRequest.id.desc())
        .all()
    )

    def history_time(entry):
        date = entry[2]
        if date is None:
            return float("-inf")
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp()

    history = sorted(
        [(item, "executed", item.timestamp) for item in executed]
        + [(item, "approved", item.reviewed_at or item.created_at) for item in approved],
        key=history_time,
        reverse=True,
    )

    page_size = 5
    sections = {}
    pages = {}
    for kind, rows in (("history", history), ("review", inbox), ("request", mine)):
        total = len(rows)
        page_count = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(request.args.get(f"{kind}_page", 1, type=int), page_count))
        start = (page - 1) * page_size
        pages[f"{kind}_page"] = page
        sections[kind] = dict(rows=rows[start:start + page_size], total=total, page=page, page_count=page_count)

    return render_template("command_requests.html", sections=sections, pages=pages, commands=COMMANDS)

@commands_bp.route("/command_requests/<int:request_id>/approve", methods=["POST"])
@login_required
def review_command_request(request_id):
    print("REVIEWING COMMAND DEBUG")
    require_command_csrf()

    decision = request.form.get("decision")
    reason = request.form.get("reason", "").strip()

    statuses = {"approve": "approved", "reject": "rejected"}

    if decision not in statuses:
        abort(400, description="Invalid review decision.")

    if len(reason) > 500:
        abort(400, description="Reason is too long.")

    item = db.get_or_404(CommandRequest, request_id)

    allowed_roles = REVIEWABLE_REQUIRED_ROLES.get(current_user.permissions, ())

    if item.required_role not in allowed_roles or item.requested_by_id == current_user.id:
        abort(403)

    if decision == "reject" and not reason:
        flash("Enter a reason before rejecting this request.", "danger")
        return redirect(url_for(
            "commands.command_requests",
            review_page=request.args.get("review_page", 1, type=int),
            _anchor=f"command-review-{request_id}",
        ))

    if item.status != "pending":
        abort(409, description="This request is no longer pending.")

    if decision == "reject":
        item.status = "rejected"
        item.reviewed_by_id = current_user.id
        item.reviewed_at = utcnow()
        item.review_reason = reason

        db.session.commit()

        flash(f"Request #{request_id} rejected.", "success")
        return redirect(url_for("commands.command_requests"))

    satellite = db.session.get(Satellite, item.satellite_id)


    try:

        result = execute_command(
            satellite,
            item.command_type,
            parameter=item.parameter,
            user_id=current_user.id
        )

        print("EXECUTION RESULT:", result, flush=True)
        print("SATELLITE ID:", satellite.id, flush=True)
        print("COMMAND TYPE:", item.command_type, flush=True)

        db.session.refresh(satellite)

        print("NEW ORBIT:", satellite.orbit_altitude_km, flush=True)
        print("NEW POWER MODE:", satellite.power_mode, flush=True)
        print("NEW ANTENNA BEARING:", satellite.antenna_bearing_deg, flush=True)
        print("NEW FIRMWARE:", satellite.firmware_version, flush=True)

        item.status = "approved"
        item.reviewed_by_id = current_user.id
        item.reviewed_at = utcnow()
        item.review_reason = reason or None

        db.session.commit()

    except Exception:
        db.session.rollback()
        raise

    flash(
        f"Request #{request_id} approved and executed successfully.",
        "success"
    )

    print("Execution result:", result)
    print("Satellite after:", satellite.power_mode)

    return redirect(url_for("commands.command_requests"))

@commands_bp.route("/display_satellites_command", methods=["GET"])
def display_satellites_command():
    sats = []
    for s in Satellite.query.order_by(Satellite.name):
        sats.append(f"  {s.name}  {s.status:<11} {s.orbit_altitude_km:>6} km  fuel {s.fuel_remaining_pct:>5}%  "
                f"fw {s.firmware_version:<10} antenna {s.antenna_bearing_deg:>5}  {s.power_mode:<9} "
                f"{s.subscribers_served:>5} customers  {s.coverage_region}")
    return sats
        
@commands_bp.route("/display_ground_stations_command", methods=["GET"])
def display_ground_stations_command():
    stats = []
    for g in GroundStation.query.order_by(GroundStation.name):
        stats.append(f"  {g.name}  {g.status:<9} {g.ip_address:<12} {g.location}")
    return stats

@commands_bp.route("/display_telemetry_command", methods=["GET"])
def display_telemetry_command():
    tels = []
    for t in TelemetryReading.query.order_by(TelemetryReading.timestamp.desc()).limit(20):
        gs = t.ground_station.name if t.ground_station else "NONE"
        tels.append(f"  {fmt(t.timestamp)}  {t.satellite.name}  via {gs:<6} battery {t.battery_pct:>5}%  "
                f"temp {t.temperature_c:>6} C  signal {t.signal_dbm} dBm  alt {t.altitude_km} km")

    return tels


@commands_bp.route("/ping_command", methods=["POST"])
@login_required
def ping_command():
    require_command_csrf()
    if current_user.permissions not in ALL_OPERATOR_ROLES:
        abort(403)

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first()
    if satellite is None:
        abort(404)

    try:
        result = execute_command(satellite, "ping", user_id=current_user.id)
    except ValueError as error:
        message = f"Ping failed: {error}"
        success = False
    else:
        message = f"Ping successful: {result}"
        success = True

    if request.accept_mimetypes.best == "application/json":
        return jsonify(success=success, message=message), 200 if success else 409

    flash(message, "success" if success else "danger")
    if current_user.permissions == "junior":
        return redirect(url_for("auth.home"))
    return getAuthorizedRoute()

@commands_bp.route("/power_mode_command", methods=["POST"])
@login_required
def power_mode_command():
    require_command_csrf()

    allowed_roles = {"junior", "midlevel", "senior", "admin"}
    if current_user.permissions not in allowed_roles:
        abort(403)

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first()
    if satellite is None:
        abort(404)

    mode = request.form.get("mode", "").strip()
    power_modes = {"0": "low_power", "1": "normal"}
    if mode not in power_modes:
        abort(400)

    return submit_command(satellite, "power_mode", power_modes[mode])

@commands_bp.route("/resume_normal_command", methods=["POST"])
@login_required
def resume_normal_command():
    allowed_roles = {"junior", "midlevel", "senior", "admin"}
    if current_user.permissions not in allowed_roles:
        abort(403)

    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first()
    if satellite is None:
        abort(404)

    execute_command(satellite, "resume", user_id=current_user.id)
    return getAuthorizedRoute()

@commands_bp.route("/safe_mode_command", methods=["POST"])
@login_required
def safe_mode_command():
    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first()
    if satellite is None:
        abort(404)

    return submit_command(satellite, "safe_mode")

@commands_bp.route("/aim_satellite_command", methods=["POST"])
@login_required
def aim_satellite_command():
    print("AimSat Debug 1")
    command_type = "antenna_point"
    access = get_command_access(command_type, current_user.permissions)
    if access == "denied":
        abort(403)

    print("AimSat Debug 2")

    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first()
    if satellite is None:
        abort(404)

    print("AimSat Debug 3")

    try:
        angle = float(request.form.get("aim_angle", "").strip())
    except ValueError:
        abort(400, description="Angle must be a number.")

    print("AimSat Debug 4")
    if not (0 <= angle <= 360):
        abort(400, description="Angle must be between 0 and 360 degrees.")

    print("AimSat Debug 5")
    return submit_command(satellite, command_type, str(angle))


@commands_bp.route("/adjust_orbit_command", methods=["POST"])
@login_required
def adjust_orbit_command():
    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first_or_404()

    try:
        km = float(request.form.get("km_change", ""))
    except ValueError:
        abort(400, description="Orbit change must be a number.")

    if not -30 <= km <= 30:
        abort(400, description="Orbit change must be between -30 and 30 km.")

    return submit_command(satellite, "orbit_adjust", str(km))


@commands_bp.route("/firmware_update_command", methods=["POST"])
@login_required
def firmware_update_command():
    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first_or_404()
    version = request.form.get("version", "").strip()
    if not version or len(version) > 20:
        abort(400, description="Firmware version must be 1 to 20 characters.")

    return submit_command(satellite, "firmware_update", version)


@commands_bp.route("/deorbit_satellite_command", methods=["POST"])
@login_required
def deorbit_satellite_command():
    require_command_csrf()

    sat_name = request.form.get("satellite", "").strip()
    satellite = Satellite.query.filter_by(name=sat_name).first_or_404()

    return submit_command(satellite, "deorbit")


@commands_bp.route("/display_subscribers_command", methods=["GET"])
def display_subscribers_command():
    subscribers = []
    for s in Subscriber.query.order_by(Subscriber.id):
        subscribers.append(f"  {s.full_name:<16} {s.email:<30} {s.phone}  {s.home_address}")
    return subscribers

@commands_bp.route("/display_users_command", methods=["GET"])
def display_users_command():
    users = []
    for u in User.query.order_by(User.id):
        users.append(f"  {u.username:<10} {u.display_name:<17} {u.job_title:<20} {u.permissions:<20} {u.employment_status}")
    return users

@commands_bp.route("/display_LegacyAccessLog_command", methods=["GET"])
def display_LegacyAccessLog_command():
    access_log = []
    for a in LegacyAccessLog.query.order_by(LegacyAccessLog.timestamp.desc()).limit(40):
        access_log.append(f"  {fmt(a.timestamp)}  {a.username:<10} {a.ip_address:<14} {'ok' if a.success else 'FAILED'}")    
    return access_log

@commands_bp.route("/display_AuditEvents_command", methods=["GET"])
@login_required
def display_AuditEvents_command():
    if current_user.permissions != "admin":
        abort(403)

    events = []
    for a in AuditEvent.query.order_by(AuditEvent.timestamp.desc()):
        reason = (a.reason_code or "").replace("_", " ").title()
        events.append(f"  {fmt(a.timestamp)}  {a.event_type:<14} {a.outcome:<14} {reason}".rstrip())
    return events

@commands_bp.route("/add_user_command", methods=["GET", "POST"])
def add_user_command():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        display_name = request.form.get("display_name", "").strip()
        job_title = request.form.get("job_title", "").strip()
        permissions = request.form.get("permissions", "").strip()

        user = User(username=username, 
                    display_name=display_name, 
                    job_title=job_title,
                    permissions=permissions)
        user.set_password(password)

        db.session.add(user)
        db.session.commit()

    if current_user.is_authenticated and current_user.permissions == "admin":
        return redirect(url_for("auth.admin_users"))
    return getAuthorizedRoute()

@commands_bp.route("/remove_user_command", methods=["GET", "POST"])
def remove_user_command():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        user = User.query.filter_by(username=username).first()

        user.employment_status = "left"
        db.session.commit()
        
    if current_user.is_authenticated and current_user.permissions == "admin":
        return redirect(url_for("auth.admin_users"))
    return getAuthorizedRoute()

@commands_bp.route("/assign_user_permissions_command", methods=["GET", "POST"])
def assign_user_permissions_command():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        permissions = request.form.get("permissions", "").strip()

        user = User.query.filter_by(username=username).first()
        user.permissions = permissions
        db.session.commit()

    if current_user.is_authenticated and current_user.permissions == "admin":
        return redirect(url_for("auth.admin_users"))
    return getAuthorizedRoute()

