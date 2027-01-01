"""W23-F8：操作紀錄的員編遮罩——黏在稽核前綴後面的、含 - _ 的都要遮到；耗時跟名錄大小無關。"""
import time

from sqlalchemy import select

from webvuln import config, directory
from webvuln.models import AuditLog, DirectoryEntry
from test_w23_review3 import A, factory, login, person
from test_w23_review7 import EMPS, _world

DASH, UNDER = "A-12345678", "B_87654321"


def _add(engine, *details):
    with factory(engine)() as s:
        for d in details:
            s.add(AuditLog(username="boss", action="auto_mail_settings", detail=d))
        s.commit()


def _activity(client, limit=300):
    r = client.get("/api/my-activity?limit=%d" % limit)
    assert r.status_code == 200, r.text
    return r


def test_old_cc_format_is_masked_for_auditor(client, engine, monkeypatch):
    _world(client, engine, monkeypatch)
    _add(engine, "名單=%s:窗口%s/CC%s,%s+0/主管%s+0" % (A, EMPS[0], EMPS[1], EMPS[2], EMPS[3]))
    login(client, "audit")
    text = _activity(client).text
    assert [e for e in EMPS[:4] if e in text] == [], text
    assert "/CC*****0002,*****0003+0" in text   # 前綴與可讀性保留


def test_new_cc_format_is_written_and_masked(client, engine, monkeypatch):
    ids = _world(client, engine, monkeypatch)
    pick = lambda e: {"dir_id": int(ids[e][2:])}
    r = client.put("/api/auto-mail", json={"departments": [{
        "department": A, "enabled": True, "cc": "", "escalate_cc": "", "send_inventory": True, "send_dunning": True,
        "windows": [pick(EMPS[3])], "cc_people": [pick(EMPS[1]), pick(EMPS[2])]}]})
    assert r.status_code == 200, r.text
    with factory(engine)() as s:
        stored = s.execute(select(AuditLog.detail).where(AuditLog.action == "auto_mail_settings")).scalars().one()
    assert "/CC:%s,%s+0" % (EMPS[1], EMPS[2]) in stored, stored
    login(client, "audit")
    text = _activity(client).text
    assert [e for e in EMPS[:4] if e in text] == [], text
    assert "/CC:*****0002,*****0003+0" in text


def test_numbers_with_dash_or_underscore_are_fully_masked(client, engine, monkeypatch):
    _world(client, engine, monkeypatch)
    with factory(engine)() as s:
        person(s, DASH, "丁一", A)
        person(s, UNDER, "丁二", A)
        s.commit()
    _add(engine, "員編=%s" % DASH, "employee_id=%s batch=1" % UNDER,
         "名單=%s:窗口%s/CC%s+0" % (A, DASH, UNDER), "名單=/CC%s,%s+0" % (DASH.lower(), UNDER),
         "圖檔 %s_scan-%s.png" % (DASH, UNDER), "員編=ZZ-99887766")   # 最後一個不在名錄
    login(client, "audit")
    text = _activity(client).text
    low = text.lower()
    for part in ("12345678", "87654321", "99887766"):
        assert part not in low, (part, text)
    assert "****5678" in text and "****4321" in text


def test_scrubber_leaves_other_text_alone(session):
    person(session, "01000002", "甲", A)
    person(session, DASH, "乙", A)
    session.commit()
    scrub = directory.emp_scrubber(session)
    for same in ("", None, "101000002", "010000021", "X01000002", "CCTV 鏡頭 /CC+0", "A-1234567 finding=12"):
        assert scrub(same) == same
    assert scrub("person:01000002") == "person:****0002"
    assert scrub("CC01000002") == "CC****0002"
    assert scrub("x-01000002.pdf") == "x-****0002.pdf"


def test_large_directory_activity_is_fast(client, engine, monkeypatch):
    _world(client, engine, monkeypatch)
    with factory(engine)() as s:
        s.add_all(DirectoryEntry(kind="person", employee_id="%s%06d" % (("E", "TW", "A-", "K_", "9")[n % 5], n),
                                 chinese_name="員%d" % n, display_name="員%d" % n, department=A) for n in range(5000))
        filler = "名單=%s:窗口E000000/CCTW000001,A-000002+0/主管K_000003+0 " % A
        s.add_all(AuditLog(username="boss", action="auto_mail_settings", target="week:2026-W53",
                           detail=(filler * 6)[:240]) for _ in range(2000))
        s.commit()
    monkeypatch.setattr(config, "NO_AUTH", False)
    login(client, "audit")
    start = time.perf_counter()
    r = _activity(client, 2000)
    spent = time.perf_counter() - start
    print("my-activity 名錄 5000 人 x 2000 筆：%.2f 秒" % spent)
    assert len(r.json()["items"]) == 2000
    leaked = [x for x in ("000001", "000002") if x in r.text]   # 不直接比整包回應：失敗時 pytest 做差異要跑十幾分鐘
    assert leaked == []
    assert spent < 8, spent   # 目標 2 秒內；上限放寬避免慢機器誤紅
