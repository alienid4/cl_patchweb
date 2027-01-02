"""make_patch.py 打出來的包：權限、內容來源、刪除清單、雜湊、殘留掃描。

在暫存 git repo 上跑，不依賴這個 repo 當下的狀態。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / ".project" / "make_patch.py"

pytestmark = pytest.mark.skipif(not _SRC.is_file(), reason="離線安裝包不含 .project/")


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "core.autocrlf=false", *args],
                       cwd=repo, capture_output=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo: Path, rel: str, data: bytes) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


@pytest.fixture()
def mp(tmp_path, monkeypatch):
    """載入 make_patch 並把 REPO 指到一個兩個 commit 的暫存 repo。"""
    # pre-commit 掛鉤（尤其在 git worktree）會帶 GIT_DIR／GIT_INDEX_FILE 進來，不拿掉的話
    # 下面的 git 指令會改到正在提交的那個 repo 的索引，而不是暫存 repo
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write(repo, "APP/frontend/config/version.js", b"window.APP_VERSION = 'V1.00';\n")
    _write(repo, "APP/webvuln/main.py", b"A = 1\n")
    _write(repo, "APP/webvuln/old_name.py", b"OLD = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    _write(repo, "APP/frontend/config/version.js", b"window.APP_VERSION = 'V1.01';\r\n")
    _write(repo, "APP/webvuln/main.py", b"A = 2\r\nB = 3\r\n")
    (repo / "APP/webvuln/old_name.py").unlink()
    _write(repo, "APP/deploy/run.sh", b"#!/usr/bin/env bash\necho hi\n")
    _write(repo, "APP/tests/test_x.py", b"def test_x(): pass\n")
    _write(repo, "APP/patch/patch_old.tar.gz", b"\x1f\x8b old")
    _write(repo, "AI/note.md", b"private\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "second")

    spec = importlib.util.spec_from_file_location("make_patch_under_test", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "REPO", repo)
    mod.base, mod.repo = base, repo
    return mod


def _build(mp, tmp_path, monkeypatch) -> tarfile.TarFile:
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["make_patch.py", mp.base, str(out)])
    mp.main()
    (tgz,) = out.glob("patch_*.tar.gz")
    sha = (out / (tgz.name[:-7] + ".sha256")).read_text(encoding="utf-8")
    assert sha == f"{hashlib.sha256(tgz.read_bytes()).hexdigest()}  {tgz.name}\n"
    return tarfile.open(tgz)


def _names(tf: tarfile.TarFile) -> set[str]:
    return {m.name.split("/", 1)[1] for m in tf.getmembers() if "/" in m.name}


def test_no_world_writable_entries(mp, tmp_path, monkeypatch):
    # Windows 打包會回報 0666/0777；包裡不可以有任何 group/other 可寫的項目
    with _build(mp, tmp_path, monkeypatch) as tf:
        for m in tf.getmembers():
            assert m.mode == (0o755 if m.isdir() else 0o644), m.name
            assert (m.uid, m.gid, m.uname, m.gname) == (0, 0, "", "")


def test_ships_only_app_code(mp, tmp_path, monkeypatch):
    with _build(mp, tmp_path, monkeypatch) as tf:
        names = _names(tf)
    assert {"files/webvuln/main.py", "files/frontend/config/version.js",
            "files/deploy/run.sh", "patch.sh", "MANIFEST.txt", "SHA256SUMS"} <= names
    assert not any("tests/" in n or "patch_old" in n or "note.md" in n for n in names)


def test_content_is_head_and_lf(mp, tmp_path, monkeypatch):
    # 工作目錄有未 commit 的改動時，包裡仍是 HEAD 的內容
    _write(mp.repo, "APP/webvuln/main.py", b"UNCOMMITTED = 1\n")
    with _build(mp, tmp_path, monkeypatch) as tf:
        top = tf.getmembers()[0].name
        main = tf.extractfile(f"{top}/files/webvuln/main.py").read()
        sums = tf.extractfile(f"{top}/SHA256SUMS").read().decode()
        sh = tf.extractfile(f"{top}/patch.sh").read()
    assert main == b"A = 2\nB = 3\n"
    assert f"{hashlib.sha256(main).hexdigest()}  files/webvuln/main.py" in sums.splitlines()
    assert b"\r" not in sh and sh.startswith(b"#!/usr/bin/env bash\n")


def test_deleted_file_listed(mp, tmp_path, monkeypatch):
    with _build(mp, tmp_path, monkeypatch) as tf:
        top = tf.getmembers()[0].name
        assert tf.extractfile(f"{top}/DELETE.txt").read() == b"webvuln/old_name.py\n"


def test_residual_blocks_package(mp, tmp_path, monkeypatch):
    # 位址用拼的：這支測試會進公開 repo，不要留下一眼看得出網段的字串
    leak = ".".join(["10", "9" + "0", "0", "1"])
    _write(mp.repo, "APP/webvuln/main.py", f'HOST = "{leak}"\n'.encode())
    _git(mp.repo, "commit", "-q", "-am", "leak")
    with pytest.raises(SystemExit):
        _build(mp, tmp_path, monkeypatch)
    assert not list((tmp_path / "out").glob("patch_*.tar.gz"))


@pytest.mark.parametrize("rel", ["/etc/passwd", "../x", "a/../../x", "a\\b", "~/x", "C:/x", ""])
def test_reject_unsafe_paths(mp, rel):
    with pytest.raises(SystemExit):
        mp._reject_unsafe(rel, "test")


def test_base_version_recorded(mp, tmp_path, monkeypatch):
    # patch.sh 靠它擋掉「裝的版本不是這包的起點」
    with _build(mp, tmp_path, monkeypatch) as tf:
        top = tf.getmembers()[0].name
        assert tf.extractfile(f"{top}/BASE_VERSION").read() == b"1.00\n"


def test_prune_moves_old_packages_aside(mp):
    base = mp.repo / "APP" / "patch"
    for n in range(1, 7):
        _write(mp.repo, f"APP/patch/20260101/patch_x_20260101_v1.0{n}.tar.gz", b"x")
        _write(mp.repo, f"APP/patch/20260101/patch_x_20260101_v1.0{n}.sha256", b"y")
    _git(mp.repo, "add", "-A")
    _git(mp.repo, "commit", "-q", "-m", "patches")
    mp._prune_patches(base, keep=5)
    moved = mp.repo / "ready_del" / "patch" / "20260101"
    assert sorted(p.name for p in moved.iterdir()) == ["patch_x_20260101_v1.01.sha256", "patch_x_20260101_v1.01.tar.gz"]
    assert not (base / "20260101" / "patch_x_20260101_v1.01.tar.gz").exists()
    assert (base / "20260101" / "patch_x_20260101_v1.02.tar.gz").exists()


def _manifest_of(tf: tarfile.TarFile) -> str:
    return tf.extractfile(f"{tf.getmembers()[0].name}/MANIFEST.txt").read().decode("utf-8")


def test_manifest_words_are_neutralised(mp, tmp_path, monkeypatch):
    # commit 標題寫進 MANIFEST 之前換成中性字眼；字串用拼的，這支測試自己也會進公開 repo
    host, dept = "2" + "21", "資訊" + "架構部"
    _write(mp.repo, "APP/webvuln/main.py", b"A = 3\n")
    _git(mp.repo, "commit", "-q", "-am", f"在 {host} 實跑，{dept}的筆數")
    with _build(mp, tmp_path, monkeypatch) as tf:
        text = _manifest_of(tf)
    assert host + " " not in text and dept not in text
    assert "測試主機" in text and "某部門" in text


@pytest.mark.parametrize("line", ["# 實測 " + "2" + "21", "# " + "2" + "21 服務", "# " + "資訊" + "維運部",
                                  "# 服務叫 " + "patch" + "web"])
def test_residual_blocks_internal_words(mp, tmp_path, monkeypatch, line):
    _write(mp.repo, "APP/webvuln/main.py", (line + "\n").encode("utf-8"))
    _git(mp.repo, "commit", "-q", "-am", "x")
    with pytest.raises(SystemExit):
        _build(mp, tmp_path, monkeypatch)


def test_residual_scan_covers_manifest_and_patch_sh(mp, tmp_path, monkeypatch):
    # files/ 是乾淨的，髒東西只在寫完 MANIFEST 之後才存在 → 也要擋下
    monkeypatch.setattr(mp, "REBUILD_NOTES", {"1.01": "# " + "資訊" + "架構部"})
    with pytest.raises(SystemExit):
        _build(mp, tmp_path, monkeypatch)
    assert not list((tmp_path / "out").glob("patch_*.tar.gz"))


# ----- patch.sh 裡內嵌的 Python 段落：抽出來實際執行 -----
def _heredoc(sh: str, marker: str) -> str:
    start = sh.index("\n", sh.index(marker)) + 1
    return sh[start:sh.index("\nPYEOF\n", start)]


@pytest.mark.parametrize("auto_mail,summary,version,expect", [
    ({"enabled": False}, 401, "1.01", "要 200"),
    ({"error": "unavailable"}, 200, "1.01", "讀資料庫出錯"),
    ({"enabled": False}, 200, "1.00", "版號"),
])
def test_verify_rejects_bad_service(mp, tmp_path, auto_mail, summary, version, expect):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            code, body = 200, f"window.APP_VERSION = 'V{version}';"
            if self.path == "/api/health":
                body = json.dumps({"status": "ok", "auto_mail": auto_mail})
            elif self.path == "/api/summary":
                code, body = summary, "{}"
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body.encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = tmp_path / "verify.py"
        script.write_text(_heredoc(mp.PATCH_SH, 'cat > "$BACKUP/verify.py"'), encoding="utf-8")
        r = subprocess.run([sys.executable, str(script), "http://127.0.0.1:%d" % srv.server_port,
                            "1.01", "5", "", "1"], capture_output=True, encoding="utf-8",
                           env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
    finally:
        srv.shutdown()
        srv.server_close()
    assert r.returncode == 1 and expect in r.stdout, r.stdout + r.stderr


def test_unit_env_parsing(mp, tmp_path):
    # 一行多組、引號、EnvironmentFile（蓋過 Environment=）、只留 WEBVULN_*
    envfile = tmp_path / "svc.env"
    envfile.write_text('# c\nWEBVULN_DB_URL="sqlite:////from/file.db"\nOTHER=1\n', encoding="utf-8")
    r = subprocess.run([sys.executable, "-", 'WEBVULN_DB_URL=sqlite:////a.db WEBVULN_NO_AUTH=1 "WEBVULN_X=a b" Y=2',
                        f"{envfile} (ignore_errors=no)"],
                       input=_heredoc(mp.PATCH_SH, 'done < <(cd / && "$PY" -').encode("utf-8"),
                       capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert sorted(x for x in r.stdout.decode().split("\0") if x) == [
        "WEBVULN_DB_URL=sqlite:////from/file.db", "WEBVULN_NO_AUTH=1", "WEBVULN_X=a b"]


@pytest.mark.parametrize("needle", [
    "weekly_stop", "give_up_stop", "stop_migration", "db_holders", "restorecon", "patch_rollback_aside_",
    'runuser -u "$DBUSER" -- test -w', "4 * DB_KB", 'BIND="[$BIND]"', "'*.patchnew.*'", "不重套",
])
def test_patch_sh_keeps_safeguards(mp, needle):
    # 這些防線是在測試主機的真 systemd 上演練過的，改寫腳本時不可以不知不覺掉了
    assert needle in mp.PATCH_SH


# ----- rollback.sh 停不下來時的處理：抽出開頭到「還原程式」之前，用假指令實際跑 bash -----
def _bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")      # Windows 上 which("bash") 可能拿到 WSL 的，改找 Git 附的
    for root in (Path(git).resolve().parents if git else []):
        if (root / "bin" / "bash.exe").is_file():
            return str(root / "bin" / "bash.exe")
    return None


def _run_stuck_rollback(mp, tmp_path, *args: str):
    sh = mp.PATCH_SH
    start = sh.index("\n", sh.index("""cat >> "$BACKUP/rollback.sh" <<'RBEOF'""")) + 1
    head = sh[start:sh.index('echo "  2) 還原程式"', start)]
    stubs = """
