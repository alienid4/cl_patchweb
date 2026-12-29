#!/usr/bin/env bash
# ============================================================
# 一鍵安裝＋設定：在 /tmp 解壓後，直接跑這一支就全部搞定。
#   cd <解壓出來的目錄>
#   sudo bash deploy/oneclick.sh
#
# 會自動：① 把程式搬到固定位置（預設 /opt/patchweb/src；/tmp 會被清、服務也不能裝在 /tmp）
#          ② 建 .venv、裝相依（需 Python 3.10+、可連網）
#          ③ 設成 systemd 服務（開機自動起、掛了自動重啟、專用帳號）
#          ④ 開防火牆
# 重裝安全：舊 data/（弱點快照／承辦疊加／申請佐證附件）原地保留，不覆蓋、不搬動。
#          動手前先停服務並確認已停，再把 data/ 與舊程式（含 .venv）備份到安裝位置旁的 reinstall-backup/
#          （資料庫用線上備份），還原指令寫在備份資料夾的 RESTORE.txt。
#          任何一步失敗或被中斷就中止，不啟動服務，並停用開機自啟。
# 可用環境變數覆蓋：
#   DEST=/opt/patchweb/src   安裝位置
#   SVC=webvuln   RUN_AS=…    服務名（沒帶時自動認出在 DEST 跑的那個）／執行帳號（沒帶時沿用原服務的）
#   PORT=3100  NO_AUTH=1      埠／免登入(1=免登入可寫入；正式要密碼設 0)
#   OPEN_FIREWALL=1           是否開防火牆(0=不開)
#   BACKUP_ROOT=<DEST 的上一層>/reinstall-backup   重裝前備份放哪（不可放在 DEST 裡面）
# 更新改版用 PATCH（patch.sh），不需要再跑這支。
# ============================================================
set -euo pipefail
umask 022

DEST="${DEST:-/opt/patchweb/src}"
PORT="${PORT:-3100}"
NO_AUTH="${NO_AUTH:-1}"
OPEN_FIREWALL="${OPEN_FIREWALL:-1}"

[ "$(id -u)" = "0" ] || { echo "!! 請用 root 執行： sudo bash $0"; exit 1; }

SRC="$(cd "$(dirname "$0")/.." && pwd -P)"   # 目前程式所在(可能在 /tmp)
DEST="$(realpath -m -- "$DEST")"              # 轉成絕對路徑（相對路徑、..、符號連結）
[ -d "$SRC/webvuln" ] || { echo "!! $SRC 底下沒有 webvuln/，請在解壓出來目錄的 deploy/ 裡執行這支"; exit 1; }

echo "════════════════════════════════════════════════"
echo " 一鍵安裝 CL_WebVuln 弱點彙總網頁版"
echo " 來源： $SRC"
echo " 安裝到： $DEST　｜　埠 $PORT　｜　免登入 NO_AUTH=$NO_AUTH"
echo "════════════════════════════════════════════════"

# 先做完所有「不用停服務就能查」的檢查
# 自動找 >=3.10 的 python（這台的 python3 可能太舊，例如 3.9）
PYBIN=""
for c in "${PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
  [ -n "$c" ] || continue
  command -v "$c" >/dev/null 2>&1 || continue
  if "$c" -c 'import sys; raise SystemExit(0 if sys.version_info>=(3,10) else 1)' 2>/dev/null; then PYBIN="$c"; break; fi
done
if [ -z "$PYBIN" ]; then
  echo "    !! 找不到 Python 3.10+（這台 python3 是 $(python3 -V 2>&1)）。"
  echo "       RHEL/CentOS 可裝： sudo dnf install -y python3.11 ，再重跑這支。"
  echo "       或改用離線安裝包（自帶 Python 3.11，不需系統 Python／不需連網）。"
  exit 1
fi

die() { echo "!! $*"; echo "   沒有動到任何東西。"; exit 1; }

