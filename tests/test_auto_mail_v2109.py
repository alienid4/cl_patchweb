"""V2.109 自動寄信「不掉球、提前通知」：
  · 送審中（等資安處理）不催負責人、不升級；窗口盤點週報另列「等資安處理（我方已送件）」僅供參考
  · 缺期限・待確認：催辦信另段、盤點週報列數字＋清單
  · 盤點週報：我方已逾期（不含送審中）、缺期限、等資安處理三段
  · 結案申請中（等複掃）照催，加提示
  · 升級副本（主管）：已逾期／N 天內到期且沒填或已過預計完成日
  · 失敗告警信＋畫面紅色橫幅
  · 測試模式：升級副本、告警收件人一律改寄測試信箱
"""
import datetime as dt
import email
from email.header import decode_header, make_header

import pytest

from webvuln import appsettings, automail, cases, config, importer, query
from webvuln.models import Finding, MailLog, User
from webvuln.schemas import FindingIn, ImportIn

MON = dt.datetime(2026, 10, 26, 8, 0)   # 2026-W44 週一
TODAY = MON.date()
DEPT = "資訊架構部"
REAL = {"qiaofeng@corp.test", "boss@corp.test", "lead@corp.test", "chief@corp.test", "ops@corp.test",
        "archive@corp.test"}


def _d(n):
    return (TODAY + dt.timedelta(days=n)).isoformat()


def _load(session, extra=()):
    F = lambda **k: FindingIn(sheet_key="s", close_status="未結案", department=DEPT, **k)  # noqa: E731
    findings = [
        F(host="h-od", plugin_id="p1", severity="High", owner="喬峰", remediation_due=_d(-10)),      # 已逾期
        F(host="h-sub", plugin_id="p2", severity="High", owner="喬峰", remediation_due=_d(-5)),     # 送審中＋已逾期
        F(host="h-sub2", plugin_id="p3", severity="Low", owner="喬峰", remediation_due=_d(30)),     # 送審中、未逾期
        F(host="h-nodue", plugin_id="p4", severity="Medium", owner="喬峰"),                         # 缺期限
        F(host="h-d10", plugin_id="p5", severity="Medium", owner="喬峰", remediation_due=_d(10)),   # 10 天內、沒填預計完成
        F(host="h-d10t", plugin_id="p6", severity="Medium", owner="喬峰", remediation_due=_d(10)),  # 10 天內、有填未來預計完成
        F(host="h-d20", plugin_id="p7", severity="Medium", owner="喬峰", remediation_due=_d(20)),   # 20 天、沒填 → 不升級
        F(host="h-res", plugin_id="p8", severity="Low", owner="喬峰", remediation_due=_d(40)),     # 等複掃
        F(host="g-d40", plugin_id="p1", severity="Low", owner="段譽", remediation_due=_d(40)),     # 段譽：沒有升級項目
    ] + list(extra)
    b = importer.create_batch(session, ImportIn(findings=findings))
    b.imported_at = dt.datetime.combine(TODAY, dt.time(7, 0))
    session.commit()
    session.add_all([
        User(username="u1", display_name="喬峰", email="qiaofeng@corp.test", department=DEPT,
             role=config.ROLE_USER, is_active=True),
        User(username="u2", display_name="段譽", email="duanyu@corp.test", department=DEPT,
             role=config.ROLE_USER, is_active=True),
        User(username="u3", display_name="王語嫣", email="boss@corp.test", department=DEPT,
             role=config.ROLE_DEPT_ADMIN, is_active=True),
    ])
    session.commit()

    def _f(host):
        return session.query(Finding).filter_by(host=host).one()
    cases.set_overlay(session, _f("h-sub").id, {"progress": "展延送審中"})
    cases.set_overlay(session, _f("h-sub2").id, {"progress": "例外送審中"})
    cases.set_overlay(session, _f("h-d10t").id, {"target_date": _d(5)})
    cases.set_overlay(session, _f("h-res").id, {"progress": "等複掃"})
    appsettings.set_email_config(session, {"enabled": True, "smtp_host": "relay.test",
                                           "from_default": "sys@corp.test", "copy_to": "archive@corp.test"})


