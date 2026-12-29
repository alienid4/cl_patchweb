"""P10：附件（清單／下載／上傳／刪除）與單筆修改的權限。

規則同批次入口：依 vuln_key 對到最新一批的每一列都在權限內才算；超管／免登入照舊全部可用。"""
from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from webvuln import attachments, batchedit, config, security
from webvuln import main as m
from webvuln.models import Attachment, AuditLog, Case, Finding


def _row(host="h1", owner="王大明", dept="甲部", **kw):
    return dict({"host": host, "plugin_id": "p1", "sheet_key": "s", "owner": owner, "department": dept,
                 "close_status": "未結案"}, **kw)


def _db(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)()


def _import(client, rows):
    r = client.post("/api/import", json={"findings": rows})
    assert r.status_code == 200, r.text


def _ids(client):
    return sorted(f["id"] for f in client.get("/api/findings").json())


def _count(engine, model, *cond):
    with _db(engine) as s:
        return s.query(model).filter(*cond).count()


def _login(client, name):
    client.cookies.clear()
    assert client.post("/api/login", json={"username": name, "password": "pw12345"}).status_code == 200


def _lock_down(engine, monkeypatch):
    """建帳號並關掉免登入。"""
    with _db(engine) as s:
        security.create_user(s, "u_wang", "pw12345", role="user", display_name="王大明")
        security.create_user(s, "u_li", "pw12345", role="user", display_name="李小華")
        security.create_user(s, "w", "pw12345", role="dept_admin", display_name="窗口甲", department="甲部")
        security.create_user(s, "boss", "pw12345", role="super_admin", display_name="管理員")
    monkeypatch.setattr(config, "NO_AUTH", False)


def _upload(client, fid, name="a.pdf", body=b"secret"):
    return client.post("/api/findings/%d/attachments?name=%s" % (fid, name), content=body)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "up")
    return tmp_path / "up"


def _setup(client, engine, monkeypatch):
    """王大明的弱點掛一個附件，回 (finding id, 附件 id)。"""
    _import(client, [_row()])
    fid = _ids(client)[0]
    att = _upload(client, fid).json()["id"]
    _lock_down(engine, monkeypatch)
    return fid, att


def _denied(r):
    assert r.status_code == 403, "%s %s" % (r.status_code, r.text)
    assert "h1" not in r.text


def test_other_user_cannot_delete(client, engine, monkeypatch, uploads):
    _, att = _setup(client, engine, monkeypatch)
    _login(client, "u_li")
    _denied(client.delete("/api/attachments/%d" % att))
    assert _count(engine, Attachment) == 1 and len(list(uploads.iterdir())) == 1
    assert _count(engine, AuditLog, AuditLog.action == "attach_del") == 0


def test_other_user_cannot_download(client, engine, monkeypatch, uploads):
    _, att = _setup(client, engine, monkeypatch)
    _login(client, "u_li")
    _denied(client.get("/api/attachments/%d/download" % att))


def test_other_user_cannot_list(client, engine, monkeypatch, uploads):
    fid, _ = _setup(client, engine, monkeypatch)
    _login(client, "u_li")
    r = client.get("/api/findings/%d/attachments" % fid)
    _denied(r)
    assert "a.pdf" not in r.text


@pytest.mark.parametrize("who", ["u_wang", "w", "boss"])
def test_allowed_users_keep_working(client, engine, monkeypatch, uploads, who):
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, who)
    assert [a["id"] for a in client.get("/api/findings/%d/attachments" % fid).json()] == [att]
    assert client.get("/api/attachments/%d/download" % att).content == b"secret"
    assert _upload(client, fid, "b.pdf", b"two").status_code == 200
    assert client.delete("/api/attachments/%d" % att).status_code == 200
    assert _count(engine, Attachment) == 1 and len(list(uploads.iterdir())) == 1
    assert client.post("/api/findings/%d/overlay" % fid,
                       json={"set_note": True, "note": "ok"}).status_code == 200


