"""P15-A：線上備份「連續 N 秒沒有進度」就中斷、不動資料、通知（畫面告警＋信）。

卡住用另一條連線拿 EXCLUSIVE 鎖重現。舊版會一直等下去，所以每個案例都有安全閥：
超過 SAFETY 秒自動放鎖，讓舊版的紅燈是「斷言失敗」而不是整套卡死。
"""
import datetime as dt
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from sqlalchemy import select

from webvuln import appsettings, automail, batchedit, casebackup, cases, config, dbbackup, rowkey, security
from webvuln.db import init_db
from webvuln.models import AppSetting, AuditLog, Case, DirectoryEntry, Finding, ImportBatch

SAFETY = 12   # 安全閥秒數：正常情況 1 秒就該中斷


def _make(path, mode="DELETE"):
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA journal_mode=%s" % mode)
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
    return path


@contextmanager
def locked(path, mode="DELETE", hold=SAFETY):
    """另一個程式拿著獨占鎖；hold 秒後自動放開。"""
    c = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    if mode == "WAL":
        c.execute("PRAGMA locking_mode=EXCLUSIVE")
    c.execute("BEGIN EXCLUSIVE")
    c.execute("INSERT INTO t VALUES (2)")
    guard = threading.Lock()
    done = []

    def release():
        with guard:
            if not done:
                done.append(1)
                c.execute("ROLLBACK")
                c.close()

    t = threading.Timer(hold, release)
    t.start()
    try:
        yield release
    finally:
        t.cancel()
        release()


