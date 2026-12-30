# CL_WebVuln 執行說明（V2）

弱點彙總網頁版：FastAPI + SQLite（內部工具）。沿用單機版整套前端（畫面一模一樣），
加上伺服器端新功能（承辦管線／結案統計／缺口示警／原封匯出／登入）。
> 部署主機 IP／實際路徑屬內網識別，不寫進此公開檔；見本機（非公開）部署筆記。

## 一鍵安裝＋設定＋起服務（只用於全新機器的首次安裝）

在 /tmp 解開 repo 後，直接跑一支：自動搬到 /opt、建 venv、裝相依、設 systemd 服務並**啟動**、開防火牆。
需 Python 3.10+、可連網。

```bash
cd cl_patchweb-main          # 解壓出來的目錄
sudo bash deploy/oneclick.sh
```

- **已經裝過的機器不要用它，更新一律走 patch**（解開 patch 後 `bash patch.sh`）。
  腳本看到安裝位置非空、有相關的 systemd 服務、或服務／`run.sh` 正在跑，就直接中止，不會動任何東西。
- 安裝路徑含符號連結（例如 `/opt` 指向 `/var/opt`）會中止，照畫面印的實際路徑用 `DEST=` 重跑。
- 首次安裝中途失敗時，照畫面印的指令把裝到一半的東西移開後再重跑。

覆蓋選項：`DEST=/opt/patchweb/src SVC=webvuln PORT=3100 NO_AUTH=1 OPEN_FIREWALL=1`（環境變數）。

## 手動安裝（分步）

```bash
# 1) 取得程式
git clone <本 repo> && cd cl_patchweb   # 或把 APP/ 內容放到目標目錄後 cd 進去
# 2) 安裝（建 venv＋裝相依；需 Python 3.10+）
bash deploy/install.sh
# 3) 啟動（預設 http://0.0.0.0:3100，測試期免登入）
bash deploy/run.sh
```

- 換埠：`PORT=8080 bash deploy/run.sh`
- 開登入（寫入需登入）：`WEBVULN_NO_AUTH=0 bash deploy/run.sh`，再用 `python -m webvuln.useradmin add <帳號> admin` 建帳號。
- 開機常駐：見 `ops/patchweb.service.example`（systemd）。
- 防火牆：`sudo firewall-cmd --add-port=3100/tcp --permanent && sudo firewall-cmd --reload`
- 首次無資料時會顯示上傳畫面：用「選擇檔案」或拖放弱點彙總報告 Excel（沿用單機版解析），
  上傳同時會存進伺服器，之後所有人開頁都直接看得到（不必重傳）。

### 離線一鍵安裝包（全新 Linux、無網路、連 Python 都沒有）

目標機不能連網、也沒裝 Python 時，用「離線安裝包」：在**有網路的機器**產出單一 tar.gz
（自帶可攜 CPython 3.11 ＋ 全相依離線 wheels），拷到目標機解開即裝，全程不連網。

```bash
# 有網路的機器：產出安裝包（約 60MB，落在 dist/install/，不進版控）
python .project/make_install_pack.py
# 目標機（Linux x86_64）：
tar xzf CL_WebVuln_離線安裝包_*.tar.gz && cd CL_WebVuln_installpack
bash setup.sh      # 解可攜 python＋離線裝相依（不連網、不動系統、不需 root）
bash run.sh        # 啟動 http://0.0.0.0:3100
```
平台鎖 Linux x86_64 / CPython 3.11；要別的平台改 `.project/make_install_pack.py` 的 `TARGET_*`。

## 本機開發

```bash
cd APP
py -m pip install -r requirements.txt        # 需 Python 3.10+（union 型別語法）
py -m webvuln.seed                            # 載入示範假資料（真實資料走匯入）
py -m uvicorn webvuln.main:app --host 127.0.0.1 --port 3100
# 開 http://127.0.0.1:3100
```

