"""W32-E 中4／低3：停用者不寄信（跟登入同一個判斷）；週報每封寄出前再確認收件人。"""
from __future__ import annotations

import smtplib

from sqlalchemy import update
from sqlalchemy.orm import Session

from webvuln import automail, config, directory, mailer
from webvuln.models import DirectoryEntry, User

CFG = {"enabled": True, "smtp_host": "x", "from_default": "a@corp.test"}


def _person(s, emp, name, enabled=True):
    s.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, display_name=name, department="甲部",
                         email=emp.lower() + "@corp.test", enabled=enabled, source="ad_import"))


def _user(s, uname, name, emp=None, role=config.ROLE_DEPT_ADMIN, weekly=True):
    u = User(username=uname, display_name=name, department="甲部", role=role, is_active=True, weekly_report=weekly,
             email=uname.lower() + "@corp.test", employee_id=emp, password_hash="x")
    s.add(u)
    return u


def test_disabled_without_bound_emp_id_gets_no_mail(session):
    """帳號沒綁員編（帳號名＝員編、AD 登入），名錄已停用：各寄信名單都不可有他。"""
    _person(session, "E1", "王一", enabled=False)
    _user(session, "E1", "王一")
    session.commit()
    assert directory.dept_windows(session, "甲部", [])[0] == []
    assert automail._inventory_recipients(session, "甲部") == []
    got = mailer.resolve_owner(session, "王一")
    assert got["status"] != "ok" and got["email"] is None


def test_weekly_rechecks_each_recipient_before_sending(session, monkeypatch):
    for n in ("w1", "w2", "w3"):
        _user(session, n, n)
    _person(session, "w3", "w3")
    session.commit()
    engine, got = session.get_bind(), []

    class Fake:
        sock = 1

        def __init__(self, *a, **k):
            pass

        def noop(self):
            return (250, b"ok")

        def sendmail(self, a, to, m):
            got.append(to[0])
            if len(got) == 1:
                with Session(engine) as o:
                    o.execute(update(User).where(User.username == "w2").values(is_active=False))
                    o.execute(update(DirectoryEntry).where(DirectoryEntry.employee_id == "w3").values(enabled=False))
                    o.commit()
            return {}

        def quit(self):
            pass

        close = quit

    monkeypatch.setattr(smtplib, "SMTP", Fake)
    out = mailer.send_weekly(session, CFG)
    assert got == ["w1@corp.test"]
    assert (out["sent"], out["skipped"]) == (1, 2)
