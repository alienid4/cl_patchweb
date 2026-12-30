"""複製使用中的 SQLite 一律走線上備份（2026-12-29，10 月 disk I/O error）。

Linux 上同一行程開、關一次資料庫檔的任何檔案代碼，就丟掉該行程在這個檔上的全部 fcntl 鎖；
服務不知道，之後外部腳本以為沒人用而刪掉 -wal/-shm。所以服務行程裡不准直接複製資料庫檔。
"""
import ast
import fnmatch
import os
import re
import shutil
import stat
import subprocess
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from sqlalchemy.orm import Session

from webvuln import casebackup, config, dbbackup, rowkey, security, seedtest
from webvuln.db import _make_engine
from webvuln.models import AppSetting, Base

APP = Path(__file__).resolve().parents[1]

# 掃描原則：寧可多報。凡是能開到、讀到、複製到檔案的寫法一律列出，不猜路徑是不是資料庫；
# 確定碰不到資料庫的才放進白名單：(檔名, 函式, 寫法) → 理由。
ALLOWED: dict[tuple[str, str, str], str] = {
    ("main.py", "api_download_attachment", "FileResponse"):
        "下載佐證附件：路徑是上傳資料夾裡的附件實體檔（attachments 產生的檔名），不是資料庫",
    ("main.py", "api_feedback_image", "FileResponse"):
        "看回報截圖：路徑是上傳資料夾裡的 fb_ 開頭截圖檔（feedback.image_path 限定在該資料夾內），不是資料庫",
    ("seedtest.py", "_password", "open"):
        "讀 WEBVULN_TEST_PASSWORD_FILE 指到的密碼檔；是獨立的建帳號行程，且不是資料庫",
}
_RISKY_MODULES = {"shutil", "subprocess", "tarfile", "zipfile", "mmap", "fileinput", "linecache"}
_RISKY_OS = ("open", "link", "system", "popen", "sendfile", "copy_file_range", "exec", "spawn", "posix_spawn")
_RISKY_METHODS = {"open", "read_bytes", "read_text"}
_ARCHIVE_METHODS = {"add", "addfile", "write", "writestr"}          # 一般物件也有，只在參數像資料庫時報
_DB_NAME = re.compile(r"(?i)^db$|db_?(path|file|url)|default_db|\.db\b")


# 不是 .open 屬性、或改名匯入後就認不出來的開檔寫法
_RISKY_QUALIFIED = {"io.FileIO", "_io.FileIO", "io.open_code", "gzip.GzipFile", "gzip.open",
                    "bz2.BZ2File", "bz2.open", "lzma.LZMAFile", "lzma.open"}


def _looks_like_db(call: ast.Call) -> bool:
    for arg in [*call.args, *(k.value for k in call.keywords)]:
        for n in ast.walk(arg):
            text = (n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                    else n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else "")
            if _DB_NAME.search(text):
                return True
    return False