測試：`cd APP && py -m pytest -q`（目前 42 passed）

## 帳號 / 登入（W4）

讀取免登入；寫入（推進承辦申請狀態等）需登入，且限 `admin` / `承辦`。密碼用 stdlib pbkdf2（零外部相依）。

```bash
# 建帳號（密碼從 WEBVULN_PWD 取，沒設就隨機產生並印出一次）
WEBVULN_PWD=請改我 py -m webvuln.useradmin add <帳號> admin --name 管理員
py -m webvuln.useradmin add <帳號> 承辦            # 不給 WEBVULN_PWD → 印臨時密碼
py -m webvuln.useradmin list                        # 列出帳號
py -m webvuln.useradmin passwd <帳號>               # 重設密碼
```

登入 API：`POST /api/login {username,password}`（設 httponly cookie）、`POST /api/logout`、`GET /api/me`。
維護時可設 `WEBVULN_DISABLE_WRITE=1` 暫停所有寫入。正式機上 TLS 後設 `WEBVULN_COOKIE_SECURE=1`。
日後轉 AD：設 `WEBVULN_AUTH_BACKEND=ad`（seam 已留於 `security.authenticate`，實作待 W4-B）。

## 匯入資料

- 網頁右上「匯入 JSON」，或 `py -m webvuln.seed` 種子。
- 契約：`POST /api/import`，body =
  ```json
  { "source_file": "報告.xlsx", "findings": [
    { "host":"...","owner":"...","severity":"Critical","department":"...",
      "sheet_key":"1-...","plugin_id":"10420","name":"...",
      "remediation_due":"2026-06-01","first_extension_due":null,"exception_due":null,
      "close_status":"未結案","close_date":null,"remark":null } ] }
  ```
  日期為 ISO（前端已解析民國年）、severity 已正規化、close_status 已分類；後端算 effective_due/stage。
- ⏳ 待補（S3）：接單機版 `sheets.js/analysis.js/profiles.js` 做「上傳 Excel → 前端解析 → /api/import」。目前用 JSON/種子。

## 部署（內部 Linux 主機）

以服務帳號執行，SQLite 檔放主機本機、以環境變數指定：

```bash
python3.11 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export WEBVULN_DB_URL="sqlite:////<部署資料目錄>/vuln.db"   # 實際路徑見內網部署筆記
python -m uvicorn webvuln.main:app --host 0.0.0.0 --port 3100
```

常駐用 systemd（見 `ops/patchweb.service.example`）。備份 SQLite 用 online backup，勿於寫入中直接複製檔。

## 從單檔備份手動還原

先分清楚要還原的是哪一種備份檔：

- **2026-12-29 線上備份修正版（P11 之後）套用後產生的**：線上備份（`.backup`），**單一完整檔**，沒有對應的 `-wal`／`-shm`。
- **更早的 `vuln.db.bak-YYYYMMDD_HHMMSS`**（建帳號腳本舊版用 `cp -p`，只拷主檔）：**可能缺最後幾筆**（缺當時還在 `-wal` 裡的資料），
  檔案本身檢查不出來。能選就選修正版之後的備份；只能用它時，還原後一定要核對資料。
- **更早的 `bak-before-*`**：舊做法另外拷了附屬檔，**要跟主檔一起複製**成 `vuln.db-wal`、`vuln.db-shm` 之後才能啟服務。
  檔名有兩種：`<備份檔>-wal`／`<備份檔>-shm`；啟動轉換的是 `vuln.db-wal.bak-before-rowkey-時間`／`vuln.db-shm.bak-before-rowkey-時間`。
  步驟 4 的指令兩種都會找。

還原後，備份時間點之後的變更會不見。以下用 root 做；`<服務名>` 依安裝時的設定（預設 `webvuln`，可用 `systemctl list-units` 查），
資料庫路徑看服務設定裡的 `WEBVULN_DB_URL`。

