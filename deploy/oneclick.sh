#!/usr/bin/env bash
# ============================================================
# 一鍵安裝＋設定（只給「全新機器的首次安裝」）：在 /tmp 解壓後，直接跑這一支。
#   cd <解壓出來的目錄>
#   sudo bash deploy/oneclick.sh
#
# 會自動：① 把程式搬到固定位置（預設 /opt/patchweb/src；/tmp 會被清、服務也不能裝在 /tmp）
#          ② 建 .venv、裝相依（需 Python 3.10+、可連網）
#          ③ 設成 systemd 服務（開機自動起、掛了自動重啟、專用帳號）
#          ④ 開防火牆
# 不做重裝、不做更新：這台只要看得出裝過（安裝位置非空、有相關的 systemd 服務、服務或 run.sh 在跑），
# 就在動任何東西之前中止。更新改版用 PATCH（patch.sh）。
# 可用環境變數覆蓋：
#   DEST=/opt/patchweb/src   安裝位置（要不存在或是空目錄）
#   SVC=webvuln   RUN_AS=webvuln   服務名／執行帳號
#   PORT=3100  NO_AUTH=1      埠／免登入(1=免登入可寫入；正式要密碼設 0)
#   OPEN_FIREWALL=1           是否開防火牆(0=不開)
# ============================================================
set -euo pipefail
umask 022

DEST="${DEST:-/opt/patchweb/src}"
PORT="${PORT:-3100}"
NO_AUTH="${NO_AUTH:-1}"
OPEN_FIREWALL="${OPEN_FIREWALL:-1}"
SVC="${SVC:-webvuln}"

[ "$(id -u)" = "0" ] || { echo "!! 請用 root 執行： sudo bash $0"; exit 1; }

SRC="$(cd "$(dirname "$0")/.." && pwd -P)"   # 目前程式所在(可能在 /tmp)
[ -d "$SRC/webvuln" ] || { echo "!! $SRC 底下沒有 webvuln/，請在解壓出來目錄的 deploy/ 裡執行這支"; exit 1; }
DEST="$(realpath -m -- "$DEST")"              # 轉成絕對路徑（相對路徑、..、符號連結）

echo "════════════════════════════════════════════════"
echo " 一鍵安裝 CL_WebVuln 弱點彙總網頁版（首次安裝）"
echo " 來源： $SRC"
echo " 安裝到： $DEST　｜　服務 $SVC　｜　埠 $PORT　｜　免登入 NO_AUTH=$NO_AUTH"
echo "════════════════════════════════════════════════"

# ===== 0. 先看這台是不是裝過。這一段只讀不寫；看不準的一律當作裝過 =====
refuse() {
  echo
  echo "!! $*"
  echo
  echo "   這台看起來已經裝過（或無法確定沒裝過），所以中止。沒有停任何服務、沒有動任何檔案。"
  echo "   更新版本請用 patch（照 PATCH 交接 SOP：開發機產 patch → 目標機解開後 bash patch.sh）。"
  echo "   真的要全新重裝：請先手動備份資料、停掉服務，把舊安裝與它的 systemd unit 移走，再重跑這支。"
  exit 1
}