def test_anonymous_must_login(client, engine, monkeypatch, uploads):
    fid, att = _setup(client, engine, monkeypatch)
    client.cookies.clear()
    for r in (client.get("/api/findings/%d/attachments" % fid), client.get("/api/attachments/%d/download" % att),
              client.delete("/api/attachments/%d" % att), _upload(client, fid)):
        assert r.status_code == 401


def test_old_id_upload_after_transfer_blocked(client, engine, monkeypatch, uploads):
    old, att = _setup(client, engine, monkeypatch)
    _login(client, "boss")
    _import(client, [_row(owner="李小華")])          # 換人；舊 id 那一列仍寫王大明
    _login(client, "u_wang")
    _denied(_upload(client, old, "late.pdf", b"late"))
    _denied(client.get("/api/findings/%d/attachments" % old))
    _denied(client.get("/api/attachments/%d/download" % att))
    _denied(client.delete("/api/attachments/%d" % att))
    assert _count(engine, Attachment) == 1 and len(list(uploads.iterdir())) == 1
    _login(client, "u_li")                          # 現任拿舊 id 照樣能用
    assert _upload(client, old, "new.pdf", b"new").status_code == 200


def test_multi_row_scope(client, engine, monkeypatch, uploads):
    """同一弱點身分兩列，一列不在範圍：單筆修改與附件四個入口都擋；超管可用。"""
    _import(client, [_row(raw={"Host": "h1"}), _row(owner="陳甲", dept="乙部", raw={"Host": "h1"})])
    ids = _ids(client)
    att = _upload(client, ids[0]).json()["id"]
    _lock_down(engine, monkeypatch)
    for who in ("u_wang", "w"):
        _login(client, who)
        for fid in ids:
            _denied(client.post("/api/findings/%d/overlay" % fid, json={"set_note": True, "note": "x"}))
            _denied(client.get("/api/findings/%d/attachments" % fid))
            _denied(_upload(client, fid, "b.pdf", b"b"))
        _denied(client.get("/api/attachments/%d/download" % att))
        _denied(client.delete("/api/attachments/%d" % att))
    assert _count(engine, Case, Case.track_note.isnot(None)) == 0 and _count(engine, Attachment) == 1
    _login(client, "boss")
    assert client.post("/api/findings/%d/overlay" % ids[0], json={"set_note": True, "note": "x"}).status_code == 200
    assert _upload(client, ids[1], "c.pdf", b"c").status_code == 200
    assert client.delete("/api/attachments/%d" % att).status_code == 200


def test_gone_from_latest_only_super(client, engine, monkeypatch, uploads):
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "boss")
    _import(client, [_row("h2")])                   # h1 不在最新一批
    _login(client, "u_wang")
    _denied(client.get("/api/findings/%d/attachments" % fid))
    _denied(client.get("/api/attachments/%d/download" % att))
    _denied(client.delete("/api/attachments/%d" % att))
    assert _upload(client, fid, "b.pdf", b"b").status_code in (400, 403)
    assert _count(engine, Attachment) == 1
    _login(client, "boss")
    assert client.get("/api/findings/%d/attachments" % fid).status_code == 200
    assert client.get("/api/attachments/%d/download" % att).status_code == 200
    assert _upload(client, fid, "b.pdf", b"b").status_code == 200
    assert client.delete("/api/attachments/%d" % att).status_code == 200


def _calls(client, fid, att):
    return {"overlay": lambda: client.post("/api/findings/%d/overlay" % fid, json={"set_note": True, "note": "x"}),
            "upload": lambda: _upload(client, fid, "b.pdf", b"b"),
            "delete": lambda: client.delete("/api/attachments/%d" % att)}