1. 先停週報排程再停服務：`systemctl stop <服務名>-weekly.timer`（沒裝週報排程就略過），接著 `systemctl stop <服務名>`
   （用 `run.sh` 手動跑的，停掉那個行程）。
2. 確認沒有行程持有資料庫：`cd <資料庫所在目錄>` 後執行 `fuser -v vuln.db vuln.db-wal vuln.db-shm`（或 `lsof` 同樣三個檔）。
   沒有列出任何行程才往下做；這台沒有這兩個指令就先裝好或請系統管理員確認，不要跳過。
3. 把現有三個檔搬到旁邊（**不要刪**；`-wal`、`-shm` 不一定存在，有就要一起搬，留著會弄壞還原後的資料庫）：
   ```bash
   OLD="restore-old-$(date +%Y%m%d_%H%M%S)" && mkdir "$OLD"
   for f in vuln.db vuln.db-wal vuln.db-shm; do [ -e "$f" ] && mv -n "$f" "$OLD/"; done
   ls -l "$OLD"; ls vuln.db vuln.db-wal vuln.db-shm 2>/dev/null   # 第二個指令應該什麼都沒列出
   ```
4. 把備份**複製**回來（備份檔本身留著），擁有者與權限比照原檔。用**同一個終端機**（要沿用步驟 3 的 `OLD`），
   第一行填備份主檔的檔名，整段貼上：
   ```bash
   B=<要還原的備份檔>
   W="$B-wal"; S="$B-shm"
   case "$B" in *vuln.db.bak-before-rowkey-*) [ -e "$W" ] || { W="${B/vuln.db.bak/vuln.db-wal.bak}"; S="${B/vuln.db.bak/vuln.db-shm.bak}"; } ;; esac
   put_back() {   # 目的檔已存在、複製或比對失敗都會回報失敗
     if [ -e "$2" ]; then echo "!! $2 已經存在"; return 1; fi
     cp "$1" "$2" && cmp "$1" "$2" && chown --reference="$OLD/vuln.db" "$2" && chmod --reference="$OLD/vuln.db" "$2"
   }
   if put_back "$B" vuln.db &&
      { [ ! -e "$W" ] || put_back "$W" vuln.db-wal; } &&
      { [ ! -e "$S" ] || put_back "$S" vuln.db-shm; }
   then echo "還原檔案完成"; ls -l vuln.db*; else echo "!! 失敗：停在這裡，不要啟服務"; fi
   ```
   只有看到「還原檔案完成」才往下做。失敗就停下找原因；要重做本步，先把這次複製出來的 `vuln.db`、`vuln.db-wal`、`vuln.db-shm`
   搬到另一個資料夾。SELinux 為 Enforcing 的機器再執行 `restorecon -v vuln.db*`。
5. 啟服務：`systemctl start <服務名>`，再啟回週報排程 `systemctl start <服務名>-weekly.timer`（沒裝就略過）。
   停用期間若剛好跨過排程時間，啟回後會馬上補寄一次週報；不要補寄就先別啟排程，問過承辦再說。
6. 開頁確認資料是預期的時間點，並看 `journalctl -u <服務名> -n 50 --no-pager` 沒有資料庫錯誤。
   不對的話要退回：照步驟 1 停週報排程與服務、照步驟 2 確認沒有行程持有，然後（只搬這三個檔名，備份檔不要動）：
   ```bash
   BAD="restore-bad-$(date +%Y%m%d_%H%M%S)" && mkdir "$BAD"
   for f in vuln.db vuln.db-wal vuln.db-shm; do [ -e "$f" ] && mv -n "$f" "$BAD/"; done
   for f in vuln.db vuln.db-wal vuln.db-shm; do [ -e "$OLD/$f" ] && mv -n "$OLD/$f" "$f"; done
   ls -l vuln.db* "$BAD" "$OLD"
   ```
   再照步驟 5 啟回。