case "$DEST" in *[[:space:]]*) echo "!! 安裝位置有空白，服務設定檔寫不進去： $DEST"; exit 1 ;; esac
case "$DEST/" in "$SRC"/*) refuse "安裝位置 $DEST 和解壓目錄是同一個地方（或在它裡面）。首次安裝請先解壓到別處（例如 /tmp）" ;; esac

if [ -e "$DEST" ] || [ -L "$DEST" ]; then
  [ -d "$DEST" ] || refuse "$DEST 已經存在，而且不是目錄"
  [ ! -e "$DEST/.git" ] || refuse "$DEST 底下有 .git（開發工作區）"
  LEFT="$(ls -A -- "$DEST")" || refuse "讀不到 $DEST"
  [ -z "$LEFT" ] || refuse "$DEST 不是空的： $(printf '%s' "$LEFT" | tr '\n' ' ' | cut -c1-200)"
fi
OUTSIDE_DB="$(dirname "$DEST")/data/vuln.db"
[ ! -e "$OUTSIDE_DB" ] || refuse "已經有資料庫： $OUTSIDE_DB"

# systemd：問它認不認得同名服務，再翻所有 unit 檔（含 drop-in）
command -v systemctl >/dev/null 2>&1 || { echo "!! 這台沒有 systemctl，這支只支援有 systemd 的 Linux"; exit 1; }
for name in "$SVC" "$SVC-weekly" webvuln patchweb; do
  state="$(systemctl show -p LoadState "$name" 2>/dev/null)" || refuse "問不到 systemd（systemctl show $name 失敗）"
  [ "${state#LoadState=}" = "not-found" ] || refuse "systemd 裡已經有服務 $name（${state:-沒有回應}）"
done
DEST_RE="$(printf '%s' "$DEST" | sed 's/[][\\.^$*+?(){}|]/\\&/g')"
for dir in /etc/systemd/system /run/systemd/system /usr/local/lib/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
  [ -d "$dir" ] || continue
  files="$(find -H "$dir" \( -name '*.service' -o -name '*.timer' -o -name '*.conf' \))" || refuse "讀不完整 $dir"
  while IFS= read -r f; do
    [ -f "$f" ] || continue                       # 指到 /dev/null 或斷掉的連結
    [ -r "$f" ] || refuse "讀不到 $f"
    ! grep -qE "webvuln\.(main|weekly)|${DEST_RE}(/|[[:space:]\"']|\$)" "$f" || refuse "已經有相關的 systemd 設定： $f"
  done <<< "$files"
done

# 手動跑的（run.sh 或直接下 uvicorn）
[ -d /proc/self/fd ] || refuse "這台沒有 /proc，無法確認有沒有在跑"
for p in /proc/[0-9]*; do
  if tr '\0' ' ' 2>/dev/null <"$p/cmdline" | grep -qE 'uvicorn.* webvuln\.main:app'; then
    refuse "弱點彙總網頁版正在執行中（PID ${p#/proc/}）"
  fi
done
echo "    ✓ 沒有發現既有安裝"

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

# ===== 從這裡開始改東西 =====
# 上面已確認原本沒有任何安裝與服務，所以失敗時停掉的一定是這次自己建的
DONE=0
on_exit() {
  rc=$?
  set +e                      # 畫面斷線時 echo 會失敗，不能因此中途跳出
  trap '' INT HUP TERM
  [ "$DONE" = "0" ] || return 0
  UNIT="/etc/systemd/system/$SVC.service"
  [ ! -f "$UNIT" ] || systemctl disable --now "$SVC" >/dev/null 2>&1
  echo
  echo "!! 首次安裝沒有完成（結束碼 $rc）。"
  [ ! -f "$UNIT" ] || echo "   這次建的服務 $SVC 已停止並停用開機自啟。"
  echo "   排除上面的問題後，先把這次裝到一半的東西移開（下面照順序貼），再重跑這支："
  [ ! -e "$DEST" ] || echo "     mv -n $DEST $DEST.failed-$(date +%Y%m%d_%H%M%S)"
  if [ -f "$UNIT" ]; then
    echo "     mv -n $UNIT $UNIT.failed-$(date +%Y%m%d_%H%M%S)"
    echo "     systemctl daemon-reload"
  fi
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 129' HUP
trap 'exit 143' TERM

echo
echo "==> [1/5] 複製程式到固定位置 $DEST"
mkdir -p "$DEST"
( cd "$SRC" && tar cf - --exclude=./.venv --exclude=./data . ) | ( cd "$DEST" && tar xf - )
cd "$DEST"

echo
echo "==> [2/5] 建 .venv、裝相依"
echo "    使用 $PYBIN（$("$PYBIN" -V 2>&1)）"
PYTHON="$PYBIN" bash deploy/install.sh

echo
echo "==> [3/5] 設成 systemd 服務"
SVC="$SVC" PORT="$PORT" NO_AUTH="$NO_AUTH" bash deploy/install-service.sh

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

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo "════════════════════════════════════════════════"
echo " ✅ 安裝完成，服務已啟動"
echo "    開瀏覽器： http://${IP:-<本機IP>}:${PORT}"
echo "    首次無資料 → 右上角「其他功能 → 重新選擇檔案」上傳弱點彙總 Excel"
echo "    服務重啟： systemctl restart $SVC"
echo "    看紀錄　： journalctl -u $SVC -n 50 --no-pager"
echo "    之後改版用 PATCH（sudo bash patch.sh），不用再跑這支"
echo "════════════════════════════════════════════════"