def _risky_file_access(source: str):
    """回傳原始碼裡可能開到／複製到資料庫檔的寫法 (所在函式, 寫法, 行號)。含別名與只傳函式不呼叫。"""
    tree = ast.parse(source)
    alias: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                alias[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(n, ast.ImportFrom) and n.module:
            for a in n.names:
                alias[a.asname or a.name] = f"{n.module}.{a.name}"

    def qualified(n) -> str:
        if isinstance(n, ast.Name):
            return alias.get(n.id, n.id)
        if isinstance(n, ast.Attribute):
            return f"{qualified(n.value)}.{n.attr}"
        return "?"

    def label(n) -> str:
        q = qualified(n)
        head, _, rest = q.partition(".")
        last = q.rsplit(".", 1)[-1]
        if (head in _RISKY_MODULES and rest) or q in _RISKY_QUALIFIED:
            return q
        if head == "os" and rest.startswith(_RISKY_OS):
            return q
        if last == "FileResponse":
            return "FileResponse"
        if q in ("open", "io.open", "builtins.open"):
            return "open"
        if isinstance(n, ast.Attribute) and n.attr in _RISKY_METHODS:
            return f".{n.attr}"
        return ""

    found = []

    def walk(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if isinstance(node, ast.ImportFrom) and node.module in _RISKY_MODULES:
            found.append((func, f"from {node.module} import", node.lineno))
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
            name = label(node)
            if name:
                found.append((func, name, node.lineno))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _ARCHIVE_METHODS and _looks_like_db(node)):
            found.append((func, f".{node.func.attr}(db)", node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, func)

    walk(tree, "<module>")
    return found


@pytest.mark.parametrize("code", [
    "open(db).close()", "open(db,'r')", "open(db, mode)", "open(a, 'rb')",
    "os.close(os.open(db, os.O_RDONLY))",
    "import shutil as sh\nsh.copy2(a,b)",
    "from shutil import copy2 as c\nc(a,b)",
    "import shutil\nrun_in_thread(shutil.copyfile, a, b)",
    "os.link(a,b)\nopen(b)", "os.link(a,b)",
    "import os as o\no.system('x')",
    "from os import open as oo\noo(db, 0)",
    "subprocess.run(['cp', db, dst])",
    "from subprocess import check_call\ncheck_call(['cp', db, dst])",
    "os.system(f'cp {db} {dst}')",
    "shutil.copy(a,b)", "shutil.copy2(a,b)", "shutil.copyfile(a,b)", "shutil.move(a,b)",
    "shutil.make_archive(n,'gztar',data_dir)", "shutil.copytree(a,b)",
    "tar.add(db)", "z.write(db)", "tarfile.open(n, 'w')", "zipfile.ZipFile(n, 'w')",
    "Path(db).read_text(errors='ignore')", "Path(a).read_bytes()", "Path(a).open(mode='rb')",
    "FileResponse(db_path)", "from fastapi.responses import FileResponse as FR\nFR(db_path)",
    "io.FileIO(db)", "from io import FileIO\nFileIO(db)", "import io\nio.open_code(db)",
    "gzip.GzipFile(db)", "from gzip import GzipFile as G\nG(db)", "gzip.open(db)", "from gzip import open as g\ng(db)",
    "bz2.open(db)", "from bz2 import open as b\nb(db)", "lzma.open(db)", "from lzma import open as x\nx(db)",
])
def test_scanner_catches(code):
    assert _risky_file_access(code), code


@pytest.mark.parametrize("code", [
    "db.add(user)", "sqlite3.connect(db_path)", "backup_sqlite(db_path, dst)", "os.stat(db_path)",
    "Path(db_path).exists()", "f.write(text)", "os.replace(tmp, dst)",
])
def test_scanner_ignores_safe(code):
    assert not _risky_file_access(code), code


def _scan_app():
    for p in sorted((APP / "webvuln").rglob("*.py")):
        for func, name, line in _risky_file_access(p.read_text(encoding="utf-8-sig")):
            yield p.name, func, name, line


def test_no_direct_file_access_in_app():
    # 已知抓不到：getattr(shutil, "copy2")、importlib.import_module 這類動態呼叫，以及第三方函式直接收路徑。
    found = [f"{f}:{line} {func}() {name}" for f, func, name, line in _scan_app() if (f, func, name) not in ALLOWED]
    assert not found, "資料庫檔只能用 webvuln.dbbackup.backup_sqlite 複製；確定不碰資料庫才加白名單：" + "、".join(found)


def test_allow_list_has_no_stale_entry():
    assert set(ALLOWED) <= {(f, func, name) for f, func, name, _ in _scan_app()}


def test_create_accounts_script_uses_online_backup_and_no_password_argument():
    text = (APP / "deploy" / "create-accounts.sh").read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert 'cp -p "$DBFILE"' not in code
    assert "-m webvuln.dbbackup" in code
    assert "${1:-" not in code                      # 密碼不從命令列參數收
    assert 'seedtest "$PW"' not in code             # 也不往下用參數傳（ps 看得到）
    assert "共同密碼： $PW" not in code


def test_seedtest_refuses_password_argument(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["seedtest", "s3cret-pw"])
    monkeypatch.setattr(seedtest, "init_db", lambda: pytest.fail("不該動資料庫"))
    assert seedtest.main() == 2
    assert "s3cret-pw" not in "".join(capsys.readouterr())


def test_seedtest_password_from_env_or_file(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBVULN_TEST_PASSWORD", "from-env")
    assert seedtest._password() == "from-env"
    monkeypatch.delenv("WEBVULN_TEST_PASSWORD")
    f = tmp_path / "pw.txt"
    f.write_bytes(b"from-file\r\n")
    monkeypatch.setenv("WEBVULN_TEST_PASSWORD_FILE", str(f))
    assert seedtest._password() == "from-file"


# ── 三個複製點：備份後原 -wal/-shm 還在、服務連線仍能寫、備份是含 WAL 資料的單一檔 ──
def _mark(session, key):
    session.add(AppSetting(key=key, value="1"))
    session.commit()


def _path(engine) -> str:
    return engine.url.database


def _assert_good_backup(engine, session, backup: str, tmp_path):
    db = _path(engine)
    assert os.path.exists(db + "-wal") and os.path.exists(db + "-shm")
    _mark(session, "after_backup")                                   # 服務連線仍能寫
    assert not os.path.exists(backup + "-wal") and not os.path.exists(backup + "-shm")
    alone = tmp_path / "alone"
    alone.mkdir()
    shutil.copyfile(backup, alone / "vuln.db")                       # 只拿備份主檔就要完整
    with closing(sqlite3.connect(alone / "vuln.db")) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        keys = {r[0] for r in c.execute("SELECT key FROM app_setting")}
    assert "only_in_wal" in keys and "after_backup" not in keys


def _assert_marker_only_in_wal(engine, tmp_path):
    probe = tmp_path / "probe.db"
    shutil.copyfile(_path(engine), probe)
    with closing(sqlite3.connect(probe)) as c:
        try:
            keys = {r[0] for r in c.execute("SELECT key FROM app_setting")}
        except sqlite3.DatabaseError:
            keys = set()
    assert "only_in_wal" not in keys


def test_case_restore_backup(engine, session, tmp_path):
    data = casebackup.export(session)
    _mark(session, "only_in_wal")
    _assert_marker_only_in_wal(engine, tmp_path)
    r = casebackup.restore(session, data, apply=True, db_path=_path(engine))
    assert ".bak-before-case-restore-" in r["db_backup"]
    _assert_good_backup(engine, session, r["db_backup"], tmp_path)


def test_rowkey_migrate_backup(engine, session, tmp_path):
    _mark(session, "only_in_wal")
    _assert_marker_only_in_wal(engine, tmp_path)
    r = rowkey.migrate(session, db_path=_path(engine))
    assert ".bak-before-rowkey-" in r["backup"]
    _assert_good_backup(engine, session, r["backup"], tmp_path)
    left = sorted(p.name for p in Path(_path(engine)).parent.glob("*.bak-before-rowkey-*"))
    assert left == [Path(r["backup"]).name]                          # 只產一個備份檔


def test_delete_batch_backup(client, engine, session, tmp_path, monkeypatch):
    row = dict(sheet_key="s1", plugin_id="101", name="弱點", host="10.30.5.1", close_status="未結案",
               raw={"Plugin ID": "101", "Host": "10.30.5.1"})
    for name in ("a.xlsx", "b.xlsx"):
        assert client.post("/api/import", json={"source_file": name, "findings": [row]}).status_code == 200
    latest = client.get("/api/snapshot-meta").json()["batch_id"]
    monkeypatch.setattr(config, "DB_URL", "sqlite:///" + _path(engine))
    _mark(session, "only_in_wal")
    r = client.delete(f"/api/batches/{latest}")
    assert r.status_code == 200, r.text
    backup = r.json()["db_backup"]
    assert f".bak-before-delete-batch{latest}-" in backup
    _assert_good_backup(engine, session, backup, tmp_path)


# ── Linux 專屬：鎖不能掉（Windows 沒有 fcntl 鎖的這個行為，在 221 上跑） ──
def _my_locks(db: str) -> int:
    inodes = {os.stat(db + s).st_ino for s in ("", "-shm") if os.path.exists(db + s)}
    n = 0
    for line in Path("/proc/locks").read_text().splitlines():
        p = line.split()
        if p[1] == "POSIX" and int(p[4]) == os.getpid() and int(p[5].rsplit(":", 1)[1]) in inodes:
            n += 1
    return n


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="fcntl 鎖行為只在 Linux 驗得到")
def test_backup_keeps_process_locks(tmp_path):
    from webvuln.dbbackup import backup_sqlite

    db = str(tmp_path / "vuln.db")
    with closing(sqlite3.connect(db)) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t(x)")
        c.commit()
        c.execute("SELECT * FROM t").fetchall()
        before = _my_locks(db)
        assert before > 0
        backup_sqlite(db, db + ".bak")
        assert _my_locks(db) == before
        shutil.copy2(db, db + ".raw")                                # 對照組：直接複製會掉鎖
        assert _my_locks(db) < before


def _locks_unchanged(engine, session, operate):
    """服務（SQLAlchemy 連線池）持有資料庫時做一個操作，本行程在 db／-shm 上的鎖要一模一樣。"""
    _mark(session, "hold")
    session.query(AppSetting).all()
    db = _path(engine)
    before = _my_locks(db)
    assert before > 0
    operate(db)
    assert _my_locks(db) == before


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="fcntl 鎖行為只在 Linux 驗得到")


@linux_only
def test_case_restore_keeps_locks(engine, session):
    data = casebackup.export(session)
    _locks_unchanged(engine, session,
                     lambda db: casebackup.restore(session, data, apply=True, db_path=db))


@linux_only
def test_rowkey_migrate_keeps_locks(engine, session):
    _locks_unchanged(engine, session, lambda db: rowkey.migrate(session, db_path=db))


@linux_only
def test_delete_batch_keeps_locks(client, engine, session, monkeypatch):
    row = dict(sheet_key="s1", plugin_id="101", name="弱點", host="10.30.5.1", close_status="未結案",
               raw={"Plugin ID": "101", "Host": "10.30.5.1"})
    for name in ("a.xlsx", "b.xlsx"):                               # 只剩一批時不能刪
        assert client.post("/api/import", json={"source_file": name, "findings": [row]}).status_code == 200
    latest = client.get("/api/snapshot-meta").json()["batch_id"]

    def delete(db):
        monkeypatch.setattr(config, "DB_URL", "sqlite:///" + db)
        r = client.delete(f"/api/batches/{latest}")
        assert r.status_code == 200 and r.json()["db_backup"], r.text

    _locks_unchanged(engine, session, delete)


# ── 線上備份的暫存檔與權限 ──
def _small_db(path):
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE t(x)")
        c.commit()


def test_failed_backup_leaves_nothing(tmp_path):
    src = tmp_path / "vuln.db"
    src.write_bytes(b"not a database" * 200)
    with pytest.raises(sqlite3.DatabaseError):
        dbbackup.backup_sqlite(src, tmp_path / "vuln.db.bak-1")
    assert [p.name for p in tmp_path.iterdir()] == ["vuln.db"]


def test_failure_after_copy_keeps_old_target(tmp_path, monkeypatch):
    src, dst = tmp_path / "vuln.db", tmp_path / "vuln.db.bak-1"
    _small_db(src)
    dst.write_bytes(b"old")

    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(dbbackup.os, "replace", boom)
    with pytest.raises(OSError):
        dbbackup.backup_sqlite(src, dst)
    assert dst.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["vuln.db", "vuln.db.bak-1"]


@linux_only
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_backup_permissions(tmp_path, monkeypatch, mode):
    src, dst = tmp_path / "vuln.db", tmp_path / "vuln.db.bak-1"
    _small_db(src)
    os.chmod(src, mode)
    during = []
    real = sqlite3.connect

    def spy(path, *a, **k):
        if ".tmp-" in str(path):
            during.append(stat.S_IMODE(os.stat(path).st_mode))
        return real(path, *a, **k)

    monkeypatch.setattr(dbbackup.sqlite3, "connect", spy)
    old = os.umask(0o022)
    try:
        dbbackup.backup_sqlite(src, dst)
    finally:
        os.umask(old)
    assert during == [0o600]                                        # 寫入期間只有擁有者能讀
    assert stat.S_IMODE(os.stat(dst).st_mode) == mode


# ── 建帳號：密碼清理、二次確認、帳號已存在 ──
def test_seedtest_strips_bom_and_newline_from_env(monkeypatch):
    monkeypatch.setenv("WEBVULN_TEST_PASSWORD", "\ufeffBom-pw-9\r\n")
    assert seedtest._password() == "Bom-pw-9"


def test_seedtest_interactive_asks_twice_until_match(monkeypatch):
    monkeypatch.delenv("WEBVULN_TEST_PASSWORD", raising=False)
    monkeypatch.delenv("WEBVULN_TEST_PASSWORD_FILE", raising=False)
    answers = iter(["abc", "abd", "xyz-1", "xyz-1"])
    monkeypatch.setattr(seedtest.getpass, "getpass", lambda *_a: next(answers))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert seedtest._password() == "xyz-1"


class _Install:
    """暫存的安裝目錄：真的腳本＋真的 webvuln 套件＋暫存資料庫；服務名是假的，碰不到任何正式服務。"""

    def __init__(self, root: Path):
        self.root = root
        app = root / "app"
        (app / "deploy").mkdir(parents=True)
        shutil.copytree(APP / "webvuln", app / "webvuln", ignore=shutil.ignore_patterns("__pycache__"))
        self.script = app / "deploy" / "create-accounts.sh"
        self.script.write_bytes((APP / "deploy" / "create-accounts.sh").read_bytes().replace(b"\r\n", b"\n"))
        py = app / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True)
        py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        py.chmod(0o755)
        (app / "data").mkdir()
        self.db = app / "data" / "vuln.db"
        self.env = {"PATH": os.environ["PATH"], "SVC": "p11-pytest-no-such-service",
                    "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}

    def run(self, pw=None, **extra):
        """pw＝用環境變數傳的密碼（走參數是避免原始碼長得像寫死密碼）。"""
        if pw is not None:
            extra["WEBVULN_TEST_PASSWORD"] = pw
        return subprocess.run(["bash", str(self.script)], env={**self.env, **extra}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)

    def type(self, lines):
        """在虛擬終端機上跑腳本，看到提示才打字。回傳畫面內容。"""
        import pty
        import select
        import signal
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", str(self.script)], self.env)
        screen, pending, asked = b"", list(lines), 0
        while True:
            if not select.select([fd], [], [], 30)[0]:              # 卡住等輸入：結束自己起的子行程
                os.kill(pid, signal.SIGKILL)
                break
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            screen += chunk
            shown = screen.decode("utf-8", "replace")
            count = shown.count("（直接按 Enter＝預設）：") + shown.count("再輸入一次確認：")
            if count > asked and pending:
                asked = count
                time.sleep(0.3)                                      # 等 read -s 關掉回顯
                os.write(fd, pending.pop(0).encode() + b"\r")
        os.waitpid(pid, 0)
        return screen.decode("utf-8", "replace")

    def can_login(self, password):
        eng = _make_engine(f"sqlite:///{self.db.as_posix()}")
        try:
            with Session(eng) as s:
                return all(security.authenticate(s, u, password) for u, _d, _r in seedtest.ACCOUNTS)
        finally:
            eng.dispose()


needs_root = pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() != 0,
                                reason="create-accounts.sh 要在 Linux 用 root 跑")


