from datetime import datetime, timezone

from flask_mail import Mail, Message
from apps.home.models import LabInstances, Labs
from apps.authentication.models import Users
from apps.audit_mixin import utcnow
from flask import render_template
from apps import db
from apps.config import app_config
from apps.controllers import k8s


def _tolerance_sec():
    return app_config.LAB_EXPIRATION_TOLERANCE_DAYS * 24 * 60 * 60


def _fmt_ts(timestamp):
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _greeting_name(user):
    """Greet by e-mail when the username is the auto-generated one
    (``user-<uid>``, see Users.__init__), which is meaningless to the user."""
    if not user.username or user.username == f"user-{user.uid}":
        return user.email
    return user.username


def alert_expiring_labs(app, send_email=False):
    """Alert users about lab instances that have already expired but are still
    within the tolerance period, i.e., not yet removed by
    run_delete_expired_labs(). The window (now - tolerance, now] ends exactly
    where the removal job starts, so the two never overlap. Meant to run once
    a day: users receive one e-mail per day while the lab is pending removal."""
    now_ts = int(utcnow().timestamp())
    tolerance = _tolerance_sec()
    lab_instances = LabInstances.query.filter(
        LabInstances.is_deleted == False,
        LabInstances.expiration_ts.isnot(None),
        LabInstances.expiration_ts <= now_ts,
        LabInstances.expiration_ts > now_ts - tolerance,
    ).all()
    app.logger.info(
        f"Checking for expired labs pending removal. Found {len(lab_instances)} lab instances..."
    )
    mail = Mail(app) if send_email else None
    for lab_instance in lab_instances:
        try:
            expired_at = _fmt_ts(lab_instance.expiration_ts)
            removal_at = _fmt_ts(lab_instance.expiration_ts + tolerance)
            user = db.session.get(Users, lab_instance.user_id)
            log_prefix = (
                f"ALERT Expired Lab {user=} {lab_instance.id=} {expired_at=} {removal_at=}."
            )
            if not user or user.is_deleted or not user.email or not send_email:
                app.logger.info(f"{log_prefix} No e-mail to send..")
                continue
            lab = db.session.get(Labs, lab_instance.lab_id)
            lab_title = lab.title if lab else lab_instance.lab_id
            greeting = _greeting_name(user)
            app.logger.info(f"{log_prefix} Sending alert to {user.email}")
            msg = Message(
                subject="HackInSDN - Your lab has expired and will be removed",
                sender=app.config["MAIL_DEFAULT_SENDER"],
                recipients=[user.email],
                body=f"Hello {greeting},\n\n"
                        f"Your Lab Instance '{lab_title}' has expired at {expired_at} "
                        f"and will be removed at {removal_at}.\n\n"
                        "You can still extend your lab execution and continue to use it! "
                        "Visit the web interface to update your lab.\n\n"
                        "Please make sure to save any important data before the removal time.\n\n"
                        "Best regards,\n"
                        "HackInSDN Team",
                html=render_template(
                    "mail/lab_expiration_alert.html",
                    greeting=greeting,
                    lab_title=lab_title,
                    expired_at=expired_at,
                    removal_at=removal_at,
                )
            )
            mail.send(msg)
        except Exception as exc:
            app.logger.error(f"Error alerting about expired lab {lab_instance.id}: {exc}")
    app.logger.info("Checking for expired labs pending removal: done")


def run_delete_expired_labs(app):
    target_ts = int(utcnow().timestamp() - _tolerance_sec())
    lab_instances = LabInstances.query.filter(
        LabInstances.is_deleted == False,
        LabInstances.expiration_ts.isnot(None),
        LabInstances.expiration_ts <= target_ts,
    ).all()
    app.logger.info(f"Removing expired labs. Found {len(lab_instances)} expired labs...")
    for lab_instance in lab_instances:
        app.logger.info(f"ALERT Lab expired {lab_instance.user_id=} {lab_instance.id=}: removing...")
        try:
            resources = lab_instance.k8s_resources
            results = k8s.delete_resources_by_name(resources)
            # Only mark the instance deleted once every resource is actually
            # gone. Otherwise leave it as-is so the next run retries the
            # still-present resources (deletes are idempotent), instead of
            # orphaning them in the cluster with no DB record to track them.
            if sum(results) != len(resources):
                failed = [
                    f"{r['kind']}/{r['name']}"
                    for r, ok in zip(resources, results) if not ok
                ]
                app.logger.error(
                    f"Incomplete teardown for expired lab {lab_instance.id}, "
                    f"will retry next run. Pending resources: {failed}"
                )
                continue
            lab_instance.is_deleted = True
            lab_instance.finish_reason = "Lab Expired"
            db.session.commit()
        except Exception as exc:
            # a failed commit leaves the session unusable for the remaining
            # instances of this run unless rolled back
            db.session.rollback()
            app.logger.error(f"Error deleting resources for lab {lab_instance.id}: {exc}")
    app.logger.info("Removing expired labs: done")
