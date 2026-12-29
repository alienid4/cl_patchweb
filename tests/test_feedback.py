"""Bug 回報與許願池（W22）：登入者新增／附截圖／留言／+1；管理員改狀態與回覆；開關與上限；機密；跳脫。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from webvuln import config, security
from webvuln.models import AuditLog, FeedbackVote

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02\x08\x02\x00\x00\x00" + b"\x00" * 24)
XSS = '<img src=x onerror=alert(1)><script>alert("x")</script>'


@pytest.fixture
def people(client, engine, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "up")
    fac = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with fac() as s:
        for name, role in (("boss", "super_admin"), ("amy", "user"), ("bob", "user")):
            security.create_user(s, name, "pw12345", role=role, display_name=name.upper())

    def login(name):
        client.cookies.clear()
        assert client.post("/api/login", json={"username": name, "password": "pw12345"}).status_code == 200
        return client
    return login


def _new(c, **kw):
    r = c.post("/api/feedback", json={"kind": "bug", "title": "按鈕沒反應", **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_user_reports_bug_with_screenshot_and_wish_admin_handles(client, people, engine):
    c = people("amy")
    bug = _new(c, body="按了沒事", page="承辦作業")
    assert bug["code"] == "F%d" % bug["id"] and bug["status_text"] == "新" and bug["votes"] == 1
    r = c.post(f"/api/feedback/{bug['id']}/images?name=shot.png", content=PNG)
    assert r.status_code == 200, r.text
    wish = _new(c, kind="wish", title="希望可以匯出")

    c = people("boss")
    items = c.get("/api/feedback").json()["items"]
    assert {i["code"] for i in items} == {bug["code"], wish["code"]}
    img = c.get(f"/api/feedback/{bug['id']}/images/1")
    assert img.content == PNG and img.headers["content-type"] == "image/png"
    assert img.headers["x-content-type-options"] == "nosniff"
    r = c.put(f"/api/feedback/{bug['id']}", json={"status": "doing", "reply": "查看中", "expected": "new"})
    assert r.status_code == 200 and r.json()["status_text"] == "處理中"
    assert c.put(f"/api/feedback/{bug['id']}", json={"status": "fixed", "expected": "new"}).status_code == 409
    assert c.put(f"/api/feedback/{wish['id']}", json={"status": "wontfix"}).status_code == 400   # 不做要理由
    assert c.put(f"/api/feedback/{wish['id']}", json={"status": "wontfix", "reply": "重複功能"}).status_code == 200
    assert c.put(f"/api/feedback/{bug['id']}", json={"reply": "下版修好"}).status_code == 200
    assert c.post(f"/api/feedback/{bug['id']}/comments", json={"body": "收到"}).status_code == 200

    d = people("amy").get(f"/api/feedback/{bug['id']}").json()
    assert d["resolution"] == "下版修好" and d["comment_list"][0]["body"] == "收到" and d["next"] == []
    assert any(h["action"] == "新 → 處理中" for h in d["history"])
    with Session(engine) as s:
        acts = {a.action for a in s.query(AuditLog).all()}
    assert {"feedback_add", "feedback_handle"} <= acts


def test_normal_user_cannot_change_status_or_settings(client, people):
    bug = _new(people("amy"))
    for who in ("amy", "bob"):
        c = people(who)
        assert c.put(f"/api/feedback/{bug['id']}", json={"status": "fixed"}).status_code == 403
        assert c.put(f"/api/feedback/{bug['id']}", json={"reply": "x"}).status_code == 403
        assert c.post("/api/feedback-settings", json={"enabled": False}).status_code == 403
    assert people("boss").get(f"/api/feedback/{bug['id']}").json()["status"] == "new"


def test_vote_not_counted_twice(client, people, engine):
    bug = _new(people("amy"))
    c = people("bob")
    for _ in range(3):
        r = c.post(f"/api/feedback/{bug['id']}/vote", json={"vote": True})
    assert r.json()["votes"] == 2 and r.json()["voted"]
    assert c.post(f"/api/feedback/{bug['id']}/vote", json={"vote": False}).json()["votes"] == 1
    assert people("amy").post(f"/api/feedback/{bug['id']}/vote", json={"vote": False}).status_code == 409
    with Session(engine) as s:
        assert s.query(FeedbackVote).count() == 1


def test_switch_off_blocks_new(client, people):
    bug = _new(people("amy"))
    assert people("boss").post("/api/feedback-settings", json={"enabled": False}).status_code == 200
    c = people("amy")
    assert c.post("/api/feedback", json={"kind": "bug", "title": "t"}).status_code == 403
    assert c.post(f"/api/feedback/{bug['id']}/images", content=PNG).status_code == 403
    assert c.get("/api/feedback").json()["settings"]["enabled"] is False
    assert c.post(f"/api/feedback/{bug['id']}/comments", json={"body": "還能留言"}).status_code == 200
    people("boss").post("/api/feedback-settings", json={"enabled": True})
    _new(people("amy"))


def test_image_limits_and_type(client, people):
    c = people("boss")
    assert c.post("/api/feedback-settings", json={"max_images": 1, "max_image_mb": 1}).status_code == 200
    assert c.post("/api/feedback-settings", json={"max_image_mb": 999}).status_code == 400
    bug = _new(people("amy"))
    url = f"/api/feedback/{bug['id']}/images?name=a.png"
    c = people("bob")
    assert c.post(url, content=PNG).status_code == 403                    # 不是提出人
    c = people("amy")
    assert c.post(url, content=b"<svg onload=alert(1)>").status_code == 400
    assert c.post(url, content=PNG + b"0" * (1024 * 1024)).status_code == 400
    assert not list(config.UPLOAD_DIR.glob("fb_*"))
    assert c.post(url, content=PNG).status_code == 200
    assert c.post(url, content=PNG).status_code == 400                    # 超過張數
    assert len(list(config.UPLOAD_DIR.glob("fb_*"))) == 1


def test_confidential_hidden_from_others(client, people):
    bug = _new(people("amy"), confidential=True)
    people("amy").post(f"/api/feedback/{bug['id']}/images", content=PNG)
    c = people("bob")
    assert c.get("/api/feedback").json()["items"] == []
    assert c.get(f"/api/feedback/{bug['id']}").status_code == 404
    assert c.get(f"/api/feedback/{bug['id']}/images/1").status_code == 404
    assert c.post(f"/api/feedback/{bug['id']}/vote", json={"vote": True}).status_code == 404
    assert c.post(f"/api/feedback/{bug['id']}/comments", json={"body": "x"}).status_code == 404
    assert len(people("boss").get("/api/feedback").json()["items"]) == 1


def test_login_required_even_in_open_mode(client, people):
    client.cookies.clear()
    assert config.NO_AUTH
    assert client.get("/api/feedback").status_code == 401
    assert client.post("/api/feedback", json={"kind": "bug", "title": "t"}).status_code == 401
    assert client.put("/api/feedback/1", json={"status": "fixed"}).status_code == 401


def test_xss_strings_stay_data(client, people):
    c = people("amy")
    bug = _new(c, title=XSS, body=XSS, page=XSS[:100])
    c.post(f"/api/feedback/{bug['id']}/comments", json={"body": XSS})
    r = c.get(f"/api/feedback/{bug['id']}")
    assert r.headers["content-type"].startswith("application/json")
    d = r.json()
    assert d["title"] == XSS and d["body"] == XSS and d["comment_list"][0]["body"] == XSS
    # 畫面端：回報區塊只用 text/textContent，innerHTML 只拿來清空
    js = (Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")
    block = js[js.index("Bug 回報與許願池（W22）"):]
    assert all(v == "''" for v in re.findall(r"innerHTML\s*\+?=\s*([^;]+);", block))
    assert "insertAdjacentHTML" not in block and "html:" not in block


# ── W22-F1（獨立審查後修正）──
def _block():
    js = (Path(__file__).resolve().parents[1] / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")
    return js[js.index("Bug 回報與許願池（W22）"):]


def test_status_change_without_reply_keeps_previous_reply(client, people):
    bug = _new(people("amy"))
    c = people("boss")
    c.put(f"/api/feedback/{bug['id']}", json={"status": "doing", "reply": "下版處理"})
    d = c.put(f"/api/feedback/{bug['id']}", json={"status": "fixed"}).json()
    assert d["status"] == "fixed" and d["resolution"] == "下版處理"
    assert c.put(f"/api/feedback/{bug['id']}", json={"status": "doing", "reply": "又壞了"}).json()["resolution"] == "又壞了"


def test_csv_export_has_bom_keeps_order_and_neutralises_formulas():
    node = shutil.which("node")
    if not node:
        pytest.skip("這台沒有 node")
    block = _block()
    fn = block[block.index("// <fbCsv>"):block.index("// </fbCsv>")]
    rows = [{"code": "F2", "kind_text": "許願", "title": '=HYPERLINK("x")', "page": "總覽", "reporter_name": "甲",
             "status_text": "新", "votes": 1, "comments": 0, "updated_at": "2026-12-30 01:00:00"},
            {"code": "F1", "kind_text": "Bug 回報", "title": "逗號,引號\"換\n行", "page": "", "reporter_name": "乙",
             "status_text": "已修", "votes": 3, "comments": 2, "updated_at": "2026-12-29 01:00:00"}]
    r = subprocess.run([node, "-e", fn + "\nprocess.stdout.write(fbCsv(" + json.dumps(rows) + "));"],
                       capture_output=True, check=True)
    out = r.stdout.decode("utf-8")
    assert out.startswith("﻿編號,類型,標題,畫面,提出人,狀態,同意數（+1）,留言,最後更新\r\n")
    assert out.index("F2,") < out.index("F1,")
    assert '"\'=HYPERLINK(""x"")"' in out and '"逗號,引號""換\n行"' in out
    # 全站會把「匯出…CSV」按鈕改成匯出整包弱點 Excel，回報的匯出鈕要排除
    assert "data-wx-list-export" in block


def test_voter_drill_down(client, people):
    bug = _new(people("amy"))
    secret = _new(people("amy"), confidential=True)
    people("bob").post(f"/api/feedback/{bug['id']}/vote", json={"vote": True})
    v = people("bob").get(f"/api/feedback/{bug['id']}/votes").json()
    assert [x["name"] for x in v["items"]] == ["AMY", "BOB"]
    assert people("bob").get(f"/api/feedback/{secret['id']}/votes").status_code == 404
    for who in ("amy", "boss"):
        v = people(who).get(f"/api/feedback/{secret['id']}/votes").json()
        assert len(v["items"]) == 1 and v["items"][0]["name"] == "（機密：不列名單）"


def test_vote_toggling_leaves_no_history(client, people):
    bug = _new(people("amy"))
    c = people("bob")
    for want in (True, False, True, False, True):
        d = c.post(f"/api/feedback/{bug['id']}/vote", json={"vote": want}).json()
    assert d["votes"] == 2 and [h["action"] for h in d["history"]] == ["提出"]


def test_daily_limit_counts_new_items_and_comments_and_is_adjustable(client, people, engine):
    assert people("boss").post("/api/feedback-settings", json={"daily_limit": 2}).status_code == 200
    bug = _new(people("amy"))
    c = people("amy")
    assert c.post(f"/api/feedback/{bug['id']}/comments", json={"body": "一"}).status_code == 200
    assert c.post(f"/api/feedback/{bug['id']}/comments", json={"body": "二"}).status_code == 400
    assert c.post("/api/feedback", json={"kind": "bug", "title": "t"}).status_code == 400
    assert people("boss").post("/api/feedback-settings", json={"daily_limit": 0}).status_code == 400
    with Session(engine) as s:
        assert any("daily_limit=2" in (a.detail or "") for a in s.query(AuditLog).all())


def test_max_pixels_is_adjustable(client, people):
    assert people("boss").post("/api/feedback-settings", json={"max_pixels": 100}).status_code == 200
    bug = _new(people("amy"))
    wide = PNG[:16] + (101).to_bytes(4, "big") + PNG[20:]
    c = people("amy")
    assert c.post(f"/api/feedback/{bug['id']}/images", content=wide).status_code == 400
    assert c.post(f"/api/feedback/{bug['id']}/images", content=PNG).status_code == 200


def test_default_limits(client, people):
    s = people("amy").get("/api/feedback").json()["settings"]
    assert (s["max_image_mb"], s["total_mb"], s["daily_limit"], s["max_images"], s["max_pixels"]) == (5, 1000, 30, 5, 10000)


def test_page_explanations_are_behind_note_button():
    block = _block()
    for text in ("同樣的問題請按 +1", "只有你與管理員看得到，設了不能改回公開"):
        lines = [ln for ln in block.splitlines() if text in ln]
        assert lines and all("fbNote(" in ln for ln in lines), text