def _settings(session, **kw):
    base = {"enabled": True, "departments": [
        {"department": DEPT, "enabled": True, "cc": "lead@corp.test", "escalate_cc": "chief@corp.test",
         "send_inventory": True, "send_dunning": True}]}
    base.update(kw)
    return automail.save_settings(session, base, now=MON - dt.timedelta(days=7))


@pytest.fixture
def smtp(monkeypatch):
    sent = []
    state = {"down": False, "fail_on": None, "n": 0}

    class _Fake:
        def __init__(self, *a, **k):
            if state["down"]:
                raise OSError("connection refused")

        def starttls(self):
            pass

        def sendmail(self, frm, to, msg):
            state["n"] += 1
            if state["fail_on"] and state["n"] == state["fail_on"]:
                raise OSError("boom")
            m = email.message_from_string(msg)
            sent.append({"env": list(to), "msg": m})

        def quit(self):
            pass

    monkeypatch.setattr(automail.smtplib, "SMTP", _Fake)
    sent_state = state
    return sent, sent_state


def _subj(m):
    return str(make_header(decode_header(m["msg"]["Subject"])))


def _body(m):
    return m["msg"].get_payload(decode=True).decode("utf-8")


def _jobs(session, now=MON):
    return automail.preview(session, now)["jobs"]


def _dun(session):
    return {j["label"]: j for j in _jobs(session) if j["kind"] == "dunning"}


# ── 3a 送審中＝球在資安 ──
def test_waiting_on_security_rule():
    assert automail.waiting_on_security({"submitted": True}) is True
    assert automail.waiting_on_security({"submitted": False, "progress": "等複掃"}) is False


def test_dunning_excludes_all_submitted_even_overdue(session):
    _load(session)
    _settings(session)
    q = _dun(session)["喬峰"]
    hosts = [i["host"] for i in q["items"]]
    assert "h-sub" not in hosts and "h-sub2" not in hosts
    assert "送審" not in q["body"].split("已送展延")[0]       # 清單內沒有送審中的列


def test_submitted_overdue_alone_does_not_escalate(session):
    """只有「送審中已逾期」的負責人：不寄催辦、也不副本主管。"""
    _load(session, extra=[FindingIn(sheet_key="s", close_status="未結案", department=DEPT, host="z1",
                                    plugin_id="p9", severity="High", owner="虛竹", remediation_due=_d(-30))])
    cases.set_overlay(session, session.query(Finding).filter_by(host="z1").one().id, {"progress": "例外送審中"})
    _settings(session)
    assert "虛竹" not in _dun(session)


def test_inventory_waiting_section_informational_and_counts_unchanged(session):
    _load(session)
    _settings(session)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    body = inv["body"]
    assert "等資安處理（我方已送件）" in body and "不需處理" in body
    seg = body.split("【等資安處理（我方已送件）】")[1].split("二、盤點數字")[0]
    assert "h-sub" in seg and "h-sub2" in seg and "已送審" in seg and "已逾期 5 天" in seg
    m = dict(inv["metrics"])
    assert m["等資安處理（我方已送件）"] == 2 and m["　其中已逾期"] == 1
    # 未結照算（含送審中，跟資安 Excel 一致）
    assert m["未結"] == 9 == query.weekly_report(session, department=DEPT, today=TODAY)["unresolved"]
    assert m["已逾期"] == 2 and m["　我方已逾期（不含送審中）"] == 1


# ── 3b 缺期限 ──
def test_nodue_in_owner_mail_own_section(session):
    _load(session)
    _settings(session)
    q = _dun(session)["喬峰"]
    it = [i for i in q["items"] if i["host"] == "h-nodue"][0]
    assert it["section"] == "nodue" and not it["escalate"]
    assert q["items"][-1]["host"] == "h-nodue"           # 放最後一段
    assert "期限待確認（請向資安確認到期日）" in q["body"]
    assert "期限待確認 1 筆" in q["subject"] and "60 天內到期未修補" in q["subject"]


