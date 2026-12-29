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
from contextlib import closing, suppress


def backup_sqlite(src, dst) -> None:
    src, dst = str(src), str(dst)
    if not os.path.isfile(src):                       # sqlite3.connect 會默默建出空檔
        raise FileNotFoundError(src)
    mode = stat.S_IMODE(os.stat(src).st_mode)          # stat 不開檔案代碼
    # 先寫到同目錄的暫存檔（mkstemp 建出來是 0600），成功才換成目的檔：失敗不留殘檔、途中別人讀不到
    # 檔名以 . 開頭：行程被砍掉留下的殘檔才不會落進「<db>.bak-*」的保留清理、擠掉完整備份
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(dst) + ".tmp-", dir=os.path.dirname(os.path.abspath(dst)))
    os.close(fd)
    try:
        with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(tmp)) as target:
            source.backup(target)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        for left in (tmp, tmp + "-journal", tmp + "-wal", tmp + "-shm"):   # 只清自己剛建的
            with suppress(FileNotFoundError):
                os.unlink(left)
        raise


if __name__ == "__main__":
    backup_sqlite(sys.argv[1], sys.argv[2])