@pytest.mark.parametrize("what", ["overlay", "upload", "delete"])
def test_scope_rechecked_inside_lock(client, engine, monkeypatch, uploads, what):
    """通過第一次檢查後、拿到寫入鎖前被轉走：不寫。"""
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "u_wang")
    real = batchedit.lock_for_write

    def moved(db):
        with _db(engine) as s:
            s.get(Finding, fid).owner = "李小華"
            s.commit()
        real(db)

    monkeypatch.setattr(batchedit, "lock_for_write", moved)
    _denied(_calls(client, fid, att)[what]())
    assert _count(engine, Attachment) == 1 and len(list(uploads.iterdir())) == 1
    assert _count(engine, Case, Case.track_note.isnot(None)) == 0


@pytest.mark.parametrize("what", ["overlay", "upload", "delete"])
def test_busy_database_rolls_back(client, engine, monkeypatch, uploads, what):
    """稽核寫不進去（資料庫忙碌）：整筆不寫、實體檔不刪、回白話訊息。"""
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "u_wang")

    def busy(db, **kw):
        db.flush()
        raise OperationalError("insert", {}, Exception("database is locked"))

    monkeypatch.setattr(security, "log_audit", busy)
    r = _calls(client, fid, att)[what]()
    assert r.status_code == 503 and "忙碌" in r.json()["detail"]
    with _db(engine) as s:
        assert [a.id for a in s.query(Attachment).all()] == [att]
    assert _count(engine, Case, Case.track_note.isnot(None)) == 0
    assert (uploads / _stored(engine, att)).exists()
    assert len(list(uploads.iterdir())) == 1          # 沒寫進資料庫的檔案不能留在磁碟


def test_busy_upload_keeps_shared_file(client, engine, monkeypatch, uploads):
    """內容相同共用實體檔：上傳失敗清孤兒檔時不能把別人還在用的檔刪掉。"""
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "u_wang")

    def busy(db, **kw):
        raise OperationalError("insert", {}, Exception("database is locked"))

    monkeypatch.setattr(security, "log_audit", busy)
    assert _upload(client, fid, "same.pdf", b"secret").status_code == 503
    assert (uploads / _stored(engine, att)).read_bytes() == b"secret"


@pytest.mark.parametrize("victim", ["h1", "h2"])
def test_delete_does_not_hit_reused_id(client, engine, monkeypatch, uploads, victim):
    """鎖外驗完權限後那個附件被刪、別人上傳拿到同一個編號：不能刪到新的那一份。"""
    _import(client, [_row("h1"), _row("h2", owner="李小華")])
    f = {x["host"]: x["id"] for x in client.get("/api/findings").json()}
    att = _upload(client, f["h1"]).json()["id"]
    _lock_down(engine, monkeypatch)
    _login(client, "u_wang")
    real = batchedit.lock_for_write
    new = {}

    def swapped(db):
        with _db(engine) as s:
            attachments.delete(s, att)
            new.update(attachments.save_for_finding(s, f[victim], b"other", "other.pdf", "WBS", "boss"))
        real(db)

    monkeypatch.setattr(batchedit, "lock_for_write", swapped)
    r = client.delete("/api/attachments/%d" % att)
    assert new["id"] == att                             # 前提：編號真的被重用
    assert r.status_code == 404, "%s %s" % (r.status_code, r.text)
    assert _count(engine, Attachment) == 1 and (uploads / _stored(engine, att)).read_bytes() == b"other"
    assert _count(engine, AuditLog, AuditLog.action == "attach_del") == 0


def _history(client, fid):
    r = client.get("/api/findings/%d/history" % fid)
    assert r.status_code == 200, r.text
    return [i["text"] for i in r.json()["items"] if i["src"] == "系統"]


def _history_setup(client, engine, monkeypatch):
    """上傳一個、再用批次復原解除一個：歷程裡有 attach_add 與 attach_del 兩種。"""
    fid, _ = _setup(client, engine, monkeypatch)
    _login(client, "boss")
    no = client.post("/api/attachments/bulk?name=undo.pdf&ids=%d" % fid, content=b"u").json()["batch_no"]
    assert client.post("/api/batch-edits/%d/undo" % no).status_code == 200
    assert client.post("/api/findings/%d/overlay" % fid, json={"set_note": True, "note": "歷程備註"}).status_code == 200
    return fid