def test_owner_with_only_nodue_gets_mail(session):
    _load(session, extra=[FindingIn(sheet_key="s", close_status="未結案", department=DEPT, host="y1",
                                    plugin_id="p9", severity="High", owner="阿紫")])
    _settings(session)
    j = _dun(session)["阿紫"]
    assert j["count"] == 1 and j["nodue_count"] == 1 and "天內到期未修補" not in j["subject"]


# ── 3c 盤點週報三段 ──
def test_inventory_attention_lists(session):
    _load(session)
    _settings(session)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    body = inv["body"]
    head = body.split("【等資安處理")[0]
    assert "已逾期（不含送審中）：1 筆" in head and "h-od" in head and "h-sub" not in head
    assert "缺期限・待確認：1 筆" in head and "h-nodue" in head
    assert dict(inv["metrics"])["缺期限・待確認（請向資安確認到期日）"] == 1


def test_inventory_list_capped(session, monkeypatch):
    monkeypatch.setattr(automail, "LIST_CAP", 1)
    extra = [FindingIn(sheet_key="s", close_status="未結案", department=DEPT, host="od%d" % i, plugin_id="q%d" % i,
                       severity="Low", owner="喬峰", remediation_due=_d(-3)) for i in range(3)]
    _load(session, extra=extra)
    _settings(session)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert "…另 3 筆" in inv["body"]


# ── 結案申請中（等複掃）照催＋提示 ──
def test_rescan_still_dunned_with_hint(session):
    _load(session)
    _settings(session)
    it = [i for i in _dun(session)["喬峰"]["items"] if i["host"] == "h-res"][0]
    assert automail.RESCAN_HINT in it["progress_text"]


# ── 5 升級副本（主管）──
def test_escalation_rules_and_cc(session):
    _load(session)
    _settings(session)
    d = _dun(session)
    esc = {i["host"]: i["escalate"] for i in d["喬峰"]["items"]}
    assert esc == {"h-od": True, "h-d10": True, "h-d10t": False, "h-d20": False, "h-res": False, "h-nodue": False}
    q = d["喬峰"]
    assert q["escalate_count"] == 2 and q["escalate_cc"] == ["chief@corp.test"]
    assert q["cc"] == ["lead@corp.test", "chief@corp.test"]
    assert "★ h-od" in q["body"] and "★ h-d10" in q["body"] and "已副本主管：chief@corp.test" in q["body"]
    # 段譽沒有升級項目 → 不加主管副本
    assert d["段譽"]["escalate_cc"] == [] and d["段譽"]["cc"] == ["lead@corp.test"]


def test_escalation_target_passed_and_days_config(session):
    _load(session)
    cases.set_overlay(session, session.query(Finding).filter_by(host="h-d10t").one().id, {"target_date": _d(-1)})
    _settings(session)
    assert {i["host"]: i["escalate"] for i in _dun(session)["喬峰"]["items"]}["h-d10t"] is True
    _settings(session, escalate_days=0)            # 0＝只有已逾期
    esc = [i["host"] for i in _dun(session)["喬峰"]["items"] if i["escalate"]]
    assert esc == ["h-od"]
    _settings(session, escalate_days=30)
    assert "h-d20" in [i["host"] for i in _dun(session)["喬峰"]["items"] if i["escalate"]]


def test_real_send_envelope_has_escalation_cc(session, smtp):
    sent, _ = smtp
    _load(session)
    _settings(session)
    automail.tick(session, MON)
    q = [m for m in sent if "qiaofeng@corp.test" in m["env"]][0]
    assert "chief@corp.test" in q["env"] and "chief@corp.test" in q["msg"]["Cc"]
    dy = [m for m in sent if "duanyu@corp.test" in m["env"]][0]
    assert "chief@corp.test" not in dy["env"]


