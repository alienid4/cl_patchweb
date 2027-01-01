"""SQLAlchemy 2.0 資料模型（快照式）。

import_batch：一次上傳＝一版快照；finding：明細，屬於某快照。
每次上傳新增一版、不覆蓋；查詢預設看 is_latest=True 那版。歷史留著供趨勢。
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ImportBatch(Base):
    __tablename__ = "import_batch"

    id: Mapped[int] = mapped_column(primary_key=True)
    imported_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    source_file: Mapped[str | None] = mapped_column(String(500))
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    is_latest: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    note: Mapped[str | None] = mapped_column(Text)
    # 這批的衍生欄位（到期日／階段／結案分類）是用哪一版規則算的（logic.RULES_VERSION，V2.110）。
    # 跟程式目前的規則版本不同 → 前端開頁時由管理者就地重算（不新增批次），見 importcheck.recompute
    rules_version: Mapped[str | None] = mapped_column(String(40))
    # 匯入檢核報告（V2.110）：日期讀不到、缺期限、申請無日期、工作表／欄位消失、消失的項目、舊檔覆蓋…
    import_report: Mapped[dict | None] = mapped_column(JSON)

    findings: Mapped[list["Finding"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", passive_deletes=True
    )
    sheets: Mapped[list["SheetColumns"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", passive_deletes=True
    )


class SheetColumns(Base):
    """每張來源工作表的欄位清單＋順序（供原封匯出 1:1 還原欄序）。"""
    __tablename__ = "sheet_columns"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("import_batch.id", ondelete="CASCADE"), index=True
    )
    sheet_key: Mapped[str] = mapped_column(String(100))
    columns: Mapped[list] = mapped_column(JSON)  # 有序欄名 list

    batch: Mapped["ImportBatch"] = relationship(back_populates="sheets")


class User(Base):
    """登入帳號（本地帳號；日後可切 AD，見 config.AUTH_BACKEND）。"""
    __tablename__ = "app_user"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))  # 本地帳號才有；AD 帳號留空
    display_name: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20), default="viewer", index=True)  # admin/承辦/viewer
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # #8 每週一自動寄部門週報：由本人(dept_admin)決定開/關，預設關(不煩少用的人)
    weekly_report: Mapped[bool] = mapped_column(Boolean, default=False)
    # 帳號註解（管理用，自由填）；建議格式：員編_姓名_部門_用途，例 01000000_某某_某部_系統代號
    note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    # ── 匯入 AD 名單（V2.111）：負責人從沒登入也收得到催辦信；只存寄信需要的欄位（不存電話／分機）──
    employee_id: Mapped[str | None] = mapped_column(String(50), index=True)   # AD employeeID（員編）
    ad_department: Mapped[str | None] = mapped_column(String(200))   # AD 部門（長名，僅供參考；不影響窗口範圍用的 department）
    manager_name: Mapped[str | None] = mapped_column(String(100))    # AD 主管（manager DN 的 CN 中文名）
    manager_email: Mapped[str | None] = mapped_column(String(200))   # AD 主管信箱：升級副本優先用這個
    # 信箱來源：ad_import（匯入 AD 名單）／manual（帳號與權限手填）／空（AD 登入或舊資料）
    email_source: Mapped[str | None] = mapped_column(String(20))
    email_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)   # 最近一次跟 AD 名單核對的時間
    email_note: Mapped[str | None] = mapped_column(String(300))      # 信箱被清掉的原因（例：AD 已停用）
    # 身分衝突（帳號已綁的員編 ≠ AD 唯一同名者）：有值＝這個名字的催辦信先轉部門窗口，直到管理者確認
    ad_conflict: Mapped[str | None] = mapped_column(String(300))
    ad_bound_by: Mapped[str | None] = mapped_column(String(100))     # 管理者人工指定「這個負責人＝這位員編」的人
    ad_bound_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # 部門來源（V2.112，見 deptmap.py）：ad_auto＝AD 部門自動對應到 Excel 短名；manual＝帳號與權限手填；空＝舊資料（視同手填）
    department_source: Mapped[str | None] = mapped_column(String(20))


class DirectoryEntry(Base):
    """員工名錄＋群組信箱（V2.113，見 directory.py）。person 由 AD 名單匯入刷新；group 由管理者維護。不存電話／分機。"""
    __tablename__ = "directory_person"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), default="person", index=True)     # person／group
    employee_id: Mapped[str | None] = mapped_column(String(50), unique=True, index=True)   # group 為空
    chinese_name: Mapped[str] = mapped_column(String(100), index=True)   # names.owner_key；group＝群組名
    group_key: Mapped[str | None] = mapped_column(String(100), unique=True)   # 群組正規化名（唯一）；person 為空
    display_name: Mapped[str | None] = mapped_column(String(200))
    ad_department: Mapped[str | None] = mapped_column(String(256))       # AD 原始部門
    department: Mapped[str | None] = mapped_column(String(200))          # 對應到的 Excel 部門（deptmap）
    email: Mapped[str | None] = mapped_column(String(200))
    manager_name: Mapped[str | None] = mapped_column(String(100))
    manager_email: Mapped[str | None] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    source: Mapped[str | None] = mapped_column(String(20))               # ad_import／ad_login／manual
    last_seen: Mapped[dt.datetime | None] = mapped_column(DateTime)      # 最近一次 AD 登入（V2.114）
    created_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=dt.datetime.now)
    disabled_reason: Mapped[str | None] = mapped_column(String(20))      # ad_disabled／absent／manual
    absent_count: Mapped[int | None] = mapped_column(Integer, default=0)  # 連續幾次匯入名單沒有這人
    login_conflict: Mapped[str | None] = mapped_column(String(300))      # AD 登入與名錄對不上（給管理者看）
    updated_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=dt.datetime.now)


class UserSession(Base):
    """伺服器端 session（cookie 帶隨機 token 對到這裡）。"""
    __tablename__ = "user_session"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class AuditLog(Base):
    """稽核：誰、何時、對什麼、做了什麼（寫入類動作一律留痕）。"""
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    username: Mapped[str | None] = mapped_column(String(100), index=True)
    action: Mapped[str] = mapped_column(String(50), index=True)  # login/logout/case_transition…
    target: Mapped[str | None] = mapped_column(String(200))      # e.g. case:123
    detail: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(String(64))


class Case(Base):
    """承辦疊加層：以弱點身分(穩定鍵)為主鍵的申請案，跨快照存活。

    快照(finding)每次匯入重生；case 不重生，只 reconcile：仍在最新快照→更新去正規化欄與 source_closed；
    不在→標 is_orphan(來源已消失，多半修好或移除)。申請管線狀態由承辦手動推進(見 logic.CASE_*)。
    """
    __tablename__ = "case_overlay"

    id: Mapped[int] = mapped_column(primary_key=True)
    vuln_key: Mapped[str] = mapped_column(String(400), unique=True, index=True)  # sheet|plugin|host(正規化)
    sheet_key: Mapped[str | None] = mapped_column(String(100))
    plugin_id: Mapped[str | None] = mapped_column(String(50))
    host: Mapped[str | None] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(200), index=True)
    owner: Mapped[str | None] = mapped_column(String(100), index=True)  # 去正規化：最新快照的承辦
    # 管理員在系統內改的負責人（覆蓋 Excel 來的值）；重匯時套回 finding，不會被洗掉
    owner_override: Mapped[str | None] = mapped_column(String(100))
    # 有人從名錄挑過的員編（W18）；owner_emp_for＝挑的時候的姓名鍵，負責人名字換了就不沿用
    owner_emp: Mapped[str | None] = mapped_column(String(50))
    owner_emp_for: Mapped[str | None] = mapped_column(String(100))
    # 記住「來源是誰時，管理員改成誰」（W32-E）：{來源姓名鍵: {owner, emp, emp_for, department}}；
    # 空（NULL）＝還沒記過（升版前的指定值在下次匯入時用最新一批的來源建立）
    owner_pins: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    # 管理員在系統內改的部門（負責人可能是別單位的人）；重匯時套回 finding，不會被洗掉
    department_override: Mapped[str | None] = mapped_column(String(200))
    # 被覆蓋前的 Excel 原值（V2.113）：清除覆蓋時立刻還原；每次匯入套回覆蓋前會更新成最新 Excel 值
    owner_excel: Mapped[str | None] = mapped_column(String(100))
    department_excel: Mapped[str | None] = mapped_column(String(200))
    # 管理追蹤備註（承辦回報「何時做什麼動作」管理人記這裡）；只存系統、不動 Excel 原備註
    track_note: Mapped[str | None] = mapped_column(Text)
    # 預計完成日（承辦回報、管理人登記）；結構化欄位，供週報彙總「預計 X 完成幾支」
    target_date: Mapped[dt.date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="未申請", index=True)
    note: Mapped[str | None] = mapped_column(Text)
    # 結案申請中(等複掃)時勾「已送複掃」的時間（W15）；是否有效一律看 logic.rescan_sent
    rescan_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    # reconcile 用
    last_seen_batch_id: Mapped[int | None] = mapped_column(Integer, index=True)
    is_orphan: Mapped[bool] = mapped_column(Boolean, default=False, index=True)  # 不在最新快照
    source_closed: Mapped[bool] = mapped_column(Boolean, default=False)          # 最新快照顯示已結案
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, default=dt.datetime.now, onupdate=dt.datetime.now
    )
    # 承辦最後推進管線狀態的時間（只在 transition 更新，reconcile 不動）；供可疑聲稱的匯入時間差比對
    status_changed_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    # 資安已確認結案的證據（2026-10-28；只在處理進度＝資安已確認結案時有值，清掉狀態就一起清）
    confirm_by: Mapped[str | None] = mapped_column(String(100))      # 確認人（資安窗口）
    confirm_date: Mapped[dt.date | None] = mapped_column(Date)       # 確認日期（≤ 今天）
    confirm_basis: Mapped[str | None] = mapped_column(String(500))   # 依據：email 主旨／iForm 編號…


class ApplyEvent(Base):
    """申請事件（W16，見 applyevents.py）：處理進度每變一次一列，只新增不刪，不跟案件／批次連動。"""
    __tablename__ = "apply_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    audit_id: Mapped[int | None] = mapped_column(Integer, unique=True, index=True)   # 來源操作紀錄；還原寫的＝空
    vuln_key: Mapped[str] = mapped_column(String(500), index=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    since: Mapped[dt.datetime | None] = mapped_column(DateTime)   # 還原帶來的原始標記時間（起算日用）
    action: Mapped[str] = mapped_column(String(50))
    progress: Mapped[str] = mapped_column(String(200), default="")
    batch_no: Mapped[int | None] = mapped_column(Integer)         # 批次修改第幾號
    undo_of: Mapped[int | None] = mapped_column(Integer)          # 這列是復原第幾號批次
    username: Mapped[str | None] = mapped_column(String(100))
    # 事件當下的歸屬：案件被清掉後靠這幾欄顯示與判斷權限範圍
    sheet_key: Mapped[str | None] = mapped_column(String(100))
    plugin_id: Mapped[str | None] = mapped_column(String(50))
    host: Mapped[str | None] = mapped_column(String(200))
    department: Mapped[str | None] = mapped_column(String(200))
    owner: Mapped[str | None] = mapped_column(String(100))


class AppSetting(Base):
    """系統設定(key-value，value 存 JSON 字串)。AD 連線設定等放這，Super Admin 於畫面編輯、免重部署。"""
    __tablename__ = "app_setting"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    value: Mapped[str | None] = mapped_column(Text)   # JSON
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, onupdate=dt.datetime.now)


class RoleGrant(Base):
    """角色指派紀錄（W23，見 roles.py）。撤銷／暫停只改 status，不刪。"""
    __tablename__ = "role_grant"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20), index=True)      # super_admin／company_ro／manager／dept_admin
    departments: Mapped[list | None] = mapped_column(JSON)          # 主管：可看部門；窗口：所屬部門
    status: Mapped[str] = mapped_column(String(10), default="active", index=True)   # active／suspended／revoked
    approval_no: Mapped[str | None] = mapped_column(String(100))    # R1／R2 必填
    reason: Mapped[str | None] = mapped_column(String(300))
    granted_by: Mapped[str | None] = mapped_column(String(100))
    granted_at: Mapped[dt.datetime | None] = mapped_column(DateTime, default=dt.datetime.now)
    suspended_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    suspend_reason: Mapped[str | None] = mapped_column(String(300))
    revoked_by: Mapped[str | None] = mapped_column(String(100))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    snapshot: Mapped[dict | None] = mapped_column(JSON)             # 指派當下名錄上的部門／主管／在職
    review_note: Mapped[str | None] = mapped_column(String(500))    # 沒暫停但要管理員看（最後一位管理員）


class Attachment(Base):
    """申請佐證文件：展延／例外申請的 WBS、理由說明等，掛在弱點(穩定鍵)上。

    以 vuln_key 關聯(跟 Case 疊加層同命)：重匯 Excel 不洗、對 Excel 唯讀。
    檔案實體存檔案系統(config.UPLOAD_DIR/stored_name)，此表只存 metadata；
    同內容(同 sha256)多筆共用一個實體檔，刪到最後一個參照才刪檔。
    """
    __tablename__ = "attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    vuln_key: Mapped[str] = mapped_column(String(400), index=True)  # sheet|plugin|host(正規化)
    sheet_key: Mapped[str | None] = mapped_column(String(100))
    plugin_id: Mapped[str | None] = mapped_column(String(50))
    host: Mapped[str | None] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(30), default="其他")  # 展延申請書/例外申請書/WBS/佐證/其他
    orig_name: Mapped[str] = mapped_column(String(300))            # 原始檔名(顯示用)
    stored_name: Mapped[str] = mapped_column(String(80), index=True)  # 實體檔名(uuid.ext)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    size: Mapped[int] = mapped_column(Integer, default=0)
    content_type: Mapped[str | None] = mapped_column(String(120))
    uploaded_by: Mapped[str | None] = mapped_column(String(100))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)


class MailLog(Base):
    """一鍵發送的逐封寄送紀錄（供「發信紀錄」查：誰在何時寄給誰、成功/失敗/轉窗口）。

    與 AuditLog 分開：AuditLog 記「動作」（寄送這批），MailLog 記「每一封」的結果明細。
    """
    __tablename__ = "mail_log"
    # 同一輪寄送的同一個收件項目只有一列（P18）；run_id 空的舊紀錄與告警信不受限。索引名與 db.py、alembic 相同
    __table_args__ = (Index("uq_mail_log_run_item", "run_id", "item_key", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sent_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    sender: Mapped[str | None] = mapped_column(String(100), index=True)   # 操作者員編
    owner: Mapped[str | None] = mapped_column(String(100))                # 該封對應的負責人
    to: Mapped[str | None] = mapped_column(String(300))                   # 實際收件人
    cc: Mapped[str | None] = mapped_column(String(500))
    mode: Mapped[str] = mapped_column(String(20), default="send")         # send/fallback/skip
    # 舊列：ok/partial/failed/skip。P18 逐封紀錄（run_id 有值）另有 pending/sending/uncertain/confirmed
    status: Mapped[str] = mapped_column(String(20), default="ok")
    count: Mapped[int] = mapped_column(Integer, default=0)                # 該封涵蓋的弱點數
    error: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[int | None] = mapped_column(Integer)                   # mail_run.id（P18）
    item_key: Mapped[str | None] = mapped_column(String(400))             # 本輪內的收件項目
    attempted_at: Mapped[dt.datetime | None] = mapped_column(DateTime)    # 寄出前寫下的時間


class MailRun(Base):
    """一輪寄送一列（P18）。寄送狀態以本表＋mail_log 為準，轉換規則見 mailrun.py。"""
    __tablename__ = "mail_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))                         # auto/reminders/weekly/test
    week: Mapped[str | None] = mapped_column(String(10))                  # 自動寄信的 ISO 週
    lock_key: Mapped[str | None] = mapped_column(String(20), unique=True)  # 進行中才有值
    request_id: Mapped[str] = mapped_column(String(64), unique=True)      # 防重複送出
    owner_token: Mapped[str | None] = mapped_column(String(64))           # 本輪寄送者
    claim_raw: Mapped[str | None] = mapped_column(String(100))            # 本輪寫入認領列的完整值
    heartbeat_at: Mapped[dt.datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20))                       # sending/done/aborted/interrupted
    error_kind: Mapped[str | None] = mapped_column(String(10))            # smtp/config
    parent_run_id: Mapped[int | None] = mapped_column(Integer)
    root_run_id: Mapped[int | None] = mapped_column(Integer)              # 補寄鏈起點（首輪＝自己）
    scope_dept: Mapped[str | None] = mapped_column(String(200))           # NULL＝全部門
    scope_params: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))   # 不含信箱
    trigger: Mapped[str | None] = mapped_column(String(20))
    by_user: Mapped[str | None] = mapped_column(String(100))
    test_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class Finding(Base):
    __tablename__ = "finding"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("import_batch.id", ondelete="CASCADE"), index=True
    )
    # 每一列的穩定識別碼(見 rowkey.py)；承辦疊加層／附件／趨勢靠它對到同一列。舊資料由啟動時一次性轉換補上
    row_key: Mapped[str | None] = mapped_column(String(500), index=True)
    sheet_key: Mapped[str | None] = mapped_column(String(100), index=True)
    plugin_id: Mapped[str | None] = mapped_column(String(50))
    name: Mapped[str | None] = mapped_column(Text)
    host: Mapped[str | None] = mapped_column(String(200), index=True)
    # 嚴重度：正規化 Critical/High/Medium/Low（前端已對應好）＋保留原值
    severity: Mapped[str | None] = mapped_column(String(20), index=True)
    severity_raw: Mapped[str | None] = mapped_column(String(100))
    department: Mapped[str | None] = mapped_column(String(200), index=True)
    owner: Mapped[str | None] = mapped_column(String(100), index=True)
    owner_emp: Mapped[str | None] = mapped_column(String(50), index=True)   # 負責人員編（W18，見 identity.py）
    # 三個原始期限（前端已解析成 ISO date）
    remediation_due: Mapped[dt.date | None] = mapped_column(Date)      # 修補期限
    first_extension_due: Mapped[dt.date | None] = mapped_column(Date)  # 首次展延上限
    exception_due: Mapped[dt.date | None] = mapped_column(Date)        # 例外核准期限
    # 衍生（入庫時算好；逾期天數不存，查詢時現算）
    effective_due: Mapped[dt.date | None] = mapped_column(Date, index=True)  # 真正到期日
    stage: Mapped[str | None] = mapped_column(String(30), index=True)        # 處置階段
    close_status: Mapped[str | None] = mapped_column(String(30), index=True)  # 未結案/已結案/其他
    close_date: Mapped[dt.date | None] = mapped_column(Date)
    remark: Mapped[str | None] = mapped_column(Text)
    # 整列原始資料（原欄名→原值），供原封匯出；工具用的對映欄仍各自存於上方以利查詢
    raw: Mapped[dict | None] = mapped_column(JSON)
    # 當批 Excel 原值 {"owner", "department"}：匯入時存下、之後不改。owner／department 是顯示值＝原值＋系統指定值。
    excel_src: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    batch: Mapped["ImportBatch"] = relationship(back_populates="findings")


class BatchEdit(Base):
    """一次批次修改（W24）：id＝畫面上的批次號；可整批復原。紀錄不自動清除。"""
    __tablename__ = "batch_edit"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    username: Mapped[str | None] = mapped_column(String(100), index=True)
    kind: Mapped[str] = mapped_column(String(10))                 # overlay＝改欄位／attach＝掛附件
    summary: Mapped[str | None] = mapped_column(Text)             # 改了什麼（白話）
    reverted_at: Mapped[dt.datetime | None] = mapped_column(DateTime)   # 最近一次按復原
    reverted_by: Mapped[str | None] = mapped_column(String(100))


class BatchEditItem(Base):
    """批次修改裡的一筆：用弱點身分(vuln_key)對應（finding id 會隨匯入重生，不能用）。"""
    __tablename__ = "batch_edit_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_edit_id: Mapped[int] = mapped_column(
        ForeignKey("batch_edit.id", ondelete="CASCADE"), index=True
    )
    vuln_key: Mapped[str] = mapped_column(String(500), index=True)
    host: Mapped[str | None] = mapped_column(String(200))
    name: Mapped[str | None] = mapped_column(Text)
    import_batch_id: Mapped[int | None] = mapped_column(Integer)   # 修改當時是哪一批匯入
    before: Mapped[dict | None] = mapped_column(JSON)              # 修改前的值
    after: Mapped[dict | None] = mapped_column(JSON)               # 修改後的值（判斷之後有沒有又被改）
    status: Mapped[str] = mapped_column(String(10), default="applied")   # applied／reverted／kept(沒復原)
    reason: Mapped[str | None] = mapped_column(String(200))        # 沒復原的原因


# ── 匯入間的變化紀錄（2026-10-07 使用者：5 天後套新 Excel，要知道變了什麼） ──
class ChangeRun(Base):
    """一次「這批 vs 前一批」的比對紀錄：比過了就有一列（冪等用），也記上一批被換掉當下的時間。"""
    __tablename__ = "change_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)      # 這批（新）
    prev_batch_id: Mapped[int | None] = mapped_column(Integer, index=True)      # 跟哪一批比
    prev_asof: Mapped[dt.datetime | None] = mapped_column(DateTime)             # 上一批「被換掉當下」＝上次報表的時間點
    progress_captured: Mapped[bool] = mapped_column(Boolean, default=False)     # 上一批的承辦進度有沒有拍下來（補算的舊批沒有）
    n_changes: Mapped[int] = mapped_column(Integer, default=0)
    computed_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class FindingChange(Base):
    """逐筆逐欄的變化：哪一筆(穩定鍵)、哪個欄位、舊值→新值、哪次匯入。只記會影響追蹤的欄位。"""
    __tablename__ = "finding_change"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(Integer, index=True)
    prev_batch_id: Mapped[int | None] = mapped_column(Integer, index=True)
    vuln_key: Mapped[str] = mapped_column(String(500), index=True)
    kind: Mapped[str] = mapped_column(String(10))            # field／new（新出現）／gone（從來源消失）
    field: Mapped[str | None] = mapped_column(String(50))
    old: Mapped[str | None] = mapped_column(Text)
    new: Mapped[str | None] = mapped_column(Text)
    at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)   # ＝這批的匯入時間


class ProgressSnap(Base):
    """新批匯入前，把舊批當下的承辦進度拍下來（承辦進度只存最新狀態，不拍就算不出「上次」的送審數）。"""
    __tablename__ = "progress_snap"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(Integer, index=True)
    vuln_key: Mapped[str] = mapped_column(String(500))
    progress: Mapped[str | None] = mapped_column(String(30))


class Transfer(Base):
    """一次整批轉單（W26）：id＝畫面上的轉單號；負責人與部門一起換、可整批收回。紀錄不自動清除。"""
    __tablename__ = "transfer"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now, index=True)
    username: Mapped[str | None] = mapped_column(String(100))       # 轉出人帳號
    user_id: Mapped[int | None] = mapped_column(Integer)            # 轉出人帳號編號（收回時比對）
    by_name: Mapped[str | None] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(Text)
    to_owner: Mapped[str] = mapped_column(String(100))
    to_department: Mapped[str] = mapped_column(String(200))
    to_employee_id: Mapped[str | None] = mapped_column(String(50))
    clear_target: Mapped[bool] = mapped_column(Boolean, default=False)
    reverted_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    reverted_by: Mapped[str | None] = mapped_column(String(100))


class TransferItem(Base):
    """轉單裡的一筆（以 vuln_key 對應）。"""
    __tablename__ = "transfer_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    transfer_id: Mapped[int] = mapped_column(ForeignKey("transfer.id", ondelete="CASCADE"), index=True)
    vuln_key: Mapped[str] = mapped_column(String(500), index=True)
    host: Mapped[str | None] = mapped_column(String(200))
    name: Mapped[str | None] = mapped_column(Text)
    import_batch_id: Mapped[int | None] = mapped_column(Integer)
    before: Mapped[dict | None] = mapped_column(JSON)          # 轉單前
    after: Mapped[dict | None] = mapped_column(JSON)           # 轉單後（判斷之後有沒有被動過）
    attach_sig: Mapped[list | None] = mapped_column(JSON)      # 轉單當下的附件清單
    audit_id: Mapped[int | None] = mapped_column(Integer)      # 本次轉單的操作紀錄編號（之後的紀錄＝被動過）
    from_owner: Mapped[str | None] = mapped_column(String(100))
    from_department: Mapped[str | None] = mapped_column(String(200))
    excel_owner: Mapped[str | None] = mapped_column(String(100))        # 轉單當下資安 Excel 寫的
    excel_department: Mapped[str | None] = mapped_column(String(200))
    conflict_batch_id: Mapped[int | None] = mapped_column(Integer)      # 有值＝那一批 Excel 寫成第三人
    conflict_owner: Mapped[str | None] = mapped_column(String(100))
    conflict_department: Mapped[str | None] = mapped_column(String(200))
    synced_batch_id: Mapped[int | None] = mapped_column(Integer)        # 哪一批讓它變「Excel 已追上」（刪那批要補回）
    synced_override: Mapped[dict | None] = mapped_column(JSON)          # 當時清掉的指定值
    origin_owner: Mapped[str | None] = mapped_column(String(100))       # 轉單當下 Excel 原值（不隨「維持系統的」改）
    origin_department: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(10), default="applied")  # applied／reverted／synced／excel
    reason: Mapped[str | None] = mapped_column(String(200))             # 沒收回的原因


# ── Bug 回報與許願池（W22／U4；移植自 WEBITv3 意見回饋 2.088.0）。不碰任何弱點資料，紀錄不刪 ──
class FeedbackItem(Base):
    """一筆回報（id＝畫面上的固定編號 F<id>）。"""
    __tablename__ = "feedback_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))                       # bug／wish
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")
    page: Mapped[str] = mapped_column(String(100), default="")          # 發生在哪個畫面
    app_version: Mapped[str] = mapped_column(String(40), default="")
    browser: Mapped[str] = mapped_column(String(300), default="")
    reporter: Mapped[str] = mapped_column(String(100), index=True)      # 帳號
    reporter_name: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(10), default="new")      # new／doing／fixed／wontfix
    resolution: Mapped[str | None] = mapped_column(Text)                # 管理員回覆／不做的理由
    confidential: Mapped[bool] = mapped_column(Boolean, default=False)  # 只有提出人與管理員看得到
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class FeedbackVote(Base):
    """+1：一人一筆一票（主鍵擋重複）。"""
    __tablename__ = "feedback_vote"

    item_id: Mapped[int] = mapped_column(ForeignKey("feedback_item.id", ondelete="CASCADE"), primary_key=True)
    username: Mapped[str] = mapped_column(String(100), primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class FeedbackComment(Base):
    __tablename__ = "feedback_comment"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("feedback_item.id", ondelete="CASCADE"), index=True)
    author: Mapped[str] = mapped_column(String(100))
    author_name: Mapped[str] = mapped_column(String(100), default="")
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class FeedbackImage(Base):
    """截圖：實體檔放附件目錄（config.UPLOAD_DIR，檔名 fb_ 開頭），DB 只存 metadata。"""
    __tablename__ = "feedback_image"

    item_id: Mapped[int] = mapped_column(ForeignKey("feedback_item.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    orig_name: Mapped[str] = mapped_column(String(300))
    stored_name: Mapped[str] = mapped_column(String(100))
    content_type: Mapped[str] = mapped_column(String(50))
    size: Mapped[int] = mapped_column(Integer)
    uploaded_by: Mapped[str] = mapped_column(String(100))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)


class FeedbackEvent(Base):
    """處理紀錄：誰、何時、做了什麼、理由。"""
    __tablename__ = "feedback_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("feedback_item.id", ondelete="CASCADE"), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(20))
    before_status: Mapped[str | None] = mapped_column(String(10))
    after_status: Mapped[str | None] = mapped_column(String(10))
    reason: Mapped[str | None] = mapped_column(Text)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.now)