class FakeSMTP:
    sent: list = []
    broken = False

    def __init__(self, host, port, timeout=None):
        if FakeSMTP.broken:
            raise OSError("refused")

    def starttls(self):
        pass

    def sendmail(self, frm, to, msg):
        FakeSMTP.sent.append((frm, list(to), msg))
        return {}

    def quit(self):
        pass


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.broken = [], False
    monkeypatch.setattr(automail.smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


def _alert_wait():
    from webvuln import backupalert
    backupalert.wait()


@pytest.fixture(autouse=True)
def _clean_alert_state():
    yield
    try:
        from webvuln import backupalert
    except ImportError:
        return
    backupalert.wait()
    backupalert._PENDING.clear()


def _mail_settings(session, recipients=("boss@corp.test",)):
    appsettings.set_email_config(session, {"enabled": True, "smtp_host": "smtp.test", "from_default": "sys@corp.test"})
    appsettings.set_json(session, "auto_mail", {"alert_recipients": list(recipients)})


def _stall_after(session, seconds=1):
    appsettings.set_general_config(session, {"backup_stall_seconds": seconds})


# ── 備份本體 ──
@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_stalled_backup_raises_and_leaves_nothing(tmp_path, mode):
    src = _make(tmp_path / "vuln.db", mode)
    with locked(src, mode):
        t0 = time.monotonic()
        with pytest.raises(dbbackup.BackupStalled) as ei:
            dbbackup.backup_sqlite(src, tmp_path / "vuln.db.bak-1", stall_seconds=1)
        assert time.monotonic() - t0 < SAFETY - 2
    assert "備份卡住 1 秒沒有進度" in str(ei.value)
    assert not [p.name for p in tmp_path.iterdir() if "bak-1" in p.name]


def test_lock_released_in_time_succeeds(tmp_path):
    src = _make(tmp_path / "vuln.db")
    with locked(src, hold=0.8):
        dbbackup.backup_sqlite(src, tmp_path / "out.db", stall_seconds=5)
    with closing(sqlite3.connect(tmp_path / "out.db")) as c:
        assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_zero_means_no_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", 1)   # 明確傳 0 要蓋過環境變數
    src = _make(tmp_path / "vuln.db")
    with locked(src, hold=2.5):
        dbbackup.backup_sqlite(src, tmp_path / "out.db", stall_seconds=0)
    assert (tmp_path / "out.db").exists()


def test_env_and_setting_precedence(session, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", None)
    assert appsettings.backup_stall_seconds(session) == 120
    _stall_after(session, 7)
    assert appsettings.backup_stall_seconds(session) == 7
    _stall_after(session, 0)
    assert appsettings.backup_stall_seconds(session) == 0
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", 45)
    assert appsettings.backup_stall_seconds(session) == 45


def test_env_parsing():
    assert config._parse_seconds("45") == 45 and config._parse_seconds("0") == 0
    for bad in (None, "", "abc", "-1"):
        assert config._parse_seconds(bad) is None


def test_general_settings_api(super_login):
    g = super_login.get("/api/general-settings").json()
    assert g["backup_stall_seconds"] == 120 and g["backup_alert_repeat_hours"] == 24
    g = super_login.post("/api/general-settings", json={"backup_stall_seconds": 0, "backup_alert_repeat_hours": 0}).json()
    assert g["backup_stall_seconds"] == 0 and g["backup_alert_repeat_hours"] == 1
    g = super_login.post("/api/general-settings", json={"backup_stall_seconds": 999999}).json()
    assert g["backup_stall_seconds"] == 86400


# ── 三個呼叫處：卡住 → 中斷 → 沒動資料 ──
def _two_batches(client):
    row = dict(sheet_key="s1", plugin_id="101", name="弱點", host="10.30.5.1", close_status="未結案",
               raw={"Plugin ID": "101", "Host": "10.30.5.1"})
    for name in ("a.xlsx", "b.xlsx"):
        assert client.post("/api/import", json={"source_file": name, "findings": [row]}).status_code == 200
    return client.get("/api/snapshot-meta").json()["batch_id"]


def test_delete_batch_stalled_deletes_nothing(client, session, tmp_path, monkeypatch, smtp):
    latest = _two_batches(client)
    _mail_settings(session)
    _stall_after(session)
    other = _make(tmp_path / "vuln.db")
    monkeypatch.setattr(config, "DB_URL", "sqlite:///" + other.as_posix())
    with locked(other):
        r = client.delete(f"/api/batches/{latest}")
    assert r.status_code == 503, r.text
    assert r.json()["detail"] == "備份卡住 1 秒沒有進度，這次沒有動資料，請稍後再試"
    assert client.get("/api/snapshot-meta").json()["batch_id"] == latest
    assert not [p.name for p in tmp_path.iterdir() if "bak-" in p.name]
    assert not session.execute(select(AuditLog).where(AuditLog.action == "delete_batch")).scalars().all()
    _alert_wait()
    assert len(smtp.sent) == 1 and smtp.sent[0][1] == ["boss@corp.test"]
    banner = client.get("/api/auto-mail/alerts").json()["items"]
    assert any("備份卡住" in i["text"] and "刪除匯入批次" in i["text"] for i in banner), banner


def test_case_restore_stalled_changes_nothing(client, session, tmp_path, monkeypatch, smtp):
    _two_batches(client)
    _stall_after(session)
    f = session.execute(select(Finding).join(ImportBatch).where(ImportBatch.is_latest.is_(True))).scalars().first()
    c = session.execute(select(Case).where(Case.vuln_key == cases.key_str(f))).scalar_one_or_none()
    if c is None:
        c = Case(vuln_key=cases.key_str(f), sheet_key=f.sheet_key, plugin_id=f.plugin_id, host=f.host,
                 status="", is_orphan=False)
        session.add(c)
    c.track_note = "原值"
    session.commit()
    data = casebackup.export(session)
    assert data["count"] == 1
    data["items"][0]["track_note"] = "不可寫入"
    other = _make(tmp_path / "vuln.db")
    monkeypatch.setattr(config, "DB_URL", "sqlite:///" + other.as_posix())
    with locked(other):
        r = client.post("/api/cases/restore", json={"data": data, "apply": True, "overwrite": True})
    assert r.status_code == 503, r.text
    assert "備份卡住 1 秒沒有進度，這次沒有動資料" in r.json()["detail"]
    assert not session.execute(select(AuditLog).where(AuditLog.action == "case_restore")).scalars().all()
    session.expire_all()
    assert session.execute(select(Case.track_note)).scalars().all() == ["原值"]
    _alert_wait()


def test_boot_rowkey_stalled_skips_conversion_and_boots(engine, session, tmp_path, monkeypatch, smtp):
    _mail_settings(session)
    _stall_after(session)
    other = _make(tmp_path / "vuln.db")
    real = dbbackup.backup_sqlite
    monkeypatch.setattr(rowkey, "backup_sqlite", lambda s, d, **kw: real(other, d, **kw))
    with locked(other):
        init_db(engine)                                    # 不可丟例外、不可卡住
    session.expire_all()
    assert not rowkey.migrated(session)                    # 沒有備份就不轉換
    _alert_wait()
    assert len(smtp.sent) == 1
    assert any("開機" in i["text"] for i in automail.alert_banner(session))
    monkeypatch.setattr(rowkey, "backup_sqlite", real)     # 下次重開再試
    init_db(engine)
    session.expire_all()
    assert rowkey.migrated(session)


# ── 通知：24 小時只寄一次、寄不出不影響主流程 ──
def test_mail_once_per_repeat_window(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session)
    now = dt.datetime(2026, 12, 30, 9, 0)
    for plus in (0, 1, 23):
        backupalert.report(engine, "delete_batch", 300, now=now + dt.timedelta(hours=plus))
        _alert_wait()
    assert len(smtp.sent) == 1
    backupalert.report(engine, "case_restore", 300, now=now + dt.timedelta(hours=25))
    _alert_wait()
    assert len(smtp.sent) == 2


def test_repeat_hours_setting(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session)
    appsettings.set_general_config(session, {"backup_alert_repeat_hours": 1})
    now = dt.datetime(2026, 12, 30, 9, 0)
    for plus in (0, 2):
        backupalert.report(engine, "delete_batch", 300, now=now + dt.timedelta(hours=plus))
        _alert_wait()
    assert len(smtp.sent) == 2


def test_recipients_fallback_to_super_admins(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session, recipients=())
    security.create_user(session, "boss", "pw12345", role="super_admin", email="super@corp.test")
    security.create_user(session, "joe", "pw12345", role="user", email="joe@corp.test")
    backupalert.report(engine, "delete_batch", 300)
    _alert_wait()
    assert [m[1] for m in smtp.sent] == [["super@corp.test"]]


# ── P23：改寄最高管理員時，名錄停用（會被擋登入）的人不寄 ──
def _super(session, name, email, emp, enabled=True):
    session.add(DirectoryEntry(kind="person", employee_id=emp, chinese_name=name, enabled=enabled))
    u = security.create_user(session, name, "pw12345", role="super_admin", email=email)
    u.employee_id = emp
    session.commit()
    return u


def _set_enabled(session, emp, on):
    session.execute(select(DirectoryEntry).where(DirectoryEntry.employee_id == emp)).scalar_one().enabled = on
    session.commit()


def _alert_events(session):
    session.expire_all()
    return [ev for _k, ev in automail.list_alerts(session)]


def test_fallback_skips_directory_blocked_admin(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session, recipients=())
    _super(session, "stay", "stay@corp.test", "90000001")
    _super(session, "left", "left@corp.test", "90000002", enabled=False)
    backupalert.report(engine, "delete_batch", 300)
    _alert_wait()
    assert [m[1] for m in smtp.sent] == [["stay@corp.test"]]


def test_fallback_empty_after_exclusion_sends_nothing(engine, session, smtp, caplog):
    from webvuln import backupalert
    _mail_settings(session, recipients=())
    _super(session, "stay", None, "90000001")
    _super(session, "left", "left@corp.test", "90000002", enabled=False)
    now = dt.datetime(2026, 12, 30, 9, 0)
    with caplog.at_level(logging.WARNING, logger="webvuln.automail"):
        backupalert.report(engine, "delete_batch", 300, now=now)
        _alert_wait()
        for plus in (11, 22):
            automail.tick(session, now + dt.timedelta(minutes=plus))
    assert not smtp.sent
    [ev] = _alert_events(session)
    assert ev["status"] == "no_recipient" and ev["error"] == "告警沒有可寄的管理員"
    assert len([r for r in caplog.records if "告警沒有可寄的管理員" in r.getMessage()]) == 1
    texts = [i["text"] for i in automail.alert_banner(session, now)]
    assert any("備份卡住" in t for t in texts) and any("告警沒有可寄的管理員" in t for t in texts), texts


def test_retry_rechecks_directory_state(engine, session, smtp, caplog):
    """第一次寄不出、重試前那個人在名錄被停用：重試不寄給他，沒人可寄就記一筆。"""
    from webvuln import backupalert
    _mail_settings(session, recipients=())
    _super(session, "stay", None, "90000001")
    _super(session, "left", "left@corp.test", "90000002")
    smtp.broken = True
    now = dt.datetime(2026, 12, 30, 9, 0)
    backupalert.report(engine, "delete_batch", 300, now=now)
    _alert_wait()
    smtp.broken = False
    _set_enabled(session, "90000002", False)
    with caplog.at_level(logging.WARNING, logger="webvuln.automail"):
        automail.tick(session, now + dt.timedelta(minutes=11))
    assert not smtp.sent
    assert _alert_events(session)[0]["status"] == "no_recipient"
    assert any("告警沒有可寄的管理員" in r.getMessage() for r in caplog.records)
    _set_enabled(session, "90000002", True)
    automail.tick(session, now + dt.timedelta(minutes=22))
    assert [m[1] for m in smtp.sent] == [["left@corp.test"]]


def test_fallback_keeps_last_loginable_admin(engine, session, smtp):
    """沿用 W23 例外：沒有別位在職又登得進來的管理員時，名錄停用的管理員仍能登入，告警照寄。"""
    from webvuln import backupalert
    _mail_settings(session, recipients=())
    _super(session, "only", "only@corp.test", "90000001", enabled=False)
    backupalert.report(engine, "delete_batch", 300)
    _alert_wait()
    assert [m[1] for m in smtp.sent] == [["only@corp.test"]]


def test_configured_recipients_unaffected_by_directory(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session, recipients=("left@corp.test",))
    _super(session, "stay", "stay@corp.test", "90000001")
    _super(session, "left", "left@corp.test", "90000002", enabled=False)
    backupalert.report(engine, "delete_batch", 300)
    _alert_wait()
    assert [m[1] for m in smtp.sent] == [["left@corp.test"]]


def test_smtp_failure_retried_by_tick_and_not_fatal(engine, session, smtp):
    from webvuln import backupalert
    _mail_settings(session)
    smtp.broken = True
    now = dt.datetime(2026, 12, 30, 9, 0)
    backupalert.report(engine, "delete_batch", 300, now=now)
    _alert_wait()
    assert not smtp.sent
    assert any("備份卡住" in i["text"] for i in automail.alert_banner(session, now))
    smtp.broken = False
    automail.tick(session, now + dt.timedelta(minutes=11))
    assert len(smtp.sent) == 1


def test_locked_app_db_keeps_alert_until_writable(tmp_path, smtp):
    """鎖住的就是系統自己的資料庫時，記錄寫不進去：畫面先照樣顯示，之後排程補寫、補寄。"""
    from sqlalchemy.orm import Session

    from webvuln import backupalert
    from webvuln.db import _make_engine
    from webvuln.models import Base

    path = tmp_path / "app.db"
    eng = _make_engine("sqlite:///" + path.as_posix())
    Base.metadata.create_all(eng)
    with Session(eng) as s:
        _mail_settings(s)
    eng.dispose()
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")                           # 寫入鎖：讀得到、寫不進去
    try:
        backupalert.report(eng, "delete_batch", 300)
        _alert_wait()
        with Session(eng) as s:
            assert any("備份卡住" in i["text"] for i in automail.alert_banner(s))
        assert not smtp.sent
    finally:
        c.execute("ROLLBACK")
        c.close()
    with Session(eng) as s:
        backupalert.flush(s)
        assert s.execute(select(AppSetting).where(AppSetting.key == backupalert.KEY)).scalars().first()
    assert len(smtp.sent) == 1
    eng.dispose()


def test_total_time_does_not_matter(tmp_path, monkeypatch):
    """沒有被鎖時，就算整個備份花的時間遠超過 N 也不中斷（用假時鐘：每看一次時間就過 1000 秒）。"""
    from types import SimpleNamespace
    clock = iter(range(0, 10**9, 1000))
    monkeypatch.setattr(dbbackup, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    src = _make(tmp_path / "vuln.db")
    dbbackup.backup_sqlite(src, tmp_path / "out.db", stall_seconds=1)
    assert (tmp_path / "out.db").exists()


# ── P15-A-F1 M1：開機轉換另有上限，不能卡過套版健康檢查（180 秒） ──
def test_default_and_boot_cap():
    assert config.BACKUP_STALL_DEFAULT == 120
    assert config.BACKUP_STALL_BOOT_MAX == 120


@pytest.mark.parametrize("saved,used", [(300, 120), (0, 120), (7, 7)])
def test_boot_rowkey_uses_capped_seconds(engine, session, monkeypatch, saved, used):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", None)
    _stall_after(session, saved)
    seen = []
    monkeypatch.setattr(rowkey, "backup_sqlite", lambda s, d, **kw: seen.append(kw["stall_seconds"]))
    init_db(engine)
    assert seen == [used]


@pytest.mark.parametrize("saved", [300, 0])
def test_boot_rowkey_really_stops_at_cap(engine, session, tmp_path, monkeypatch, smtp, saved):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", None)
    monkeypatch.setattr(config, "BACKUP_STALL_BOOT_MAX", 1, raising=False)
    _stall_after(session, saved)
    other = _make(tmp_path / "vuln.db")
    real = dbbackup.backup_sqlite
    monkeypatch.setattr(rowkey, "backup_sqlite", lambda s, d, **kw: real(other, d, **kw))
    with locked(other):
        init_db(engine)
    session.expire_all()
    assert not rowkey.migrated(session)   # 到上限就放棄轉換（舊版會等到鎖放開、照樣轉）
    _alert_wait()


# ── M2：負數不能變成「不限」 ──
def test_saved_negative_reads_as_default(session, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", None)
    for bad in (-5, -0.5, "-1"):
        appsettings.set_json(session, "general", {"backup_stall_seconds": bad})
        assert appsettings.get_general_config(session)["backup_stall_seconds"] == 120, bad
        assert appsettings.backup_stall_seconds(session) == 120, bad


def test_api_rejects_negative(super_login):
    super_login.post("/api/general-settings", json={"backup_stall_seconds": 45})
    for bad in (-5, -0.5, "-1"):
        r = super_login.post("/api/general-settings", json={"backup_stall_seconds": bad})
        assert r.status_code == 400, (bad, r.text)
        assert r.json()["detail"] == "秒數不能是負數；0 代表不設期限"
    assert super_login.get("/api/general-settings").json()["backup_stall_seconds"] == 45


# ── M3：環境變數覆蓋要看得到 ──
def test_api_shows_effective_value(super_login, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", None)
    g = super_login.post("/api/general-settings", json={"backup_stall_seconds": 45}).json()
    for body in (g, super_login.get("/api/general-settings").json()):
        assert body["backup_stall_seconds_effective"] == 45 and body["backup_stall_env_override"] is False
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", 9)
    g = super_login.get("/api/general-settings").json()
    assert g["backup_stall_seconds"] == 45
    assert g["backup_stall_seconds_effective"] == 9 and g["backup_stall_env_override"] is True


@pytest.mark.parametrize("raw,warns", [("-1", True), ("abc", True), ("30s", True), ("45", False), ("0", False),
                                       ("", False), (None, False)])
def test_boot_warns_on_bad_env(monkeypatch, caplog, raw, warns):
    from fastapi.testclient import TestClient

    from webvuln import main as m

    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV_RAW", raw, raising=False)
    monkeypatch.setattr(config, "BACKUP_STALL_SECONDS_ENV", config._parse_seconds(raw))
    monkeypatch.setattr(m, "init_db", lambda: None)
    monkeypatch.setattr(m.query, "warm_snapshot_cache", lambda: None)
    monkeypatch.setattr(m.automail, "start_scheduler", lambda f: None)
    with caplog.at_level(logging.WARNING):
        with TestClient(m.app):
            pass
    hits = [r.getMessage() for r in caplog.records if "WEBVULN_BACKUP_STALL_SECONDS" in r.getMessage()]
    assert len(hits) == (1 if warns else 0), hits


_FAKE_DOM = r"""
function node(tag, attrs, kids) {
  var a = attrs || {};
  var n = { tag: tag, text: a.text || '', value: a.value || '', type: a.type || '', kids: [], on: {}, style: {}, readOnly: false,
    appendChild: function (c) { n.kids.push(c); }, addEventListener: function (e, f) { n.on[e] = f; } };
  Object.defineProperty(n, 'textContent', { get: function () { return n.text; }, set: function (v) { n.text = v; } });
  (kids || []).forEach(n.appendChild);
  return n;
}
function all(n) { return [n].concat([].concat.apply([], n.kids.map(all))); }
var U = { el: node }, modal = null, posted = null;
var UI = { toast: function () {}, openModal: function (t, body) { modal = body; } };
function jget() { return Promise.resolve(CFG); }
function ensureDir() {}
function newMailReq() { return { id: 'x', expected: null, lock: '' }; }
function fetch(u, o) { posted = JSON.parse(o.body); return Promise.resolve({ ok: true, json: function () { return Promise.resolve(CFG); } }); }
"""


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node，前端函式測不了")
@pytest.mark.parametrize("override", [True, False])
def test_frontend_override_is_readonly_and_labelled(override):
    src = (Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")
    fn = re.search(r"^  async function openGeneralSettings\(\).*?^  }$", src, re.S | re.M).group(0)
    cfg = {"backup_stall_seconds": 600, "backup_stall_seconds_effective": 9 if override else 600,
           "backup_stall_env_override": override}
    js = ("var CFG=" + json.dumps(cfg) + ";\n" + _FAKE_DOM + fn +
          "\n(async function(){await openGeneralSettings(); var ns=all(modal);"
          "var box=ns.filter(function(n){return n.type==='number'&&n.value===String(CFG.backup_stall_seconds_effective)})[0];"
          "await ns.filter(function(n){return n.text==='儲存'})[0].on.click();"
          "process.stdout.write(JSON.stringify({ro:box?box.readOnly:null,posted:posted,"
          "text:ns.map(function(n){return n.text}).join('|')}))})()")
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, encoding="utf-8", check=True).stdout)
    assert out["ro"] is override, out
    assert ("伺服器設定覆蓋中：實際值 9 秒" in out["text"]) is override, out["text"]
    if override:
        assert "backup_stall_seconds" not in out["posted"]   # 覆蓋中按儲存，不可把覆蓋值寫進畫面設定
    else:
        assert out["posted"]["backup_stall_seconds"] == 600


# ── 注意事項：讀設定失敗的 rollback 不可放掉已拿到的寫入鎖 ──
def test_restore_reads_seconds_before_taking_lock(session, tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(appsettings, "backup_stall_seconds", lambda s: order.append("read") or 1)
    real = batchedit.lock_for_write
    monkeypatch.setattr(batchedit, "lock_for_write", lambda s: order.append("lock") or real(s))
    monkeypatch.setattr(casebackup, "backup_sqlite", lambda s, d, **kw: order.append("backup"))
    data = casebackup.export(session)
    casebackup.restore(session, data, apply=True, db_path=str(_make(tmp_path / "vuln.db")))
    assert order == ["read", "lock", "backup"]