def test_test_mode_never_mails_escalation_or_alert_recipients(session, smtp):
    sent, st = smtp
    _load(session)
    _settings(session, test_mode=True, test_addresses="t1@corp.test", alert_recipients="ops@corp.test")
    st["fail_on"] = 3                               # 讓一封（段譽那封）失敗 → 觸發告警
    automail.tick(session, MON)
    assert sent
    for m in sent:
        assert m["env"] == ["t1@corp.test"] and not m["msg"].get("Cc")
        assert _subj(m).startswith("[測試]")
    alert = [m for m in sent if "告警" in _subj(m)]
    assert alert and "ops@corp.test" in _body(alert[0])          # 正式告警收件人只寫在信件開頭
    assert any("chief@corp.test" in _body(m) for m in sent)    # 升級副本只寫在測試信開頭


def test_test_run_and_sample_never_mail_escalation(client, session, smtp):
    sent, _ = smtp
    _load(session)
    _settings(session, alert_recipients="ops@corp.test")
    automail.test_run(session, MON, "admin", ["t1@corp.test"])
    automail.sample_test(session, MON, "admin", ["t1@corp.test"], DEPT)
    assert sent and all(set(m["env"]) == {"t1@corp.test"} for m in sent)
    assert not any("告警" in _subj(m) for m in sent)       # 測試寄送不發告警


# ── 4 告警 ──
def test_alert_on_failed_mail_once(session, smtp):
    sent, st = smtp
    _load(session)
    _settings(session, alert_recipients="ops@corp.test, ops2@corp.test")
    st["fail_on"] = 2
    r = automail.tick(session, MON)
    assert r["result"]["failed"] == 1
    alerts = [m for m in sent if "告警" in _subj(m)]
    assert len(alerts) == 1 and set(alerts[0]["env"]) == {"ops@corp.test", "ops2@corp.test"}
    assert "失敗" in _body(alerts[0])
    assert session.query(MailLog).filter_by(mode="alert", status="ok").count() == 1
    automail.tick(session, MON.replace(minute=5))
    assert len([m for m in sent if "告警" in _subj(m)]) == 1
    a = automail.get_state(session)["alerts"][0]
    assert a["status"] == "ok" and a["week"] == "2026-W44"
    assert automail.alert_banner(session, MON.replace(minute=10)) == []   # 告警已寄到 → 不出橫幅


def test_alert_on_skipped_no_recipient(session, smtp):
    sent, _ = smtp
    _load(session)
    session.query(User).filter_by(username="u3").update({"email": None})   # 窗口沒信箱 → 盤點週報略過
    session.commit()
    _settings(session, alert_recipients="ops@corp.test")
    automail.tick(session, MON)
    alert = [m for m in sent if "告警" in _subj(m)]
    assert len(alert) == 1 and "略過" in _body(alert[0]) and "此部門無窗口信箱" in _body(alert[0])


def test_no_alert_when_all_ok(session, smtp):
    sent, _ = smtp
    _load(session)
    _settings(session, alert_recipients="ops@corp.test")
    automail.tick(session, MON)
    assert sent and not any("告警" in _subj(m) for m in sent)
    assert automail.get_state(session)["alerts"] == []


def test_missed_week_alert_and_banner(session, smtp):
    sent, _ = smtp
    _load(session)
    _settings(session, alert_recipients="ops@corp.test")
    # 補寄截止前沒有橫幅
    assert automail.alert_banner(session, MON.replace(hour=11), try_mail=False) == []
    # 服務整個早上沒開：過截止後畫面就有橫幅（還沒 tick 也看得到），並補寄一次告警
    b = automail.alert_banner(session, MON.replace(hour=13))
    assert b and "沒有完成" in b[0]["text"]
    automail.alert_banner(session, MON.replace(hour=14))
    automail.tick(session, MON.replace(hour=14, minute=1))        # tick 記漏寄，不重複寄告警
    alerts = [m for m in sent if "告警" in _subj(m)]
    assert len(alerts) == 1 and alerts[0]["env"] == ["ops@corp.test"]
    assert automail.alert_banner(session, MON.replace(hour=15))      # 仍未完成 → 橫幅還在
    # 手動補寄完成 → 橫幅消失
    automail.run_now(session, MON.replace(hour=15), "admin")
    assert automail.alert_banner(session, MON.replace(hour=16)) == []


