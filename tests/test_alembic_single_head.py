"""alembic 只能有一個 head、每個版本號唯一。

多個分支各自加版本檔，合併後最容易接成兩條線或撞號；alembic 遇到撞號只發警告、會默默丟掉一個檔。
"""
import ast
import shutil
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

SCRIPTS = Path(__file__).resolve().parents[1] / "alembic"


def _revision_of(path: Path):
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.AnnAssign):
            target = node.target
        elif isinstance(node, ast.Assign):
            target = node.targets[0]
        else:
            continue
        if getattr(target, "id", None) == "revision":
            return ast.literal_eval(node.value)
    return None


def _problems(script_dir: Path) -> list:
    ids: dict = {}
    for path in sorted((script_dir / "versions").glob("*.py")):
        ids.setdefault(_revision_of(path), []).append(path.name)
    found = ["版本號重複 %s：%s" % (rev, names) for rev, names in ids.items() if len(names) > 1]
    cfg = Config()  # 不用 ini
    cfg.set_main_option("script_location", str(script_dir))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    if len(heads) != 1:
        found.append("head 應只有一個：%s" % sorted(heads))
    return found


def test_single_head_and_unique_revisions():
    assert _problems(SCRIPTS) == []


@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.parametrize("revision, expected", [("same", "版本號重複"), ("0123456789ab", "head 應只有一個")])
def test_detector_catches_bad_scripts(tmp_path, revision, expected):
    """在複本裡放一個撞號／分岔的版本檔，確認上面的檢查真的抓得到。"""
    copy = tmp_path / "alembic"
    shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
    head = sorted((copy / "versions").glob("*.py"))[0]
    base = _revision_of(head)
    rev = base if revision == "same" else revision
    (copy / "versions" / "zz_bad.py").write_text(
        "revision = %r\ndown_revision = None\nbranch_labels = None\ndepends_on = None\n" % rev, encoding="utf-8")
    assert any(expected in p for p in _problems(copy))
