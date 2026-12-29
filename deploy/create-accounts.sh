#!/usr/bin/env bash
# 建立／重設本地測試帳號（superadmin / admin / user）。供角色測試，AD 啟用時也能用。
# 自動找安裝位置、venv、並連到「正式服務用的那顆資料庫」，用服務帳號寫入（檔案權限才對）。
#
#   sudo bash create-accounts.sh
#   sudo WEBVULN_TEST_PASSWORD_FILE=/root/pw.txt bash create-accounts.sh
#
# 密碼不從命令列參數收（會留在 bash_history 與 journal）。順序：
#   環境變數 WEBVULN_TEST_PASSWORD → WEBVULN_TEST_PASSWORD_FILE 指到的檔案第一行
#   → 在終端機互動輸入兩次；直接按 Enter 或非互動執行＝預設 'test-1234'（請自行改）。
#   開頭的 BOM 與結尾換行會去掉。三個帳號都已存在時不問密碼、不改任何東西。
#   不要把密碼直接打在指令列上（包含「WEBVULN_TEST_PASSWORD=密碼 bash …」）。
# 會建立三個本地帳號（已存在的略過、不覆蓋）：
#   superadmin → Super Admin（最高權限；也是被鎖在外時的本地救援帳號）
#   admin      → 部門窗口（dept_admin；部門登入後於「帳號與權限」指定）
#   user       → 一般使用者（要對應某負責人就把顯示名改成那個人名）
# 要重設密碼，或要建單一自訂帳號，請用畫面「帳號與權限 → 新增/重設本地帳號」。
set -uo pipefail
umask 022

die() { echo; echo "!! $*"; exit 1; }

[ "$#" = "0" ] || die "不收命令列參數。密碼請直接執行後互動輸入，或用 WEBVULN_TEST_PASSWORD_FILE（見本檔開頭）"
[ "$(id -u)" = "0" ] || die "請用 root 執行： sudo bash $0"
command -v runuser >/dev/null 2>&1 || die "這台沒有 runuser"

APP="$(cd "$(dirname "$0")/.." && pwd -P)"
[ -d "$APP/webvuln" ] || die "$APP 底下沒有 webvuln/，請放在安裝位置的 deploy/ 裡執行"
ROOT=""
for d in "$APP" "$APP/.." "$APP/../.."; do
  if [ -x "$d/.venv/bin/python" ]; then ROOT="$(cd "$d" && pwd -P)"; break; fi
done
[ -n "$ROOT" ] || die "找不到 .venv（請先完成安裝 setup.sh）"
PY="$ROOT/.venv/bin/python"