def test_history_requires_login(client, engine, monkeypatch, uploads):
    fid = _history_setup(client, engine, monkeypatch)
    client.cookies.clear()
    r = client.get("/api/findings/%d/history" % fid)
    assert r.status_code == 401 and "a.pdf" not in r.text
    monkeypatch.setattr(config, "NO_AUTH", True)        # 免登入模式照舊
    assert "a.pdf" in " ".join(_history(client, fid))


def test_history_hides_file_names_without_scope(client, engine, monkeypatch, uploads):
    fid = _history_setup(client, engine, monkeypatch)
    _login(client, "u_li")
    texts = _history(client, fid)
    joined = " ".join(texts)
    for leak in ("a.pdf", "undo.pdf", "6B"):
        assert leak not in joined
    assert any(t.endswith("：上傳了佐證") for t in texts) and any(t.endswith("：刪除了佐證") for t in texts)
    assert "歷程備註" in joined                           # 其他歷程不動


@pytest.mark.parametrize("who", ["u_wang", "w", "boss"])
def test_history_keeps_file_names_with_scope(client, engine, monkeypatch, uploads, who):
    fid = _history_setup(client, engine, monkeypatch)
    _login(client, who)
    joined = " ".join(_history(client, fid))
    assert "a.pdf 6B" in joined and "解除 undo.pdf" in joined and "歷程備註" in joined


def _stored(engine, att):
    with _db(engine) as s:
        return s.get(Attachment, att).stored_name


# ── 我的動態（同一個遮罩）──
def _activity(client):
    r = client.get("/api/my-activity")
    assert r.status_code == 200, r.text
    return [(i["action"], i["username"], i["detail"] or "") for i in r.json()["items"] if i["action"].startswith("attach")]


def _activity_setup(client, engine, monkeypatch):
    """甲部的王大明：單筆上傳 a.pdf、批次上傳 bulk.pdf、批次上傳 undo.pdf 再復原、單筆上傳 del.pdf 再刪。"""
    _import(client, [_row()])
    fid = _ids(client)[0]
    _lock_down(engine, monkeypatch)
    with _db(engine) as s:
        s.query(security.User).filter_by(username="u_wang").one().department = "甲部"
        s.commit()
    _login(client, "u_wang")
    assert _upload(client, fid).status_code == 200
    assert client.post("/api/attachments/bulk?name=bulk.pdf&ids=%d" % fid, content=b"b").json()["applied"] == 1
    no = client.post("/api/attachments/bulk?name=undo.pdf&ids=%d" % fid, content=b"u").json()["batch_no"]
    assert client.post("/api/batch-edits/%d/undo" % no).status_code == 200
    att = _upload(client, fid, "del.pdf", b"d").json()["id"]
    assert client.delete("/api/attachments/%d" % att).status_code == 200
    return fid


def _transfer(client):
    _login(client, "boss")
    _import(client, [_row(owner="李小華", dept="乙部")])


def test_activity_window_after_transfer_sees_no_file_names(client, engine, monkeypatch, uploads):
    _activity_setup(client, engine, monkeypatch)
    _transfer(client)
    _login(client, "w")
    acts = _activity(client)
    assert len(acts) == 6
    assert all(d in ("上傳了佐證", "刪除了佐證") for _, _, d in acts), acts
    assert ".pdf" not in client.get("/api/my-activity").text


def test_activity_owner_after_transfer_keeps_only_own_bulk_name(client, engine, monkeypatch, uploads):
    _activity_setup(client, engine, monkeypatch)
    _transfer(client)
    _login(client, "u_wang")
    for action, _, d in _activity(client):
        if action == "attach_bulk":
            assert ".pdf" in d            # 本人的批次紀錄照舊
        else:
            assert d in ("上傳了佐證", "刪除了佐證"), (action, d)