@needs_root
def test_script_password_file_with_bom_and_crlf(tmp_path):
    inst = _Install(tmp_path)
    pw = tmp_path / "pw.txt"
    pw.write_bytes(b"\xef\xbb\xbfBom-pw-9\r\n")
    r = inst.run(WEBVULN_TEST_PASSWORD_FILE=str(pw))
    assert r.returncode == 0, r.stdout + r.stderr
    assert inst.can_login("Bom-pw-9")


@needs_root
def test_script_env_password_is_cleaned(tmp_path):
    inst = _Install(tmp_path)
    r = inst.run(pw="\ufeffEnv-pw-3\r\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert inst.can_login("Env-pw-3")


@needs_root
def test_script_interactive_asks_twice(tmp_path):
    inst = _Install(tmp_path)
    screen = inst.type(["typed-a", "typed-b", "Typed-pw-7", "Typed-pw-7"])
    assert "兩次輸入不一致" in screen and "Typed-pw-7" not in screen, screen
    assert inst.can_login("Typed-pw-7")


@needs_root
def test_script_when_all_accounts_exist(tmp_path):
    inst = _Install(tmp_path)
    assert inst.run(pw="First-pw-1").returncode == 0
    screen = inst.type([])
    assert "直接按 Enter" not in screen and "剛才的密碼" not in screen, screen
    assert "沒有改密碼" in screen and "webvuln.useradmin passwd" in screen, screen
    assert inst.can_login("First-pw-1")


@needs_root
def test_script_when_some_accounts_exist(tmp_path):
    inst = _Install(tmp_path)
    assert inst.run(pw="First-pw-1").returncode == 0
    with closing(sqlite3.connect(inst.db)) as c:
        c.execute("DELETE FROM app_user WHERE username='user'")
        c.commit()
    screen = inst.type(["Second-pw-2", "Second-pw-2"])
    assert "原本就有的帳號沒有改密碼" in screen, screen
    assert not inst.can_login("Second-pw-2")


# ── 第 2 輪檢查：暫存殘檔、完成訊息、密碼檔編碼 ──
def _leave_tmp(monkeypatch, src, dst):
    """模擬備份途中行程被砍：清理沒跑到，暫存檔留在原地。回傳留下的檔名。"""
    before = set(os.listdir(dst.parent))

    def killed(*_a):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(dbbackup.os, "replace", killed)
        m.setattr(dbbackup.os, "unlink", lambda *_a: None)
        with pytest.raises(KeyboardInterrupt):
            dbbackup.backup_sqlite(src, dst)
    left = set(os.listdir(dst.parent)) - before
    assert left
    return left


def test_leftover_tmp_is_outside_rotation_glob(tmp_path, monkeypatch):
    src = tmp_path / "vuln.db"
    _small_db(src)
    for name in _leave_tmp(monkeypatch, src, tmp_path / "vuln.db.bak-20261229_000000"):
        assert name.startswith(".") and not fnmatch.fnmatchcase(name, "vuln.db.bak-*"), name


def _empty_schema(db: Path):
    eng = _make_engine(f"sqlite:///{db.as_posix()}")
    Base.metadata.create_all(eng)
    eng.dispose()


@needs_root
def test_rotation_ignores_leftover_tmp(tmp_path, monkeypatch):
    inst = _Install(tmp_path)
    _empty_schema(inst.db)
    old = []
    for i in range(19):                                              # 19 份完整備份（較舊）
        p = inst.db.parent / f"vuln.db.bak-20260101_0000{i:02d}"
        _small_db(p)
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
        old.append(p)
    for i in range(3):                                               # 3 個殘檔（較新）
        _leave_tmp(monkeypatch, inst.db, inst.db.parent / f"vuln.db.bak-20260201_00000{i}")
    r = inst.run(pw="Rot-pw-1")                   # 這次再加 1 份＝剛好 20
    assert r.returncode == 0, r.stdout + r.stderr
    assert [p.name for p in old if not p.exists()] == []
    assert len(list(inst.db.parent.glob("vuln.db.bak-2*"))) == 20    # 不含 seedtest 開機轉換另存的那份


@needs_root
@pytest.mark.parametrize("state", ["no_tables", "no_accounts"])
def test_script_message_when_db_exists_without_accounts(tmp_path, state):
    inst = _Install(tmp_path)
    if state == "no_tables":
        _small_db(inst.db)
    else:
        _empty_schema(inst.db)
    r = inst.run(pw="New-pw-4")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "剛才的密碼登入" in r.stdout and "原本就有" not in r.stdout, r.stdout
    assert "RESULT " not in r.stdout                                  # 給腳本看的那行不顯示
    assert inst.can_login("New-pw-4")


@needs_root
@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_script_rejects_utf16_password_file(tmp_path, encoding):
    inst = _Install(tmp_path)
    _empty_schema(inst.db)
    pw = tmp_path / "pw.txt"
    pw.write_bytes("\ufeffUtf16-pw-5\r\n".encode(encoding))
    r = inst.run(WEBVULN_TEST_PASSWORD_FILE=str(pw))
    assert r.returncode != 0 and "UTF-8" in r.stdout, r.stdout + r.stderr
    assert not list(inst.db.parent.glob("vuln.db.bak-*"))             # 備份之前就停
    with closing(sqlite3.connect(inst.db)) as c:
        assert c.execute("SELECT count(*) FROM app_user").fetchone()[0] == 0


# ── 保留最近 20 份：只算本腳本自己產生的 <db>.bak-YYYYMMDD_HHMMSS ──
def _put(path: Path, mtime: int) -> Path:
    path.write_bytes(path.name.encode())
    os.utime(path, (mtime, mtime))
    return path


@needs_root
def test_rotation_prunes_only_own_backups(tmp_path):
    inst = _Install(tmp_path)
    _empty_schema(inst.db)
    data = inst.db.parent
    # 自己那類 24 份（加這次新建的 1 份＝25）；修改時間故意與檔名時間相反
    own = [_put(data / f"vuln.db.bak-20200101_0000{i:02d}", 1_700_000_000 - i) for i in range(24)]
    # 其他類別與名稱相近的檔：修改時間有新有舊，一律不准動
    names = [f"vuln.db.bak-before-delete-batch{i}-20200101_000000" for i in range(3)]
    names += [f"vuln.db.bak-before-rowkey-2020010{i}_000000" for i in (1, 2)]
    names += ["vuln.db.bak-before-case-restore-20200101_000000", "vuln.db.bak-manual",
              "vuln.db.bak-20190101_000000.keep", "vuln.db.bak-20190101_000000-wal",
              "vuln.db.bak-20190101_000000-shm", "vuln.db.bak-20190101_0000",
              "vuln.db-wal.bak-20190101_000000", "other.db.bak-20190101_000000"]
    others = [_put(data / n, 1_600_000_000 + i * 50_000_000) for i, n in enumerate(names)]
    # 名稱完全符合樣式但不是普通檔：指向資料夾外的符號連結、資料夾
    outside = _put(tmp_path / "outside.db", 1_500_000_000)
    link = data / "vuln.db.bak-20180101_000000"
    link.symlink_to(outside)
    os.utime(link, (1_500_000_000, 1_500_000_000), follow_symlinks=False)
    folder = data / "vuln.db.bak-20180101_000001"
    folder.mkdir()

    r = inst.run(pw="Keep-pw-1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [p.name for p in others if not p.exists() or p.read_bytes() != p.name.encode()] == []
    assert link.is_symlink() and outside.read_bytes() == b"outside.db" and folder.is_dir()
    left = sorted(p.name for p in data.glob("vuln.db.bak-*")
                  if re.fullmatch(r"vuln\.db\.bak-\d{8}_\d{6}", p.name) and p.is_file() and not p.is_symlink())
    assert len(left) == 20
    assert left[:19] == [p.name for p in own[5:]]                     # 舊的 5 份清掉，留檔名時間最新的
    assert left[19] > own[-1].name                                    # 第 20 份是這次新建的


@needs_root
def test_rotation_keeps_backup_just_made_when_clock_went_back(tmp_path):
    inst = _Install(tmp_path)
    _empty_schema(inst.db)
    data = inst.db.parent
    future = [_put(data / f"vuln.db.bak-20990101_0000{i:02d}", 1_700_000_000 + i) for i in range(20)]
    r = inst.run(pw="Clock-pw-1")
    assert r.returncode == 0, r.stdout + r.stderr
    made = re.search(r"已備份： (\S+)", r.stdout).group(1)
    assert Path(made).is_file(), r.stdout
    assert [p.name for p in future if not p.exists()] == []


@needs_root
def test_rotation_warns_when_old_backup_cannot_be_removed(tmp_path):
    inst = _Install(tmp_path)
    _empty_schema(inst.db)
    data = inst.db.parent
    own = [_put(data / f"vuln.db.bak-20200101_0000{i:02d}", 1_700_000_000 + i) for i in range(21)]   # 加新的＝22，清 2 份
    shim = tmp_path / "bin" / "rm"                                  # 假的 rm：只有最舊那份刪不掉（root 不受權限擋）
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nfor a; do case "$a" in *{own[0].name}) exit 1;; esac; done\nexec "{shutil.which("rm")}" "$@"\n')
    shim.chmod(0o755)
    inst.env["PATH"] = f"{shim.parent}:{inst.env['PATH']}"
    r = inst.run(pw="Warn-pw-1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "舊備份刪不掉" in r.stdout and own[0].name in r.stdout, r.stdout
    assert own[0].exists() and not own[1].exists()                   # 警告後繼續清下一份
    assert inst.can_login("Warn-pw-1")
