"""P17：例外字串與操作紀錄 log 不得帶出個資；資料寫入遇忙要整筆退回（回 503）。SMTP 一律假物件。
寄完信後的排程狀態寫入遇忙另開 P18，這裡不涵蓋。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import test_auto_mail
import test_casebackup
import test_v2111_ad_import
from test_busy import _busy_at_audit, _hold_lock, _release, _smtp
from webvuln import adimport, appsettings, automail, casebackup, cases, main, security
from webvuln.models import Case, Finding, User

NOW = test_auto_mail.MON.replace(hour=9)
WEEK = automail.iso_week(NOW.date())
APP = Path(__file__).resolve().parents[1]


def _prep(session):
    test_auto_mail._load(session)
    test_auto_mail._settings(session, time="08:00")   # 不早於啟用時間，才不會另外觸發「上週漏寄」


def _db(engine):
    return Session(engine, expire_on_commit=False)


def _no_personal_data(caplog):
    txt = caplog.text
    for bad in ("喬峰", "王語嫣", "段譽", "@corp.test", "[parameters:"):
        assert bad not in txt, bad


def _locked_error():
    return OperationalError("x", {}, sqlite3.OperationalError("database is locked"))


def _db_error():
    return OperationalError("INSERT INTO app_user VALUES (?, ?)", ("喬峰", "qiaofeng@corp.test"),
                            sqlite3.OperationalError("disk I/O error"))


def test_run_failure_stores_safe_summary_only(engine, session, monkeypatch, caplog):
    _prep(session)

    def _boom(*a, **k):
        raise _db_error()

    monkeypatch.setattr(automail, "build_jobs", _boom)
    with _db(engine) as db:
        res = automail.tick(db, NOW)["result"]
    assert res["error"] == "OperationalError: disk I/O error"
    with _db(engine) as db:
        body = automail.list_alerts(db)[0][1]["body"]
        assert "disk I/O error" in body and "喬峰" not in body and "@corp.test" not in body
    _no_personal_data(caplog)


def test_engine_errors_never_carry_parameters(engine):
    holder = _hold_lock(engine)
    try:
        with pytest.raises(OperationalError) as e, engine.begin() as c:
            c.execute(text("INSERT INTO audit_log (username) VALUES (:u)"), {"u": "喬峰"})
    finally:
        _release(holder)
    assert "喬峰" not in str(e.value) and "喬峰" not in repr(e.value)


@pytest.mark.parametrize("target,want", [("owner:王小明", "owner:***"), ("user:mail:王小明", "user:***"),
                                         ("mail:王小明", "mail:***"), ("batch:12", "batch:12")])
def test_audit_log_masks_target(session, monkeypatch, caplog, target, want):
    def _busy(db, **kw):
        raise OperationalError("x", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(security, "log_audit", _busy)
    assert main._audit_after_commit(session, username="u1", action="a", target=target) is True
    assert "target=%s" % want in caplog.text and "username=u1" in caplog.text and "王小明" not in caplog.text


def test_alert_create_busy_log_has_no_personal_data(engine, session, caplog):
    holder = _hold_lock(engine)
    try:
        with _db(engine) as db:
            assert automail.raise_alert(db, {}, WEEK, "k", "主旨", "收件人 喬峰 qiaofeng@corp.test", NOW) is None
    finally:
        _release(holder)
    assert "database is locked" in caplog.text
    _no_personal_data(caplog)


# ── 0 封寄出：操作紀錄遇忙也不得說「信已寄出」──
def test_zero_mails_and_audit_busy_reports_zero_sent(client, engine, session, monkeypatch):
    test_auto_mail._load(session, dt.date.today())
    test_auto_mail._settings(session)
    sent = _smtp(monkeypatch)
    holders = _busy_at_audit(monkeypatch, engine)
    try:
        r = client.post("/api/send-reminders",
                        json={"owners": [], "request_id": "r1", "expected_last_run_id": None})
    finally:
        for h in holders:
            _release(h)
    j = r.json()
    assert r.status_code == 200 and not sent and (j["sent"], j["fallback"], j["record_pending"]) == (0, 0, True), r.text


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node，前端函式測不了")
@pytest.mark.parametrize("resp,shown", [
    ({"record_pending": True, "sent": 0, "failed": 3}, False),
    ({"record_pending": True, "sent": 0, "fallback": 0, "skipped": 2}, False),
    ({"record_pending": True, "sent": 2}, True),
    ({"record_pending": True, "sent": 0, "fallback": 1}, True),
    ({"record_pending": False, "sent": 2}, False),
])
def test_frontend_resend_warning_only_when_mail_went_out(resp, shown):
    src = (APP / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")
    fn = re.search(r"^  function warnRecordPending\(.*?(?=^  async function jget)", src, re.S | re.M).group(0)
    js = ("var box=[],toast=[];var UI={toast:function(m){toast.push(m)}};"
          "var U={el:function(t,a){return a}};\n" + fn +
          "\nwarnRecordPending(" + json.dumps(resp) + ",{appendChild:function(e){box.push(e.text)}});"
          "process.stdout.write(JSON.stringify({box:box,toast:toast}))")
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, encoding="utf-8", check=True).stdout)
    want = ["信已寄出，但操作紀錄沒有寫入，請勿重寄"] if shown else []
    assert out == {"box": want, "toast": want}          # box＝常駐在結果區


# ── P17-6：寄信端點遇 503，提示要常駐在畫面上（浮動框 2.6 秒就消失，使用者會重按）──
MAIL_BUSY = "系統忙碌：信件可能已經寄出，請先到寄送紀錄確認，不要直接重寄"
_FAKE_UI = r"""
function node(tag, attrs, kids) {
  var n = { tag: tag, text: (attrs || {}).text || '', value: (attrs || {}).value || '', kids: [], on: {},
    appendChild: function (c) { n.kids.push(c); }, addEventListener: function (e, f) { n.on[e] = f; } };
  Object.defineProperty(n, 'textContent', { get: function () { return n.text; }, set: function (v) { n.text = v; } });
  Object.defineProperty(n, 'innerHTML', { set: function () { n.kids = []; n.text = ''; } });
  if (tag === 'select') n.value = 'D1';
  (kids || []).forEach(n.appendChild);
  return n;
}
function all(n) { return n.text + n.kids.map(all).join(''); }
var U = { el: node }, toasts = [], modal = null, closed = false;
var UI = { toast: function (m) { toasts.push(m); }, openModal: function (t, body, o) { modal = { body: body, go: o.footer }; }, closeModal: function () { closed = true; } };
function confirm() { return true; }
function fetch() { return Promise.resolve({ ok: false, status: 503, json: function () { return Promise.resolve({ detail: DETAIL }); } }); }
"""


def _cut(src, start, end):
    return src[src.index(start):src.index(end, src.index(start))]


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node，前端函式測不了")
@pytest.mark.parametrize("what", ["run-now", "test", "test-run", "send-reminders"])
def test_frontend_mail_busy_message_stays_on_screen(what):
    src = (APP / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")
    helpers = _cut(src, "  function warnRecordPending(", "  // 讀「左側目前選的部門」")
    if what == "send-reminders":
        js = ("var blocked=false,checks={a:{checked:true}},data={},result=node('div'),box=node('div');"
              "function qd(){return ''} var global=globalThis;\n" + helpers +
              _cut(src, "    var sending = false;\n    var sendBtn", "    UI.openModal('一鍵發送（催辦信）'") +
              "(async function(){await sendBtn.on.click();"
              "process.stdout.write(JSON.stringify({shown:all(result),btn:sendBtn.textContent,disabled:sendBtn.disabled}))})()")
    else:
        press = {"run-now": "await bNow.on.click(); var shown=all(out), btn=bNow;",
                 "test": "bSample.on.click(); await modal.go.on.click(); var shown=all(modal.body), btn=modal.go;",
                 "test-run": "bFull.on.click(); await modal.go.on.click(); var shown=all(modal.body), btn=modal.go;"}[what]
        js = ("var global=globalThis,data={departments:['D1']},tt={},pv={},jobs=[];"
              "var bSample=node('b'),bFull=node('b'),bNow=node('b'),out=node('div'),nowReq=null;"
              "function myTestAddr(){return 'me@corp.test'} function showResult(){} function refreshBanner(){}\n" + helpers +
              _cut(src, "  async function amSend(", "  function amTable(") +
              _cut(src, "      // 測試收件人：自己填", "      if (!jobs.length)") +
              "(async function(){nowReq=newMailReq(null);" + press +
              "process.stdout.write(JSON.stringify({shown:shown,btn:btn.textContent,disabled:btn.disabled,closed:closed}))})()")
    js = "var DETAIL=" + json.dumps(MAIL_BUSY) + ";\n" + _FAKE_UI + js
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, encoding="utf-8", check=True).stdout)
    assert MAIL_BUSY in out["shown"], out
    assert out["disabled"] is False
    assert out["btn"] == {"run-now": "立即寄出一次", "send-reminders": "寄送失敗，請先確認寄送紀錄"}.get(what, "寄出")
    assert not out.get("closed")     # 測試寄送的彈窗要留著，訊息才看得到


# ── 案件還原／AD 名單：同一筆交易，遇忙整筆退回 ──
def _restore_data(tmp_path):
    """跟 client 同一個 DB；備份檔要把 A 列改給王小明／證券資訊部。"""
    s = test_casebackup._db(tmp_path, "t.db")
    c = test_casebackup._case(s, "A")
    c.owner_override, c.department_override = "王小明", "證券資訊部"
    s.commit()
    data = casebackup.export(s)
    c.owner_override = c.department_override = None
    s.commit()
    s.close()
    return data


def _state_a(engine):
    with _db(engine) as s:
        f = s.query(Finding).filter(Finding.name == "A").one()
        c = s.query(Case).filter(Case.vuln_key == cases.key_str(f)).one()
        return (f.owner, f.department, c.owner_override, c.department_override)


def test_case_restore_busy_rolls_back_everything(client, engine, tmp_path, monkeypatch):
    data = _restore_data(tmp_path)
    before = _state_a(engine)

    def _busy(*a, **k):
        raise _locked_error()

    monkeypatch.setattr(cases, "apply_owner_overrides", _busy)
    r = client.post("/api/cases/restore", json={"data": data, "apply": True, "overwrite": True})
    assert r.status_code == 503, r.text
    assert _state_a(engine) == before


def test_case_restore_applies_to_findings_without_autoflush(engine, tmp_path):
    """正式環境的 Session 是 autoflush=False：同一交易內套指定值仍要看得到剛還原的 Case。"""
    data = _restore_data(tmp_path)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, class_=Session)() as s:
        assert casebackup.restore(s, data, apply=True, overwrite=True)["applied"]
    assert _state_a(engine) == ("王小明", "證券資訊部", "王小明", "證券資訊部")


def _busy_history(monkeypatch):
    real = appsettings.set_json

    def _f(db, key, value, **kw):
        if key == adimport.HIST_KEY:
            raise _locked_error()
        return real(db, key, value, **kw)

    monkeypatch.setattr(appsettings, "set_json", _f)


def _ad_state(engine):
    with _db(engine) as s:
        return (sorted((u.username, u.email or "", u.employee_id or "", u.ad_bound_by or "") for u in s.query(User)),
                appsettings.get_json(s, adimport.HIST_KEY, []))


@pytest.mark.parametrize("what", ["apply", "confirm"])
def test_ad_import_history_busy_rolls_back_everything(client, engine, session, monkeypatch, what):
    t = test_v2111_ad_import
    t._load(session)
    pv = t._post(client, t._base_rows()).json()
    if what == "confirm":
        bid = t._post(client, t._base_rows(), apply=True, token=pv["token"]).json()["batch_id"]
    before = _ad_state(engine)
    _busy_history(monkeypatch)
    r = (t._post(client, t._base_rows(), apply=True, token=pv["token"]) if what == "apply" else
         client.post("/api/users/ad-import/confirm", json={"name": "王小明", "employee_id": "1005", "batch_id": bid}))
    assert r.status_code == 503, r.text
    assert _ad_state(engine) == before