def test_activity_window_in_scope(client, engine, monkeypatch, uploads):
    """範圍內看得到單筆附件的檔名；別人的批次上傳總紀錄（沒有弱點身分）一律不露檔名。"""
    _activity_setup(client, engine, monkeypatch)
    _login(client, "w")
    acts = _activity(client)
    single = " ".join(d for a, _, d in acts if a != "attach_bulk")
    assert "a.pdf" in single and "del.pdf" in single and "undo.pdf" in single
    assert [d for a, _, d in acts if a == "attach_bulk"] == ["上傳了佐證"] * 2


@pytest.mark.parametrize("who", ["boss", None])
def test_activity_super_and_open_mode_see_all(client, engine, monkeypatch, uploads, who):
    _activity_setup(client, engine, monkeypatch)
    _transfer(client)
    if who is None:
        client.cookies.clear()
        monkeypatch.setattr(config, "NO_AUTH", True)
    joined = " ".join(d for _, _, d in _activity(client))
    assert all(n in joined for n in ("a.pdf", "bulk.pdf", "undo.pdf", "del.pdf"))


def test_single_delete_shows_in_history(client, engine, monkeypatch, uploads):
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "u_wang")
    assert client.delete("/api/attachments/%d" % att).status_code == 200
    assert any("刪除 其他 a.pdf" in t for t in _history(client, fid))
    _login(client, "u_li")
    texts = _history(client, fid)
    assert any(t.endswith("：刪除了佐證") for t in texts) and "a.pdf" not in " ".join(texts)


# ── 批次上傳失敗不留孤兒檔 ──
@pytest.mark.parametrize("exc", [ValueError("壞掉"), OperationalError("insert", {}, Exception("database is locked"))])
def test_bulk_upload_failure_leaves_no_orphan(client, engine, monkeypatch, uploads, exc):
    _import(client, [_row("h1"), _row("h2")])

    def boom(*a, **kw):
        raise exc

    monkeypatch.setattr(batchedit, "add_item", boom)
    j = client.post("/api/attachments/bulk?name=x.pdf&ids=%s" % ",".join(map(str, _ids(client))), content=b"x").json()
    assert j["applied"] == 0 and len(j["failed"]) == 2
    assert _count(engine, Attachment) == 0 and list(uploads.iterdir()) == []


def test_bulk_upload_partial_failure_keeps_shared_file(client, engine, monkeypatch, uploads):
    _import(client, [_row("h1"), _row("h2")])
    real, calls = batchedit.add_item, []

    def second_fails(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise OperationalError("insert", {}, Exception("database is locked"))
        return real(*a, **kw)

    monkeypatch.setattr(batchedit, "add_item", second_fails)
    j = client.post("/api/attachments/bulk?name=x.pdf&ids=%s" % ",".join(map(str, _ids(client))), content=b"x").json()
    assert j["applied"] == 1 and _count(engine, Attachment) == 1 and len(list(uploads.iterdir())) == 1


# ── 寫入鎖真的擋得住別的寫入者 ──
def _other_writer_blocked(engine) -> bool:
    con = sqlite3.connect(engine.url.database, timeout=0, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        con.close()


def test_lock_for_write_blocks_other_writer(engine):
    with _db(engine) as s:
        assert not _other_writer_blocked(engine)
        batchedit.lock_for_write(s)
        assert _other_writer_blocked(engine)
        s.rollback()
    assert not _other_writer_blocked(engine)


@pytest.mark.parametrize("what", ["overlay", "upload", "delete"])
def test_recheck_runs_while_other_writers_blocked(client, engine, monkeypatch, uploads, what):
    """鎖內重驗讀資料的那一刻，另一條連線拿不到寫入鎖。"""
    fid, att = _setup(client, engine, monkeypatch)
    _login(client, "u_wang")
    real, probes = m._latest_rows, []

    def probing(db):
        probes.append(_other_writer_blocked(engine))
        return real(db)

    monkeypatch.setattr(m, "_latest_rows", probing)
    assert _calls(client, fid, att)[what]().status_code == 200
    assert probes == [False, True]
