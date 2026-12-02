"""Pytest suite for apps/cli/lab_schedule.py.

Covers alert_expiring_labs (the send/skip branches) and run_delete_expired_labs
(delete, keep-within-tolerance, and the teardown-error path). Mail and the k8s
teardown are monkeypatched; no real email is sent and no cluster is touched.

Runs entirely against a throwaway temporary SQLite database created in a temp
directory - it never touches the real dev/production database
(apps/data/db.sqlite3).

Usage:
    pip install -r requirements-dev.txt
    pytest tests/test_lab_schedule.py -v

Both functions scan *all* LabInstances in the (shared, singleton) DB, so this
module neutralises pre-existing instances once at setup and wipes its own lab's
instances before each test, then asserts on this file's users/instances only.
The seeded names are prefixed "ls" to avoid collisions with other modules.
"""
import os
import sys
import tempfile
import types

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

# --- isolate the test run from any real data --------------------------------
TEST_DATA_DIR = tempfile.mkdtemp(prefix="hackinsdn_test_")
os.environ["DATA_DIR"] = TEST_DATA_DIR
os.environ.setdefault("OPTIONAL_MODULES", "")

# stub the clabernetes controller (needs a 'clabverter' binary at import time)
_fake_clabernetes = types.ModuleType("apps.controllers.clabernetes")


class _StubC9sController:
    def __getattr__(self, name):
        raise NotImplementedError("clabernetes stub - not needed for these tests")


_fake_clabernetes.C9sController = _StubC9sController
sys.modules["apps.controllers.clabernetes"] = _fake_clabernetes

from run import app as flask_app  # noqa: E402
from apps import db  # noqa: E402
from apps.config import app_config  # noqa: E402
from apps.authentication.models import Users  # noqa: E402
from apps.home.models import Labs, LabInstances  # noqa: E402
import apps.cli.lab_schedule as lab_schedule  # noqa: E402
from apps.audit_mixin import utcnow  # noqa: E402

flask_app.config["TESTING"] = True

TOL = app_config.LAB_EXPIRATION_TOLERANCE_DAYS * 24 * 60 * 60


