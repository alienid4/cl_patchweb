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
echo "systemctl $*" >> "$FAKE/log"
cmd=$1; shift
val=0; prop=; unit=; quiet=0; now=0
while [ $# -gt 0 ]; do case $1 in -p) prop=$2; shift;; --value) val=1;; --quiet) quiet=1;; --now) now=1;; --*) ;; *) unit=${1%.service};; esac; shift; done
U=/etc/systemd/system/$unit.service
[ -f "$U" ] || U=/usr/lib/systemd/system/$unit.service
loaded() { [ -f "$U" ] || [ -f "$FAKE/loaded.$unit" ] || [ -f "$FAKE/active.$unit" ]; }
case $cmd in
  show)
    [ -z "$FAKE_SHOW_FAILS" ] || { echo "Failed to connect to bus" >&2; exit 1; }
    if [ "$prop" = LoadState ]; then v=not-found; loaded && v=loaded
    elif [ "$prop" = MainPID ]; then v=0
    else v=$(grep "^$prop=" "$U" 2>/dev/null | cut -d= -f2- | tr '\n' ' '); v=${v% }; fi
    [ $val = 1 ] && { echo "$v"; exit 0; }
    echo "$prop=$v" ;;
  stop|start|restart|enable|disable)
    loaded || { echo "Unit $unit.service not loaded." >&2; exit 5; }
    case $cmd in
      stop) rm -f "${FAKE:?}/active.${unit:?}" ;;
      start|restart) touch "$FAKE/active.$unit" ;;
      enable) touch "$FAKE/enabled.$unit"; [ $now = 0 ] || touch "$FAKE/active.$unit" ;;
      disable) rm -f "${FAKE:?}/enabled.${unit:?}"; [ $now = 0 ] || rm -f "${FAKE:?}/active.${unit:?}" ;;
    esac ;;
  is-enabled) [ -f "$FAKE/enabled.$unit" ] ;;
  is-active) if [ -f "$FAKE/active.$unit" ]; then s=active; else s=inactive; fi; [ $quiet = 1 ] || echo $s; [ $s = active ] ;;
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


class _Box:
    DEST = "/opt/patchweb/src"                                      # 命名空間裡看到的路徑

    def __init__(self, root: Path):
        self.root, self.fake, self.opt = root, root / "fake", root / "opt"
        self.units, self.libunits = root / "units", root / "libunits"
        self.src = root / "extract"
        self.dest = self.opt / "patchweb" / "src"                   # 同一個東西在外面的路徑
        for d in (self.opt, self.units, self.libunits):
            d.mkdir(parents=True)
        bin_ = self.fake / "bin"
        _script(bin_ / "systemctl", SYSTEMCTL)
        _script(bin_ / "curl", '#!/bin/sh\n[ -z "$FAKE_UNHEALTHY" ] || exit 7\n'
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

    def unit(self, name="webvuln", body=None, lib=False):
        body = body or (f"[Service]\nUser=webvuln\nWorkingDirectory={self.DEST}\n"
                        "ExecStart=python -m uvicorn webvuln.main:app\n")
        ((self.libunits if lib else self.units) / f"{name}.service").write_text(body)

    def sh(self, body: str, **extra):
        env = {"PATH": f"{self.fake}/bin:{os.environ['PATH']}", "FAKE": str(self.fake), "DEST": self.DEST,
               "PYTHON": sys.executable, "OPEN_FIREWALL": "0", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
               **extra}
        q = lambda p: shlex.quote(str(p))
        prelude = (f"mount --bind {q(self.opt)} /opt && mount --bind {q(self.units)} /etc/systemd/system && "
                   f"mount --bind {q(self.libunits)} /usr/lib/systemd/system && "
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
        for root in (self.opt, self.units, self.libunits, self.src):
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
    "usr-lib 的 unit": lambda b: b.unit("patchweb", lib=True),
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


@pytest.mark.parametrize("extra", [{"DEST": "/opt/a b"}, {"DEST": "extract/inside"}], ids=["空白", "在來源裡"])
def test_bad_dest_is_refused(box, extra):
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
    return [box.sh(c).returncode for c in cmds]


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
