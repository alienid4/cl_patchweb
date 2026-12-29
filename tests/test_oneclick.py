"""一鍵重裝 oneclick.sh：認得正確的服務、停了才碰資料、資料庫線上備份、舊程式可退回、任何中斷都不啟動半套。

在私有命名空間（unshare -r -m）跑真的 oneclick.sh 與 install-service.sh：/etc/systemd/system、/opt、
/etc/passwd 都換成暫存資料夾裡的東西；systemctl 等是假的（看服務名），install.sh 是不連網的替身。
碰不到任何真的服務。需要 Linux。
"""
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]


def _can_unshare():
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    return subprocess.run(["unshare", "-r", "-m", "true"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _can_unshare(), reason="oneclick.sh 測試要在 Linux 的私有命名空間跑（unshare -r -m）")

SYSTEMCTL = r'''#!/bin/bash
: "${FAKE:?}"
echo "systemctl $*" >> "$FAKE/log"
cmd=$1; shift
val=0; prop=; unit=; quiet=0
while [ $# -gt 0 ]; do case $1 in -p) prop=$2; shift;; --value) val=1;; --quiet) quiet=1;; --*) ;; *) unit=${1%.service};; esac; shift; done
U=/etc/systemd/system/$unit.service
case $cmd in
  show)
    if [ "$prop" = MainPID ]; then v=$(cat "$FAKE/$unit.pid" 2>/dev/null || echo 0)
    else v=$(grep "^$prop=" "$U" 2>/dev/null | cut -d= -f2- | tr '\n' ' '); v=${v% }; fi
    [ $val = 1 ] && { echo "$v"; exit 0; }
    echo "$prop=$v" ;;
  stop)
    [ -z "$FAKE_STOP_FAILS" ] || exit 1
    if [ -f "$FAKE/$unit.pid" ]; then
      p=$(cat "$FAKE/$unit.pid"); kill -9 $p 2>/dev/null; while [ -e /proc/$p/fd/0 ]; do sleep 0.1; done
      rm -f "${FAKE:?}/${unit:?}.pid"
    fi
    rm -f "${FAKE:?}/active.${unit:?}" ;;
  start|restart) touch "$FAKE/active.$unit" ;;
  enable) touch "$FAKE/enabled.$unit" ;;
  disable) rm -f "${FAKE:?}/enabled.${unit:?}" ;;
  is-enabled) [ -f "$FAKE/enabled.$unit" ] ;;
  is-active)
    if [ -f "$FAKE/active.$unit" ] || [ -f "$FAKE/$unit.pid" ]; then s=active; else s=inactive; fi
    [ $quiet = 1 ] || echo $s; [ $s = active ] ;;
esac
'''

# 服務替身：開著資料庫、有一筆資料只在 WAL 裡；被砍掉後 -wal 會留著
HOLDER = r'''
import sqlite3, sys, time
c = sqlite3.connect(sys.argv[1])
c.execute("PRAGMA journal_mode=WAL")
c.execute("PRAGMA wal_autocheckpoint=0")
c.execute("CREATE TABLE IF NOT EXISTS t(x)")
c.execute("INSERT INTO t VALUES('in_main')")
c.commit()
c.execute("PRAGMA wal_checkpoint(FULL)")
c.execute("INSERT INTO t VALUES('only_in_wal')")
c.commit()
print("ready", flush=True)
time.sleep(60)
'''

INSTALL_STUB = r'''echo install >> "$FAKE/log"
stat -c '%i %z' data/uploads/proof.txt > "$FAKE/attachment_at_install" 2>/dev/null
[ -z "${FAKE_INSTALL_SLOW:-}" ] || sleep 5
[ -z "${FAKE_INSTALL_FAILS:-}" ] || exit 1
mkdir -p .venv/bin; printf '#!/bin/sh\n# new venv\nexit 0\n' > .venv/bin/python; chmod 755 .venv/bin/python
'''


def _script(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode())
    path.chmod(0o755)


class _Box:
    DEST = "/opt/patchweb/src"                                      # 命名空間裡看到的路徑

    def __init__(self, root: Path):
        self.root, self.fake, self.opt, self.units = root, root / "fake", root / "opt", root / "units"
        self.src = root / "extract"
        self.dest = self.opt / "patchweb" / "src"                   # 同一個東西在外面的路徑
        self.db = self.dest / "data" / "vuln.db"
        self.attachment = self.dest / "data" / "uploads" / "proof.txt"
        self.units.mkdir(parents=True)
        bin_ = self.fake / "bin"
        _script(bin_ / "systemctl", SYSTEMCTL)
        _script(bin_ / "curl", '#!/bin/sh\ncase "$*" in *http_code*) echo -n 200;; *) echo \'{"ok":true}\';; esac\n')
        _script(bin_ / "systemd-run", "#!/bin/sh\necho ok\n")
        _script(bin_ / "runuser", "#!/bin/sh\nexit 0\n")
        _script(bin_ / "pgrep", "#!/bin/sh\nexit 1\n")
        _script(bin_ / "useradd", '#!/bin/sh\necho "useradd $*" >> "$FAKE/log"\n')
        _script(bin_ / "ps", '#!/bin/sh\ncat "$FAKE/ps_user"\n')
        # 測試用帳號都對到命名空間裡唯一的 uid 0，chown／chgrp／id 就能用真的
        extra = ["webvuln", "patchweb"]
        (self.fake / "passwd").write_text(Path("/etc/passwd").read_text() + "".join(f"{u}:x:0:0::/:/bin/sh\n" for u in extra))
        (self.fake / "group").write_text(Path("/etc/group").read_text() + "".join(f"{u}:x:0:\n" for u in extra))
        (self.fake / "ps_user").write_text("webvuln\n")
        (self.fake / "log").write_text("")
        shutil.copytree(APP / "webvuln", self.src / "webvuln", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("oneclick.sh", "install-service.sh"):
            _script(self.src / "deploy" / name, (APP / "deploy" / name).read_text(encoding="utf-8"))
        _script(self.src / "deploy" / "install.sh", INSTALL_STUB)
        self.attachment.parent.mkdir(parents=True)
        self.attachment.write_text("proof")
        (self.dest / "old_program.py").write_text("old")
        _script(self.dest / ".venv" / "bin" / "python", "#!/bin/sh\n# old venv\n")

    def unit(self, name="webvuln", user="webvuln", workdir=None, db=None, env=""):
        db = db or f"{self.DEST}/data/vuln.db"
        (self.units / f"{name}.service").write_text(
            f"[Service]\nUser={user}\nWorkingDirectory={workdir or self.DEST}\n"
            f"Environment=WEBVULN_DB_URL=sqlite:///{db}\n{env}ExecStart=python -m uvicorn webvuln.main:app\n")
        (self.fake / f"enabled.{name}").touch()
        (self.fake / "ps_user").write_text(user + "\n")

    def sh(self, body: str, **extra):
        env = {"PATH": f"{self.fake}/bin:{os.environ['PATH']}", "FAKE": str(self.fake), "DEST": self.DEST,
               "PYTHON": sys.executable, "OPEN_FIREWALL": "0", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
               **extra}
        q = lambda p: shlex.quote(str(p))
        prelude = (f"mount --bind {q(self.opt)} /opt && mount --bind {q(self.units)} /etc/systemd/system && "
                   f"mount --bind {q(self.fake / 'passwd')} /etc/passwd && "
                   f"mount --bind {q(self.fake / 'group')} /etc/group || exit 97\n")
        r = subprocess.run(["unshare", "-r", "-m", "bash", "-c", prelude + body], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode != 97, r.stderr
        r.out = r.stdout + r.stderr
        return r

    def run(self, serve=None, manual=False, cwd=None, **extra):
        """serve＝先起一個持有資料庫的服務（unit 名）；manual＝它不歸 systemd 管。"""
        body = f"cd {shlex.quote(cwd or '/')}\n"
        if serve:
            ready = shlex.quote(str(self.fake / "ready"))
            body += (f"( cd {self.DEST} && exec {shlex.quote(sys.executable)} -c {shlex.quote(HOLDER)} "
                     f"{self.DEST}/data/vuln.db -m uvicorn webvuln.main:app > {ready} 2>&1 ) &\nH=$!\n"
                     f"for i in $(seq 100); do grep -q ready {ready} 2>/dev/null && break; sleep 0.1; done\n")
            if not manual:
                body += f'echo $H > "$FAKE/{serve}.pid"\n'
        body += f"bash {shlex.quote(str(self.src / 'deploy' / 'oneclick.sh'))} 2>&1; rc=$?\n"
        if serve:
            (self.fake / "alive").unlink(missing_ok=True)
            body += 'kill -0 $H 2>/dev/null && touch "$FAKE/alive"; kill -9 $H 2>/dev/null\n'
        return self.sh(body + "exit $rc", **extra)

    def log(self):
        return (self.fake / "log").read_text().splitlines()

    def backups(self):
        root = self.opt / "patchweb" / "reinstall-backup"
        return sorted(root.iterdir()) if root.exists() else []

    def backup(self) -> Path:
        [bk] = self.backups()
        return bk

    def assert_untouched(self):
        assert (self.dest / "old_program.py").exists()
        assert "old venv" in (self.dest / ".venv" / "bin" / "python").read_text()
        assert "install" not in self.log() and not self.backups()

    def assert_not_started(self, svc="webvuln"):
        starts = [ln for ln in self.log() if ln.startswith(("systemctl start", "systemctl restart", "systemctl enable"))]
        assert not starts, starts
        assert not (self.fake / f"active.{svc}").exists()

    def paste(self, text: str):
        """照 RESTORE.txt 一行一行貼，回傳各行結束碼。"""
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        return [self.sh(ln).returncode for ln in lines]


@pytest.fixture
def box(tmp_path):
    return _Box(tmp_path)


def _rows(db: Path):
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return {r[0] for r in c.execute("SELECT x FROM t")}


def _make_db(db: Path):
    with closing(sqlite3.connect(db)) as c:
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES('in_main')")
        c.commit()


def test_success_stops_first_backs_up_online_and_keeps_old_program(box):
    box.unit()
    stat = f"stat -c '%i %z' {box.DEST}/data/uploads/proof.txt"
    before = box.sh(stat).stdout
    r = box.run(serve="webvuln")
    assert r.returncode == 0, r.out
    log = box.log()
    assert log.index("systemctl stop webvuln") < log.index("install") < log.index("systemctl restart webvuln"), log
    bk = box.backup()
    assert f"/opt/patchweb/reinstall-backup/{bk.name}/data/vuln.db" in r.out
    assert _rows(bk / "data" / "vuln.db") == {"in_main", "only_in_wal"}
    assert not (bk / "data" / "vuln.db-wal").exists() and ".bak-" not in str(bk)
    assert (bk / "data" / "uploads" / "proof.txt").read_text() == "proof"
    assert (bk / "program" / "old_program.py").exists()
    assert "old venv" in (bk / "program" / ".venv" / "bin" / "python").read_text()
    # data/ 原地不動、沒有被拷回蓋過（在 install.sh 那一刻比；之後 install-service.sh 的 chown 會改 ctime）
    assert before and (box.fake / "attachment_at_install").read_text() == before
    assert not (box.dest / "old_program.py").exists() and (box.dest / "webvuln" / "dbbackup.py").exists()


def test_first_install_without_anything(box):
    shutil.rmtree(box.dest)
    r = box.run()
    assert r.returncode == 0, r.out
    assert not box.backups() and (box.units / "webvuln.service").exists()


# ── H1：服務名 ──
def test_single_matching_unit_is_adopted_with_its_account(box):
    box.unit("patchweb", user="patchweb")
    _make_db(box.db)
    r = box.run(serve="patchweb")
    assert r.returncode == 0, r.out
    assert "patchweb" in r.out and not (box.units / "webvuln.service").exists()
    assert "User=patchweb" in (box.units / "patchweb.service").read_text()           # M3
    assert "systemctl is-active --quiet webvuln" not in box.log()                    # M2
    assert "systemctl restart webvuln" not in r.out and "journalctl -u webvuln " not in r.out
    assert "systemctl restart patchweb" in r.out


def test_wrong_service_name_is_refused_twice(box):
    box.unit("patchweb", user="patchweb")
    _make_db(box.db)
    for _attempt in range(2):
        r = box.run(SVC="webvuln")
        assert r.returncode != 0 and "SVC=patchweb" in r.out, r.out
        assert "別名的服務" not in r.out
        box.assert_untouched()
        box.sh("systemctl stop patchweb")                            # 使用者自己停掉再重跑
    assert not (box.units / "webvuln.service").exists()


def test_git_work_tree_is_refused_twice(box):
    """221 的佈局：DEST 是 git 工作區、程式在 APP/、資料庫在 ../data。"""
    (box.dest / ".git").mkdir()
    (box.dest / "APP").mkdir()
    box.unit("patchweb", user="patchweb", workdir=f"{box.DEST}/APP", db="/opt/patchweb/data/vuln.db")
    for _attempt in range(2):
        r = box.run()
        assert r.returncode != 0 and ".git" in r.out, r.out
        assert (box.dest / ".git").is_dir() and (box.dest / "APP").is_dir()
        box.assert_untouched()
        box.sh("systemctl stop patchweb")
    assert not (box.units / "webvuln.service").exists()


def test_two_matching_units_are_refused(box):
    box.unit("patchweb")
    box.unit("webvuln")
    r = box.run()
    assert r.returncode != 0 and "patchweb" in r.out, r.out
    box.assert_untouched()


def test_unit_in_subdirectory_is_refused(box):
    box.unit(workdir=f"{box.DEST}/APP")
    r = box.run()
    assert r.returncode != 0, r.out
    box.assert_untouched()


def test_database_outside_default_location_is_refused_on_old_systemd_too(box):
    box.unit(db="/opt/custom/vuln.db")
    real = (box.fake / "bin" / "systemctl").read_text()              # 舊版 systemd：show 不認得 --value
    _script(box.fake / "bin" / "systemctl", real.replace(
        "cmd=$1; shift", 'case "$*" in *Environment*--value*) exit 1;; esac\ncmd=$1; shift'))
    r = box.run()
    assert r.returncode != 0 and "/opt/custom/vuln.db" in r.out, r.out
    box.assert_untouched()


# ── 停服務、佔用、備份失敗 ──
def test_stop_failure_aborts_before_touching_anything(box):
    box.unit()
    r = box.run(serve="webvuln", FAKE_STOP_FAILS="1")
    assert r.returncode != 0, r.out
    box.assert_untouched()


def test_process_still_holding_database_aborts(box):
    box.unit()
    r = box.run(serve="webvuln", manual=True)
    assert r.returncode != 0 and "PID " in r.out, r.out
    box.assert_untouched()
    assert (box.fake / "alive").exists()                             # 不代替使用者砍行程


def test_backup_failure_aborts_with_old_program_intact(box):
    box.unit()
    box.db.write_bytes(b"not a database" * 200)
    r = box.run()
    assert r.returncode != 0 and "systemctl start webvuln" in r.out, r.out
    assert (box.dest / "old_program.py").exists() and "install" not in box.log()
    box.assert_not_started()


# ── M1／M4／L3：失敗與中斷之後能照 RESTORE.txt 退回 ──
def _assert_restore_works(box, svc="webvuln"):
    bk = box.backup()
    text = (bk / "RESTORE.txt").read_text()
    old_bak = box.db.parent / "vuln.db.bak-20260101_000000"
    old_bak.write_text("keep")
    with closing(sqlite3.connect(box.db)) as c:                      # 現場資料又變了
        c.execute("DELETE FROM t")
        c.commit()
    codes = box.paste(text)
    assert codes and set(codes) == {0}, (codes, text)
    assert (box.dest / "old_program.py").exists() and "old venv" in (box.dest / ".venv/bin/python").read_text()
    assert "in_main" in _rows(box.db) and old_bak.read_text() == "keep"
    assert (box.fake / f"enabled.{svc}").exists()
    # 整份再貼一次：不可覆蓋現場
    with closing(sqlite3.connect(box.db)) as c:
        c.execute("INSERT INTO t VALUES('after_restore')")
        c.commit()
    box.paste(text)
    assert "after_restore" in _rows(box.db) and (box.dest / "old_program.py").exists()


def test_install_failure_keeps_unit_disabled_and_restore_works(box):
    box.unit("patchweb", user="patchweb")
    _make_db(box.db)
    r = box.run(FAKE_INSTALL_FAILS="1")
    assert r.returncode != 0 and "RESTORE.txt" in r.out, r.out
    box.assert_not_started("patchweb")
    assert not (box.fake / "enabled.patchweb").exists()              # 重開機不會啟動半套
    assert "chown patchweb:" in (box.backup() / "RESTORE.txt").read_text()
    _assert_restore_works(box, "patchweb")


def _signal_during_install(box, sig):
    script = shlex.quote(str(box.src / "deploy" / "oneclick.sh"))
    return box.sh(f'set -m\nbash {script} > "$FAKE/out" 2>&1 & P=$!\nset +m\n'
                  'for i in $(seq 100); do grep -qx install "$FAKE/log" && break; sleep 0.1; done; sleep 0.3\n'
                  f"kill -{sig} -- -$P; wait $P", FAKE_INSTALL_SLOW="1")


@pytest.mark.parametrize("sig,code", [("INT", 130), ("HUP", 129), ("TERM", 143)])
def test_signal_during_install_aborts_cleanly(box, sig, code):
    box.unit()
    _make_db(box.db)
    r = _signal_during_install(box, sig)
    out = (box.fake / "out").read_text()
    assert r.returncode == code, (r.returncode, out)
    assert "重裝中止" in out
    box.assert_not_started()
    assert not (box.fake / "enabled.webvuln").exists()
    _assert_restore_works(box)


def test_kill_9_still_leaves_restore_file(box):
    box.unit()
    _make_db(box.db)
    _signal_during_install(box, "KILL")
    assert not (box.fake / "enabled.webvuln").exists()
    _assert_restore_works(box)


# ── L1／L2／L4 ──
def test_relative_paths_are_made_absolute(box):
    box.unit()
    _make_db(box.db)
    r = box.run(cwd="/opt", DEST="patchweb/src")
    assert r.returncode == 0, r.out
    assert f"/opt/patchweb/reinstall-backup/{box.backup().name}/data/vuln.db" in r.out


def test_backup_root_inside_dest_via_dotdot_is_refused(box):
    box.unit()
    r = box.run(BACKUP_ROOT=f"{box.DEST}/../src/bk")
    assert r.returncode != 0, r.out
    box.assert_untouched()


@pytest.mark.parametrize("fails", ["", "1"])
def test_weekly_timer_is_stopped_and_restored(box, fails):
    box.unit()
    _make_db(box.db)
    (box.fake / "active.webvuln-weekly.timer").touch()
    r = box.run(FAKE_INSTALL_FAILS=fails)
    log = box.log()
    assert log.index("systemctl stop webvuln-weekly.timer") < log.index("install")
    if fails:
        assert "systemctl start webvuln-weekly.timer" not in log
        assert "systemctl start webvuln-weekly.timer" in (box.backup() / "RESTORE.txt").read_text()
    else:
        assert r.returncode == 0, r.out
        assert (box.fake / "active.webvuln-weekly.timer").exists()


def test_no_timer_means_no_timer_command(box):
    box.unit()
    _make_db(box.db)
    assert box.run().returncode == 0
    assert not [ln for ln in box.log()
                if ln.startswith(("systemctl stop webvuln-weekly", "systemctl start webvuln-weekly"))]


def test_uploads_symlink_and_external_upload_dir_are_backed_up(box):
    shutil.rmtree(box.attachment.parent)
    for d, name in (("linked", "a.txt"), ("external", "b.txt")):
        (box.opt / d).mkdir()
        (box.opt / d / name).write_text(name)
    os.symlink("/opt/linked", box.dest / "data" / "uploads")
    box.unit(env="Environment=WEBVULN_UPLOAD_DIR=/opt/external\n")
    _make_db(box.db)
    r = box.run()
    assert r.returncode == 0, r.out
    bk = box.backup()
    assert not (bk / "data" / "uploads").is_symlink()
    assert (bk / "data" / "uploads" / "a.txt").read_text() == "a.txt"
    assert (bk / "upload_dir" / "b.txt").read_text() == "b.txt"
    assert "符號連結" in r.out and "WEBVULN_UPLOAD_DIR" in r.out
