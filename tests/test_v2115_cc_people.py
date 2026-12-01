"""V2.115：部門 CC、升級副本（主管）從名錄挑（存員編、寄送當下取信箱）；手打欄只留群組信箱。"""
import pytest

from webvuln import appsettings, automail
from tests.test_v2113_directory import DEPT, MON, _apply, _batch, _jobs, _pick, _r, _rows


def _save(session, **dep_extra):
    appsettings.set_email_config(session, {"enabled": True, "smtp_host": "relay.test", "from_default": "sys@corp.test"})
    dep = {"department": DEPT, "enabled": True, "cc": "", "escalate_cc": "", "send_inventory": True, "send_dunning": True,
           "windows": [{"dir_id": int(_pick(session, "90000006")[2:])}]}
    dep.update(dep_extra)
    return automail.save_settings(session, {"enabled": True, "departments": [dep]})


def _p(session, emp):
    return [{"dir_id": int(_pick(session, emp)[2:])}]


def test_cc_people_saved_by_employee_and_merged_with_group(session):
    _batch(session)
    _apply(session, _rows())
    cfg = _save(session, cc_people=_p(session, "90000005"), cc="team@corp.test")
    d = cfg["departments"][0]
    assert d["cc_people"] == [{"employee_id": "90000005", "name": "趙主管"}]
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert inv["cc"] == ["boss@corp.test", "team@corp.test"]


def test_cc_people_email_refreshed_and_disabled_skipped(session):
    _batch(session)
    _apply(session, _rows())
    _save(session, cc_people=_p(session, "90000005"))
    rows = _rows()
    rows[4]["mail"] = "boss.new@corp.test"
    _apply(session, rows)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert inv["cc"] == ["boss.new@corp.test"]
    rows[4]["Enabled"] = "FALSE"
    _apply(session, rows, confirm=True)
    inv = [j for j in _jobs(session) if j["kind"] == "inventory"][0]
    assert inv["cc"] == [] and "AD 已停用，略過" in inv["final_cc_reason"]


def test_new_disabled_person_rejected_with_label(session):
    _batch(session)
    _apply(session, _rows())
    with pytest.raises(ValueError, match="CC"):
        _save(session, cc_people=_p(session, "90000004"))
    with pytest.raises(ValueError, match="升級副本"):
        _save(session, escalate_people=_p(session, "90000004"))


def test_escalate_people_used_when_no_ad_manager(session):
    _batch(session, owners=("林窗口",))   # 林窗口沒有 AD 主管 → 用部門設定的升級副本
    _apply(session, _rows())
    _save(session, escalate_people=_p(session, "90000005"))
    dun = [j for j in _jobs(session) if j["kind"] == "dunning"][0]
    assert "boss@corp.test" in (dun.get("escalate_cc") or []) + (dun.get("escalate_would_cc") or [])


def test_omitted_keeps_and_empty_clears(session):
    _batch(session)
    _apply(session, _rows())
    _save(session, cc_people=_p(session, "90000005"))
    cfg = _save(session)                              # 沒帶＝沿用
    assert cfg["departments"][0]["cc_people"][0]["employee_id"] == "90000005"
    cfg = _save(session, cc_people=[])                # 空清單＝清掉
    assert cfg["departments"][0]["cc_people"] == []


def test_api_view_and_validation(client, session):
    _batch(session)
    _apply(session, _rows())
    _save(session, cc_people=_p(session, "90000005"))
    v = client.get("/api/auto-mail").json()
    d = v["settings"]["departments"][0]
    assert d["cc_people"][0]["email"] == "boss@corp.test" and d["escalate_people"] == []
