"""使用中的 SQLite 資料庫只用「線上備份」複製（2026-12-29，10 月 disk I/O error）。

不可用 shutil.copy／cp／open 直接碰使用中的 vuln.db、-wal、-shm：Linux 上同一行程關掉該檔任一個
檔案代碼，就丟掉這個行程在該檔上的全部 fcntl 鎖，之後別的行程以為沒人用而刪掉 -wal/-shm。
線上備份走 sqlite3 自己的連線（同行程的鎖由 SQLite 管），連 WAL 裡還沒合併的資料一起帶走，
只產出一個檔。維運腳本用： python -m webvuln.dbbackup <來源> <目的>
"""
from __future__ import annotations

import os
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing, suppress

from . import config

_BUSY, _LOCKED = 5, 6   # SQLITE_BUSY／SQLITE_LOCKED


class BackupStalled(RuntimeError):
    """備份連續 N 秒沒有任何進度（來源被別的程式鎖住）而中斷；目的檔沒有產生。"""

    def __init__(self, seconds):
        self.seconds = seconds
        super().__init__("備份卡住 %g 秒沒有進度" % seconds)


def _copy(src: str, tmp: str, stall_seconds) -> None:
    if not stall_seconds:                              # 0＝不設期限（原本的行為）
        with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(tmp)) as target:
            source.backup(target)
        return
    last = time.monotonic()

    def progress(status, _remaining, _total):          # 每走一步（含被鎖擋下的那一步）呼叫一次
        nonlocal last
        if status & 0xFF not in (_BUSY, _LOCKED):
            last = time.monotonic()
        elif time.monotonic() - last >= stall_seconds:
            raise BackupStalled(stall_seconds)

    # timeout=0：被鎖時那一步立刻回 BUSY（backup 自己會稍等再試），計時才準
    with closing(sqlite3.connect(src, timeout=0)) as source, closing(sqlite3.connect(tmp)) as target:
        # 維持一步複製整個檔（pages=-1）：分成小批的話，批與批之間有人寫入會從頭重抄，可能永遠抄不完。
        # 所以大檔只要抄得到就不會被中斷，不看總時間；只有拿不到鎖的時間會累計。
        source.backup(target, pages=-1, progress=progress)


def backup_sqlite(src, dst, stall_seconds=None) -> None:
    """stall_seconds：連續幾秒沒有進度就丟 BackupStalled；0＝不設期限；None＝環境變數或預設值。"""
    if stall_seconds is None:
        env = config.BACKUP_STALL_SECONDS_ENV
        stall_seconds = config.BACKUP_STALL_DEFAULT if env is None else env
    src, dst = str(src), str(dst)
    if not os.path.isfile(src):                       # sqlite3.connect 會默默建出空檔
        raise FileNotFoundError(src)
    mode = stat.S_IMODE(os.stat(src).st_mode)          # stat 不開檔案代碼
    # 先寫到同目錄的暫存檔（mkstemp 建出來是 0600），成功才換成目的檔：失敗不留殘檔、途中別人讀不到
    # 檔名以 . 開頭：行程被砍掉留下的殘檔才不會落進「<db>.bak-*」的保留清理、擠掉完整備份
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(dst) + ".tmp-", dir=os.path.dirname(os.path.abspath(dst)))
    os.close(fd)
    try:
        _copy(src, tmp, stall_seconds)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        for left in (tmp, tmp + "-journal", tmp + "-wal", tmp + "-shm"):   # 只清自己剛建的
            with suppress(FileNotFoundError):
                os.unlink(left)
        raise


if __name__ == "__main__":
    backup_sqlite(sys.argv[1], sys.argv[2])