DBFILE="$DEST/data/vuln.db"
BACKUP_ROOT="$(realpath -m -- "${BACKUP_ROOT:-$(dirname "$DEST")/reinstall-backup}")"
[ "$DEST" != "/" ] || die "DEST 不可以是 /"
case "$DEST$BACKUP_ROOT" in *[[:space:]]*) die "DEST／BACKUP_ROOT 路徑裡有空白，服務設定檔寫不進去" ;; esac
case "$BACKUP_ROOT/" in "$DEST"/*) die "備份位置 $BACKUP_ROOT 在安裝位置裡面，重裝時會被清掉" ;; esac
case "$SRC/" in "$DEST"/?*) die "解壓出來的目錄 $SRC 在安裝位置裡面，重裝時會被清掉。請解壓到別處（例如 /tmp）" ;; esac
[ -d /proc/self/fd ] || die "這台沒有 /proc，無法確認資料庫沒人在用"
[ ! -e "$DEST/.git" ] || die "$DEST 底下有 .git：這是開發工作區，不是安裝目錄。重裝會清掉整個工作區，所以中止。
   這台要更新版本請用 git 或 PATCH（sudo bash patch.sh）"

# 找出「在安裝位置底下跑 webvuln」的服務，服務名不一定叫 webvuln
FOUND=()
for u in /etc/systemd/system/*.service; do
  [ -f "$u" ] || continue
  if [ -L "$u" ]; then case "$(readlink -f "$u")" in /etc/systemd/system/*) continue ;; esac; fi   # 別名連結不重複算
  grep -qE 'webvuln\.main:app' "$u" 2>/dev/null || continue
  wd="$(sed -n 's/^WorkingDirectory=-\{0,1\}//p' "$u" | tail -1 | tr -d '\r')"
  [ -n "$wd" ] || continue
  wd="$(realpath -m -- "$wd")"
  case "$wd/" in "$DEST"/*) : ;; *) continue ;; esac
  name="$(basename "$u" .service)"
  [ "$wd" = "$DEST" ] || die "服務 $name 是在 $wd 跑的（安裝位置的子目錄），佈局和這支重裝不同。更新版本請用 PATCH"
  FOUND+=("$name")
done
if [ "${#FOUND[@]}" -gt 1 ]; then
  die "有多個服務都在 $DEST 跑 webvuln： ${FOUND[*]} 。請先確認要留哪一個、處理掉多的 unit 再重跑"
fi
if [ "${#FOUND[@]}" = "1" ]; then
  if [ -z "${SVC:-}" ]; then
    SVC="${FOUND[0]}"
    echo "    偵測到在 $DEST 跑的服務： $SVC（沿用這個名稱）"
  elif [ "$SVC" != "${FOUND[0]}" ]; then
    die "在 $DEST 跑的服務叫 ${FOUND[0]}，不是 $SVC 。請改用 SVC=${FOUND[0]} 重跑"
  fi
fi
SVC="${SVC:-webvuln}"
UNITFILE="/etc/systemd/system/${SVC}.service"

# 不用 --value：舊版 systemd 不認得，會讀成空的
unit_prop() { systemctl show -p "$1" "$SVC" 2>/dev/null | sed "s/^$1=//" || true; }
UNIT_ENV="$(unit_prop Environment)"
env_of() { printf '%s\n' "$UNIT_ENV" | tr ' ' '\n' | sed -n "s/^$1=//p" | tail -1; }

# 停了服務之後，install-service.sh 讀不到原本行程的資料庫設定，會改用預設路徑；
# 原服務若用別的資料庫，先擋下來，免得重裝完變成空資料庫。
UNIT_DB="$(env_of WEBVULN_DB_URL)"
if [ -n "$UNIT_DB" ]; then
  P="${UNIT_DB#sqlite:///}"
  case "$P" in /*) : ;; *) P="$DEST/$P" ;; esac
  if [ "${UNIT_DB#sqlite:///}" = "$UNIT_DB" ] || { [ "$P" != "$DBFILE" ] && ! [ "$P" -ef "$DBFILE" ]; }; then
    die "服務 $SVC 目前用的資料庫不是 $DBFILE ：
     $UNIT_DB
   這支重裝會把它改回預設路徑，所以中止。改版請用 PATCH（sudo bash patch.sh）"
  fi
fi
UPLOAD_DIR="$(env_of WEBVULN_UPLOAD_DIR)"

# 執行帳號：沿用原服務的，不默默換掉
UNIT_USER=""
[ ! -f "$UNITFILE" ] || UNIT_USER="$(unit_prop User)"
if [ -z "${RUN_AS:-}" ]; then
  RUN_AS="${UNIT_USER:-webvuln}"
  if [ -f "$UNITFILE" ] && [ -z "$UNIT_USER" ]; then echo "    ⚠ 原服務 $SVC 沒有設 User=（用 root 跑），重裝後改用帳號 $RUN_AS"; fi
elif [ -n "$UNIT_USER" ] && [ "$UNIT_USER" != "$RUN_AS" ]; then
  echo "    ⚠ 依你指定的 RUN_AS，服務帳號會從 $UNIT_USER 改成 $RUN_AS"
fi
[ "$RUN_AS" != "root" ] || die "服務 $SVC 的帳號是 root，本系統不用 root 跑服務。請帶 RUN_AS=<專用帳號> 重跑"
export SVC RUN_AS

DONE=0         # 正常結束
STOPPED=0      # 已經去停服務
TOUCHED=0      # 舊程式已開始被換掉
TIMER=0        # 週報 timer 原本在跑
BK=""          # 本次備份資料夾
on_exit() {
  rc=$?
  set +e                      # 畫面斷線時 echo 會失敗，不能因此中途跳出
  trap '' INT HUP TERM
  [ "$DONE" = "0" ] && [ "$STOPPED" = "1" ] || return 0
  systemctl stop "$SVC" >/dev/null 2>&1
  [ "$TOUCHED" = "0" ] || systemctl disable "$SVC" >/dev/null 2>&1
  echo
  echo "!! 重裝中止（結束碼 $rc）。服務 $SVC 保持停止。"
  if [ "$TOUCHED" = "0" ]; then
    echo "   舊程式與資料都沒有動。排除上面的問題後重跑；要先恢復舊版服務： systemctl start $SVC"
    [ "$TIMER" = "0" ] || echo "   週報排程也停著： systemctl start $SVC-weekly.timer"
  else
    echo "   程式檔已經換掉（或只換到一半），不要啟動服務；已停用開機自啟。"
    echo "   排除上面的問題後重跑這支，或照下面檔案退回舊版："
    echo "     $BK/RESTORE.txt"
    [ "$TIMER" = "0" ] || echo "   重跑成功後週報排程要手動打開： systemctl start $SVC-weekly.timer"
    echo "------------------------------------------------"
    cat "$BK/RESTORE.txt" 2>/dev/null
    echo "------------------------------------------------"
  fi
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 129' HUP
trap 'exit 143' TERM

# 回傳還在用這份安裝的行程：開著資料庫檔的，或在安裝位置底下跑 webvuln 的
holders() {
  local p fd f real=""
  [ -d "$DEST" ] && real="$(cd "$DEST" && pwd -P)"
  for p in /proc/[0-9]*; do
    if [ -n "$real" ] && tr '\0' ' ' 2>/dev/null <"$p/cmdline" | grep -q 'webvuln\.main:app'; then
      case "$(readlink "$p/cwd" 2>/dev/null || true)/" in "$real"/*) echo "${p#/proc/}"; continue ;; esac
    fi
    for fd in "$p"/fd/*; do
      for f in "$DBFILE" "$DBFILE-wal" "$DBFILE-shm"; do
        if [ "$fd" -ef "$f" ]; then echo "${p#/proc/}"; continue 3; fi
      done
    done
  done
}

# 還原步驟。每一行自成一串（&&），貼第二次會停在 mkdir，不會覆蓋現場
write_restore() {
  {
    echo "# 重裝前備份： $BK （$(date '+%F %T')）"
    echo "# 用 root 一行一行貼；成功的行最後會印 OK。同一行貼第二次不會覆蓋任何東西。"
    echo "# 若重跑過好幾次，舊版在最早那一次的備份資料夾。"
    echo "#"
    echo "# 一、退回舊版程式（含 .venv；data/ 不動）"
    echo "systemctl stop $SVC && mkdir $BK/failed-new && find $DEST -mindepth 1 -maxdepth 1 ! -name data -exec mv -n -t $BK/failed-new {} + && cp -a $BK/program/. $DEST/ && echo OK"
    if [ -f "$BK/unit.service" ]; then
      echo "mkdir $BK/failed-unit && { [ ! -f $UNITFILE ] || mv -n $UNITFILE $BK/failed-unit/; } && cp -p $BK/unit.service $UNITFILE && systemctl daemon-reload && echo OK"
    fi
    if [ -f "$BK/data/vuln.db" ]; then
      echo "#"
      echo "# 二、只有確定要把資料庫倒回重裝前才做（一般不需要，data/ 沒有被覆蓋）。不要的話跳過這一行"
      echo "systemctl stop $SVC && mkdir $BK/replaced && find $DEST/data/ -maxdepth 1 \\( -name vuln.db -o -name vuln.db-wal -o -name vuln.db-shm \\) -exec mv -n -t $BK/replaced {} + && cp -p $BK/data/vuln.db $DBFILE && chown $RUN_AS: $DBFILE && echo OK"
    fi
    echo "#"
    echo "# 三、啟動"
    echo "systemctl enable $SVC && systemctl start $SVC && echo OK"
    [ "$TIMER" = "0" ] || echo "systemctl start $SVC-weekly.timer && echo OK"
  } > "$BK/RESTORE.txt"
}

echo
echo "==> [1/5] 停服務（$SVC）、備份、複製程式到 $DEST"
STOPPED=1
systemctl stop "$SVC" >/dev/null 2>&1 || true      # 首次安裝沒有這個服務，停不了是正常的，下面再確認
STATE="$(systemctl is-active "$SVC" 2>/dev/null || true)"
case "$STATE" in
  active|activating|deactivating|reloading)
    DONE=1
    echo "!! 服務 $SVC 停不下來（狀態 $STATE），中止。沒有動到任何檔案。"
    echo "   查原因： journalctl -u $SVC -n 50 --no-pager"
    exit 1 ;;
esac
echo "    ✓ 服務 $SVC 沒有在執行"
if [ "$(systemctl is-active "$SVC-weekly.timer" 2>/dev/null || true)" = "active" ]; then
  TIMER=1
  systemctl stop "$SVC-weekly.timer"
  echo "    ✓ 週報排程 $SVC-weekly.timer 先停著，裝完會打開"
fi
BUSY="$(holders)"
if [ -n "$BUSY" ]; then
  for pid in $BUSY; do echo "!! PID $pid 還在使用這份安裝： $(tr '\0' ' ' 2>/dev/null <"/proc/$pid/cmdline" || true)"; done
  echo "   請確認後停掉它（例如手動跑的 run.sh），再重跑這支。"
  exit 1
fi
echo "    ✓ 沒有行程開著資料庫"

# data/ 只備份、不拷回；舊程式（含 .venv）整份複製一份，新版裝不起來才退得回去
if [ -d "$DEST" ] && [ -n "$(ls -A "$DEST")" ]; then
  mkdir -p "$BACKUP_ROOT"
  BK="$(mktemp -d "$BACKUP_ROOT/$(date +%Y%m%d_%H%M%S)_XXXX")"
  mkdir "$BK/data" "$BK/program"
  if [ -f "$DBFILE" ]; then
    ( cd "$SRC" && PYTHONDONTWRITEBYTECODE=1 "$PYBIN" -m webvuln.dbbackup "$DBFILE" "$BK/data/vuln.db" )
    echo "    ✓ 資料庫已線上備份： $BK/data/vuln.db"
  fi
  for item in "$DEST/data"/* "$DEST/data"/.[!.]* "$DEST/data"/..?*; do
    [ -e "$item" ] || [ -L "$item" ] || continue
    case "${item##*/}" in vuln.db|vuln.db-wal|vuln.db-shm|vuln.db-journal|vuln.db.bak-*) continue ;; esac
    if [ -L "$item" ] && [ -d "$item" ]; then
      echo "    ⚠ $item 是符號連結（指到 $(readlink -f "$item")），備份它的實際內容"
      mkdir "$BK/data/${item##*/}"
      cp -a "$item/." "$BK/data/${item##*/}/"
    elif [ -L "$item" ]; then
      echo "    ⚠ $item 是符號連結，備份它的實際內容"
      cp -pL "$item" "$BK/data/"
    else
      cp -a "$item" "$BK/data/"
    fi
  done
  if [ -n "$UPLOAD_DIR" ]; then
    case "$UPLOAD_DIR" in /*) : ;; *) UPLOAD_DIR="$DEST/$UPLOAD_DIR" ;; esac
    case "$(realpath -m -- "$UPLOAD_DIR")/" in
      "$DEST"/data/*) : ;;
      *)
        echo "    ⚠ 原服務設了 WEBVULN_UPLOAD_DIR=$UPLOAD_DIR（在 data/ 外面）。重裝後的服務設定不會帶這一項，"
        echo "      裝完請把它加回 $UNITFILE ，否則舊附件會讀不到。"
        if [ -d "$UPLOAD_DIR" ]; then
          mkdir "$BK/upload_dir"
          cp -a "$UPLOAD_DIR/." "$BK/upload_dir/"
          echo "      附件實際內容已備份到 $BK/upload_dir"
        fi ;;
    esac
  fi
  echo "    ✓ 附件等其他檔案已備份到 $BK/data （舊的資料庫備份檔 vuln.db.bak-* 留在原 data/，不重複拷）"
  chmod --reference="$DEST" "$BK/program"
  chown --reference="$DEST" "$BK/program"
  find "$DEST" -mindepth 1 -maxdepth 1 ! -name 'data' -exec cp -a -t "$BK/program" {} +
  [ ! -f "$UNITFILE" ] || cp -p "$UNITFILE" "$BK/unit.service"
  write_restore
  echo "    ✓ 舊程式已備份，還原步驟在 $BK/RESTORE.txt"
fi

# 換程式前先停用開機自啟：就算被 kill -9 或斷電，重開機也不會用半套程式啟動（裝完 install-service.sh 會再打開）
[ ! -f "$UNITFILE" ] || systemctl disable "$SVC" >/dev/null 2>&1
TOUCHED=1
if [ "$SRC" = "$DEST" ]; then
  echo "    已在 $DEST，略過複製"
else
  mkdir -p "$DEST"
  # 清掉舊程式(保留 data)，再把新程式複製進去(排除 .venv 與 data)
  find "$DEST" -mindepth 1 -maxdepth 1 ! -name 'data' -exec rm -rf {} +
  ( cd "$SRC" && tar cf - --exclude=./.venv --exclude=./data . ) | ( cd "$DEST" && tar xf - )
fi
cd "$DEST"

echo
echo "==> [2/5] 建 .venv、裝相依"
echo "    使用 $PYBIN（$("$PYBIN" -V 2>&1)）"
rm -rf "${DEST:?}/.venv"        # 重裝：重建乾淨的 venv
PYTHON="$PYBIN" bash deploy/install.sh

echo
echo "==> [3/5] 設成 systemd 服務"
PORT="$PORT" NO_AUTH="$NO_AUTH" bash deploy/install-service.sh

echo
echo "==> [4/5] 防火牆"
if [ "$OPEN_FIREWALL" = "1" ] && command -v firewall-cmd >/dev/null 2>&1; then
  firewall-cmd --add-port="${PORT}/tcp" --permanent >/dev/null 2>&1 || true
  firewall-cmd --reload >/dev/null 2>&1 || true
  echo "    已開 ${PORT}/tcp"
else
  echo "    略過（無 firewall-cmd 或 OPEN_FIREWALL=0）"
fi

echo
echo "==> [5/5] 確認服務已啟動"
# install-service.sh 已 enable --now＋重啟；這裡再明確確認一次（含開機啟動與健康檢查）
systemctl is-active --quiet "$SVC" && echo "    ✓ 服務 $SVC 執行中（active）" || { echo "    !! 服務未啟動，嘗試啟動…"; systemctl enable --now "$SVC" || true; }
systemctl is-active --quiet "$SVC" || { echo "    !! 服務 $SVC 起不來"; exit 1; }
systemctl is-enabled --quiet "$SVC" && echo "    ✓ 已設為開機自動啟動" || echo "    !! 未設開機啟動"
if command -v curl >/dev/null 2>&1; then
  for i in 1 2 3 4 5 6 7 8 9 10; do
    case "$(curl -s -m 3 "http://127.0.0.1:${PORT}/api/health" 2>/dev/null)" in
      *ok*) echo "    ✓ 後端有回應（埠 ${PORT}）"; break ;;
    esac
    sleep 1
  done
fi

DONE=1
if [ "$TIMER" = "1" ]; then
  systemctl start "$SVC-weekly.timer" && echo "    ✓ 週報排程已打開" || echo "    !! 週報排程沒打開，請手動： systemctl start $SVC-weekly.timer"
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo "════════════════════════════════════════════════"
echo " ✅ 安裝完成，服務已啟動"
[ -z "$BK" ] || echo "    重裝前備份： $BK"
echo "    開瀏覽器： http://${IP:-<本機IP>}:${PORT}"
echo "    首次無資料 → 右上角「其他功能 → 重新選擇檔案」上傳弱點彙總 Excel"
echo "    服務重啟： systemctl restart $SVC"
echo "    看紀錄　： journalctl -u $SVC -n 50 --no-pager"
echo "    之後改版用 PATCH（sudo bash patch.sh），不用再跑這支"
echo "════════════════════════════════════════════════"