def test_smtp_down_banner_is_fallback(session, smtp):
    sent, st = smtp
    _load(session)
    _settings(session, alert_recipients="ops@corp.test")
    st["down"] = True
    automail.tick(session, MON)                                     # retry
    assert automail.get_state(session)["alerts"] == []               # 重試中不告警
    automail.tick(session, MON.replace(hour=12, minute=5))           # 截止 → error → 告警（也寄不出）
    a = automail.get_state(session)["alerts"][0]
    assert a["status"] == "failed" and "寄不出" in a["error"]
    texts = [x["text"] for x in automail.alert_banner(session, MON.replace(hour=13), try_mail=False)]
    assert any("沒有完成" in t for t in texts) and any("告警信沒寄出" in t for t in texts)
    assert session.query(MailLog).filter_by(mode="alert", status="failed").count() == 1
    assert not sent


def test_no_alert_recipient_shows_banner(session, smtp):
    _, st = smtp
    _load(session)
    _settings(session)
    st["fail_on"] = 1
    automail.tick(session, MON)
    texts = [x["text"] for x in automail.alert_banner(session, MON.replace(minute=5), try_mail=False)]
    assert any("未設定告警收件人" in t for t in texts)


def test_banner_quiet_when_disabled_paused_or_enabled_late(session):
    _load(session)
    assert automail.alert_banner(session, MON.replace(hour=13)) == []            # 未啟用
    _settings(session, paused_week="2026-W44")
    assert automail.alert_banner(session, MON.replace(hour=13)) == []            # 暫停本週
    automail.save_settings(session, {"enabled": False, "paused_week": ""})
    automail.save_settings(session, {"enabled": True}, now=MON.replace(hour=13))  # 排程後才開
    assert automail.alert_banner(session, MON.replace(hour=14)) == []


def test_banner_last_week_never_ran(session):
    _load(session)
    _settings(session)
    # 上週一整週服務都沒開（沒有任何認領），本週一 07:00 還沒到本週排程 → 仍看得到上週沒寄
    texts = [x["text"] for x in automail.alert_banner(session, MON + dt.timedelta(days=7, hours=-1), try_mail=False)]
    assert any("2026-W44" in t for t in texts)


def test_alerts_endpoint_and_view(client, session):
    _load(session)
    automail.save_settings(session, {"enabled": True, "departments": [{"department": DEPT, "enabled": True}]},
                           now=dt.datetime.now() - dt.timedelta(days=30))
    r = client.get("/api/auto-mail/alerts")
    assert r.status_code == 200 and isinstance(r.json()["items"], list)
    v = client.get("/api/auto-mail").json()
    assert "alerts" in v and v["settings"]["escalate_days"] == 14 and v["settings"]["alert_recipients"] == []


# ── 設定驗證 ──
def test_settings_validation_new_fields(session):
    _load(session)
    cfg = _settings(session, alert_recipients="ops@corp.test\nops2@corp.test", escalate_days="7")
    assert cfg["alert_recipients"] == ["ops@corp.test", "ops2@corp.test"] and cfg["escalate_days"] == 7
    assert cfg["departments"][0]["escalate_cc"] == ["chief@corp.test"]
    with pytest.raises(ValueError, match="告警收件人"):
        automail.save_settings(session, {"alert_recipients": "bad"})
    with pytest.raises(ValueError, match="升級副本"):
        automail.save_settings(session, {"departments": [{"department": DEPT, "enabled": True, "escalate_cc": "x"}]})
    with pytest.raises(ValueError, match="升級天數"):
        automail.save_settings(session, {"escalate_days": 400})
    with pytest.raises(ValueError, match="升級天數"):
        automail.save_settings(session, {"escalate_days": "abc"})