APP=app BACKUP=bk DB=data/vuln.db DBDIR=data UNIT=svc.service HISTORY=history.log
OLD_VER=1.00 WAS_RUNNING=1 STOP_WAIT=1 WEEKLY_SERVICES= WEEKLY_TIMERS=svc-weekly.timer WEEKLY_ON=svc-weekly.timer
id() { echo 0; }
systemctl() { echo "systemctl $*" >> calls; }
timeout() { shift; "$@"; }
unit_state() { echo failed; }
stop_unit() { return 1; }
weekly_running() { return 1; }
weekly_stop() { return 0; }
weekly_restore() { echo weekly_restore >> calls; }
pids_of_app() { :; }
db_holders() { :; }
"""
    _write(tmp_path, "app/frontend/config/version.js", b"window.APP_VERSION = 'V1.01';\n")
    _write(tmp_path, "bk/app.tar", b"x")
    _write(tmp_path, "bk/db/vuln.db", b"before")
    _write(tmp_path, "data/vuln.db", b"after-upgrade")
    _write(tmp_path, "bk/db.sha256", f"{hashlib.sha256(b'before').hexdigest()}  vuln.db\n".encode())
    _write(tmp_path, "rb.sh", (stubs + head).encode("utf-8"))
    bash = _bash()
    if not bash:
        pytest.skip("這台沒有 bash")
    r = subprocess.run([bash, "rb.sh", *args], cwd=tmp_path, capture_output=True, encoding="utf-8",
                       errors="replace", timeout=60)
    calls = (tmp_path / "calls").read_text(encoding="utf-8") if (tmp_path / "calls").exists() else ""
    return r, calls


def test_auto_rollback_leaves_stuck_service_stopped(mp, tmp_path):
    # 自動退回時停不下來：不可以把剛剛驗證失敗的新版和週報排程開回來
    r, calls = _run_stuck_rollback(mp, tmp_path, "auto")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "start" not in calls and "weekly_restore" not in calls, calls
    assert "還沒有改任何東西" not in r.stdout
    assert "V1.01" in r.stdout and hashlib.sha256(b"after-upgrade").hexdigest() in r.stdout
    assert "sudo bash bk/rollback.sh" in r.stdout


def test_manual_rollback_reopens_stuck_service(mp, tmp_path):
    r, calls = _run_stuck_rollback(mp, tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "systemctl start svc.service" in calls and "weekly_restore" in calls, calls
    assert "還沒有改任何東西" in r.stdout


def test_stop_wait_longer_than_systemd_default(mp):
    # systemd 預設 90 秒才強制收掉卡住的服務；等得比它短會把本來停得掉的判成失敗
    assert int(re.search(r"^STOP_WAIT=(\d+)", mp.PATCH_SH, re.M).group(1)) > 90


@pytest.mark.parametrize("me,ok", [
    ({"authenticated": False, "open_write": False}, True),    # 已開登入：401 是正常的
    ({"authenticated": False, "open_write": True}, False),    # 免登入卻回 401：有問題
    (None, False),                                            # 問不到 /api/me：不放行
])
def test_verify_login_mode_accepts_401_only_when_login_required(mp, tmp_path, me, ok):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            code, body = 200, "window.APP_VERSION = 'V1.01';"
            if self.path == "/api/health":
                body = json.dumps({"status": "ok", "auto_mail": {"enabled": False}})
            elif self.path == "/api/summary":
                code, body = 401, "{}"
            elif self.path == "/api/me":
                code, body = (200, json.dumps(me)) if me else (500, "x")
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body.encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = tmp_path / "verify.py"
        script.write_text(_heredoc(mp.PATCH_SH, 'cat > "$BACKUP/verify.py"'), encoding="utf-8")
        # pid 用本測試程序：非 Linux 沒有 /proc 時「持續在跑」那關不在本測試範圍
        r = subprocess.run([sys.executable, str(script), "http://127.0.0.1:%d" % srv.server_port,
                            "1.01", "5", "", "1"], capture_output=True, encoding="utf-8",
                           env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
    finally:
        srv.shutdown()
        srv.server_close()
    if ok:
        assert "已開登入" in r.stdout and "要 200" not in r.stdout, r.stdout + r.stderr
    else:
        assert r.returncode == 1 and "要 200" in r.stdout, r.stdout + r.stderr


def test_patch_sh_reads_db_with_new_code_after_upgrade(mp):
    assert "query.summary(s)" in mp.PATCH_SH


def test_two_bases_one_package(mp, tmp_path, monkeypatch):
    # 同一包給兩個舊版本：版號都記下來，兩邊改過的檔都要收
    first = mp.base
    _write(mp.repo, "APP/frontend/config/version.js", b"window.APP_VERSION = 'V1.02';\n")
    _write(mp.repo, "APP/webvuln/extra.py", b"C = 1\n")
    _git(mp.repo, "add", "-A")
    _git(mp.repo, "commit", "-q", "-m", "third")
    out = tmp_path / "two"
    monkeypatch.setattr(sys, "argv", ["make_patch.py", "HEAD~1", str(out), "--also-base=" + first])
    mp.main()
    (tgz,) = out.glob("patch_*.tar.gz")
    with tarfile.open(tgz) as tf:
        top = tf.getmembers()[0].name
        assert tf.extractfile(f"{top}/BASE_VERSION").read() == b"1.01\n1.00\n"
        assert {"files/webvuln/extra.py", "files/webvuln/main.py", "files/deploy/run.sh"} <= _names(tf)
        assert "webvuln/old_name.py" in tf.extractfile(f"{top}/DELETE.txt").read().decode()


@pytest.mark.parametrize("installed,ok", [("3.004", True), ("3.005", True), ("3.003", False), ("3.00", False), ("", False)])
def test_patch_sh_accepts_only_listed_bases(mp, tmp_path, installed, ok):
    bash = _bash()
    if not bash:
        pytest.skip("沒有 bash")
    sh = mp.PATCH_SH
    block = sh[sh.index('BASE_VERS="$('):sh.index("# DELETE.txt 整份先檢查")]
    (tmp_path / "BASE_VERSION").write_bytes(b"3.004\n3.005\n")
    script = f'HERE=.; OLD_VER="{installed}"; NEW_VER=3.006\n{block}\necho PASSED\n'
    (tmp_path / "check.sh").write_bytes(script.encode("utf-8"))
    r = subprocess.run([bash, "check.sh"], cwd=tmp_path, capture_output=True, encoding="utf-8", errors="replace")
    assert ("PASSED" in r.stdout) is ok, r.stdout + r.stderr
    if not ok:
        assert "V3.004 或 V3.005" in r.stdout