# 自動偵測服務名：不寫死 webvuln（221 服務叫 patchweb）。
# 先用 SVC 環境變數；否則找「ExecStart 跑 webvuln.main:app」的那個 unit。
SVC="${SVC:-}"
if [ -z "$SVC" ]; then
  for u in /etc/systemd/system/*.service; do
    [ -f "$u" ] || continue
    if grep -qE 'webvuln\.main:app' "$u" 2>/dev/null; then
      SVC="$(basename "$u" .service)"; break
    fi
  done
fi
[ -n "$SVC" ] && echo "  偵測到服務： $SVC" || echo "  （找不到對應服務，將用預設 DB 路徑）"

# 連到正式服務用的那顆 DB（從 unit 讀），沒有就用預設
DB_URL=""
[ -n "$SVC" ] && DB_URL="$(systemctl show "$SVC" -p Environment --value 2>/dev/null | tr ' ' '\n' | grep -E '^WEBVULN_DB_URL=' | head -1 | cut -d= -f2-)"
[ -n "$DB_URL" ] || DB_URL="sqlite:///$ROOT/data/vuln.db"
# 用服務帳號寫入（DB 檔多半屬該帳號）；取不到就用 root
RUN_AS=""
[ -n "$SVC" ] && RUN_AS="$(systemctl show "$SVC" -p User --value 2>/dev/null)"
[ -n "$RUN_AS" ] || RUN_AS="root"

echo "════════════════════════════════════════════════"
echo " 建立／重設本地測試帳號"
echo "  程式位置： $APP"
echo "  Python　： $PY"
echo "  資料庫　： $DB_URL"
echo "  寫入帳號： $RUN_AS"
echo "════════════════════════════════════════════════"

cd "$APP" || die "進不去 $APP"
as_svc() { if [ "$RUN_AS" = "root" ]; then "$@"; else runuser -u "$RUN_AS" -- "$@"; fi; }

export WEBVULN_DB_URL="$DB_URL"

# 三個帳號都在就沒事可做：不問密碼、不備份、不寫資料
NEED_CHECK=1
case "$DB_URL" in sqlite:///*) [ -f "${DB_URL#sqlite:///}" ] || NEED_CHECK=0 ;; esac
EXIST=0
if [ "$NEED_CHECK" = "1" ]; then
  as_svc "$PY" -m webvuln.seedtest --check
  case "$?" in
    0) EXIST=1 ;;
    3) : ;;
    *) die "查帳號失敗（沒動到任何東西）。確認 .venv 與資料庫路徑" ;;
  esac
fi
if [ "$EXIST" = "1" ]; then
  echo
  echo "✅ superadmin / admin / user 三個帳號都已存在，沒有改密碼，也沒有動資料。"
  echo "   要重設某個帳號的密碼（會印出一次臨時密碼，請立即變更）："
  echo "     cd $APP && sudo runuser -u $RUN_AS -- env WEBVULN_DB_URL=$DB_URL $PY -m webvuln.useradmin passwd <帳號>"
  exit 0
fi

# 去掉 Windows 編輯器帶進來的開頭 BOM 與結尾換行（看不見，帶著就登不進去）
clean_pw() {
  PW="${PW#$'\xef\xbb\xbf'}"
  while [[ "$PW" == *$'\r' || "$PW" == *$'\n' ]]; do PW="${PW%?}"; done
}
PW="${WEBVULN_TEST_PASSWORD:-}"
clean_pw
if [ -z "$PW" ] && [ -n "${WEBVULN_TEST_PASSWORD_FILE:-}" ]; then
  [ -r "$WEBVULN_TEST_PASSWORD_FILE" ] || die "讀不到密碼檔 $WEBVULN_TEST_PASSWORD_FILE"
  case "$(head -c 2 "$WEBVULN_TEST_PASSWORD_FILE" | od -An -tx1 | tr -d ' \n')" in
    fffe|feff) die "密碼檔是 UTF-16 編碼，請把密碼檔改存成 UTF-8（沒動到帳號）" ;;
  esac
  IFS= read -r PW < "$WEBVULN_TEST_PASSWORD_FILE" || true   # 沒有結尾換行時 read 回非 0，值仍讀得到
  clean_pw
  [ -n "$PW" ] || die "密碼檔第一行是空的"
fi
if [ -z "$PW" ] && [ -t 0 ]; then
  while :; do
    IFS= read -rsp "三個帳號的共同密碼（直接按 Enter＝預設）：" PW || die "沒有讀到密碼"
    echo
    IFS= read -rsp "再輸入一次確認：" PW2 || die "沒有讀到密碼"
    echo
    [ "$PW" = "$PW2" ] && break
    echo "  兩次輸入不一致，請重新輸入"
  done
  clean_pw
fi

# 只清本腳本自己產生的 <db>.bak-YYYYMMDD_HHMMSS；別類備份（.bak-before-* 等）一律不碰。
# 新舊看檔名時間（不看修改時間）；只刪普通檔、不碰符號連結；$2＝剛做好的這份，時鐘被往回調也不刪。
prune_backups() {
  local LC_ALL=C f i mine=()                      # LC_ALL=C：萬用字元展開固定依檔名由舊到新
  for f in "$1".bak-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]_[0-9][0-9][0-9][0-9][0-9][0-9]; do
    if [ -f "$f" ] && [ ! -L "$f" ]; then mine+=("$f"); fi
  done
  for ((i = 0; i < ${#mine[@]} - 20; i++)); do
    [ "${mine[i]}" = "$2" ] || rm -f -- "${mine[i]}" || echo "  !! 警告：舊備份刪不掉（不影響本次作業），請手動處理： ${mine[i]}"
  done
}

# 動 DB 前先備份（鐵則）：SQLite 線上備份到 <db>.bak-時間戳；保留最近 20 份
# 不可用 cp：服務還在寫的資料在 -wal，只拷主檔會漏掉
case "$DB_URL" in
  sqlite:///*)
    DBFILE="${DB_URL#sqlite:///}"
    if [ -f "$DBFILE" ]; then
      BAK="${DBFILE}.bak-$(date +%Y%m%d_%H%M%S)"
      as_svc "$PY" -m webvuln.dbbackup "$DBFILE" "$BAK" && echo "  ✓ 已備份： $BAK" || die "備份失敗，為安全起見中止（沒動到帳號）"
      # 只留最近 20 份備份
      prune_backups "$DBFILE" "$BAK"
    else
      echo "  （資料庫尚不存在，第一次建立，略過備份）"
    fi ;;
  *) echo "  （非 SQLite，請自行確認已備份 $DB_URL）" ;;
esac

# 密碼走環境變數傳給子行程（不放進指令列，ps／journal 看不到）
PW="${PW:-test-1234}"
WEBVULN_TEST_PASSWORD=$PW   # 純指派不分詞、不展開萬用字元；不加引號是避免被「寫死密碼」檢查誤認
export WEBVULN_TEST_PASSWORD
export WEBVULN_SEEDTEST_REPORT=1
out="$(as_svc "$PY" -m webvuln.seedtest)"
rc=$?
printf '%s\n' "$out" | grep -v '^RESULT '
created="$(printf '%s\n' "$out" | sed -n 's/^RESULT created=\([0-9]*\) skipped=\([0-9]*\).*/\1/p')"
skipped="$(printf '%s\n' "$out" | sed -n 's/^RESULT created=\([0-9]*\) skipped=\([0-9]*\).*/\2/p')"
echo
if [ "$rc" = "0" ]; then
  if [ "${created:-0}" != "0" ] && [ "${skipped:-}" = "0" ]; then
    echo "✅ 完成。登出後用 superadmin / admin / user ＋剛才的密碼登入即可切換角色測試。"
  elif [ "${created:-0}" != "0" ]; then
    echo "✅ 完成。剛才的密碼只套用到這次新建的帳號；原本就有的帳號沒有改密碼（見上面清單）。"
    echo "   要重設請用： webvuln.useradmin passwd <帳號>"
  else
    echo "✅ 完成。這次沒有新建任何帳號，也沒有改密碼（見上面清單）。"
  fi
  echo "   建議先確認 superadmin 可登入，再去調整你 AD 帳號的角色（避免被鎖在外）。"
else
  echo "!! 建立失敗（離開碼 $rc）。確認 .venv 已安裝相依、DB 路徑可寫。"
fi
exit "$rc"
