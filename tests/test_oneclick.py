"""一鍵安裝 oneclick.sh：只做全新機器的首次安裝；看到任何既有安裝就在動手前拒絕。

在私有命名空間（unshare：使用者＋掛載＋行程）跑真的 oneclick.sh 與 install-service.sh：systemd 的
unit 資料夾、/opt、/etc/passwd 都換成暫存資料夾裡的東西；systemctl 等是假的，install.sh 是不連網的替身。
看不到、也碰不到任何真的服務。需要 Linux。
"""
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
UNSHARE = ["unshare", "-r", "-m", "-p", "-f", "--mount-proc"]


def _can_unshare():
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    return subprocess.run([*UNSHARE, "true"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _can_unshare(), reason="oneclick.sh 測試要在 Linux 的私有命名空間跑（unshare）")

# 比照真的 systemd：對不存在的 unit 做 stop／enable 等回非 0；show -p LoadState 回 not-found
SYSTEMCTL = r'''#!/bin/bash
: "${FAKE:?}"
# 載入清單 $FAKE/loaded.<名> 只在 daemon-reload 時照磁碟刷新；執行狀態另外記（active.／failed.）
echo "systemctl $*" >> "$FAKE/log"
cmd=$1; shift
val=0; props=; unit=; quiet=0; now=0
while [ $# -gt 0 ]; do case $1 in -p) props="$props $2"; shift;; --value) val=1;; --quiet) quiet=1;; --now) now=1;; --) ;; --*) ;; *) unit=${1%.service};; esac; shift; done
case $unit in *.timer) file=$unit ;; *) file=$unit.service ;; esac
U=/etc/systemd/system/$file
[ -f "$U" ] || U=/usr/lib/systemd/system/$file
loaded() { [ -f "$FAKE/loaded.$unit" ]; }
active() { if [ -f "$FAKE/active.$unit" ]; then echo active; elif [ -f "$FAKE/failed.$unit" ]; then echo failed; else echo inactive; fi; }
known() { loaded || [ -f "$U" ] || [ -f "$FAKE/active.$unit" ] || [ -f "$FAKE/failed.$unit" ]; }
case $cmd in
  daemon-reload)
    rm -f "${FAKE:?}"/loaded.*
    for d in /etc/systemd/system /run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system; do
      for f in "$d"/*.service "$d"/*.timer; do [ -f "$f" ] || continue; n=${f##*/}; touch "$FAKE/loaded.${n%.service}"; done
    done ;;
  show)
    [ -z "$FAKE_SHOW_FAILS" ] || { echo "Failed to connect to bus" >&2; exit 1; }
    for prop in $props; do
      case $prop in
        LoadState) v=not-found; loaded && v=loaded ;;
        ActiveState) v=$(active) ;;
        MainPID) v=0 ;;
        *) v=$(grep "^$prop=" "$U" 2>/dev/null | cut -d= -f2- | tr '\n' ' '); v=${v% } ;;
      esac
      if [ $val = 1 ]; then echo "$v"; else echo "$prop=$v"; fi
    done ;;
  reset-failed)
    loaded || [ -f "$FAKE/failed.$unit" ] || { echo "Failed to reset failed state of unit $file: Unit $file not loaded." >&2; exit 1; }
    rm -f "${FAKE:?}/failed.${unit:?}" ;;
  stop|start|restart|enable|disable)
    known || { echo "Unit $file not loaded." >&2; exit 5; }
    case $cmd in
      stop) rm -f "${FAKE:?}/active.${unit:?}" ;;
      start|restart) if [ -n "$FAKE_CRASH" ]; then touch "$FAKE/failed.$unit"; else touch "$FAKE/active.$unit"; fi ;;
      enable) touch "$FAKE/enabled.$unit" ;;
      disable)
        [ -z "$FAKE_DISABLE_FAILS" ] || { echo "Failed to disable unit: Connection timed out" >&2; exit 1; }
        rm -f "${FAKE:?}/enabled.${unit:?}"
        if [ $now = 1 ]; then
          rm -f "${FAKE:?}/active.${unit:?}"
          [ -f "$FAKE/failed.$unit" ] || rm -f "${FAKE:?}/loaded.${unit:?}"
        fi ;;
    esac ;;
  is-enabled) [ -f "$FAKE/enabled.$unit" ] ;;
  is-active) s=$(active); [ $quiet = 1 ] || echo $s; [ $s = active ] ;;
esac
'''

INSTALL_STUB = r'''echo install >> "$FAKE/log"
[ -z "${FAKE_INSTALL_SLOW:-}" ] || sleep 5
[ -z "${FAKE_INSTALL_FAILS:-}" ] || exit 1
mkdir -p .venv/bin data; printf '#!/bin/sh\nexit 0\n' > .venv/bin/python; chmod 755 .venv/bin/python
'''

CHANGING = ("systemctl stop", "systemctl start", "systemctl restart", "systemctl enable", "systemctl disable",
            "systemctl daemon-reload", "install", "useradd")


def _script(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode())
    path.chmod(0o755)


# 掛載點不存在時：最近的既有上層蓋暫存檔案系統，把原本的項目接回去，再建出缺的目錄（只影響這個命名空間）
OVER = r'''over() {
  if [ ! -d "$2" ]; then
    p="$2"; while [ ! -d "$p" ]; do p="${p%/*}"; done
    o="$(mktemp -d "${FAKE:?}/orig.XXXXXX")" && mount --rbind "$p" "$o" && mount -t tmpfs none "$p" || return 1
    for e in "$o"/* "$o"/.[!.]*; do
      [ -e "$e" ] || [ -L "$e" ] || continue
      ln -s "$e" "$p/${e##*/}" || return 1
    done
    mkdir -p "$2" || return 1
  fi
  mount --bind "$1" "$2"
}
'''


class _Box:
    DEST = "/opt/patchweb/src"                                      # 命名空間裡看到的路徑

    def __init__(self, root: Path):
        self.root, self.fake, self.opt = root, root / "fake", root / "opt"
        self.units, self.libunits = root / "units", root / "libunits"
        self.rununits, self.localunits = root / "rununits", root / "localunits"
        self.src = root / "extract"
        self.dest = self.opt / "patchweb" / "src"                   # 同一個東西在外面的路徑
        for d in (self.opt, self.units, self.libunits, self.rununits, self.localunits):
            d.mkdir(parents=True)
        bin_ = self.fake / "bin"
        _script(bin_ / "systemctl", SYSTEMCTL)
        # grep 出錯的情境：只讓「檢查 unit 檔內容」那次回 2
        _script(bin_ / "grep", '#!/bin/bash\nif [ -n "$FAKE_GREP_FAILS" ]; then case "${!#}" in /etc/systemd/*) exit 2;; esac; fi\n'
                               'exec /usr/bin/grep "$@"\n')
        _script(bin_ / "curl", '#!/bin/sh\n[ -z "$FAKE_UNHEALTHY" ] || exit 7\n[ -z "$FAKE_SLOW_HEALTH" ] || /bin/sleep 8\n'
                               'case "$*" in *http_code*) echo -n 200;; *) echo \'{"ok":true}\';; esac\n')
        _script(bin_ / "systemd-run", "#!/bin/sh\necho ok\n")
        _script(bin_ / "runuser", "#!/bin/sh\nexit 0\n")
        _script(bin_ / "pgrep", "#!/bin/sh\nexit 1\n")
        _script(bin_ / "sleep", '#!/bin/sh\n[ -n "$FAKE_UNHEALTHY" ] && exit 0\nexec /bin/sleep "$@"\n')
        _script(bin_ / "useradd", '#!/bin/sh\necho "useradd $*" >> "$FAKE/log"\n')
        _script(bin_ / "ps", "#!/bin/sh\necho webvuln\n")
        # 服務帳號對到命名空間裡唯一的 uid 0，chown／chgrp／id 就能用真的
        (self.fake / "passwd").write_text(Path("/etc/passwd").read_text() + "webvuln:x:0:0::/:/bin/sh\n")
        (self.fake / "group").write_text(Path("/etc/group").read_text() + "webvuln:x:0:\n")
        (self.fake / "log").write_text("")
        shutil.copytree(APP / "webvuln", self.src / "webvuln", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("oneclick.sh", "install-service.sh"):
            _script(self.src / "deploy" / name, (APP / "deploy" / name).read_text(encoding="utf-8"))
        _script(self.src / "deploy" / "install.sh", INSTALL_STUB)

    def put(self, rel: str, text: str = "x"):
        """在 /opt/patchweb/ 底下放一個檔（rel 以 src/ 開頭就是在安裝位置裡）。"""
        p = self.opt / "patchweb" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def unit(self, name="webvuln", body=None, where=None, loaded=True):
        body = body or (f"[Service]\nUser=webvuln\nWorkingDirectory={self.DEST}\n"
                        "ExecStart=python -m uvicorn webvuln.main:app\n")
        file = name if name.endswith(".timer") else f"{name}.service"
        ((where or self.units) / file).write_text(body)
        if loaded:
            (self.fake / f"loaded.{name}").touch()

    def sh(self, body: str, **extra):
        env = {"PATH": f"{self.fake}/bin:{os.environ['PATH']}", "FAKE": str(self.fake), "DEST": self.DEST,
               "PYTHON": sys.executable, "OPEN_FIREWALL": "0", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
               **extra}
        q = lambda p: shlex.quote(str(p))
        prelude = OVER + (f"mount --bind {q(self.opt)} /opt && mount --bind {q(self.units)} /etc/systemd/system && "
                   f"mount --bind {q(self.libunits)} /usr/lib/systemd/system && "
                   f"over {q(self.rununits)} /run/systemd/system && over {q(self.localunits)} /usr/local/lib/systemd/system && "
                   f"mount --bind {q(self.fake / 'passwd')} /etc/passwd && "
                   f"mount --bind {q(self.fake / 'group')} /etc/group || exit 97\n")
        r = subprocess.run([*UNSHARE, "bash", "-c", prelude + body], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode != 97, r.stderr
        r.out = r.stdout + r.stderr
        return r

    def run(self, cwd="/", script=None, before="", **extra):
        script = script or str(self.src / "deploy" / "oneclick.sh")
        return self.sh(f"cd {shlex.quote(cwd)}\n{before}bash {shlex.quote(script)} 2>&1", **extra)

    def log(self):
        return (self.fake / "log").read_text().splitlines()

    def tree(self):
        """安裝位置與 unit 資料夾的完整快照（含內容、權限、修改與狀態時間）。"""
        out = {}
        for root in (self.opt, self.units, self.libunits, self.rununits, self.localunits, self.src):
            for p in [root, *sorted(root.rglob("*"))]:
                if "__pycache__" in p.parts:
                    continue
                s = os.lstat(p)
                data = p.read_bytes() if p.is_file() and not p.is_symlink() else b""
                out[str(p)] = (s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns, data)
        return out


@pytest.fixture
def box(tmp_path):
    return _Box(tmp_path)


def _assert_refused(box, r, before):
    assert r.returncode != 0, r.out
    assert "沒有停任何服務、沒有動任何檔案" in r.out and "patch" in r.out, r.out
    assert "✅" not in r.out
    changed = [ln for ln in box.log() if ln.startswith(CHANGING)]
    assert not changed, changed
    assert box.tree() == before


def _unit_envfile(b):
    b.opt.joinpath("custom").mkdir()
    b.opt.joinpath("custom/env").write_text("WEBVULN_DB_URL=sqlite:////opt/custom/vuln.db\n")
    b.unit(body=f"[Service]\nWorkingDirectory={b.DEST}\nEnvironmentFile=/opt/custom/env\n"
                "ExecStart=python -m uvicorn webvuln.main:app\n")


def _dropin(b):
    d = b.units / "other.service.d"
    d.mkdir()
    (d / "override.conf").write_text(f"[Service]\nWorkingDirectory={b.DEST}\n")


def _dest_is_file(b):
    b.put("src", "not a directory")


def _link(b, rel, target):
    p = b.opt / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, p)


def _link_empty(b):
    (b.opt / "empty").mkdir()
    _link(b, "patchweb/src", "/opt/empty")


def _link_parent(b):
    (b.opt / "real").mkdir()
    _link(b, "patchweb", "/opt/real")


def _timer_only(b, name):
    b.unit(name, body="[Timer]\nOnCalendar=Mon *-*-* 08:00:00\n")


def _state_only(b, kind, name):
    """unit 檔已移走並 daemon-reload（not-found），但服務還在跑或停在 failed。"""
    (b.fake / f"{kind}.{name}").touch()


EXISTING = {
    "資料庫": lambda b: b.put("src/data/vuln.db"),
    "只有 data 目錄": lambda b: (b.dest / "data").mkdir(parents=True),
    "只有程式": lambda b: b.put("src/webvuln/__init__.py"),
    "只有 venv": lambda b: b.put("src/.venv/pyvenv.cfg"),
    "殘留隱藏檔": lambda b: b.put("src/.leftover"),
    "git 工作區": lambda b: b.put("src/.git/HEAD"),
    "DEST 是檔案": _dest_is_file,
    "上一層有資料庫（221 佈局）": lambda b: b.put("data/vuln.db"),
    "etc 的 unit": lambda b: b.unit(),
    "usr-lib 的 unit": lambda b: b.unit("patchweb", where=b.libunits),
    "run 的 unit（未載入，靠掃檔）": lambda b: b.unit("vulnsite", where=b.rununits, loaded=False),
    "usr-local-lib 的 unit（未載入，靠掃檔）": lambda b: b.unit("vulnsite", where=b.localunits, loaded=False),
    "只剩週報 timer": lambda b: _timer_only(b, "webvuln-weekly.timer"),
    "只剩別名的週報 timer": lambda b: _timer_only(b, "patchweb-weekly.timer"),
    "檔案移走但服務還在跑": lambda b: _state_only(b, "active", "webvuln"),
    "檔案移走但服務 failed": lambda b: _state_only(b, "failed", "patchweb"),
    "檔案移走但 timer 還在": lambda b: _state_only(b, "active", "webvuln-weekly.timer"),
    "EnvironmentFile 的 unit": _unit_envfile,
    "同名但無關的 unit": lambda b: b.unit("webvuln", body="[Service]\nExecStart=/bin/true\n"),
    "別處的 webvuln 服務": lambda b: b.unit("vulnsite", body="[Service]\nWorkingDirectory=/srv/x\n"
                                                        "ExecStart=python -m uvicorn webvuln.main:app\n"),
    "只提到 DEST 的 unit": lambda b: b.unit("job", body=f"[Service]\nExecStart=/bin/bash {b.DEST}/deploy/run.sh\n"),
    "drop-in 指向 DEST": _dropin,
    "systemd 已載入但沒有檔案": lambda b: (b.fake / "loaded.patchweb").touch(),
    "週報服務": lambda b: b.unit("webvuln-weekly", body="[Service]\nExecStart=python -m webvuln.weekly\n"),
}


@pytest.mark.parametrize("make", EXISTING.values(), ids=EXISTING.keys())
def test_existing_install_is_refused_without_touching_anything(box, make):
    make(box)
    before = box.tree()
    _assert_refused(box, box.run(), before)


def test_manual_run_sh_process_is_refused(box, tmp_path):
    starter = tmp_path / "serve.sh"                                  # 另放檔案：外層 bash 的命令列不含關鍵字
    _script(starter, f"{shlex.quote(sys.executable)} -c 'import time;time.sleep(30)' -m uvicorn webvuln.main:app "
                     ">/dev/null 2>&1 &\n/bin/sleep 0.5\n")
    before = box.tree()
    r = box.run(before=f"bash {shlex.quote(str(starter))}\n")
    _assert_refused(box, r, before)
    assert "PID " in r.out


def test_cannot_ask_systemd_is_refused(box):
    before = box.tree()
    _assert_refused(box, box.run(FAKE_SHOW_FAILS="1"), before)


def test_running_from_inside_dest_is_refused(box):
    shutil.copytree(box.src, box.dest)
    before = box.tree()
    _assert_refused(box, box.run(script=f"{box.DEST}/deploy/oneclick.sh"), before)


def test_refused_even_after_custom_settings(box):
    box.unit("patchweb")
    before = box.tree()
    _assert_refused(box, box.run(SVC="newname", PORT="8080", NO_AUTH="0"), before)


def test_grep_error_is_refused(box):
    box.unit("other", body="[Service]\nExecStart=/bin/true\n")
    before = box.tree()
    r = box.run(FAKE_GREP_FAILS="1")
    _assert_refused(box, r, before)
    assert "grep 結束碼 2" in r.out


def test_relative_dest_from_symlinked_cwd_is_refused(box):
    (box.opt / "real").mkdir()
    os.symlink("/opt/real", box.opt / "via")
    before = box.tree()
    _assert_link_refused(box, box.run(cwd="/opt/via", DEST="app"), before)


def _assert_link_refused(box, r, before):
    assert r.returncode != 0 and "安裝路徑含符號連結" in r.out and "沒有動任何檔案" in r.out, r.out
    assert "若這台曾經裝過，請改用 patch" in r.out, r.out
    for word in ("已經裝過", "patch.sh", "✅"):
        assert word not in r.out, (word, r.out)
    assert not [ln for ln in box.log() if ln.startswith(CHANGING)] and box.tree() == before


def _suggested_dest(output):
    found = [w[len("DEST="):] for ln in output.splitlines() if ln.startswith("     sudo ") for w in ln.split()
             if w.startswith("DEST=")]
    assert len(found) == 1, output
    return found[0]


@pytest.mark.parametrize("make,dest,real", [
    (_link_parent, "/opt/patchweb/src", "/opt/real/src"),
    (_link_empty, "/opt/patchweb/src", "/opt/empty"),
    (lambda b: ((b.opt / "var").mkdir(), _link(b, "opt-link", "var")),
     "/opt/opt-link/patchweb/src", "/opt/var/patchweb/src"),
], ids=["上層是連結", "DEST 是指向空目錄的連結", "像 /opt 指向別處"])
def test_symlink_path_says_how_to_rerun_and_real_path_installs(box, make, dest, real):
    make(box)
    before = box.tree()
    r = box.run(DEST=dest)
    _assert_link_refused(box, r, before)
    assert _suggested_dest(r.out) == real
    again = box.run(DEST=real)
    assert again.returncode == 0 and "安裝完成" in again.out, again.out


# 連結擋下之前，既有安裝偵測要對看到的路徑與實際路徑都做完：查到就說已裝過、不建議重跑
def _runsh_unit(b, path):
    b.unit("myjob", body=f"[Service]\nExecStart=/bin/bash {path}/deploy/run.sh\n")


def _workdir_dropin(b, path):
    d = b.units / "myjob.service.d"
    d.mkdir()
    (d / "override.conf").write_text(f"[Service]\nWorkingDirectory={path}\n")


def _real_parent_db(b):
    (b.opt / "real" / "data").mkdir()                              # patchweb 是連結，要從實際位置放
    (b.opt / "real" / "data" / "vuln.db").write_text("x")


def _dest_link_to(b, target):
    (b.opt / target).mkdir(parents=True)
    _link(b, "patchweb/src", f"/opt/{target}")


BEHIND_LINK = {
    "上層連結＋unit 只寫看到的路徑": lambda b: (_link_parent(b), _runsh_unit(b, b.DEST)),
    "上層連結＋drop-in 只寫看到的路徑": lambda b: (_link_parent(b), _workdir_dropin(b, b.DEST)),
    "上層連結＋unit 只寫實際路徑": lambda b: (_link_parent(b), _runsh_unit(b, "/opt/real/src")),
    "上層連結＋實際位置有資料庫": lambda b: (_link_parent(b), _real_parent_db(b)),
    "DEST 是連結＋看到的上一層有資料庫": lambda b: (_link_empty(b), b.put("data/vuln.db")),
    "DEST 是連結＋實際的上一層有資料庫": lambda b: (_dest_link_to(b, "x/src"), b.put("../x/data/vuln.db")),
    "DEST 是連結＋目標不是空的": lambda b: (_link_empty(b), b.put("../empty/old.py")),
    "DEST 是連結＋目標在解壓目錄裡": lambda b: _link(b, "patchweb/src", str(b.src / "deploy")),
    "斷掉的連結＋看到的上一層有資料庫": lambda b: (_link(b, "patchweb/src", "/opt/gone"), b.put("data/vuln.db")),
    "斷掉的連結＋unit 寫看到的路徑": lambda b: (_link(b, "patchweb/src", "/opt/gone"), _runsh_unit(b, b.DEST)),
}


@pytest.mark.parametrize("make", BEHIND_LINK.values(), ids=BEHIND_LINK.keys())
def test_existing_install_behind_a_link_is_refused_on_first_run(box, make):
    make(box)
    before = box.tree()
    r = box.run()
    _assert_refused(box, r, before)
    assert "DEST=" not in r.out.split("\n!! ", 1)[1] and "安裝路徑含符號連結" not in r.out, r.out


def test_real_path_behind_a_link_still_goes_through_detection(box):
    _link_parent(box)
    suggested = _suggested_dest(box.run().out)     # 乾淨時拿到建議路徑，重跑前實際位置才出現資料庫
    (box.opt / "real" / "data").mkdir()
    (box.opt / "real" / "data" / "vuln.db").write_text("x")
    before = box.tree()
    _assert_refused(box, box.run(DEST=suggested), before)


def test_broken_link_suggests_no_path(box):
    _link(box, "patchweb/src", "/opt/not-mounted/src")
    before = box.tree()
    r = box.run()
    _assert_link_refused(box, r, before)
    assert "DEST=" not in r.out.split("安裝路徑含符號連結")[1] and "磁碟沒掛上" in r.out


def test_sandbox_mounting_keeps_existing_entries(box):
    """補掛不存在的目錄時，上層原本的東西（例如 /usr/local/lib 裡的 Python）要還看得到。"""
    parent = box.root / "parent"
    (parent / "python-lib").mkdir(parents=True)
    (parent / "python-lib" / "keep").write_text("still here")
    (parent / ".hidden").write_text("h")
    q = shlex.quote
    r = box.sh(f"over {q(str(box.rununits))} {q(str(parent))}/systemd/system || exit 3\n"
               f"cat {q(str(parent))}/python-lib/keep {q(str(parent))}/.hidden && test -d {q(str(parent))}/systemd/system")
    assert r.returncode == 0 and "still here" in r.out, r.out
    listed = set(box.sh("ls -A /usr/local/lib").stdout.split())
    assert set(os.listdir("/usr/local/lib")) <= listed


BAD = {
    "DEST 空白": {"DEST": "/opt/a b"}, "DEST 括號": {"DEST": "/opt/a(b)"}, "DEST 萬用字元": {"DEST": "/opt/a*"},
    "DEST 分號": {"DEST": "/opt/a;b"}, "DEST 錢號": {"DEST": "/opt/$x"}, "DEST 中文": {"DEST": "/opt/網站"},
    "DEST 含點點": {"DEST": "/opt/x/../patchweb/src"}, "在來源裡": {"DEST": "extract/inside"},
    "SVC 帶 service": {"SVC": "webvuln.service"}, "SVC 帶 timer": {"SVC": "webvuln.timer"},
    "SVC 減號開頭": {"SVC": "-H"}, "SVC 空白": {"SVC": "a b"}, "SVC 分號": {"SVC": "a;b"}, "SVC 斜線": {"SVC": "a/b"},
}


@pytest.mark.parametrize("extra", BAD.values(), ids=BAD.keys())
def test_bad_dest_or_name_is_refused(box, extra):
    before = box.tree()
    r = box.run(cwd=str(box.root), **extra)
    assert r.returncode != 0 and box.tree() == before and not [x for x in box.log() if x.startswith(CHANGING)], r.out


# ── 首次安裝 ──
def _unit_text(box, svc="webvuln"):
    return (box.units / f"{svc}.service").read_text()


@pytest.mark.parametrize("prepare", [False, True], ids=["DEST 不存在", "DEST 是空目錄"])
def test_first_install(box, prepare):
    if prepare:
        box.dest.mkdir(parents=True)
    r = box.run()
    assert r.returncode == 0 and "安裝完成" in r.out, r.out
    assert (box.dest / "webvuln" / "dbbackup.py").exists()
    assert "Environment=WEBVULN_DB_URL=sqlite:////opt/patchweb/src/data/vuln.db" in _unit_text(box)
    assert (box.fake / "active.webvuln").exists() and (box.fake / "enabled.webvuln").exists()


def test_first_install_with_custom_settings_and_relative_dest(box):
    r = box.run(cwd="/opt", DEST="other/app", SVC="vulnweb", PORT="8080", NO_AUTH="0")
    assert r.returncode == 0, r.out
    text = _unit_text(box, "vulnweb")
    assert "WorkingDirectory=/opt/other/app" in text and "WEBVULN_NO_AUTH=0" in text and "--port 8080" in text
    assert "systemctl restart vulnweb" in r.out and "systemctl is-active --quiet webvuln" not in box.log()


def _follow(box, output):
    """照失敗訊息印出的指令做（縮排 5 格、以 mv／systemctl 開頭的行）。"""
    cmds = [ln.strip() for ln in output.splitlines() if ln.startswith("     ") and ln.strip().startswith(("mv ", "systemctl "))]
    assert cmds, output
    return [box.sh("set -e\n" + "\n".join(cmds)).returncode]


def _assert_first_install_failure(box, r):
    assert r.returncode != 0 and "首次安裝沒有完成" in r.out, r.out
    for word in ("舊版", "RESTORE", "還原", "安裝完成 ✓\n ✅"):
        assert word not in r.out.split("首次安裝沒有完成")[1], word
    assert not (box.fake / "enabled.webvuln").exists() and not (box.fake / "active.webvuln").exists()


def test_install_failure_message_and_retry(box):
    r = box.run(FAKE_INSTALL_FAILS="1")
    _assert_first_install_failure(box, r)
    assert not (box.units / "webvuln.service").exists()
    codes = _follow(box, r.out)
    assert set(codes) == {0}, (codes, r.out)
    again = box.run()
    assert again.returncode == 0, again.out


def test_service_failure_leaves_nothing_enabled_and_retry(box):
    r = box.run(FAKE_UNHEALTHY="1")
    _assert_first_install_failure(box, r)
    assert (box.units / "webvuln.service").exists() and "systemctl disable --now webvuln" in box.log()
    codes = _follow(box, r.out)
    assert set(codes) == {0}, (codes, r.out)
    again = box.run()
    assert again.returncode == 0, again.out


@pytest.mark.parametrize("sig,code", [("INT", 130), ("HUP", 129), ("TERM", 143)])
def test_signal_during_first_install(box, sig, code):
    script = shlex.quote(str(box.src / "deploy" / "oneclick.sh"))
    r = box.sh(f'set -m\nbash {script} > "$FAKE/out" 2>&1 & P=$!\nset +m\n'
               'for i in $(seq 100); do grep -qx install "$FAKE/log" && break; /bin/sleep 0.1; done; /bin/sleep 0.3\n'
               f"kill -{sig} -- -$P; wait $P", FAKE_INSTALL_SLOW="1")
    r.out = (box.fake / "out").read_text()
    assert r.returncode == code, (r.returncode, r.out)
    _assert_first_install_failure(box, r)


def test_readme_says_first_install_only():
    text = (APP / "README_RUN.md").read_text(encoding="utf-8")
    assert "重裝不洗資料" not in text and "首次安裝" in text and "patch" in text


# ── 服務已經建好之後才失敗或被中斷 ──
def _assert_cleanup_then_retry(box, output):
    assert not (box.fake / "active.webvuln").exists() or "無法自動停止" in output
    codes = _follow(box, output)
    assert set(codes) == {0}, (codes, output)
    assert not (box.fake / "active.webvuln").exists() and not (box.fake / "enabled.webvuln").exists()
    again = box.run()
    assert again.returncode == 0, again.out


@pytest.mark.parametrize("sig,code", [("INT", 130), ("HUP", 129), ("TERM", 143)])
def test_signal_after_service_started(box, sig, code):
    script = shlex.quote(str(box.src / "deploy" / "oneclick.sh"))
    r = box.sh(f'set -m\nbash {script} > "$FAKE/out" 2>&1 & P=$!\nset +m\n'
               'for i in $(seq 100); do grep -q "^systemctl restart" "$FAKE/log" && break; /bin/sleep 0.1; done; /bin/sleep 0.5\n'
               'test -f "$FAKE/active.webvuln" && test -f "$FAKE/enabled.webvuln" || exit 96\n'
               f"kill -{sig} -- -$P; wait $P", FAKE_SLOW_HEALTH="1")
    out = (box.fake / "out").read_text()
    assert r.returncode == code, (r.returncode, out)
    assert "systemctl disable --now webvuln" in box.log() and "已停止並停用" in out
    _assert_first_install_failure(box, _Out(code, out))
    _assert_cleanup_then_retry(box, out)


class _Out:
    def __init__(self, returncode, out):
        self.returncode, self.out = returncode, out


def test_disable_failure_is_reported_and_listed_first(box):
    r = box.run(FAKE_UNHEALTHY="1", FAKE_DISABLE_FAILS="1")
    assert r.returncode != 0 and "無法自動停止／停用服務 webvuln" in r.out, r.out
    assert "已停止並停用" not in r.out
    cmds = [ln.strip() for ln in r.out.splitlines() if ln.startswith("     ")]
    assert "systemctl disable --now -- webvuln" in cmds
    assert cmds.index("systemctl disable --now -- webvuln") < next(i for i, c in enumerate(cmds) if c.startswith("mv "))
    _assert_cleanup_then_retry(box, r.out)


@pytest.mark.parametrize("extra", [{"FAKE_UNHEALTHY": "1"}, {"FAKE_UNHEALTHY": "1", "FAKE_DISABLE_FAILS": "1"}],
                         ids=["已卸載", "停用失敗後手動停用"])
def test_cleanup_lines_survive_reset_failed_on_unloaded_unit(box, extra):
    r = box.run(**extra)
    line = next(ln.strip() for ln in r.out.splitlines() if "reset-failed" in ln and ln.startswith("     "))
    assert line == "systemctl reset-failed -- webvuln 2>/dev/null || true", r.out
    _assert_cleanup_then_retry(box, r.out)
    assert "systemctl reset-failed -- webvuln" in box.log()


def test_crashed_service_can_be_cleaned_up_and_retried(box):
    r = box.run(FAKE_CRASH="1", FAKE_UNHEALTHY="1")
    assert r.returncode != 0 and "webvuln 沒起來" in r.out, r.out                    # 服務停在 failed
    assert "systemctl reset-failed -- webvuln" in box.log()                        # 腳本自己清掉
    assert not (box.fake / "failed.webvuln").exists()
    _assert_cleanup_then_retry(box, r.out)
