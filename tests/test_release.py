"""打包流程 .project/release.py：沒審過不出、版號改對、公開內容掃描擋得住。

假的敏感字串一律用拼接寫，免得這支測試自己被公開掃描擋下。
"""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / ".project" / "release.py"
pytestmark = pytest.mark.skipif(not _SRC.is_file(), reason="離線安裝包不含 .project/")

if _SRC.is_file():
    sys.path.insert(0, str(_SRC.parent))
    import release  # noqa: E402

LAN = "192.168" + ".77.8"
KEY = "-----BEGIN " + "PRIVATE KEY-----\nMIIabc\n"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "core.autocrlf=false", *args],
                       cwd=repo, capture_output=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo: Path, rel: str, data: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data.encode("utf-8"))


def _commit(repo: Path, msg: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "--short=7", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@example.com")
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, release.VERSION_JS,
           "window.APP_VERSION = 'V1.00';\r\nwindow.APP_VERSION_DATE = '2000-01-01';\r\n")
    _write(tmp_path, release.INDEX_HTML, '<script src="a.js?v=1.00"></script>\r\n')
    _write(tmp_path, "APP/webvuln/a.py", "x = 1\n")
    _commit(tmp_path)
    return tmp_path


def test_bump_and_version_only_change_counts_as_reviewed(repo):
    reviewed = _git(repo, "rev-parse", "HEAD")
    _write(repo, release.DATA_JS, '{"updated": "2000-01-01", "version": "V1.00", "x": {"version": "V0.9"}}')
    assert release.bump_version("V1.01", repo, "2001-02-03")
    assert (repo / release.DATA_JS).read_text("utf-8") == \
        '{"updated": "2001-02-03", "version": "V1.01", "x": {"version": "V0.9"}}'
    assert not release.bump_version("V1.01", repo)
    assert b"?v=1.01" in (repo / release.INDEX_HTML).read_bytes()
    assert b"'2001-02-03';\r\n" in (repo / release.VERSION_JS).read_bytes()
    _commit(repo)
    assert release.unreviewed_changes(reviewed, repo) == []


def test_code_change_after_review_is_listed_but_tests_and_patch_are_not(repo):
    reviewed = _git(repo, "rev-parse", "HEAD")
    _write(repo, "APP/tests/test_x.py", "1\n")
    _write(repo, "APP/patch/p.txt", "1\n")
    _write(repo, "APP/webvuln/a.py", "x = 2\n")
    _write(repo, release.INDEX_HTML, '<script src="evil.js?v=1.00"></script>\r\n')
    _commit(repo)
    assert release.unreviewed_changes(reviewed, repo) == [release.INDEX_HTML, "APP/webvuln/a.py"]


@pytest.mark.parametrize("body,ok", [
    ("## 結論：放行。看過 abc1234\n", True),
    ("## 結論：不放行。看過 abc1234\n", False),
    ("## 結論：放行。看過別的\n", False),
])
def test_review_record(tmp_path, body, ok):
    _write(tmp_path, f"{release.REVIEW_DIR}/V101_審查.md", body)
    if ok:
        assert release.review_record("V1.01", "abc1234", tmp_path).endswith("V101_審查.md")
    else:
        with pytest.raises(release.Stop):
            release.review_record("V1.01", "abc1234", tmp_path)


def _public(repo: Path) -> None:
    sha = _git(repo, "commit-tree", _git(repo, "rev-parse", "HEAD:APP"), "-m", "pub")
    _git(repo, "branch", "pub", sha)


def test_public_commit_fast_forwards_and_carries_no_private_messages(repo):
    _public(repo)
    _write(repo, "APP/webvuln/a.py", "x = 2\n")
    _write(repo, "AI/note.md", LAN)
    _commit(repo, "私人訊息 " + LAN)
    c = release.public_commit("V1.01", repo, base="pub")
    assert _git(repo, "rev-parse", c + "^") == _git(repo, "rev-parse", "pub")
    assert _git(repo, "rev-list", "--count", f"pub..{c}") == "1"
    assert release.scan_public(c, "pub", repo) == ([], [])


def test_scan_blocks_new_hits_inside_tarball_and_allows_already_public(repo):
    _write(repo, "APP/webvuln/old.txt", LAN + "\n")
    _commit(repo)
    _public(repo)
    _write(repo, "APP/webvuln/again.txt", LAN + "\n")
    _commit(repo)
    blocked, old = release.scan_public(release.public_commit("V1.01", repo, base="pub"), "pub", repo)
    assert blocked == [] and old == ["內網IP 2 處"]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = ("host " + "10.93" + ".1.2\n" + KEY).encode()
        info = tarfile.TarInfo("p/files/c.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    (repo / "APP/patch").mkdir()
    (repo / "APP/patch/p.tar.gz").write_bytes(buf.getvalue())
    _write(repo, "APP/data/vuln.db", "x")
    _commit(repo)
    blocked, _ = release.scan_public(release.public_commit("V1.01", repo, base="pub"), "pub", repo)
    text = "\n".join(blocked)
    assert "[私鑰]" in text and "[內網IP] APP/patch" not in text
    assert "[內網IP] patch/p.tar.gz!p/files/c.txt" in text
    assert "[檔名] data/vuln.db" in text