# --- fixtures ----------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def _cleanup_temp_data_dir():
    yield
    import shutil

    shutil.rmtree(TEST_DATA_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def app():
    with flask_app.app_context():
        db.create_all()
        yield flask_app
        db.session.remove()


@pytest.fixture(scope="session")
def ids(app):
    # neutralise any instances seeded by other modules so only ours can match
    LabInstances.query.update({LabInstances.expiration_ts: None})
    db.session.commit()

    user = Users(username="ls_user", password="p", email="ls_user@test.local", category="student")
    noemail = Users(username="ls_noemail", password="p", email="", category="student")
    # no username given: gets the auto-generated "user-<uid>"
    autoname = Users(password="p", email="ls_autoname@test.local", category="student")
    lab = Labs(title="Ls Lab", description="scheduled lab")
    db.session.add_all([user, noemail, autoname, lab])
    db.session.commit()
    return {
        "user_id": user.id, "user_email": user.email, "noemail_id": noemail.id,
        "autoname_id": autoname.id, "autoname_email": autoname.email, "lab_id": lab.id,
    }


@pytest.fixture(autouse=True)
def _clean_lab_instances(app, ids):
    """Each test controls its own set of instances for this file's lab."""
    LabInstances.query.filter_by(lab_id=ids["lab_id"]).delete()
    db.session.commit()
    yield


@pytest.fixture()
def mail_outbox(monkeypatch):
    outbox = []

    class FakeMail:
        def __init__(self, app):
            pass

        def send(self, msg):
            outbox.append(msg)

    monkeypatch.setattr(lab_schedule, "Mail", FakeMail)
    monkeypatch.setitem(flask_app.config, "MAIL_DEFAULT_SENDER", "noreply@test.local")
    return outbox


@pytest.fixture()
def k8s_calls(monkeypatch):
    calls = []
    ns = types.SimpleNamespace(delete_resources_by_name=lambda res: calls.append(res) or [])
    monkeypatch.setattr(lab_schedule, "k8s", ns)
    return calls


# --- helpers -----------------------------------------------------------
def make_instance(ids, expiration_ts, user_id=None, is_deleted=False, lab_id=None):
    inst = LabInstances(
        user_id=user_id if user_id is not None else ids["user_id"],
        lab_id=lab_id or ids["lab_id"],
        is_deleted=is_deleted,
        expiration_ts=expiration_ts,
    )
    inst.k8s_resources = []
    db.session.add(inst)
    db.session.commit()
    return inst


def now_ts():
    return int(utcnow().timestamp())


# --- alert_expiring_labs ------------------------------------------------
class TestAlertExpiringLabs:
    def test_no_send_when_send_email_false(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() - 3600)  # expired, within tolerance
        lab_schedule.alert_expiring_labs(flask_app, send_email=False)
        assert mail_outbox == []

    def test_sends_for_expired_within_tolerance(self, app, ids, mail_outbox):
        exp = now_ts() - 3600
        make_instance(ids, expiration_ts=exp)
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert len(mail_outbox) == 1
        msg = mail_outbox[0]
        assert msg.recipients == [ids["user_email"]]
        expired_at = lab_schedule._fmt_ts(exp)
        removal_at = lab_schedule._fmt_ts(exp + TOL)
        assert f"has expired at {expired_at}" in msg.body
        assert f"will be removed at {removal_at}" in msg.body
        assert expired_at in msg.html and removal_at in msg.html
        assert "Ls Lab" in msg.body

    def test_not_yet_expired_not_alerted(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() + 3600)
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox == []

    def test_beyond_tolerance_not_alerted(self, app, ids, mail_outbox):
        # past the tolerance it belongs to run_delete_expired_labs
        make_instance(ids, expiration_ts=now_ts() - TOL - 60)
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox == []

    def test_greets_custom_username(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() - 3600)
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox[0].body.startswith("Hello ls_user,")
        assert "Hello ls_user," in mail_outbox[0].html

    def test_greets_auto_username_by_email(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() - 3600, user_id=ids["autoname_id"])
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert len(mail_outbox) == 1
        assert mail_outbox[0].body.startswith(f"Hello {ids['autoname_email']},")
        assert "Hello user-" not in mail_outbox[0].html

    def test_no_send_for_user_without_email(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() - 3600, user_id=ids["noemail_id"])
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox == []

    def test_missing_user_is_skipped(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=now_ts() - 3600, user_id=999999)
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox == []

    def test_deleted_user_is_skipped(self, app, ids, mail_outbox):
        user = db.session.get(Users, ids["user_id"])
        user.is_deleted = True
        db.session.commit()
        try:
            make_instance(ids, expiration_ts=now_ts() - 3600)
            lab_schedule.alert_expiring_labs(flask_app, send_email=True)
            assert mail_outbox == []
        finally:
            user.is_deleted = False
            db.session.commit()

    def test_missing_lab_does_not_abort(self, app, ids, mail_outbox):
        orphan = make_instance(ids, expiration_ts=now_ts() - 3600, lab_id="ls-missing-lab")
        try:
            make_instance(ids, expiration_ts=now_ts() - 3600)
            lab_schedule.alert_expiring_labs(flask_app, send_email=True)
            assert len(mail_outbox) == 2
            assert any("ls-missing-lab" in m.body for m in mail_outbox)
        finally:
            db.session.delete(orphan)
            db.session.commit()

    def test_send_failure_does_not_abort(self, app, ids, mail_outbox, monkeypatch):
        calls = []

        class FlakyMail:
            def __init__(self, app):
                pass

            def send(self, msg):
                calls.append(msg)
                if len(calls) == 1:
                    raise RuntimeError("SMTP down")
                mail_outbox.append(msg)

        monkeypatch.setattr(lab_schedule, "Mail", FlakyMail)
        make_instance(ids, expiration_ts=now_ts() - 3600)
        make_instance(ids, expiration_ts=now_ts() - 7200, user_id=ids["autoname_id"])
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert len(calls) == 2
        assert len(mail_outbox) == 1

    def test_none_expiration_and_deleted_excluded(self, app, ids, mail_outbox):
        make_instance(ids, expiration_ts=None)  # no expiration set
        make_instance(ids, expiration_ts=now_ts() - 3600, is_deleted=True)  # already gone
        lab_schedule.alert_expiring_labs(flask_app, send_email=True)
        assert mail_outbox == []


# --- run_delete_expired_labs --------------------------------------------
class TestRunDeleteExpiredLabs:
    def test_deletes_expired_instance(self, app, ids, k8s_calls):
        inst = make_instance(ids, expiration_ts=now_ts() - TOL - 3600)
        lab_schedule.run_delete_expired_labs(flask_app)

        db.session.refresh(inst)
        assert inst.is_deleted is True
        assert inst.finish_reason == "Lab Expired"
        assert len(k8s_calls) == 1

    def test_within_tolerance_is_kept(self, app, ids, k8s_calls):
        inst = make_instance(ids, expiration_ts=now_ts() - 3600)  # expired recently, still tolerated
        lab_schedule.run_delete_expired_labs(flask_app)

        db.session.refresh(inst)
        assert inst.is_deleted is False
        assert k8s_calls == []

    def test_teardown_error_keeps_instance(self, app, ids, monkeypatch):
        def boom(resources):
            raise RuntimeError("cluster unavailable")

        monkeypatch.setattr(lab_schedule, "k8s", types.SimpleNamespace(delete_resources_by_name=boom))
        inst = make_instance(ids, expiration_ts=now_ts() - TOL - 3600)
        lab_schedule.run_delete_expired_labs(flask_app)

        db.session.refresh(inst)
        assert inst.is_deleted is False

    def test_partial_teardown_keeps_instance(self, app, ids, monkeypatch):
        # one resource fails to delete (returns False, not raising): the
        # instance must stay so the next run retries the still-present resource
        # instead of orphaning it with no DB record.
        monkeypatch.setattr(
            lab_schedule, "k8s",
            types.SimpleNamespace(delete_resources_by_name=lambda resources: [True, False]),
        )
        inst = make_instance(ids, expiration_ts=now_ts() - TOL - 3600)
        inst.k8s_resources = [
            {"kind": "Deployment", "name": "mininet-sec-abc"},
            {"kind": "Service", "name": "mininet-sec-abc"},
        ]
        db.session.commit()

        lab_schedule.run_delete_expired_labs(flask_app)

        db.session.refresh(inst)
        assert inst.is_deleted is False


    def test_commit_failure_is_rolled_back(self, app, ids, k8s_calls, monkeypatch):
        # a failed commit must be rolled back, otherwise its pending change
        # leaks into (or breaks) the next instance's commit in the same run
        real_commit = db.session.commit
        calls = []

        def flaky_commit():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("db unavailable")
            real_commit()

        a = make_instance(ids, expiration_ts=now_ts() - TOL - 3600)
        b = make_instance(ids, expiration_ts=now_ts() - TOL - 7200)
        monkeypatch.setattr(lab_schedule.db.session, "commit", flaky_commit)
        lab_schedule.run_delete_expired_labs(flask_app)
        monkeypatch.undo()

        db.session.refresh(a)
        db.session.refresh(b)
        assert sorted([a.is_deleted, b.is_deleted]) == [False, True]
