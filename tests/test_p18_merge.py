"""P18 併到主線（W23／W29 之後）：P18 新路由的登入與角色限制、週報寄送當下的角色判斷。"""
import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, mailer, security
from webvuln import main as m
from webvuln.models import MailLog, RoleGrant, User

ROUTES = ["/api/send-weekly/status", "/api/mail-runs", "/api/mail-runs/by-request/x", "/api/mail-runs/1"]


@pytest.fixture(autouse=True)
def _fresh_open_cache(monkeypatch):
    monkeypatch.setattr(m, "_last_open", None, raising=False)


def _factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)


def _seed(engine):
    with _factory(engine)() as s:
        security.create_user(s, "boss", "pw12345", role=config.ROLE_SUPER)
        security.create_user(s, "plain", "pw12345", role=config.ROLE_USER, department="甲部")
        security.create_user(s, "nodept", "pw12345", role=config.ROLE_DEPT_ADMIN)
        ro = security.create_user(s, "ro", "pw12345", role=config.ROLE_USER, department="甲部")
        security.create_user(s, "win", "pw12345", role=config.ROLE_DEPT_ADMIN, department="甲部")
        s.flush()
        s.add(RoleGrant(user_id=ro.id, role="company_ro", status="active"))
        s.commit()


def test_new_routes_need_login(client, engine, monkeypatch):
    _seed(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    for url in ROUTES:
        assert client.get(url).status_code == 401, url


@pytest.mark.parametrize("who", ["plain", "ro", "nodept"])
def test_new_routes_refuse_roles_that_cannot_send(client, engine, monkeypatch, who):
    _seed(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.post("/api/login", json={"username": who, "password": "pw12345"}).status_code == 200
    for url in ROUTES:
        assert client.get(url).status_code == 403, url


def test_dept_window_sees_reminder_runs_only(client, engine, monkeypatch):
    _seed(engine)
    monkeypatch.setattr(config, "NO_AUTH", False)
    assert client.post("/api/login", json={"username": "win", "password": "pw12345"}).status_code == 200
    assert client.get("/api/mail-runs").status_code == 200
    assert client.get("/api/send-weekly/status").status_code == 403


def test_weekly_skips_user_whose_role_cannot_receive(session, monkeypatch):
    """開了週報但角色已不能收（W23）：寫一列略過，不寄。"""
    u = security.create_user(session, "plain", "pw12345", role=config.ROLE_USER, department="甲部",
                             email="plain@test.invalid")
    u.weekly_report = True
    session.commit()

    def _no_smtp(*a, **k):
        raise AssertionError("不該連郵件主機")

    monkeypatch.setattr(mailer.smtplib, "SMTP", _no_smtp)
    cfg = {"enabled": True, "smtp_host": "127.0.0.1", "smtp_port": 25, "from_default": "s@test.invalid"}
    got = mailer.send_weekly(session, cfg)
    assert (got["sent"], got["skipped"], got["failed"]) == (0, 1, 0)
    row = session.query(MailLog).one()
    assert row.status == "skip" and row.error == "目前角色不能收部門週報"
