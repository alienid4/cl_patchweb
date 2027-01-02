/* ============================================================
 * js/webext.js  — 網頁版黏合層（不改單機版任何原檔）
 * 1) 開頁：抓伺服器最新快照 → 重建 workbook → 餵回原本 #file-input →
 *    走單機版原本的解析/render，畫面一模一樣（差別只在資料來自伺服器）。
 * 2) 使用者上傳 Excel：照原本渲染之外，另把 raw 存回伺服器(/api/import) 供持久化與新功能。
 * 原本 js 一律不動；本檔只做「加法」，載入順序在 main.js 之後。
 * ============================================================ */
(function (global) {
  'use strict';
  var suppressPersist = false;  // 由伺服器回填的合成上傳不要再存回伺服器（避免回圈）

  function isoLocal(d) {
    if (!d) return null;
    if (typeof d === 'string') return d.slice(0, 10) || null;
    if (d instanceof Date && !isNaN(d)) {
      var m = String(d.getMonth() + 1).padStart(2, '0'), day = String(d.getDate()).padStart(2, '0');
      return d.getFullYear() + '-' + m + '-' + day;
    }
    return null;
  }
  function cleanRaw(raw) {
    if (!raw || typeof raw !== 'object') return raw;
    var out = {};
    Object.keys(raw).forEach(function (k) {
      var v = raw[k];
      out[k] = (v instanceof Date && !isNaN(v))
        ? v.getFullYear() + '/' + String(v.getMonth() + 1).padStart(2, '0') + '/' + String(v.getDate()).padStart(2, '0')
        : v;
    });
    return out;
  }
  function recToFinding(r) {
    return {
      sheet_key: r.sheet, plugin_id: r.pluginId || null, name: r.name || null,
      host: (r.hostRaw !== undefined ? r.hostRaw : r.host) || null,   // 存真實主機；畫面顯示的資產名稱不存進 host
      severity: (r.severity && r.severity !== 'Unknown') ? r.severity : null,
      severity_raw: r.severityRaw || null,
      department: r.unit || null,
      owner: (r.owner && r.owner !== '(未指定)') ? r.owner : null,
      remediation_due: isoLocal(r.fixDeadline || r.otherDue),
      first_extension_due: isoLocal(r.firstExtension),
      exception_due: isoLocal(r.exceptionApproval),
      close_status: r.closeBucket === 'closed' ? '已結案' : r.closeBucket === 'other' ? '其他' : '未結案',
      close_date: isoLocal(r.closeDate),
      remark: r.remark || null,
      raw: cleanRaw(r.raw) || null,
      row_no: r.rowNo || null,   // V2.110 Excel 列號（只給匯入檢核報告用）
    };
  }

  /* 把伺服器快照重建成 workbook（沿用原欄序、原值），再包成 File */
  // 由 snapshot 組出「workbook 物件」(不寫成二進位)；伺服器版直接餵這個進解析，省掉 XLSX.write+read
  function snapshotToWb(snap) {
    var wb = XLSX.utils.book_new();
    snap.sheets.forEach(function (s) {
      var ws = XLSX.utils.json_to_sheet(s.rows, { header: s.columns });
      if (s.ids) ws['!ids'] = s.ids;   // 每列的 finding id（點清單看原始資料用）
      XLSX.utils.book_append_sheet(wb, ws, String(s.name || 'sheet').slice(0, 31));
    });
    return wb;
  }
  // 舊路徑(相容備援)：組成 .xlsx File 走 file-input→XLSX.read
  function snapshotToFile(snap) {
    var out = XLSX.write(snapshotToWb(snap), { type: 'array', bookType: 'xlsx' });
    return new File([out], snap.source_file || 'server.xlsx',
      { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  }

  function feedToApp(file, fromServer) {
    var input = document.getElementById('file-input');
    if (!input) return;
    suppressPersist = !!fromServer;
    var dt = new DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    // change 是同步派發，原本 handleFile 會接手；旗標於下一輪還原
    setTimeout(function () { suppressPersist = false; }, 0);
  }

  // 右上角資訊堆疊：上＝資料檔(版本)，下＝登入者／角色／目前登入人數
  var _dataFile = '';
  function _headInfo() {
    var ha = document.querySelector('.header-actions'); if (!ha) return null;
    var stack = document.getElementById('webext-headinfo');
    if (!stack) {
      stack = U.el('div', { id: 'webext-headinfo', style: 'display:flex;flex-direction:column;align-items:flex-end;gap:3px;align-self:center' });
      var df = U.el('span', { id: 'webext-datafile', title: '目前載入的資料檔（版本）',
        style: 'font-weight:700;color:#fff;background:rgba(255,255,255,.18);padding:5px 12px;border-radius:8px;font-size:14px;max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' });
      var who = U.el('span', { id: 'webext-whoami', style: 'color:#eaf5ef;font-size:12.5px;white-space:nowrap' });
      stack.appendChild(df); stack.appendChild(who); ha.appendChild(stack);
    }
    return stack;
  }
  function showDataFile(name) {
    if (name) _dataFile = name;
    if (!_headInfo()) return;
    var slot = document.getElementById('webext-datafile');
    slot.textContent = _dataFile ? ('📄 ' + _dataFile) : '';
    slot.title = _dataFile ? ('目前資料檔：' + _dataFile) : '';
  }
  function _roleLabel(roles) {
    var t = { R1: '弱點管理員', R2: '全公司唯讀', R3: '主管', R4: '部門窗口', R5: '一般使用者' };
    return (roles || []).map(function (r) { return t[r] || r; }).join('兼') || '使用者';
  }

  // ── snapshot 快取（IndexedDB，依匯入批次為鍵；資料沒換就不重抓 5MB）──
  var _IDB_NAME = 'wxsnap', _IDB_STORE = 'snap';
  function idbOpen() {
    return new Promise(function (res, rej) {
      if (!global.indexedDB) return rej(new Error('no idb'));
      var r = indexedDB.open(_IDB_NAME, 1);
      r.onupgradeneeded = function () { try { r.result.createObjectStore(_IDB_STORE); } catch (e) {} };
      r.onsuccess = function () { res(r.result); };
      r.onerror = function () { rej(r.error); };
    });
  }
  function idbGet(key) {
    return idbOpen().then(function (db) {
      return new Promise(function (res) {
        try { var q = db.transaction(_IDB_STORE, 'readonly').objectStore(_IDB_STORE).get(key);
          q.onsuccess = function () { res(q.result || null); }; q.onerror = function () { res(null); };
        } catch (e) { res(null); }
      });
    }).catch(function () { return null; });
  }
  function idbPutOnly(key, val) {   // 只留最新一份：先清空再寫，自動汰舊
    return idbOpen().then(function (db) {
      return new Promise(function (res) {
        try { var os = db.transaction(_IDB_STORE, 'readwrite').objectStore(_IDB_STORE);
          os.clear(); var p = os.put(val, key);
          p.onsuccess = function () { res(true); }; p.onerror = function () { res(false); };
        } catch (e) { res(false); }
      });
    }).catch(function () { return false; });
  }

  async function loadFromServer() {
    try {
      // 先問輕量 meta：資料換了沒（免下載整包）
      var meta = null;
      try { var mr = await fetch('/api/snapshot-meta'); if (mr.ok) meta = await mr.json(); } catch (e) {}
      // 快取鍵含換人指紋：系統上改了負責人／部門，總覽才會跟著更新（2026-10-06 總覽停在 300、週報 294）
      var key = (meta && meta.batch_id != null) ? ('b' + meta.batch_id + '|' + (meta.imported_at || '') + '|' + (meta.ov_sig || '') + '|' + (meta.scope_sig || '') + '|ids') : null;   // |ids：升版前存的快照沒有列編號，不沿用
      var snap = null;
      if (key) { try { snap = await idbGet(key); } catch (e) {} }   // 命中快取＝秒開，不下載
      if (!snap) {
        var r = await fetch('/api/snapshot');
        if (!r.ok) return false;
        snap = await r.json();
        if (key && snap && snap.sheets && snap.sheets.length) { idbPutOnly(key, snap); }   // 背景存，不 await
      }
      if (!snap || !snap.sheets || !snap.sheets.length) {
        // 有資料但不在我的範圍：不要退回「上傳檔案」畫面
        if (meta && meta.batch_id != null && me.authenticated && !me.is_super && global.App && global.App.showNoData) {
          global.App.showNoData(meta.source_file); showDataFile(meta.source_file);
          _meta = meta; _loadedDay = _todayKey(); _shownBatchId = meta.batch_id;
          return true;
        }
        return false;
      }
      showDataFile(snap.source_file);
      // 快路徑：直接把伺服器資料組成 workbook 物件餵進解析，跳過 XLSX.write+read（大量列省近 1 秒）
      if (global.App && global.App.importWorkbookObj) {
        global.App.importWorkbookObj(snapshotToWb(snap), snap.source_file);
      } else {
        feedToApp(snapshotToFile(snap), true);   // 相容備援：舊 main.js 沒有新入口時走原路
      }
      _meta = meta; _loadedDay = _todayKey();
      _shownBatchId = (snap.batch_id != null) ? snap.batch_id : (meta ? meta.batch_id : null);   // 畫面上是哪一批
      // V2.110（事故 c：右上角顯示舊檔 V20261111、DB 已是 V20261116）：單機版會把「這台上次手動上傳的檔」存在本機，
      // 開頁先畫它、跨午夜也拿它重算——網頁版資料一律以伺服器為準，載完伺服器就把本機那份清掉，跨日改由下面重抓伺服器。
      try { localStorage.removeItem('vulnDashboard.v2'); } catch (e) {}
      return true;
    } catch (e) { return false; }
  }

  // ── V2.110 伺服器資料為準：跨日或別人匯入了新批 → 重抓伺服器（取代單機版拿本機舊檔重算）──
  var _meta = null, _loadedDay = null, _shownBatchId = null;
  function _todayKey() { var d = new Date(); return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate(); }
  var _syncBusy = false;
  async function syncWithServer() {
    if (_syncBusy || !_meta) return;
    _syncBusy = true;
    try {
      var m = null;
      try { var r = await fetch('/api/snapshot-meta', { cache: 'no-store' }); if (r.ok) m = await r.json(); } catch (e) {}
      var batchChanged = m && (m.batch_id !== _meta.batch_id || m.ov_sig !== _meta.ov_sig || m.imported_at !== _meta.imported_at);
      if (batchChanged || _loadedDay !== _todayKey()) {
        if (me.personal_only) {   // 沒有整包快照可重載：重抓清單就好
          if (m) { _meta = m; _loadedDay = _todayKey(); showDataFile(m.source_file); refreshGov(); }
        } else if (await loadFromServer()) {
          if (batchChanged) UI.toast('伺服器資料已更新為「' + (m.source_file || '') + '」，畫面已重新載入', 'info');
          postLoadChecks();
        }
      }
    } finally { _syncBusy = false; }
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) syncWithServer(); });
  window.addEventListener('focus', function () { syncWithServer(); });
  setInterval(syncWithServer, 10 * 60 * 1000);

  // ── V2.110 開頁後兩件事：①規則版本不同→管理者就地重算最新一批 ②伺服器數字 vs 瀏覽器即時解析 對不對得上 ──
  var _checkBusy = false;
  async function postLoadChecks() {
    if (_checkBusy) return;
    _checkBusy = true;
    try {
      var who = {};
      try { who = await jget('/api/me'); } catch (e) {}
      var m = _meta || {};
      var frontRV = global.MultiSheet && global.MultiSheet.RULES_VERSION;
      var notes = [];
      if (m.batch_id != null && m.rules_version && m.batch_rules_version !== m.rules_version) {
        if (frontRV !== m.rules_version) {
          notes.push('這台瀏覽器的程式是舊版（規則 ' + (frontRV || '無') + '，伺服器 ' + m.rules_version + '），請按 Ctrl+F5 重新整理');
        } else if (who.is_super) {
          try {
            var rr = await recomputeLatest(m.batch_id);
            if (rr && !rr.already) {
              UI.toast('已依新規則（' + rr.rules_version + '）重算目前資料：更新 ' + rr.updated + ' 筆（不新增批次）', 'success');
              _lastCompare = null; refreshGov();
            }
            _meta.batch_rules_version = m.rules_version;
          } catch (e) { notes.push('依新規則重算失敗：' + (e && e.message || e)); }
        } else {
          notes.push('系統規則已更新，目前資料還是舊規則算的；請通知管理者開一次本頁（會自動重算）');
        }
      }
      await consistencyCheck(who, notes);
    } finally { _checkBusy = false; }
  }

  async function recomputeLatest(batchId) {
    var src = await jget('/api/recompute/source');
    if (src.batch_id !== batchId) throw new Error('資料已換批，請重新整理');
    var wb = XLSX.utils.book_new();
    (src.sheets || []).forEach(function (s) {
      XLSX.utils.book_append_sheet(wb, XLSX.utils.json_to_sheet(s.rows, { header: s.columns }), String(s.name || 'sheet').slice(0, 31));
    });
    var items = {}, list = [];
    global.MultiSheet.parseWorkbookWb(wb).forEach(function (s) {
      s.records.forEach(function (r) {
        var fid = r.raw && r.raw.__fid;
        if (fid == null || fid === '' || items[fid]) return;   // 計數字串展開的多筆是同一筆 finding，取第一筆
        var f = recToFinding(r);
        items[fid] = 1;
        list.push({ id: Number(fid), remediation_due: f.remediation_due, first_extension_due: f.first_extension_due,
          exception_due: f.exception_due, close_status: f.close_status, remark: f.remark });
      });
    });
    var rp = await fetch('/api/recompute', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ batch_id: batchId, rules_version: global.MultiSheet.RULES_VERSION, items: list }) });
    var j = await rp.json().catch(function () { return {}; });
    if (!rp.ok) throw new Error(typeof j.detail === 'string' ? j.detail : ('HTTP ' + rp.status));
    return j;
  }

  // 一致性自檢（事故 b：週報逾期 2、畫面 1）：同一份快照，伺服器存的數字 vs 瀏覽器用目前規則即時解析的數字。
  // 範圍：全部門、全部工作表；登入者只看得到自己（部門）的，就兩邊都照同一個範圍算。
  function liveCounts() {
    var st = global.App && global.App.getState && global.App.getState();
    if (!st || !st.sheets) return null;
    var c = { unresolved: 0, overdue: 0, soon: 0, due_days_sum: 0, row_sig: null };
    var openRecs = [];
    st.sheets.forEach(function (s) {
      (s.records || []).forEach(function (r) {
        if (r.closeBucket !== 'open') return;
        c.unresolved++;
        openRecs.push(r);
        if (r.daysLeft != null) c.due_days_sum += r.daysLeft;
        if (r.daysLeft != null && r.daysLeft < 0) c.overdue++;
        else if (r.daysLeft != null && r.daysLeft >= 0 && r.daysLeft <= 30) c.soon++;
      });
    });
    if (global.MultiSheet && global.MultiSheet.rowSig) c.row_sig = global.MultiSheet.rowSig(openRecs);
    return c;
  }
  async function consistencyCheck(who, notes) {
    var rep = null;
    try { rep = await jget('/api/report'); } catch (e) {}
    // 抓不到伺服器數字：不是「沒問題」，是「未完成驗證」（中性提示，GPT 檢核 #4）
    if (!rep) { showConsistencyBanner([], notes || [], who, 'unverified'); return; }
    // 兩邊不是同一批（剛有人匯入、畫面還沒換）：顯示同步中，不比、不亮紅燈；稍後自動重抓
    if (rep.batch_id == null || _shownBatchId == null || rep.batch_id !== _shownBatchId) {
      showConsistencyBanner([], notes || [], who, 'syncing');
      setTimeout(syncWithServer, 2000);
      return;
    }
    var live = liveCounts();   // 快照已由伺服器照登入範圍過濾（W23），這裡不再自己篩
    var diffs = [];
    if (live) {
      [['unresolved', '未結'], ['overdue', '已逾期'], ['soon', '30 天內到期']].forEach(function (k) {
        if (rep[k[0]] !== live[k[0]]) diffs.push({ key: k[0], label: k[1], server: rep[k[0]], live: live[k[0]] });
      });
      // 筆數都一樣、但到期日不一樣（A 變不逾期、B 變逾期剛好抵銷）：比各筆距到期天數加總
      if (!diffs.length && rep.due_days_sum != null && rep.due_days_sum !== live.due_days_sum) {
        diffs.push({ key: 'due_days_sum', label: '到期日（各筆距到期天數加總）', server: rep.due_days_sum, live: live.due_days_sum });
      }
      // 加總也一樣、但兩列的到期日對調：逐筆指紋（裁判 2026-11-23）
      if (!diffs.length && rep.row_sig != null && live.row_sig != null && rep.row_sig !== live.row_sig) {
        diffs.push({ key: 'row_sig', label: '逐筆到期日指紋', server: rep.row_sig, live: live.row_sig });
      }
    }
    showConsistencyBanner(diffs, notes || [], who, live ? null : 'unverified');
  }
  function showConsistencyBanner(diffs, notes, who, state) {
    var id = 'wx-consistency', old = document.getElementById(id);
    if (old && old.parentNode) old.parentNode.removeChild(old);
    if (!diffs.length && !notes.length && !state) return;
    if (!diffs.length && !notes.length) {   // 中性提示：同步中／未完成驗證（灰色，不是紅燈）
      var nb = U.el('div', { id: id, style: 'background:#eef1f4;color:#44515c;padding:6px 16px;font-size:13.5px;border-bottom:1px solid #d5dbe0' },
        [U.el('span', { text: state === 'syncing' ? '⟳ 數字自檢：同步中（伺服器剛換了資料，畫面重新載入後再比）'
          : '數字自檢：未完成驗證（暫時抓不到伺服器數字，稍後重新整理再看）' })]);
      var h0 = document.querySelector('header') || document.body.firstElementChild;
      if (h0 && h0.parentNode) h0.parentNode.insertBefore(nb, h0.nextSibling); else document.body.insertBefore(nb, document.body.firstChild);
      return;
    }
    var isAdm = true;   // V3.001：說明大家都看得到，回報時才講得出是哪幾項
    var bar = U.el('div', { id: id, style: 'background:#c0392b;color:#fff;padding:10px 16px;font-size:15px;font-weight:700;' +
      'display:flex;gap:14px;align-items:center;flex-wrap:wrap;position:relative;z-index:50' });
    // V3.001（U10）：主訊息講白話＋先自救；細節（哪幾個數字、差多少）在「看說明」
    var msg = diffs.length ? '⚠ 畫面上的數字跟系統算的對不上（' + diffs.length + ' 項）：請先按 Ctrl+F5 重新整理；還是一樣，再通知管理者。' : '⚠ ' + notes[0];
    bar.title = diffs.map(function (d) { return d.label + '：系統 ' + d.server + '／畫面 ' + d.live; }).join('；');
    bar.appendChild(U.el('span', { text: msg }));
    if (isAdm) {
      var det = U.el('button', { class: 'btn btn-sm', text: '看說明', style: 'background:#fff;color:#c0392b' });
      det.addEventListener('click', function () {
        var box = U.el('div', { style: 'text-align:left;line-height:1.7' });
        box.appendChild(U.el('p', { text: '「伺服器」＝週報、自動寄信用的數字（匯入時算好存起來的）；「畫面」＝這台瀏覽器用目前程式即時解析同一份資料算的。兩邊應該一樣。' }));
        if (diffs.length) {
          var t = U.el('table', { class: 'tracking-table' });
          t.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項次', '項目', '伺服器', '畫面', '差（指紋不適用）'].map(function (h) { return U.el('th', { text: h }); }))]));
          var tb = U.el('tbody');
          diffs.forEach(function (d, i) {
            tb.appendChild(U.el('tr', {}, [U.el('td', { text: String(i + 1) }), U.el('td', { text: d.label }), U.el('td', { text: String(d.server) }),
              U.el('td', { text: String(d.live) }), U.el('td', { text: (typeof d.live === 'number' && typeof d.server === 'number') ? String(d.live - d.server) : '—' })]));
          });
          t.appendChild(tb); box.appendChild(t); makeSortable(t);
        }
        notes.forEach(function (n) { box.appendChild(U.el('p', { text: '・' + n })); });
        box.appendChild(U.el('p', { class: 'empty-hint', text: '常見原因：規則升版後還沒重算（最高管理員開一次本頁會自動重算）、瀏覽器程式是舊版（Ctrl+F5）、或匯入的資料有讀不懂的格子（其他功能 → 匯入檢核報告）。範圍：全部門、全部工作表（只看得到自己的帳號就照自己的範圍）。' }));
        UI.openModal('數字一致性自檢', box);
      });
      bar.appendChild(det);
    }
    var x = U.el('button', { class: 'btn btn-sm', text: '先關閉', style: 'background:transparent;color:#fff;border:1px solid #fff' });
    x.addEventListener('click', function () { if (bar.parentNode) bar.parentNode.removeChild(bar); });
    bar.appendChild(x);
    var hdr = document.querySelector('header') || document.body.firstElementChild;
    if (hdr && hdr.parentNode) hdr.parentNode.insertBefore(bar, hdr.nextSibling); else document.body.insertBefore(bar, document.body.firstChild);
  }

  /* 使用者上傳 → 解析成 findings → 存回伺服器（與原本渲染並行，不干擾） */
  async function persistToServer(file) {
    if (suppressPersist) return;
    if (!global.MultiSheet) return;
    try {
      var buf = await file.arrayBuffer();
      var sheets = global.MultiSheet.parseWorkbook(buf);
      if (!sheets.length) return;
      var findings = [], sheet_columns = {};
      sheets.forEach(function (s) {
        sheet_columns[s.name] = s.headers;
        s.records.forEach(function (rec) { findings.push(recToFinding(rec)); });
      });
      // V2.110 匯入檢核：前端才知道的（日期格讀不到、已申請卻沒日期、解析警告）一起送，後端併進檢核報告
      var checks = null;
      try { checks = global.MultiSheet.checkImport ? global.MultiSheet.checkImport(sheets) : null; } catch (e) { checks = null; }
      var payload = { source_file: file.name, findings: findings, sheet_columns: sheet_columns,
        rules_version: global.MultiSheet.RULES_VERSION || null, client_checks: checks };
      var post = function () {
        return fetch('/api/import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      };
      var rp = await post();
      // 要明確確認的兩種狀況（舊檔覆蓋、上一批有的工作表這次不見）：確認綁定伺服器回的「目前最新一批」，
      // 中間有人換批 → 伺服器再回 409 latest_changed，確認作廢（GPT 檢核 #1 #2）
      for (var round = 0; rp.status === 409 && round < 3; round++) {
        var cj = await rp.json().catch(function () { return {}; });
        var d = (cj && cj.detail) || {};
        if (d.code === 'latest_changed') {
          await backToServer('你確認的期間目前資料剛被換過（有人匯入或刪批），這次沒有匯入，請重新匯入一次');
          return;
        }
        if (d.code !== 'older_file' && d.code !== 'sheets_missing') break;
        var yes = true;
        if (d.older) {
          yes = window.confirm('要用舊檔覆蓋嗎？\n\n這份：' + (d.older.new_file || file.name) + '（資料日期 ' + d.older.new_date + '）\n'
            + '目前使用中：' + (d.older.latest_file || '') + '（資料日期 ' + d.older.latest_date + '）\n\n'
            + '按「確定」＝用這份舊檔取代目前資料（之後可在「匯入批次管理」刪掉這批回復）；按「取消」＝不匯入。');
          if (yes) payload.confirm_older = true;
        }
        if (yes && d.sheets_missing && d.sheets_missing.length) {
          yes = window.confirm('上一批有的工作表這次不見了：\n\n' + d.sheets_missing.map(function (m, i) {
            return (i + 1) + '. ' + m.sheet + '（上一批 ' + m.prev_rows + ' 筆，這次' + m.status + '）'; }).join('\n')
            + '\n\n確定要匯入嗎？（匯入後這些表的弱點會從目前資料消失）');
          if (yes) payload.confirm_missing_sheets = true;
        }
        if (!yes) { await backToServer('沒有匯入'); return; }
        payload.expected_latest_batch_id = (d.latest_batch_id == null) ? null : d.latest_batch_id;
        rp = await post();
      }
      if (rp.ok && global.UI && global.UI.toast) {
        var b = await rp.json();
        showDataFile(file.name);   // 上傳新檔→右上角版本即時更新
        global.UI.toast('已存到伺服器（' + b.row_count + ' 筆）', 'success');
        try { localStorage.removeItem('vulnDashboard.v2'); } catch (e) {}   // 以伺服器為準，不留本機副本（見 loadFromServer）
        // 匯入完把開著的週報／承辦頁重抓一次（2026-10-12：匯入後頁籤還掛著舊數字 106/53/69、分解表已是新的 227，新舊混在一起）
        _lastCompare = null;
        refreshGov();
        // 畫面改用伺服器剛存好的這一批（含系統上改過的負責人等），之後自檢才是同一批對同一批
        var reloaded = false;
        try { reloaded = await loadFromServer(); } catch (e) { reloaded = false; }
        if (b.report) openImportReport({ batch_id: b.batch_id, source_file: file.name, report: b.report }, true);
        if (reloaded) postLoadChecks();
        else showConsistencyBanner([], [], null, 'unverified');
      } else if ((rp.status === 401 || rp.status === 403) && global.UI && global.UI.toast) {
        // 關掉免登入後，要先登入(承辦/管理員)才能把資料存進伺服器
        global.UI.toast('本機已顯示，但未存到伺服器：請先登入（承辦／管理員）再匯入', 'error');
        showDataFile('⚠ 本機檔（未存入伺服器）：' + file.name);
      } else if (!rp.ok && global.UI && global.UI.toast) {
        var ej = await rp.json().catch(function () { return {}; }); global.UI.toast('未存到伺服器（' + (typeof ej.detail === 'string' ? ej.detail : rp.status) + '），畫面是本機檔：' + file.name, 'error');
        showDataFile('⚠ 本機檔（未存入伺服器）：' + file.name);
      }
    } catch (e) {
      // 網路失敗：畫面是本機檔、伺服器沒有存到 → 講清楚，並嘗試回到伺服器資料（GPT 檢核 #7）
      await backToServer('未存到伺服器（網路錯誤）');
    }
  }
  // 沒匯入成功 → 畫面回到伺服器資料；只有真的重載成功才說「已回復」，失敗就明講畫面仍是本機檔
  async function backToServer(why) {
    var ok = false;
    try { ok = await loadFromServer(); } catch (e) { ok = false; }
    if (ok) {
      UI.toast(why + '；畫面已回到伺服器目前的資料（' + ((_meta && _meta.source_file) || '') + '）', 'info');
      postLoadChecks();
    } else {
      UI.toast(why + '；而且伺服器資料重新載入失敗，畫面仍是本機檔，請重新整理頁面', 'error');
      showDataFile('⚠ 本機檔（未存入伺服器）');
    }
  }

  // ===== V2.110 匯入檢核報告（匯入後自動跳出；其他功能／匯入批次管理可重開）=====
  // 頁籤：摘要（每個數字可點進明細）＋各類明細；表格可排序、每列有固定項次
  function openImportReport(data, justImported) {
    var rep = (data && data.report) || {};
    var box = U.el('div', { style: 'text-align:left' });
    var head = (justImported ? '剛匯入：' : '') + (data.source_file || rep.source_file || '') +
      (rep.data_date ? '（資料日期 ' + rep.data_date + '）' : '') + '　批次 #' + (data.batch_id || rep.batch_id || '');
    box.appendChild(U.el('div', { class: 'scope-info', style: 'margin:0 0 10px;text-align:left' }, [U.el('span', { text: head })]));
    if (rep.error) { box.appendChild(U.el('p', { text: rep.error, style: 'color:#c0392b' })); UI.openModal('匯入檢核報告', box, { wide: true }); return; }
    var c = rep.counts || {};
    var sheetIssues = (rep.sheets_missing || []).length + (rep.columns_gone || []).length;
    var tabs = [];
    function tbl(host, cols, rows, prefix) {
      if (!rows || !rows.length) { host.appendChild(U.el('p', { class: 'empty-hint', text: '沒有。' })); return; }
      var t = U.el('table', { class: 'tracking-table' });
      t.appendChild(U.el('thead', {}, [U.el('tr', {}, [U.el('th', { text: '項次' })].concat(cols.map(function (cl) { return U.el('th', { text: cl[1] }); })))]));
      var tb = U.el('tbody');
      rows.forEach(function (r, i) {
        tb.appendChild(U.el('tr', {}, [U.el('td', { text: prefix + (i + 1) })].concat(cols.map(function (cl) {
          var v = typeof cl[0] === 'function' ? cl[0](r) : r[cl[0]];
          return U.el('td', { text: v == null ? '' : String(v), style: 'white-space:pre-wrap;max-width:420px' });
        }))));
      });
      t.appendChild(tb);
      var wrap = U.el('div', { style: 'overflow:auto;max-height:62vh' }, [t]);
      host.appendChild(wrap); makeSortable(t);
    }
    function trunc(host, k) {
      if (rep.truncated && rep.truncated[k]) host.appendChild(U.el('p', { class: 'empty-hint', text: '（筆數太多，只列前面一部分；上面的計數是全部）' }));
    }
    var whoCols = [['sheet', '工作表'], ['row', 'Excel 列'], ['host', '主機／資產'], ['name', '弱點'], ['owner', '負責人']];
    var T = {
      bad: { label: '日期讀不到（' + (c.bad_dates || 0) + '）', render: function (h) {
        h.appendChild(U.el('p', { class: 'empty-hint', text: '期限欄有寫東西、但讀不出任何日期（例如「待確認」、2025/2/31）。這些列的到期日可能被當成沒有或用了別欄。只檢查未結案的列。' }));
        tbl(h, whoCols.concat([['column', '欄位'], ['raw', '格子內容']]), rep.bad_dates, 'D'); trunc(h, 'bad_dates'); } },
      nodue: { label: '缺期限（' + (c.no_due || 0) + '）', render: function (h) {
        h.appendChild(U.el('p', { class: 'empty-hint', text: '未結案、但沒有任何可用的到期日：不會算逾期，也不會被催。請跟資安確認期限。' }));
        tbl(h, whoCols.concat([['department', '部門'], ['raw', '期限格']]), rep.no_due, 'N'); trunc(h, 'no_due'); } },
      apply: { label: '已申請但沒日期（' + (c.apply_no_date || 0) + '）', render: function (h) {
        h.appendChild(U.el('p', { class: 'empty-hint', text: '備註或單號欄顯示已申請例外／展延，卻找不到那個日期 → 系統只能退回用較早的期限判斷。' }));
        tbl(h, whoCols.concat([['kind', '申請'], ['basis', '依據'], ['remark', '備註']]), rep.apply_no_date, 'A'); trunc(h, 'apply_no_date'); } },
      sheet: { label: '工作表／欄位（' + sheetIssues + '）', render: function (h) {
        h.appendChild(U.el('h4', { text: '上一批有、這次不見或 0 筆的工作表' }));
        tbl(h, [['sheet', '工作表'], ['prev_rows', '上一批筆數'], ['now_rows', '這次筆數'], ['status', '狀況']], rep.sheets_missing, 'S');
        h.appendChild(U.el('h4', { text: '這次新出現的工作表' }));
        tbl(h, [['sheet', '工作表'], ['now_rows', '這次筆數']], rep.sheets_new, 'W');
        h.appendChild(U.el('h4', { text: '不見的欄位（資安改格式時最常出事）' }));
        tbl(h, [['sheet', '工作表'], [function (r) { return (r.columns || []).join('、'); }, '不見的欄']], rep.columns_gone, 'C');
        h.appendChild(U.el('h4', { text: '新出現的欄位' }));
        tbl(h, [['sheet', '工作表'], [function (r) { return (r.columns || []).join('、'); }, '新欄']], rep.columns_new, 'E'); } },
      gone: { label: '消失的項目（' + (c.disappeared || 0) + '）', render: function (h) {
        h.appendChild(U.el('p', { class: 'empty-hint', text: '上一批還沒結案、這一批整筆不在了（不是變成已結案）。可能真的移除了，也可能是資安漏貼或改了識別欄，請確認。' }));
        var bs = rep.disappeared_by_sheet || {};
        var sumRows = Object.keys(bs).map(function (k) { return { sheet: k, n: bs[k] }; });
        if (sumRows.length) tbl(h, [['sheet', '工作表'], ['n', '消失筆數']], sumRows, 'G');
        tbl(h, [['sheet', '工作表'], ['host', '主機／資產'], ['name', '弱點'], ['owner', '負責人'], ['department', '部門'], ['effective_due', '上一批到期日'], ['stage', '上一批階段']], rep.disappeared, 'X');
        trunc(h, 'disappeared'); } },
      warn: { label: '解析警告（' + (c.parse_warnings || 0) + '）', render: function (h) {
        tbl(h, [['sheet', '工作表'], ['text', '警告']], rep.parse_warnings, 'P'); } },
    };
    var order = ['bad', 'nodue', 'apply', 'sheet', 'gone', 'warn'];
    tabs.push({ label: '摘要', render: function (h) {
      var notes = [];
      if (rep.older_file) notes.push('⚠ 這批是用「舊檔」覆蓋的（資料日期 ' + rep.older_file.new_date + '，比原本的 ' + rep.older_file.latest_date + ' 舊），已由匯入者確認。');
      if (rep.sheets_missing_confirmed) notes.push('⚠ 上一批有的工作表這次不見或 0 筆，匯入者已確認仍要匯入（見「工作表／欄位」）。');
      if (rep.same_content_as_prev) notes.push('這份內容跟上一批完全相同（可能重複匯入同一份檔），數字不會變。');
      if (rep.client_checked === false) notes.push('匯入的瀏覽器是舊版程式，沒有做「日期讀不到／已申請沒日期」檢查（請 Ctrl+F5 後再匯入一次可補）。');
      if (rep.rules_version && rep.server_rules_version && rep.rules_version !== rep.server_rules_version) notes.push('匯入時瀏覽器規則 ' + rep.rules_version + '、伺服器 ' + rep.server_rules_version + '，管理者開頁時會自動依新規則重算。');
      (rep.recompute || []).forEach(function (x) { notes.push('已依新規則重算：' + fmtMin(x.at) + '　' + (x.from || '(未記錄)') + ' → ' + x.to + '，更新 ' + x.updated + ' 筆'); });
      notes.forEach(function (n) { h.appendChild(U.el('p', { text: n, style: 'margin:4px 0;color:' + (n.charAt(0) === '⚠' ? '#c0392b' : '#333') })); });
      var cs = U.el('div', { class: 'metric-cards', style: 'margin-top:8px' });
      [['bad', c.bad_dates], ['nodue', c.no_due], ['apply', c.apply_no_date], ['sheet', sheetIssues], ['gone', c.disappeared], ['warn', c.parse_warnings]].forEach(function (p, i) {
        var lab = T[p[0]].label.replace(/（\d+）$/, '');
        cs.appendChild(card(String(p[1] || 0), (i + 1) + '. ' + lab, true, function () { selectTab(order.indexOf(p[0]) + 1); }));
      });
      h.appendChild(cs);
      var total = (c.bad_dates || 0) + (c.no_due || 0) + (c.apply_no_date || 0) + sheetIssues + (c.disappeared || 0) + (c.parse_warnings || 0);
      h.appendChild(U.el('p', { class: 'empty-hint', style: 'margin-top:10px', text: total
        ? '以上不會擋匯入，資料已經存進去了；有數字的請點進去看是哪幾筆，必要時跟資安確認。'
        : '沒有發現問題。共 ' + (rep.row_count || 0) + ' 筆。' }));
    } });
    order.forEach(function (k) { tabs.push(T[k]); });
    var host = U.el('div');
    box.appendChild(host);
    var selectTab = function (i) { var bs = host.querySelectorAll('.subtab-btn'); if (bs[i]) bs[i].click(); };
    renderTabs(host, tabs, null);
    UI.openModal('匯入檢核報告', box, { wide: true, stack: !justImported });
  }
  async function openLatestImportReport(batchId) {
    try {
      var d = await jget('/api/import-report' + (batchId ? '?batch_id=' + batchId : ''));
      if (!d.report) { UI.toast('這批沒有檢核報告（V2.110 以前匯入的）', 'info'); return; }
      openImportReport(d, false);
    } catch (e) { UI.toast('讀取匯入檢核報告失敗', 'error'); }
  }

  function wirePersist() {
    var input = document.getElementById('file-input');
    if (input) input.addEventListener('change', function (e) {
      if (e.target.files && e.target.files[0]) persistToServer(e.target.files[0]);
    });
    var dz = document.getElementById('drop-zone');
    if (dz) dz.addEventListener('drop', function (e) {
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) persistToServer(f);
    });
  }

  /* ===================== 新功能（加法，風格沿用原本）===================== */
  var U = global.Utils, UI = global.UI;
  var me = { authenticated: false };
  var PIPE = ['未申請', '待主管', '待資安', '核准', '完成', '退回補件'];
  var NEXT = { '未申請': ['待主管'], '待主管': ['待資安', '退回補件'], '待資安': ['核准', '退回補件'],
    '核准': ['完成'], '退回補件': ['待主管'], '完成': [] };
  // 能做什麼由後端依角色給（access.Perm）；後端每個端點都會再擋一次，這裡只決定按鈕顯不顯示
  function canWrite() { return !!(me.authenticated ? me.can_write : me.open_write); }
  function isSuper() { return !!me.is_super; }   // AD/權限設定、SMTP、資料管理只給 Super Admin
  function isAdminRole() { return !!(me.authenticated ? me.can_send : me.is_super); }   // super 或 部門窗口(可發送報告)
  // 信已寄出但操作紀錄沒寫進去（資料庫忙碌）：結果區常駐提醒別重寄；一封都沒寄出就不講這句
  function warnRecordPending(j, box) {
    if (!j || !j.record_pending) return;
    var sure = (j.sent || 0) + (j.fallback || 0) + (j.partial || 0);
    if (!(sure + (j.uncertain || 0) > 0)) return;
    var msg = (sure > 0 ? '信已寄出' : '信可能已經寄出') + '，但操作紀錄沒有寫入，請勿重寄';
    if (box) box.appendChild(U.el('div', { style: 'color:#c0392b;font-weight:700', text: msg }));
    UI.toast(msg, 'error');
  }
  // 寄信請求失敗：訊息常駐在結果區（只跳浮動框，2.6 秒就消失，使用者會以為沒反應而重按）
  function showSendError(box, msg) {
    box.appendChild(U.el('div', { style: 'color:#c0392b;font-weight:700', text: msg }));
    UI.toast(msg, 'error');
  }
  // ---- 寄信結果共用（P18 設計 2.6、2.9）：所有寄信畫面與寄送紀錄一律走這裡，不用有沒有錯誤字串推論寄到沒 ----
  function mailStatusText(st, active) {
    if (st === 'sending') return active ? '寄送中' : '不確定';
    return { ok: '已寄', partial: '部分收件人被拒', failed: '失敗', skip: '略過', pending: '未寄', uncertain: '不確定', confirmed: '人工確認已寄達' }[st] || '不確定';
  }
  // 結果畫面的說明欄：不確定那列的原因是連線層的英文訊息，不放（發信紀錄仍查得到）
  function mailNote(d) { return d.status === 'uncertain' || d.status === 'sending' ? '' : d.error || ''; }
  function mailState(j) {   // 停滯只看伺服器給的 is_stale，不拿瀏覽器時間算
    if (j.run_status === 'sending' && !j.is_stale) return 'sending';
    return j.incomplete || j.run_status === 'sending' ? 'incomplete' : 'done';
  }
  function mailBad(j) { return (j.failed || 0) + (j.partial || 0); }   // 要提醒人看的封數
  // 各類不重複：部分被拒另列，不算在失敗裡
  function mailFails(j) { return '失敗 ' + (j.failed || 0) + (j.partial ? '　部分被拒 ' + j.partial : ''); }
  function mailCounts(j) {   // 口徑同後端訊息：部分被拒那封算已寄，失敗算未寄
    return '已寄 ' + ((j.sent || 0) + (j.fallback || 0) + (j.partial || 0)) + '、未寄 ' + ((j.pending || 0) + (j.failed || 0)) + '、不確定 ' + (j.uncertain || 0) + (j.in_flight ? '、寄送中 ' + j.in_flight : '');
  }
  function mailNormal(j) {
    return '寄出 ' + (j.sent || 0) + (j.fallback ? '　轉窗口 ' + j.fallback : '') + '　略過 ' + (j.skipped || 0) + '　' + mailFails(j);
  }
  function mailHead(j, normalText) {
    var s = mailState(j);
    if (s === 'sending') return { state: s, color: '#b35c00', text: '寄送中：' + mailCounts(j) };
    if (s === 'incomplete') return { state: s, color: '#c0392b', text: '寄送未完成：' + mailCounts(j) + (j.error ? '　' + j.error : '') };
    return { state: s, color: mailBad(j) > 0 || j.error ? '#c0392b' : '#1a7f4b', text: normalText };
  }
  function mailLine(j, prefix, normalText) {
    var h = mailHead(j, normalText);
    return U.el('div', { class: 'scope-info', style: 'text-align:left;font-weight:600;color:' + h.color }, [U.el('span', { text: (prefix || '') + h.text })]);
  }
  function mailToast(j, okText) {
    var s = mailState(j);
    if (s === 'sending') UI.toast('寄送中，請稍後看寄送紀錄', 'error');
    else if (s === 'incomplete') UI.toast('寄送未完成，請看寄送紀錄', 'error');
    else UI.toast(mailBad(j) > 0 ? ('有 ' + mailBad(j) + ' 封失敗或部分被拒') : okText, mailBad(j) > 0 ? 'error' : 'success');
  }
  var MAIL_NET = '網路中斷，沒有收到寄送結果';
  var MAIL_STALE = '畫面資料已過期（剛剛有另一次寄送），已重新載入，請確認後再按一次';
  function newReqId() {   // 公司機可能走 http，不能用 randomUUID（只在 https／localhost 有）
    return Array.prototype.map.call(global.crypto.getRandomValues(new Uint8Array(16)), function (b) { return (b + 256).toString(16).slice(1); }).join('');
  }
  // 一個寄送視窗的狀態：識別碼、看到的最近一輪、有沒有送過、有沒有出現過結果不明、寄送鈕停用時的字樣
  function newMailReq(lastRunId) { return { id: newReqId(), expected: lastRunId == null ? null : lastRunId, tried: false, unknown: false, lock: '' }; }
  // 拿到結果之後：伺服器說可以再開一次才換發識別碼，否則停用寄送鈕
  function mailAfter(req, j) {
    if (j.can_new_request) {
      var next = newMailReq(j.last_run_id != null ? j.last_run_id : j.run_id);
      req.id = next.id; req.expected = next.expected; req.tried = req.unknown = false; req.lock = '';
    } else {
      req.lock = { done: '已寄出', sending: '寄送中', incomplete: '寄送未完成' }[mailState(j)];
    }
  }
  // 寄送請求失敗（err.status 沒有＝網路中斷）。first＝這個識別碼第一次送出
  async function mailSendFailed(req, err, first, out) {
    showSendError(out, err.status ? err.message : MAIL_NET);
    if (err.code === 'need_reload' || err.code === 'request_conflict') { req.lock = '請重新整理網頁'; return; }
    if (err.code === 'busy_before_send') { if (first && !req.unknown) req.id = newReqId(); return; }
    if (err.code === 'in_progress') { req.lock = '寄送中，請稍後重開視窗查看'; return; }   // 再按會在那一輪寄完後整批重寄
    if (err.status && err.status < 500) return;   // 被拒絕：這次沒有寄
    req.unknown = true;                            // 結果不明：用原識別碼查
    var run = null;
    try { run = await jget('/api/mail-runs/by-request/' + req.id); } catch (e) { }
    if (run) out.appendChild(mailLine(run, '', mailNormal(run)));
    if (err.status === 503) return;                // 原識別碼再送只會回放，不會重寄
    if (run) mailAfter(req, run);
    else { req.lock = '不確定，請先看寄送紀錄'; showSendError(out, req.lock); }
  }
  function mailError(r, j, fallback) {
    var e = new Error(j.detail || fallback); e.status = r.status; e.code = j.code; e.can_force = j.can_force; return e;
  }
  async function jget(u) { var r = await fetch(u, { cache: 'no-store' });   // 資料一律現抓，不吃瀏覽器快取（2026-10-12 匯入後看到舊數字）
    if (!r.ok) throw new Error(u + ' ' + r.status); return r.json(); }
  // 讀「左側目前選的部門」（沿用原本 #my-dept-select），承辦管線各面板都要吃它
  // 週報上方可另外指定部門／工作表（記在這台瀏覽器）。部門沒指定時沿用左側選單；左側選單一換就以左側為準。
  function _lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function _lsSet(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { } }
  var _deptPick = _lsGet('wx_dept');     // null＝跟左側；'__all__'＝全部門；其他＝部門名
  var _sheetPick = _lsGet('wx_sheet');   // null／''＝全部工作表
  function curDept() {
    if (_deptPick) return _deptPick === '__all__' ? null : _deptPick;
    var s = document.getElementById('my-dept-select'); var v = s && s.value; return (v && v !== '__all__') ? v : null;
  }
  function curSheet() { return _sheetPick || null; }
  function qd(params) {
    var d = curDept(); if (d) (params = params || {}).department = d;
    var sh = curSheet(); if (sh) (params = params || {}).sheet = sh;
    return new URLSearchParams(params || {}).toString();
  }
  document.addEventListener('change', function (e) {
    if (e.target && e.target.id === 'my-dept-select' && _deptPick) { _deptPick = null; _lsSet('wx_dept', null); }
  }, true);

  function card(value, label, danger, onDrill) {
    var c = U.el('div', { class: 'metric-card' }, [
      U.el('div', { class: 'metric-value', text: String(value) }),
      U.el('div', { class: 'metric-label', text: label }),
    ]);
    if (danger && value && value !== '0') c.querySelector('.metric-value').style.color = '#c0392b';
    if (onDrill && value && value !== '0' && value !== '—') {
      c.style.cursor = 'pointer'; c.title = '點我看明細';
      c.addEventListener('click', onDrill);
    }
    return c;
  }
  function group(title, cards) {
    var wrap = U.el('div', { class: 'metric-group' }, [U.el('div', { class: 'metric-group-title', text: title })]);
    var cs = U.el('div', { class: 'metric-cards' });
    cards.forEach(function (c) { cs.appendChild(c); });
    wrap.appendChild(cs);
    return wrap;
  }

  // 表格／匯出的欄位顯示值。逾期天數＝今天−真正到期日，後端對「還沒到期」回負數（例如例外核准到年底＝-87），
  // 直接顯示會被看成「逾期 -87 天」甚至以為算錯。只有 > 0 才是逾期，其餘一律顯示「—」（與單機版一致：未逾期不列天數）。
  function cellVal(r, key) {
    var v = r ? r[key] : null;
    // 處理進度存的值是「等複掃」，畫面／匯出顯示「結案申請中」（使用者 2026-10-06 改名，存值不動、舊資料免轉換）
    if (key === 'progress' && v === '等複掃') return r.rescan_sent ? '結案申請中（已送複掃）' : '結案申請中';
    // 送審中（2026-10-19）：一律標「等核准」，絕不顯示成已核准；超過送審逾時門檻加「⚠ 已 N 天」
    if (key === 'progress' && SUBMIT_SET.indexOf(v) >= 0) {
      return v + '（等核准）' + ((r.progress_state === '送審逾時' && r.submit_days != null) ? '⚠ 已 ' + r.submit_days + ' 天' : '');
    }
    // 資安已確認結案（2026-10-28）：一律帶「待 Excel 更新」，絕不只寫「已結案」；確認逾期加「⚠ 已 N 天」
    if (key === 'progress' && v === CONF_PROG) {
      return '資安已確認結案（待 Excel 更新）' + ((r.progress_state === '確認逾期未更新' && r.confirm_days != null) ? '⚠ 已 ' + r.confirm_days + ' 天' : '');
    }
    if (key === 'overdue_days') return (v != null && v > 0) ? String(v) : '—';
    return v == null ? '' : String(v);
  }

  // ⚠ 待補進度：追蹤備註有寫、處理進度沒設（2026-10-06：寫了「修補完畢」卻忘了設等複掃，狀態沒轉卻以為轉了）
  // 送審中（等核准）（2026-10-19）：承辦已送展延／例外申請、資安還沒核准（Excel 還沒更新）
  var SUBMIT_SET = ['展延送審中', '例外送審中'];
  // 資安已確認結案（待 Excel 更新）（2026-10-28）：資安已確認修好、Excel 還沒更新；系統當已結（不在未結清單裡），要附證據
  var CONF_PROG = '資安已確認結案';
  var PROGRESS_SET = ['處理中', '要申請展延', '要申請例外', '等複掃'].concat(SUBMIT_SET).concat([CONF_PROG]);
  function isConfProg(r) { return !!r && r.progress === CONF_PROG; }
  function noteNoProgress(r) { return !!(r && String(r.track_note || '').trim() && PROGRESS_SET.indexOf(r.progress) < 0); }
  function isSubmitProg(r) { return !!r && SUBMIT_SET.indexOf(r.progress) >= 0; }
  // 送審中的進度格：琥珀色（跟已核准的綠色分開，一眼看出還在等）；送審逾時加深
  // 到期日欄紅字（使用者 2026-12-01：「14 天內的要用紅色」「就是 14 天不送就會到期」）
  function dueTd(r) {
    var td = U.el('td', { text: r.effective_due || '—' });
    if (r.effective_due && r.close_status !== '已結案' && r.apply_result == null && !r.readonly && !isConfProg(r)) {
      var t = new Date(); t.setHours(0, 0, 0, 0);
      var dd = (r.overdue_days != null && r.overdue_days > 0) ? -r.overdue_days
        : Math.round((new Date(String(r.effective_due).slice(0, 10) + 'T00:00:00') - t) / 86400000);
      // 14 天內＝再不送申請就會逾期；已送審／資安已確認的不催（已經送出去了），已逾期一律紅
      var sent = isSubmitProg(r);
      if (dd < 0 || (dd <= 14 && !sent)) {
        td.style.color = '#c0392b'; td.style.fontWeight = '700';
        td.title = dd < 0 ? '已逾期 ' + (-dd) + ' 天' : (dd === 0 ? '今天到期' : dd + ' 天內到期') + '，再不送申請就會逾期';
      }
    }
    return td;
  }

  function paintSubmit(td, r) {
    if (isConfProg(r)) {   // 資安已確認：青綠色（跟送審中琥珀、Excel 已結案分開）；確認逾期未更新加深
      var cst = r.progress_state === '確認逾期未更新';
      td.style.color = cst ? '#7a4a00' : '#0b6e5f'; td.style.fontWeight = '600';
      td.style.background = cst ? '#ffe9cc' : '#e3f6f1';
      td.title = '資安已確認結案，Excel 還沒更新（系統當已結）' + (r.confirm_by ? '；確認人 ' + r.confirm_by : '')
        + (r.confirm_date ? '；' + r.confirm_date : '') + (r.confirm_basis ? '；依據 ' + r.confirm_basis : '')
        + (cst ? '；已超過門檻天數 Excel 仍未結案，請追資安更新' : '');
      return td;
    }
    if (!isSubmitProg(r)) return td;
    var stale = r.progress_state === '送審逾時';
    td.style.color = stale ? '#a04a00' : '#b9770e'; td.style.fontWeight = '600';
    td.style.background = stale ? '#ffe9cc' : '#fff6e5';
    td.title = '承辦已送審，資安尚未核准（Excel 還沒更新）' + (r.submit_days != null ? '；已送審 ' + r.submit_days + ' 天' : '') + (stale ? '，已超過送審逾時門檻，請追' : '');
    return td;
  }

  // 一組弱點的處置統計（下鑽頂端與「依負責人」共用，同一套定義）。兩個維度分開看：
  //   ① Excel 官方階段：展延＝首次展延中；例外＝例外管理中（其餘是原始修補期限）
  //   ② 承辦處理進度（四類加起來＝總筆數）：尚未修補＝沒回報（維持原來狀態）；修補中＝處理中；
  //      要申請＝要申請展延／例外；送審中（等核准）＝展延送審中／例外送審中（2026-10-19）；
  //      結案申請中＝等複掃（使用者 2026-10-06 改名；存的值仍是「等複掃」）
  function dispoStats(rs) {
    var st = { total: rs.length, overdue: 0, notdue: 0, orig: 0, ext: 0, exc: 0, todo: 0, wip: 0, sub: 0, subext: 0, subexc: 0, pend: 0, rescan: 0, rescansent: 0, notewarn: 0, pendstale: 0, secok: 0, confstale: 0 };
    rs.forEach(function (r) {
      if (noteNoProgress(r)) st.notewarn++;   // 提醒用旗標，不屬於三組互斥
      if (STAT_DEFS.pendstale.test(r)) st.pendstale++;   // 送審逾時（提醒用旗標，2026-10-19）
      if (STAT_DEFS.confstale.test(r)) st.confstale++;   // 確認逾期未更新（提醒用旗標，2026-10-28）
      // 時間（互斥，相加＝總）：逾期＝已過真正到期日；未逾期＝其餘（還在期限內／無到期日）
      if (r.overdue_days != null && r.overdue_days > 0) st.overdue++;
      else st.notdue++;
      // 處置階段（互斥，相加＝總）：展延＝首次展延中；例外＝例外管理中；其餘＝原始修補（目前狀態）
      if (r.stage === '首次展延中') st.ext++;
      else if (r.stage === '例外管理中') st.exc++;
      else st.orig++;
      // 承辦進度（互斥，相加＝總）
      if (r.progress === '處理中') st.wip++;
      else if (r.progress === '等複掃') { st.rescan++; if (r.rescan_sent) st.rescansent++; }
      else if (r.progress === '要申請展延' || r.progress === '要申請例外') {
        st.sub++;
        if (r.progress === '要申請展延') st.subext++; else st.subexc++;
      }
      else if (isSubmitProg(r)) st.pend++;
      else if (isConfProg(r)) st.secok++;   // 只會出現在「全部／資安已確認」清單（未結清單已排除）
      else st.todo++;
    });
    return st;
  }

  // 統計分組定義：key→{label, 所屬組, 判定函式}；供「數字可點下鑽」與各處共用，與 dispoStats 同一套。
  // 三組各自互斥、各自相加＝總（同一批從三個角度看，不要跨組相加）：time／stage／prog
  var STAT_DEFS = {
    overdue: { label: '逾期', grp: 'time', test: function (r) { return r.overdue_days != null && r.overdue_days > 0; } },
    notdue: { label: '未逾期', grp: 'time', test: function (r) { return !(r.overdue_days != null && r.overdue_days > 0); } },
    orig: { label: '原始修補', grp: 'stage', test: function (r) { return r.stage !== '首次展延中' && r.stage !== '例外管理中'; } },
    ext: { label: '展延', grp: 'stage', test: function (r) { return r.stage === '首次展延中'; } },
    exc: { label: '例外', grp: 'stage', test: function (r) { return r.stage === '例外管理中'; } },
    todo: { label: '尚未修補', grp: 'prog', test: function (r) { return r.progress !== '處理中' && r.progress !== '等複掃' && r.progress !== '要申請展延' && r.progress !== '要申請例外' && !isSubmitProg(r) && !isConfProg(r); } },
    wip: { label: '修補中', grp: 'prog', test: function (r) { return r.progress === '處理中'; } },
    sub: { label: '要申請展延／例外', grp: 'prog', test: function (r) { return r.progress === '要申請展延' || r.progress === '要申請例外'; } },
    rescan: { label: '結案申請中', grp: 'prog', test: function (r) { return r.progress === '等複掃'; } },
    rescansent: { label: '已送複掃', grp: 'prog', test: function (r) { return r.progress === '等複掃' && !!r.rescan_sent; } },   // 「已送 N」下鑽
    // 2026-10-19：原標「展延送審／例外送審」改回「要申請展延／例外」，避免跟真正的「送審中（等核准）」搞混
    subext: { label: '要申請展延', grp: 'prog', test: function (r) { return r.progress === '要申請展延'; } },
    subexc: { label: '要申請例外', grp: 'prog', test: function (r) { return r.progress === '要申請例外'; } },
    pend: { label: '送審中（等核准）', grp: 'prog', test: isSubmitProg },
    notewarn: { label: '⚠ 待補進度', grp: 'warn', test: noteNoProgress },
    pendstale: { label: '⚠ 送審逾時', grp: 'warn', test: function (r) { return isSubmitProg(r) && r.progress_state === '送審逾時'; } },
    secok: { label: '資安已確認（待更新）', grp: 'prog', test: isConfProg },
    confstale: { label: '⚠ 確認逾期未更新', grp: 'warn', test: function (r) { return isConfProg(r) && r.progress_state === '確認逾期未更新'; } },
  };
  // 承辦進度互斥各類（相加＝總）；依負責人／依弱點表的欄、統計膠囊都用這份（2026-10-19 加送審中）
  var PROG_COL_KEYS = ['todo', 'wip', 'subext', 'subexc', 'pend', 'rescan', 'secok'];

  // 表格儲存格：Excel 有填但備註沒有申請紀錄的展延上限／例外核准期限＝不算數，標灰並說明
  // （使用者 2026-10-05：看得出是原始資料的問題，不會誤以為已經展延）
  // V3.001（U6）：長文字一格最多顯示一行寬度，超過出「…」，滑鼠停上去看全文、點一下展開（跟下鑽清單同一套）
  // 時間一律顯示到分鐘（V3.001 U14：不要出現 11:38:24.833530 這種）
  function fmtMin(t) { return String(t || '').replace('T', ' ').slice(0, 16); }

  function clipTd(text, w) {
    var td = U.el('td', { text: text || '', title: text || '' });
    td.style.whiteSpace = 'nowrap'; td.style.maxWidth = (w || 240) + 'px'; td.style.overflow = 'hidden';
    td.style.textOverflow = 'ellipsis'; td.style.textAlign = 'left'; td.style.cursor = 'pointer';
    td.addEventListener('click', function () {
      if (String(window.getSelection ? window.getSelection() : '').length) return;   // 正在選字複製
      var full = td.style.whiteSpace === 'nowrap';
      td.style.whiteSpace = full ? 'normal' : 'nowrap'; td.style.overflow = full ? 'visible' : 'hidden';
      td.style.overflowWrap = full ? 'anywhere' : '';
    });
    return td;
  }

  function cellTd(r, key) {
    if (key === 'effective_due') { var dtd = dueTd(r); dtd.style.whiteSpace = 'nowrap'; return dtd; }   // 下鑽清單的到期日也套紅字（V3.001）
    var td = U.el('td', { text: cellVal(r, key) });
    var off = (key === 'first_extension_due' && r.first_extension_due && r.ext_applied === false) ||
              (key === 'exception_due' && r.exception_due && r.exc_applied === false);
    if (off) {
      td.style.color = '#b0b8b4'; td.style.textDecoration = 'line-through';
      td.title = 'Excel 有填，但備註沒有' + (key === 'exception_due' ? '例外' : '展延') + '的申請紀錄，系統不採用這個日期（請確認原始資料）';
    }
    // 一列固定一行（使用者 2026-10-06）：長文字截斷成「…」，滑鼠移上去看完整；日期、階段等短欄不折行
    var CLIP = { name: 280, remark: 170, track_note: 170, progress_state: 110, change_note: 260 };
    if (key === 'change_note') { td.style.color = '#0f5f35'; td.style.fontWeight = '600'; }
    td.style.whiteSpace = 'nowrap';
    if (CLIP[key]) {
      td.style.maxWidth = CLIP[key] + 'px'; td.style.overflow = 'hidden'; td.style.textOverflow = 'ellipsis'; td.style.textAlign = 'left';
      if (!td.title) td.title = td.textContent;
      // 點一下切換「整段顯示／截斷」（tooltip 要停住才出現，點的比較直覺）
      td.style.cursor = 'pointer';
      td.addEventListener('click', function () {
        var full = td.style.whiteSpace === 'nowrap';
        td.style.whiteSpace = full ? 'normal' : 'nowrap';
        td.style.overflow = full ? 'visible' : 'hidden';
      });
    }
    if (key === 'progress' && noteNoProgress(r)) {
      td.textContent = '⚠ 未設'; td.style.color = '#b9770e'; td.style.fontWeight = '600';
      td.title = '追蹤備註有寫（' + String(r.track_note).slice(0, 40) + '），但處理進度沒設——狀態還是「尚未修補」。點 ✏️ 補上（做完了就設「結案申請中」）';
    }
    if (key === 'progress') paintSubmit(td, r);
    if (key === 'progress_state' && (r.progress_state === '等核准' || r.progress_state === '送審逾時')) {
      td.style.color = r.progress_state === '送審逾時' ? '#a04a00' : '#b9770e'; td.style.fontWeight = '600';
    }
    // 資安已確認：已確認待更新＝青綠、確認逾期未更新＝琥珀（2026-10-28）
    if (key === 'progress_state' && (r.progress_state === '已確認待更新' || r.progress_state === '確認逾期未更新')) {
      td.style.color = r.progress_state === '確認逾期未更新' ? '#a04a00' : '#0b6e5f'; td.style.fontWeight = '600';
    }
    return td;
  }

  // 分頁：tbody 裡標 wx-pgu 的列，每頁 size 筆（群組列的展開明細 _detail 跟著它顯示/隱藏）。
  // 用顯示/隱藏而不是只畫一頁：排序照全部資料排、勾選跨頁保留；總計列不標 wx-pgu＝永遠顯示。
  var PAGE_SIZE = 20;
  function pager(table, size) {
    size = size || PAGE_SIZE;
    var tb = table.tBodies[0], page = 0;
    var bar = U.el('div', { style: 'display:none;gap:10px;align-items:center;justify-content:center;margin:6px 0;font-size:14px' });
    function units() { return Array.prototype.filter.call(tb.rows, function (r) { return r.classList.contains('wx-pgu'); }); }
    function render() {
      var us = units(), n = us.length, pages = Math.max(1, Math.ceil(n / size));
      if (page >= pages) page = pages - 1;
      us.forEach(function (r, i) {
        var on = i >= page * size && i < (page + 1) * size;
        r.style.display = on ? '' : 'none';
        if (r._detail) r._detail.style.display = on ? '' : 'none';
      });
      bar.innerHTML = '';
      if (n <= size) { bar.style.display = 'none'; return; }
      bar.style.display = 'flex';
      function btn(t, to, dis) {
        var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: t });
        b.disabled = dis; b.addEventListener('click', function (e) { e.stopPropagation(); page = to; render(); });
        return b;
      }
      bar.appendChild(btn('« 第一頁', 0, page === 0));
      bar.appendChild(btn('‹ 上一頁', page - 1, page === 0));
      bar.appendChild(U.el('span', { text: '第 ' + (page + 1) + ' / ' + pages + ' 頁（共 ' + n + ' 筆，每頁 ' + size + '）' }));
      bar.appendChild(btn('下一頁 ›', page + 1, page >= pages - 1));
      bar.appendChild(btn('最後一頁 »', pages - 1, page >= pages - 1));
    }
    table._afterSort = function () { page = 0; render(); };
    render();
    return bar;
  }

  // 讓表格可點欄位排序（數字欄按數值、其餘按字串；再點反向）。點了會在欄名顯示 ▲/▼,讓排序看得見。
  function makeSortable(table) {
    var ths = table.tHead ? table.tHead.rows[0].cells : [];
    function clearInd() {
      for (var k = 0; k < ths.length; k++) {
        var s = ths[k].querySelector('.webext-sortind'); if (s) s.textContent = '';
      }
    }
    for (var i = 0; i < ths.length; i++) (function (ci, th) {
      th.style.cursor = 'pointer'; th.title = '點我排序';
      if (!th.querySelector('.webext-sortind')) {
        th.appendChild(U.el('span', { class: 'webext-sortind', style: 'color:#1a7f4b;font-weight:700' }));
      }
      var asc = true;
      th.addEventListener('click', function () {
        var tb = table.tBodies[0]; if (!tb) return;
        var rows = Array.prototype.slice.call(tb.rows).filter(function (r) { return r.cells.length === ths.length; });
        rows.sort(function (a, b) {
          var x = a.cells[ci].textContent.trim(), y = b.cells[ci].textContent.trim();
          var nx = parseFloat(x.replace(/[^\d.-]/g, '')), ny = parseFloat(y.replace(/[^\d.-]/g, ''));
          // 日期時間、IP 不能當單一數字比（parseFloat 只吃到年份／前兩段）
          var seg = /^\d{4}-\d\d-\d\d|^\d{1,3}(\.\d{1,3}){3}/;
          var both = !isNaN(nx) && !isNaN(ny) && x !== '' && y !== '' && !seg.test(x) && !seg.test(y);
          var r = both ? (nx - ny) : (seg.test(x) && seg.test(y)) ? x.localeCompare(y, undefined, { numeric: true }) : (x > y ? 1 : x < y ? -1 : 0);
          return asc ? r : -r;
        });
        clearInd();
        var ind = th.querySelector('.webext-sortind'); if (ind) ind.textContent = asc ? ' ▲' : ' ▼';
        asc = !asc;
        rows.forEach(function (r) { tb.appendChild(r); });
        if (table._afterSort) table._afterSort();   // 有分頁就回到第一頁重新分
      });
    })(i, ths[i]);
  }

  // ===== 小項內的頁籤：沿用原生膠囊樣式(.subtabs/.subtab-btn)，全系統一致 =====
  var _tabState = {};   // stateKey -> 目前開著第幾個頁籤(重繪時還原，不會跳回第一頁)
  // tabs = [{label, render(container)}]；stateKey 讓重繪(如編輯後)停在同一個頁籤
  function renderTabs(host, tabs, stateKey) {
    if (!document.getElementById('wx-tab-style')) {
      var ts = document.createElement('style'); ts.id = 'wx-tab-style';
      ts.textContent = '.subtab-btn.wx-tab-zero:not(.active){opacity:.5}' +
        '.subtab-btn.wx-tab-hot{border-color:#c0392b;color:#c0392b;font-weight:700}' +
        '.subtab-btn.wx-tab-hot.active{background:#c0392b;border-color:#c0392b;color:#fff}';
      document.head.appendChild(ts);
    }
    var bar = U.el('nav', { class: 'subtabs' });   // 與總覽「項目狀態/圖表/趨勢」同款膠囊
    var body = U.el('div');
    var btns = [];
    var initial = (stateKey && _tabState[stateKey] != null) ? _tabState[stateKey] : 0;
    if (initial >= tabs.length) initial = 0;
    function select(i) {
      btns.forEach(function (b, j) { b.classList.toggle('active', j === i); });
      if (stateKey) _tabState[stateKey] = i;
      body.innerHTML = '';
      tabs[i].render(body);
    }
    tabs.forEach(function (t, i) {
      var b = U.el('button', { class: 'subtab-btn', text: t.label });
      // V3.001（U2）：0 筆的分頁變淡；要處理的（逾期、待追查）紅框，一眼看出先點哪個
      if (t.zero) b.classList.add('wx-tab-zero');
      if (t.hot) b.classList.add('wx-tab-hot');
      b.addEventListener('click', function () { select(i); });
      btns.push(b); bar.appendChild(b);
    });
    host.appendChild(bar); host.appendChild(body);
    select(initial);
  }

  // 下鑽視窗放到接近滿版（不改原檔 CSS，注入一次；只作用在掛了 .wx-drillmax 的下鑽視窗）
  function ensureDrillMaxStyle() {
    if (document.getElementById('wx-drillmax-style')) return;
    var s = document.createElement('style'); s.id = 'wx-drillmax-style';
    s.textContent = '.modal.wx-drillmax{max-width:100%;width:100%;max-height:97vh}' +
      '#modal-overlay.show:has(.wx-drillmax){padding:8px}';
    document.head.appendChild(s);
  }

  // 下鑽：開視窗顯示 /api/findings 篩出的明細（可排序、可匯出此清單）
  async function openFindings(title, params, keep) {   // keep＝重開時保留的畫面狀態（存檔後刷新不要把人踢回原點）
    var box = U.el('div');
    var cols = [['host', '主機'], ['owner', '負責人'], ['severity', '嚴重度'], ['name', '弱點'],
      ['plugin_id', 'Plugin'], ['remediation_due', '原始期限'], ['first_extension_due', '展延上限'], ['exception_due', '例外核准期限'], ['effective_due', '到期日'], ['remark', '備註(Excel)'], ['overdue_days', '逾期天數'],
      ['stage', '處置階段'], ['progress', '處理進度'], ['progress_state', '對帳狀態'],
      ['department', '部門'], ['target_date', '預計完成日'], ['track_note', '追蹤備註']];
    var curRows = [];   // 載入後填入,供「匯出」用(匯的是眼前這份子集)
    // 匯出：有勾選＝只匯出勾的那幾筆；沒勾＝匯出眼前這份（2026-10-06 使用者勾了 16 筆要匯出，卻匯出整個視窗）
    var expBtns = listExportButtons(function () {
      var ids = (typeof selIds === 'function') ? selIds() : [];
      if (ids.length) {
        var set = {}; ids.forEach(function (id) { set[id] = 1; });
        return (allRows || []).filter(function (r) { return set[r.id]; });
      }
      return curRows;
    }, title);
    var footer = U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap' }, expBtns);   // 完整/簡易 兩顆
    UI.openModal(title, box, { footer: footer, wide: true, noBackdropClose: true });   // 寬版＋點外面不關(只 ✕／Esc)
    var rows;
    var _q = Object.assign({ status: '未結案' }, params || {}); var _stat0 = _q._stat; delete _q._stat;   // _stat＝開窗先選好某統計類（不送後端）
    var _src = _q._src || '/api/findings'; delete _q._src;   // _src＝改向別的清單來源要資料（如「與上次匯入比較」）
    try { rows = await jget(_src + '?' + qd(_q)); }
    catch (e) { box.appendChild(U.el('p', { class: 'empty-hint', text: '讀取失敗' })); return; }
    if (!rows.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: '無資料' })); return; }
    var allRows = rows;   // 這個視窗的完整清單；rows 是套用搜尋後「眼前這份」，三種檢視、全選、匯出都吃 rows
    // 比較清單帶「變了什麼」：三種檢視的明細都在弱點後面多這一欄
    var hasNote = rows.some(function (r) { return r.change_note; });
    function withNote(cs) {
      if (!hasNote) return cs;
      var i = cs.findIndex(function (c) { return c[0] === 'name'; });
      cs = cs.slice(); cs.splice(i >= 0 ? i + 1 : 1, 0, ['change_note', '變了什麼']); return cs;
    }
    cols = withNote(cols);
    curRows = rows;
    // 存檔／批次套用後的刷新：保留搜尋字、到期篩選、檢視方式、統計下鑽、捲動位置（2026-10-12 使用者：容易跳出）
    var self = function () {
      var mb = document.getElementById('modal-body');
      openFindings(title, params, { q: qInput.value, pq: pInput.value, dueOn: Object.assign({}, dueOn), mode: mode, statKey: statKey,
        scroll: mb ? mb.scrollTop : 0 });
    };
    function nPluginOf(rs) { var s = {}; rs.forEach(function (r) { s[(r.plugin_id || '') + '|' + (r.name || '')] = 1; }); return Object.keys(s).length; }
    ensureDrillMaxStyle();
    var _mEl = document.querySelector('#modal-overlay .modal'); if (_mEl) _mEl.classList.add('wx-drillmax');   // 下鑽放到接近滿版
    var statKey = (_stat0 && STAT_DEFS[_stat0]) ? _stat0 : null;   // 點統計數字下鑽：只顯示該類（null＝全部）
    var shown = rows;          // 眼前真正顯示的列（rows 再套 statKey）

    // ── 頂端固定區（往下捲也留在上面）：頁籤＋筆數、搜尋、批次列 ──
    // .modal-body 有 20px 內距，top 用 -20px 才會貼齊視窗頂邊
    var stickyTop = U.el('div', { style: 'position:sticky;top:-20px;z-index:5;background:#fff;margin:-20px -22px 8px;padding:8px 22px 6px;border-bottom:1px solid #e3ebe7;box-shadow:0 4px 8px -6px rgba(0,0,0,.18)' });
    box.appendChild(stickyTop);
    // 切換：依負責人(預設，追人) / 依弱點彙總 / 依主機明細；筆數放同一列右側，不再獨佔一大塊空白
    var tgl = U.el('nav', { class: 'subtabs', style: 'margin:0' });
    var bO = U.el('button', { class: 'subtab-btn active', text: '依負責人' });
    var bP = U.el('button', { class: 'subtab-btn', text: '依弱點彙總' });
    var bH = U.el('button', { class: 'subtab-btn', text: '依主機（明細）' });
    tgl.appendChild(bO); tgl.appendChild(bP); tgl.appendChild(bH);
    var sumEl = U.el('span', { style: 'color:#6b7a73;font-size:14.5px;margin-left:auto' });
    // 收合統計／到期，騰出空間給清單勾選（記在本機，下次沿用）
    var collapsed = true; try { collapsed = localStorage.getItem('wx.drillCollapse') !== '0'; } catch (e) {}   // V3.001（U20）：預設收合，清單多一點空間
    if (params && params._stat) collapsed = false;   // 帶統計下鑽：要看得到「清除下鑽」
    var tgBtn = U.el('button', { class: 'btn btn-secondary btn-sm', title: '收合／展開 統計與到期篩選，騰出空間勾選' });
    stickyTop.appendChild(U.el('div', { style: 'display:flex;align-items:center;gap:12px;flex-wrap:wrap' }, [tgl, sumEl, tgBtn]));
    // 處置統計：總筆數／逾期／展延／例外／修補中／已送審／待複掃（跟著搜尋結果變）
    var statsEl = U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap;margin-top:5px' });
    stickyTop.appendChild(statsEl);
    // 到期篩選（依真正到期日、今天起算），可複選。每顆是一段，互不重疊：
    //   已逾期(<0)｜14 天內(0–14)｜30 天內(15–30)｜60 天內(31–60)｜90(61–90)｜120(91–120)｜180(121–180)｜360 天內(181–360)（使用者 2026-10-06 加後四段）
    //   各段獨立：點哪段＝只選那段，再點＝取消；要累加就多點幾段；「全部」＝清掉所有選擇
    var DUE_SEG = [['overdue', '已逾期', null, -1], [14, '14 天內', 0, 14], [30, '30 天內', 15, 30], [60, '60 天內', 31, 60],
      [90, '90 天內', 61, 90], [120, '120 天內', 91, 120], [180, '180 天內', 121, 180], [360, '360 天內', 181, 360], [9999, '360 天以上', 361, 99999]];
    var dueOn = {};          // 段 key → true
    // 預設看 30 天內（含已逾期）——使用者 2026-10-06：主要目的是抓快到期的。
    // 但下鑽本身已帶到期範圍（到期倒數分桶、30/60/90 累計、逾期等）就不再疊預設，否則那一桶會被藏掉。
    var _pp = params || {};
    // 這幾類下鑽依定義就是「到期日還遠」（已申請處置中＝展延/例外期限通常在數月後、暫無需申請、高風險未結不含近期），
    // 疊預設 30 天會整批藏掉（2026-10-07：已申請處置中 69 支點進去 0 筆）→ 不疊預設
    var _farByDef = _pp.applied || _pp.not_apply || _pp.no_due_bucket || _pp.risk === 'high_only' || _pp._src || _pp.horizon != null   // 比較清單、拉霸範圍也不疊預設
      || _pp.status || _pp.submitted || _pp.stage || _pp.no_target || _pp.flagged || _pp.note_no_progress
      || _pp.reported || _pp.severity || _pp.no_owner || _pp._stat;   // 資安已確認、送審中：點的數字就是那幾筆，不能再藏（使用者 2026-12-01：「點 4 怎只有一筆」）
    if (_pp.due_min == null && _pp.due_max == null && !_pp.band && !_farByDef) { dueOn = { overdue: true, 14: true, 30: true }; }
    var dueBar = U.el('div', { style: 'display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:5px' },
      [U.el('span', { text: '到期（可複選）：', style: 'color:#6b7a73;font-size:14px' })]);
    var bAll = U.el('button', { class: 'subtab-btn', text: '全部', style: 'padding:3px 12px;font-size:14px' });
    bAll.addEventListener('click', function () { dueOn = {}; paintDue(); applyFilter(); draw(); });
    dueBar.appendChild(bAll);
    var dueBtns = DUE_SEG.map(function (sg, i) {
      var b = U.el('button', { class: 'subtab-btn', text: sg[1], style: 'padding:3px 12px;font-size:14px',
        title: sg[0] === 'overdue' ? '已過真正到期日' : ('距到期 ' + sg[2] + '–' + sg[3] + ' 天') });
      b.addEventListener('click', function () {
        if (dueOn[sg[0]]) delete dueOn[sg[0]];   // 已亮→取消；沒亮→加選（各段獨立，可複選累加）
        else dueOn[sg[0]] = true;
        paintDue(); applyFilter(); draw();
      });
      dueBar.appendChild(b); return b;
    });
    function paintDue() {
      var any = Object.keys(dueOn).length > 0;
      bAll.classList.toggle('active', !any);
      dueBtns.forEach(function (b, i) { b.classList.toggle('active', !!dueOn[DUE_SEG[i][0]]); });
    }
    paintDue();
    stickyTop.appendChild(dueBar);
    function applyCollapse() {   // V3.001（U20）：只收統計列；到期篩選一直看得到（它會藏筆數，不能藏起來）
      statsEl.style.display = collapsed ? 'none' : 'flex';
      tgBtn.textContent = collapsed ? '展開統計 ▾' : '收合統計 ▴';
    }
    tgBtn.addEventListener('click', function () {
      collapsed = !collapsed; try { localStorage.setItem('wx.drillCollapse', collapsed ? '1' : '0'); } catch (e) {}
      applyCollapse();
    });
    applyCollapse();
    var _today = (function () { var d = new Date(); d.setHours(0, 0, 0, 0); return d; })();
    function daysToDue(r) {
      if (!r.effective_due) return null;
      var p = String(r.effective_due).slice(0, 10).split('-');
      var d = new Date(+p[0], +p[1] - 1, +p[2]);
      return Math.round((d - _today) / 86400000);
    }
    function passDue(r) {
      if (!Object.keys(dueOn).length) return true;
      var n = daysToDue(r);
      if (n == null) return false;
      return DUE_SEG.some(function (sg) {
        if (!dueOn[sg[0]]) return false;
        return sg[0] === 'overdue' ? n < 0 : (n >= sg[2] && n <= sg[3]);
      });
    }

    // 搜尋：可一次貼一整欄 IP（從 Excel 複製，換行／空白／逗號分隔都行）
    //   IP → 跟主機欄「完全相同」才算（避免 .2 誤中 .22）；其他字 → 主機／負責人／弱點／Plugin／部門／處理進度／追蹤備註／預計完成日 包含即中
    // 用 textarea 不用 input：單行 input 貼上時會把換行直接吃掉，Excel 一欄 IP 會黏成一串
    var qInput = U.el('textarea', { rows: '1', placeholder: '搜尋：可直接貼上 Excel 一整欄 IP（多筆，可寫區間如 10.1.1.111-116）；或輸入負責人、弱點、Plugin、部門、處理進度（如 處理中）、追蹤備註',
      style: 'flex:1;min-width:280px;padding:7px 10px;border:1px solid #cfd8d3;border-radius:6px;font-size:15px;resize:vertical;max-height:120px;line-height:1.4;font-family:inherit' });
    function fitQ() { qInput.style.height = 'auto'; qInput.style.height = Math.min(qInput.scrollHeight + 2, 120) + 'px'; }
    var qClear = U.el('button', { class: 'btn btn-secondary btn-sm', text: '清除' });
    var pInput = U.el('input', { type: 'text', placeholder: '弱點編號（可多個）', title: '跟左邊的 IP／關鍵字要同時符合，只留這些弱點編號',
      style: 'width:190px;padding:7px 10px;border:1px solid #cfd8d3;border-radius:6px;font-size:15px;font-family:inherit' });
    var qInfo = U.el('div', { style: 'font-size:14px;margin-top:4px;color:#6b7a73' });
    stickyTop.appendChild(U.el('div', { style: 'display:flex;gap:8px;align-items:center;margin-top:10px' }, [qInput, pInput, qClear]));
    stickyTop.appendChild(qInfo);
    var batchHost = U.el('div', { style: 'margin-top:8px' }); stickyTop.appendChild(batchHost);
    var listBox = U.el('div'); box.appendChild(listBox);

    var dueHid = 0;   // 被到期篩選藏掉的筆數（V3.001 U19）
    function hayOf(r) {
      return [r.host, r.owner, r.name, r.plugin_id, r.department, r.progress, cellVal(r, 'progress'), r.progress_state, r.track_note, r.target_date, r.stage]
        .map(function (v) { return String(v == null ? '' : v).toLowerCase(); }).join('\n');
    }
    function searchNow() {   // 目前搜尋框＋弱點編號 → 一列的比對函式
      var q = IpSearch.parse(qInput.value), plugins = IpSearch.parsePlugins(pInput.value);
      return { q: q, plugins: plugins, hit: function (r) { return IpSearch.match(r, q, plugins, q.words.length ? hayOf(r) : ''); } };
    }
    function applyFilter() {
      var s = searchNow(), q = s.q;
      var base = allRows.filter(passDue);
      qInfo.innerHTML = '';
      if (!q.count && !s.plugins.length) { rows = base; dueHid = allRows.length - base.length; return; }
      rows = base.filter(function (r) { return s.hit(r).ok; });
      // 命中／查無看整個視窗（含被到期篩選藏起來的）：藏起來另外講，不能算成查無
      var hitIp = {}, hitWord = {}, total = 0;
      allRows.forEach(function (r) {
        var m = s.hit(r);
        if (!m.ok) return;
        total++;
        m.ips.forEach(function (ip) { hitIp[ip] = 1; });
        m.words.forEach(function (w) { hitWord[w] = 1; });
      });
      dueHid = total - rows.length;
      qInfo.appendChild(U.el('span', { text: '查了 ' + q.count + ' 個條件' + (s.plugins.length ? ('、弱點編號 ' + s.plugins.length + ' 個') : '') + '，符合 ' + rows.length + ' 筆。' }));
      var missIp = q.ips.filter(function (ip) { return !hitIp[ip]; });
      if (q.ips.length) {
        qInfo.appendChild(U.el('span', { style: 'margin-left:8px;font-weight:600',
          text: 'IP 展開後 ' + q.ips.length + ' 台、命中 ' + (q.ips.length - missIp.length) + ' 台、查無 ' + missIp.length + ' 台。' }));
      }
      // 查無的要講出來：「沒找到」跟「沒查」看起來一樣是 0，必須分得出來
      var miss = missIp.concat(q.words.filter(function (w) { return !hitWord[w]; }));
      if (miss.length) {
        qInfo.appendChild(U.el('span', { style: 'color:#c0392b;margin-left:8px',
          text: '查無：' + miss.slice(0, 30).join('、') + (miss.length > 30 ? (' …等 ' + miss.length + ' 個') : '') +
            '（這個視窗只含目前的篩選範圍，例如未結案、所選部門' + (s.plugins.length ? '、指定的弱點編號' : '') + '）' }));
      }
      if (q.errors.length) {
        qInfo.appendChild(U.el('div', { style: 'color:#c0392b;font-weight:600', text: '這些寫法有錯、沒有拿去查：' + q.errors.join('、') }));
      }
    }
    // 符合搜尋、但被到期篩選藏起來又沒勾到的（批次套用前要提醒）
    function dueHiddenRows() {
      var s = searchNow();
      return allRows.filter(function (r) { return !passDue(r) && !selected[r.id] && s.hit(r).ok; });
    }
    var _qTimer = null;
    qInput.addEventListener('input', function () { fitQ(); clearTimeout(_qTimer); _qTimer = setTimeout(function () { applyFilter(); draw(); }, 200); });
    qInput.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !e.shiftKey) e.preventDefault(); });   // Enter 不換行（貼上的換行照收）
    pInput.addEventListener('input', function () { clearTimeout(_qTimer); _qTimer = setTimeout(function () { applyFilter(); draw(); }, 200); });
    qClear.addEventListener('click', function () { qInput.value = ''; pInput.value = ''; fitQ(); applyFilter(); draw(); qInput.focus(); });
    var mode = 'byowner';
    function setMode(m, btn) { mode = m; [bO, bP, bH].forEach(function (b) { b.classList.remove('active'); }); btn.classList.add('active'); draw(); }
    bO.addEventListener('click', function () { setMode('byowner', bO); });
    bP.addEventListener('click', function () { setMode('byplugin', bP); });
    bH.addEventListener('click', function () { setMode('byhost', bH); });

    // ── 跨檢視共用的批次勾選（依負責人／依弱點／依主機都能勾，共用一組 selected）──
    var writable = canWrite();
    var selected = {};          // finding id -> true
    var cntEl = null;           // 每次 draw 重建的「已選 N 筆」標籤
    function selIds() { return Object.keys(selected).filter(function (k) { return selected[k]; }).map(Number); }
    function updCount() {
      var ids = selIds(), n = ids.length;
      // 搜尋換了範圍，先前勾的不會自動取消；不在眼前的要講出來，免得批次動作改到看不到的那幾筆
      var vis = {}; shown.forEach(function (r) { vis[r.id] = 1; });
      var hidden = ids.filter(function (id) { return !vis[id]; }).length;
      if (cntEl) {
        cntEl.textContent = '已選 ' + n + ' 筆' + (hidden ? '（其中 ' + hidden + ' 筆不在目前篩選結果中）' : '');
        cntEl.style.color = hidden ? '#c0392b' : '';
      }
      // 匯出鈕跟著勾選改字：看得出這次會匯出什麼
      if (expBtns) {
        expBtns[0].textContent = n ? ('完整匯出已選 ' + n + ' 筆 (CSV)') : '完整匯出 (CSV)';
        expBtns[1].textContent = n ? ('簡易匯出已選 ' + n + ' 筆 (CSV)') : '簡易匯出 (CSV)';
        expBtns.forEach(function (b) { b.classList.toggle('btn-primary', !!n); b.classList.toggle('btn-secondary', !n); });
      }
    }
    function rowCb(id) {
      var cb = U.el('input', { type: 'checkbox', class: 'wx-rowcb' });
      cb.checked = !!selected[id];
      cb.addEventListener('change', function () { selected[id] = cb.checked; updCount(); });
      return cb;
    }
    function groupCb(ids) {   // 群組勾選框：勾一個群組＝選到它底下全部
      var cb = U.el('input', { type: 'checkbox', class: 'wx-gcb' });
      cb.checked = ids.length > 0 && ids.every(function (id) { return selected[id]; });
      cb.addEventListener('click', function (e) { e.stopPropagation(); });   // 不要觸發整列的展開
      cb.addEventListener('change', function () { ids.forEach(function (id) { selected[id] = cb.checked; }); updCount(); });
      return cb;
    }
    // 有搜尋（合計 300 筆內）或只剩一組時自動展開，搜到的那幾筆直接看得到（2026-10-06 使用者：搜尋後下方沒出現）
    function autoExpand() {
      var searching = !!String((qInput.value || '') + (pInput.value || '')).trim();
      var nGroups = 0, seen = {};
      shown.forEach(function (r) { var g = mode === 'byplugin' ? ((r.plugin_id || '') + '|' + (r.name || '')) : (((r.owner || '').trim()) || '— 未指派'); if (!seen[g]) { seen[g] = 1; nGroups++; } });
      return (searching && shown.length <= 300) || nGroups === 1;
    }
    // 展開明細的表頭：「選」欄是勾選框＝只選這一組（這個負責人／這個弱點底下）的列，不會選到別人
    function innerHead(icols, grp, inner) {
      var tr = U.el('tr', {});
      if (writable) {
        var ids = grp.map(function (x) { return x.id; });
        var hcb = U.el('input', { type: 'checkbox', title: '只選這一組的 ' + ids.length + ' 筆（含其他頁；不會選到其他負責人）' });
        hcb.checked = ids.length > 0 && ids.every(function (id) { return selected[id]; });
        hcb.addEventListener('click', function (e) { e.stopPropagation(); });
        hcb.addEventListener('change', function () {
          ids.forEach(function (id) { selected[id] = hcb.checked; });
          inner.querySelectorAll('tbody .wx-rowcb').forEach(function (cb) { cb.checked = hcb.checked; });
          updCount();
        });
        tr.appendChild(U.el('th', { style: 'white-space:nowrap' }, [hcb, U.el('span', { text: ' 選', style: 'font-size:12px' })]));
      }
      icols.forEach(function (c) { tr.appendChild(U.el('th', { text: c[1] })); });
      tr.appendChild(U.el('th', { text: '操作' }));
      return U.el('thead', {}, [tr]);
    }
    function batchBar() {
      ensureLists();
      cntEl = U.el('span', { text: '已選 0 筆', style: 'font-weight:600;min-width:72px' });
      function onDone() { self(); }
      var bStatus = U.el('button', { class: 'btn btn-primary btn-sm', text: '批次改狀態' });
      var bAttach = U.el('button', { class: 'btn btn-secondary btn-sm', text: '批次上傳佐證' });
      function start(open) {
        var ids = selIds();
        if (!ids.length) { UI.toast('請先勾選項目', 'error'); return; }
        if (ids.length > BATCH_MAX) { UI.toast('一次最多 ' + BATCH_MAX + ' 筆，你選了 ' + ids.length + ' 筆；請分批處理', 'error'); return; }
        var pick = {}; ids.forEach(function (id) { pick[id] = 1; });
        var sel = allRows.filter(function (r) { return pick[r.id]; }), s = searchNow();
        open(ids, onDone, { hosts: IpSearch.hostCount(sel), hidden: dueHiddenRows().length,
          outside: sel.filter(function (r) { return !s.hit(r).ok; }).length });
      }
      bStatus.addEventListener('click', function () { start(openBatchStatus); });
      bAttach.addEventListener('click', function () { start(openBatchAttach); });
      var bHist = U.el('button', { class: 'btn btn-secondary btn-sm', text: '批次修改紀錄' });
      bHist.addEventListener('click', function () { openBatchEdits(onDone); });
      var bTransfer = U.el('button', { class: 'btn btn-secondary btn-sm', text: '轉單', title: '負責人和部門一起換' });
      bTransfer.addEventListener('click', function () { start(openTransfer); });
      var bTransfers = U.el('button', { class: 'btn btn-secondary btn-sm', text: '轉單紀錄' });
      bTransfers.addEventListener('click', function () { openTransfers(onDone); });
      var bSelAll = U.el('button', { class: 'btn btn-secondary btn-sm', text: '全選全部（' + shown.length + ' 筆）',
        title: '選目前畫面上全部負責人的 ' + shown.length + ' 筆。只要選某一個人的：展開他，勾明細表頭的「選」' });
      var bSelNone = U.el('button', { class: 'btn btn-secondary btn-sm', text: '全不選' });
      bSelAll.addEventListener('click', function () { shown.forEach(function (r) { selected[r.id] = true; }); draw(); });
      bSelNone.addEventListener('click', function () { selected = {}; draw(); });
      return U.el('div', { style: 'display:flex;gap:8px;align-items:center;flex-wrap:nowrap;overflow-x:auto;padding:6px 12px;background:#f0f6f3;border:1px solid #cfe3d8;border-radius:8px', title: '三種檢視都能勾（勾「弱點」或「負責人」＝選到其底下全部）→ 一次改狀態或掛同一份佐證' }, [
        bSelAll, bSelNone, cntEl, bStatus, canTransfer() ? bTransfer : null, bAttach, bHist, bTransfers,
        U.el('span', { class: 'empty-hint', style: 'margin:0;white-space:nowrap', text: '勾負責人／弱點＝選其底下全部' }),
      ]);
    }

    // 群組列的展開明細，可篩成只看某一類（key＝STAT_DEFS 的鍵，null＝全部）。
    // 點群組列＝展開／收合全部；點列上的數字＝只看那一類，再點同一個數字收合。
    function filterableDetail(grp, icols, colspan, onState) {
      var box = U.el('td', { colspan: String(colspan), style: 'background:#f6f8f7;padding:6px' });
      var detail = U.el('tr', { class: 'hidden' }, [box]);
      var cur = null, built = false;
      function fill(key) {
        cur = key; built = true;
        var rows = key ? grp.filter(STAT_DEFS[key].test) : grp;
        box.innerHTML = '';
        if (key) {
          var all = U.el('button', { class: 'btn btn-sm', text: '顯示全部 ' + grp.length + ' 筆' });
          all.addEventListener('click', function (e) { e.stopPropagation(); fill(null); });
          box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center;margin:0 0 6px 2px;font-size:13.5px' }, [
            U.el('span', { text: '只看「' + STAT_DEFS[key].label + '」' + rows.length + ' 筆', style: 'font-weight:700;color:#0f5f35' }), all]));
        }
        var inner = U.el('table', { class: 'tracking-table', style: 'margin:0' });
        inner.appendChild(innerHead(icols, rows, inner));
        var itb = U.el('tbody');
        rows.forEach(function (r) {
          var tds = writable ? [U.el('td', {}, [rowCb(r.id)])] : [];
          icols.forEach(function (c) { tds.push(cellTd(r, c[0])); });
          tds.push(opsCell(r, self));
          itb.appendChild(U.el('tr', { class: 'wx-pgu' }, tds));
        });
        inner.appendChild(itb); makeSortable(inner);
        box.appendChild(inner); box.appendChild(pager(inner));
      }
      function isOpen() { return !detail.classList.contains('hidden'); }
      function open(key) { if (!built || cur !== key) fill(key); detail.classList.remove('hidden'); onState(true); }
      function close() { detail.classList.add('hidden'); onState(false); }
      return {
        detail: detail, open: open,
        toggleAll: function () { if (isOpen() && cur === null) close(); else open(null); },
        wireCell: function (td, key) {
          if (!td || td.textContent === '—' || td.textContent === '0') return;
          td.style.cursor = 'pointer'; td.style.textDecoration = 'underline dotted';
          td.title = '點我展開，只看「' + STAT_DEFS[key].label + '」';
          td.addEventListener('click', function (e) {
            e.stopPropagation();
            if (isOpen() && cur === key) close(); else open(key);
          });
        },
      };
    }

    // 依負責人：誰還有幾支＋其中逾期(主角度，追人不追 IP)；點名字展開他的明細
    // 欄位分三段（直線＋表頭標題）：時間(旗標逾期)｜處置階段 原始修補/展延/例外(互斥)｜承辦進度 尚未修補/修補中/送審中/待複掃(互斥)
    function drawOwner() {
      var groups = {};
      shown.forEach(function (r) { var k = ((r.owner || '').trim()) || '— 未指派'; (groups[k] = groups[k] || []).push(r); });
      var keys = Object.keys(groups).sort(function (a, b) { return groups[b].length - groups[a].length; });
      var BLH = ';border-left:2px solid #1a7f4b', BLB = ';border-left:2px solid #e3ebe7', BLT = ';border-left:2px solid #ccd9d1';
      var lead = (writable ? 1 : 0) + 3;   // 選?＋負責人＋部門＋總筆數
      // 承辦進度欄（互斥，相加＝總筆數）；欄位順序、可點下鑽的格位置都從這份清單算，不再寫死欄號（2026-10-19 加送審中）
      var OWNER_PROG = PROG_COL_KEYS;
      var table = U.el('table', { class: 'tracking-table' });
      // 第一列：分組標題（時間／處置階段／承辦進度）
      var GH = ';color:#fff;font-weight:700;font-size:13px;background:#0f5f35';   // 分組標題：白字＋深綠底（彩字在綠底上看不到）
      var ghr = U.el('tr', {}, [
        U.el('th', { colspan: String(lead), style: GH.slice(1) }),
        U.el('th', { text: '時間（互斥）', colspan: '2', style: GH.slice(1) + ';border-left:2px solid #fff' }),
        U.el('th', { text: '承辦進度（互斥）', colspan: String(OWNER_PROG.length), style: GH.slice(1) + ';border-left:2px solid #fff' }),
        U.el('th', { style: GH.slice(1) }),
      ]);
      // 第二列：欄名
      function th(t, bl) { return U.el('th', { text: t, style: bl || '' }); }
      var hr = U.el('tr', {}, (writable ? [th('選')] : []).concat([
        th('負責人'), th('部門'), th('總筆數'),
        th('逾期', BLH.slice(1)), th('未逾期')]).concat(
        OWNER_PROG.map(function (k, i) { return th(STAT_DEFS[k].label, i === 0 ? BLH.slice(1) : ''); })).concat([
        th('附件')]));
      table.appendChild(U.el('thead', {}, [ghr, hr]));
      var tb = U.el('tbody');
      var icols = [['host', '主機'], ['severity', '嚴重度'], ['name', '弱點'], ['plugin_id', 'Plugin'],
        ['remediation_due', '原始期限'], ['first_extension_due', '展延上限'], ['exception_due', '例外核准期限'], ['effective_due', '到期日'], ['remark', '備註(Excel)'], ['overdue_days', '逾期天數'],
        ['stage', '處置階段'], ['progress', '處理進度'], ['progress_state', '對帳狀態'],
        ['target_date', '預計完成日'], ['track_note', '追蹤備註']];
      icols = withNote(icols);
      var colspanAll = lead + 2 + OWNER_PROG.length + 1;   // 全表欄數（給明細展開列用）：時間2＋承辦N＋附件1
      function numTd(n, extra) { return U.el('td', { text: n ? String(n) : '—', style: (n ? 'font-weight:600' : 'color:#9aa5a0') + (extra || '') }); }
      keys.forEach(function (k) {
        var grp = groups[k], r0 = grp[0];
        var od = grp.filter(function (x) { return x.overdue_days != null && x.overdue_days > 0; }).length;
        var att = grp.reduce(function (s, x) { return s + (x.att_count || 0); }, 0);
        var ds = dispoStats(grp);
        var nameTd = U.el('td', { text: '▸ ' + k, style: 'font-weight:600;color:#1a7f4b;cursor:pointer;text-align:left;min-width:120px' });
        var cells = [];
        if (writable) cells.push(U.el('td', {}, [groupCb(grp.map(function (x) { return x.id; }))]));
        var wire = {};   // 統計鍵 → 該格（可點下鑽）；直接記格子，不靠欄號
        wire.overdue = U.el('td', { text: od ? String(od) : '—', style: (od ? 'color:#c0392b;font-weight:600' : 'color:#9aa5a0') + BLB });
        wire.notdue = numTd(ds.notdue);
        OWNER_PROG.forEach(function (pk) {
          wire[pk] = pk === 'todo'
            ? U.el('td', { text: ds.todo ? String(ds.todo) : '—', style: (ds.todo ? 'font-weight:600;color:#b9770e' : 'color:#9aa5a0') + BLB })
            : numTd(ds[pk], pk === 'pend' && ds.pend ? ';color:#b9770e' : '');
        });
        cells = cells.concat([nameTd,
          U.el('td', { text: r0.department || '' }),
          U.el('td', { text: String(grp.length), style: 'font-weight:700' }),
          wire.overdue, wire.notdue]).concat(OWNER_PROG.map(function (pk) { return wire[pk]; })).concat([
          U.el('td', { text: att ? ('📎' + att) : '' })]);
        var head = U.el('tr', { style: 'cursor:pointer' }, cells);
        var fd = filterableDetail(grp, icols, colspanAll, function (open) { nameTd.textContent = (open ? '▾ ' : '▸ ') + k; });
        // 數字格可點＝展開時只看那一類（使用者 2026-10-06：點 31 就只看那 31 筆）
        Object.keys(wire).forEach(function (sk) { fd.wireCell(wire[sk], sk); });
        head.addEventListener('click', fd.toggleAll);
        if (autoExpand()) fd.open(null);
        head.classList.add('wx-pgu'); head._detail = fd.detail;
        tb.appendChild(head); tb.appendChild(fd.detail);
      });
      // 總計列（表尾；每欄加總＝目前顯示的全部）
      var T = dispoStats(shown);
      var attT = shown.reduce(function (s, x) { return s + (x.att_count || 0); }, 0);
      function totTd(n, extra, danger) { return U.el('td', { text: String(n), style: 'font-weight:700' + (danger && n ? ';color:#c0392b' : '') + (extra || '') }); }
      var totCells = [];
      if (writable) totCells.push(U.el('td', {}));
      totCells = totCells.concat([
        U.el('td', { text: '總計', style: 'font-weight:700' }),
        U.el('td', {}),
        U.el('td', { text: String(T.total), style: 'font-weight:700' }),
        totTd(T.overdue, BLT, true), totTd(T.notdue)]).concat(
        OWNER_PROG.map(function (pk, i) { return totTd(T[pk], i === 0 ? BLT : ''); })).concat([
        U.el('td', { text: attT ? ('📎' + attT) : '', style: 'font-weight:700' })]);
      tb.appendChild(U.el('tr', { style: 'background:#f0f6f3;border-top:2px solid #1a7f4b' }, totCells));
      table.appendChild(tb); listBox.appendChild(table); listBox.appendChild(pager(table));
    }

    function drawHost() {
      var heads = (writable ? ['選'] : []).concat(cols.map(function (c) { return c[1]; })); heads.push('操作');
      var table = U.el('table', { class: 'tracking-table' });
      table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
      var tb = U.el('tbody');
      shown.forEach(function (r) {
        var tds = [];
        if (writable) tds.push(U.el('td', {}, [rowCb(r.id)]));
        cols.forEach(function (c) {
          var td = cellTd(r, c[0]);
          tds.push(td);
        });
        tds.push(opsCell(r, self));
        tb.appendChild(U.el('tr', { class: 'wx-pgu' }, tds));
      });
      table.appendChild(tb); listBox.appendChild(table); listBox.appendChild(pager(table));
    }
    // 依弱點彙總的排序狀態（點表頭切換；預設台數多→少）
    var SEV_RANK = { Critical: 4, High: 3, Medium: 2, Low: 1 };
    var _pSort = { key: 'count', dir: -1 };
    function drawPlugin() {
      var groups = {};
      shown.forEach(function (r) { var k = (r.plugin_id || '') + '|' + (r.name || ''); (groups[k] = groups[k] || []).push(r); });
      // 每個弱點彙總成一列的聚合值（供排序與顯示）
      var aggs = Object.keys(groups).map(function (k) {
        var grp = groups[k], r0 = grp[0];
        var od = grp.filter(function (x) { return x.overdue_days != null && x.overdue_days > 0; }).length;
        function minDate(field) { var ds = grp.map(function (x) { return x[field]; }).filter(Boolean).sort(); return ds.length ? ds[0] : ''; }
        function dueTxt(field) { var ds = {}; grp.forEach(function (x) { if (x[field]) ds[x[field]] = 1; }); var ks = Object.keys(ds).sort(); return ks.length <= 1 ? (ks[0] || '—') : (ks[0] + ' 等'); }
        return { k: k, grp: grp, r0: r0, count: grp.length, od: od,
          name: r0.name || r0.plugin_id || '', sev: SEV_RANK[r0.severity] || 0,
          effMin: minDate('effective_due'), origMin: minDate('remediation_due'),
          effTxt: dueTxt('effective_due'), origTxt: dueTxt('remediation_due'),
          stage: r0.stage || '', plugin: r0.plugin_id || '', ds: dispoStats(grp) };
      });
      // 承辦進度各類筆數攤平到聚合值上，表頭可直接點來排序
      var PROG_KEYS = PROG_COL_KEYS;
      aggs.forEach(function (a) { PROG_KEYS.forEach(function (k) { a[k] = a.ds[k]; }); });
      aggs.sort(function (a, b) {
        var kf = _pSort.key, va = a[kf], vb = b[kf];
        if (va < vb) return -1 * _pSort.dir; if (va > vb) return 1 * _pSort.dir;
        return b.count - a.count;   // 同值再以台數多者在前
      });
      var table = U.el('table', { class: 'tracking-table' });
      // 可排序表頭：[顯示字, 排序鍵]；點擊切換升降序
      var HEADS = [['弱點', 'name'], ['Plugin', 'plugin'], ['嚴重度', 'sev'], ['台數', 'count'],
        ['原始期限', 'origMin'], ['到期日', 'effMin'], ['處置階段', 'stage'], ['其中逾期', 'od']].concat(
        PROG_KEYS.map(function (k) { return [STAT_DEFS[k].label, k]; }));
      var NUM_SORT = ['count', 'sev', 'od'].concat(PROG_KEYS);   // 數字欄預設多→少
      var BLH = 'border-left:2px solid #1a7f4b', BLB = ';border-left:2px solid #e3ebe7';
      // 第一列分組標題（跟「依負責人」同一套：承辦進度互斥，五欄相加＝台數）
      var GH = 'color:#fff;font-weight:700;font-size:13px;background:#0f5f35';
      var ghr = U.el('tr', {}, [
        U.el('th', { colspan: String(HEADS.length - PROG_KEYS.length + (writable ? 1 : 0)), style: GH }),
        U.el('th', { text: '承辦進度（互斥）', colspan: String(PROG_KEYS.length), style: GH + ';border-left:2px solid #fff' })]);
      var htr = U.el('tr', {});
      if (writable) htr.appendChild(U.el('th', { text: '選' }));
      HEADS.forEach(function (h) {
        var arrow = _pSort.key === h[1] ? (_pSort.dir === 1 ? ' ▲' : ' ▼') : '';
        var th = U.el('th', { text: h[0] + arrow, style: 'cursor:pointer;user-select:none' + (h[1] === 'todo' ? ';' + BLH : '') });
        th.title = '點擊依此欄排序';
        th.addEventListener('click', function () {
          if (_pSort.key === h[1]) _pSort.dir *= -1;
          else { _pSort.key = h[1]; _pSort.dir = NUM_SORT.indexOf(h[1]) >= 0 ? -1 : 1; }
          draw();
        });
        htr.appendChild(th);
      });
      table.appendChild(U.el('thead', {}, [ghr, htr]));
      function numTd(n, extra) { return U.el('td', { text: n ? String(n) : '—', style: (n ? 'font-weight:600' : 'color:#9aa5a0') + (extra || '') }); }
      function progTds(ds) {   // 跟 PROG_KEYS 同順序
        return PROG_KEYS.map(function (pk) {
          return pk === 'todo'
            ? U.el('td', { text: ds.todo ? String(ds.todo) : '—', style: (ds.todo ? 'font-weight:600;color:#b9770e' : 'color:#9aa5a0') + BLB })
            : numTd(ds[pk], pk === 'pend' && ds.pend ? ';color:#b9770e' : '');
        });
      }
      var pColspan = HEADS.length + (writable ? 1 : 0);
      var tb = U.el('tbody');
      var icols = [['host', '主機'], ['remediation_due', '原始期限'], ['first_extension_due', '展延上限'], ['exception_due', '例外核准期限'], ['effective_due', '到期日'], ['remark', '備註(Excel)'], ['overdue_days', '逾期天數'],
        ['stage', '處置階段'], ['progress', '處理進度'], ['progress_state', '對帳狀態'],
        ['target_date', '預計完成日'], ['track_note', '追蹤備註']];
      icols = withNote(icols);
      aggs.forEach(function (a) {
        var grp = a.grp, r0 = a.r0;
        // 一列一行：弱點名稱太長截斷，滑鼠移上去看完整
        var nameTd = U.el('td', { text: '▸ ' + a.name, title: a.name, style: 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:320px;font-weight:600;color:#1a7f4b;cursor:pointer;min-width:240px;text-align:left' });
        var pcells = [];
        if (writable) pcells.push(U.el('td', {}, [groupCb(grp.map(function (x) { return x.id; }))]));
        var odTd = U.el('td', { text: a.od ? String(a.od) : '—', style: a.od ? 'color:#c0392b;font-weight:600' : '' });
        var ptds = progTds(a.ds);
        pcells = pcells.concat([nameTd,
          U.el('td', { text: a.plugin }), U.el('td', { text: r0.severity || '' }),
          U.el('td', { text: String(a.count), style: 'font-weight:700' }),
          U.el('td', { text: a.origTxt }), U.el('td', { text: a.effTxt }), U.el('td', { text: a.stage }),
          odTd].concat(ptds));
        pcells.forEach(function (td) { td.style.whiteSpace = 'nowrap'; });   // 日期、階段不折行
        var head = U.el('tr', { style: 'cursor:pointer' }, pcells);
        // 展開：這個弱點影響的主機；展開時名稱整段顯示（折行），收合回一行截斷（使用者 2026-10-06：點了要看得到全名）
        function nameState(open) { nameTd.textContent = (open ? '▾ ' : '▸ ') + a.name; nameTd.style.whiteSpace = open ? 'normal' : 'nowrap'; }
        var fd = filterableDetail(grp, icols, pColspan, nameState);
        // 其中逾期＋承辦進度五欄可點＝只看那一類
        // 直接拿格子接，不靠欄號（2026-10-19：加了送審中一欄，寫死的欄號會整排錯位）
        fd.wireCell(odTd, 'overdue');
        PROG_KEYS.forEach(function (pk, i) { fd.wireCell(ptds[i], pk); });
        head.addEventListener('click', fd.toggleAll);
        if (autoExpand()) fd.open(null);
        head.classList.add('wx-pgu'); head._detail = fd.detail;
        tb.appendChild(head); tb.appendChild(fd.detail);
      });
      // 總計列：台數＝目前顯示總筆數、其中逾期＝逾期總數（與頂端統計一致）
      var pOd = shown.filter(function (x) { return x.overdue_days != null && x.overdue_days > 0; }).length;
      var ptc = [];
      if (writable) ptc.push(U.el('td', {}));
      ptc = ptc.concat([
        U.el('td', { text: '總計', style: 'font-weight:700' }),
        U.el('td', {}), U.el('td', {}),
        U.el('td', { text: String(shown.length), style: 'font-weight:700' }),
        U.el('td', {}), U.el('td', {}), U.el('td', {}),
        U.el('td', { text: pOd ? String(pOd) : '—', style: 'font-weight:700' + (pOd ? ';color:#c0392b' : '') })]);
      var PT = dispoStats(shown);
      PROG_KEYS.forEach(function (k, i) { ptc.push(U.el('td', { text: String(PT[k]), style: 'font-weight:700' + (i === 0 ? BLB : '') })); });
      tb.appendChild(U.el('tr', { style: 'background:#f0f6f3;border-top:2px solid #1a7f4b' }, ptc));
      table.appendChild(tb); listBox.appendChild(table); listBox.appendChild(pager(table));
    }
    // 統計分組顯示（時間旗標／處置階段互斥／承辦進度互斥），每個數字可點＝下鑽只看那類
    var STAT_GROUPS = [
      { title: '時間（互斥）', color: '#a3342d', keys: ['overdue', 'notdue'] },
      { title: '承辦進度（互斥）', color: '#1a7f4b', keys: PROG_COL_KEYS },
      { title: '提醒', color: '#b9770e', keys: ['notewarn', 'pendstale', 'confstale'], hideZero: true },   // 備註有寫、進度沒設；送審逾時（另一把尺，不跟上面相加）
    ];
    function renderStats(st) {
      statsEl.innerHTML = '';
      // 總筆數
      statsEl.appendChild(U.el('span', { style: 'display:inline-flex;gap:5px;align-items:baseline;margin-right:4px' }, [
        U.el('span', { text: '總筆數', style: 'color:#6b7a73;font-size:13.5px' }),
        U.el('b', { text: String(st.total), style: 'font-size:17px;color:#1a7f4b' })]));
      STAT_GROUPS.forEach(function (g) {
        if (g.hideZero && !g.keys.some(function (k) { return st[k] || statKey === k; })) return;
        statsEl.appendChild(U.el('span', { style: 'width:1px;height:22px;background:#cfd8d3;margin:0 2px' }));
        statsEl.appendChild(U.el('span', { text: g.title, style: 'color:' + g.color + ';font-size:12px;font-weight:600;align-self:center' }));
        g.keys.forEach(function (key) {
          var active = statKey === key;
          var chip = U.el('span', { title: '點我只看「' + STAT_DEFS[key].label + '」（再點取消）',
            style: 'display:inline-flex;gap:4px;align-items:baseline;padding:3px 10px;border:1px solid ' + (active ? g.color : '#dfe8e3') + ';border-radius:999px;cursor:pointer;background:' + (active ? g.color : '#f7faf8') }, [
            U.el('span', { text: STAT_DEFS[key].label, style: 'font-size:13.5px;color:' + (active ? '#fff' : '#6b7a73') }),
            U.el('b', { text: String(st[key]), style: 'font-size:15px;color:' + (active ? '#fff' : (key === 'overdue' ? '#c0392b' : (key === 'notewarn' || key === 'pendstale' || key === 'confstale') ? '#b9770e' : '#2a3430')) })]);
          if (key === 'rescan' && st.rescansent) {
            var sent = U.el('span', { text: '（已送 ' + st.rescansent + '）', title: '點我只看已送複掃（再點取消）', style: 'font-size:12.5px;text-decoration:underline;color:' + (active || statKey === 'rescansent' ? (active ? '#fff' : g.color) : '#6b7a73') });
            sent.addEventListener('click', function (e) { e.stopPropagation(); statKey = (statKey === 'rescansent') ? null : 'rescansent'; draw(); });
            chip.appendChild(sent);
          }
          chip.addEventListener('click', function () { statKey = (statKey === key) ? null : key; draw(); });
          statsEl.appendChild(chip);
        });
      });
      if (statKey) {
        statsEl.appendChild(U.el('button', { class: 'btn btn-secondary btn-sm', style: 'margin-left:6px', text: '清除下鑽（' + STAT_DEFS[statKey].label + '）',
          onclick: function () { statKey = null; draw(); } }));
      }
    }
    function draw() {
      listBox.innerHTML = '';
      batchHost.innerHTML = '';
      var st = dispoStats(rows);                 // 統計一律以「搜尋/到期篩選後」為母數，數字穩定不跳
      shown = statKey ? rows.filter(STAT_DEFS[statKey].test) : rows;   // 點了統計數字就只顯示那類
      curRows = shown;                            // 匯出＝眼前這份
      var extra = statKey ? ('　·　下鑽：' + STAT_DEFS[statKey].label + ' ' + shown.length + ' 筆') : '';
      sumEl.textContent = (rows.length < allRows.length ? '篩選結果 ' + rows.length + ' / ' : '共 ') +
        allRows.length + ' 筆、' + nPluginOf(rows) + ' 種弱點' + extra;
      renderStats(st);
      // V3.001（U19）：有筆數被到期篩選藏起來時，清單上方黃條講明白（使用者：「點 4 怎只有一筆」）
      var hidN = dueHid;
      if (hidN > 0 && Object.keys(dueOn).length) {
        var segs = DUE_SEG.filter(function (sg) { return dueOn[sg[0]]; }).map(function (sg) { return sg[1]; }).join('／');
        var seeAll = U.el('button', { class: 'btn btn-secondary btn-sm', text: '取消到期篩選（多看 ' + hidN + ' 筆）', style: 'margin-left:8px' });
        seeAll.addEventListener('click', function () { dueOn = {}; paintDue(); applyFilter(); draw(); });
        listBox.appendChild(U.el('div', { style: 'background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;border-radius:6px;padding:6px 10px;margin:4px 0 8px;font-weight:600' },
          [U.el('span', { text: '目前只看到期「' + segs + '」，另 ' + hidN + ' 筆沒顯示。' }), seeAll]));
      }
      if (writable) batchHost.appendChild(batchBar());
      if (!shown.length) listBox.appendChild(U.el('p', { class: 'empty-hint', text: statKey ? '這一類目前沒有項目' : '沒有符合搜尋的項目' }));
      else (mode === 'byowner' ? drawOwner : mode === 'byplugin' ? drawPlugin : drawHost)();
      updCount();
    }
    // 保險：預設的到期篩選若把這份清單整批濾光（有資料卻 0 筆），自動改看全部，不讓人以為沒資料
    if (Object.keys(dueOn).length && allRows.length && !allRows.some(passDue)) { dueOn = {}; paintDue(); }
    if (keep) {   // 刷新：還原剛才的畫面
      dueOn = keep.dueOn || {}; paintDue();
      if (keep.q) { qInput.value = keep.q; fitQ(); }
      if (keep.pq) pInput.value = keep.pq;
      if (keep.statKey && STAT_DEFS[keep.statKey]) statKey = keep.statKey;
      if (keep.mode) { mode = keep.mode; [bO, bP, bH].forEach(function (b) { b.classList.remove('active'); });
        ({ byowner: bO, byplugin: bP, byhost: bH }[mode] || bO).classList.add('active'); }
    }
    applyFilter();   // 先套預設的到期篩選再畫
    draw();
    if (keep && keep.scroll) { var _mb = document.getElementById('modal-body'); if (_mb) _mb.scrollTop = keep.scroll; }
  }

  var PROGRESS_OPTS = [['', '（不變）'], ['處理中', '處理中'], ['要申請展延', '要申請展延'],
    ['要申請例外', '要申請例外'], ['展延送審中', '展延送審中（等核准）'], ['例外送審中', '例外送審中（等核准）'],
    ['等複掃', '結案申請中'], [CONF_PROG, '資安已確認結案（待 Excel 更新）'], ['__clear__', '清除進度']];

  // 本機日期 YYYY-MM-DD（toISOString 是 UTC，台灣早上 8 點前會變成昨天，2026-10-28 獨立測試指出）
  function localToday() {
    var t = new Date();
    return t.getFullYear() + '-' + ('0' + (t.getMonth() + 1)).slice(-2) + '-' + ('0' + t.getDate()).slice(-2);
  }

  // 資安已確認結案的證據欄（確認人／確認日期／依據）：單筆編輯與批次共用（2026-10-28）
  function confirmFields(init) {
    init = init || {};
    var CS = 'display:block;width:100%;margin:2px 0 8px;padding:7px;border:1px solid #9fd6c8;border-radius:6px;font-size:14px;font-family:inherit';
    var by = U.el('input', { type: 'text', value: init.confirm_by || '', placeholder: '例：資安部 王小明', style: CS });
    var dt = U.el('input', { type: 'date', value: init.confirm_date || '', max: localToday(), style: CS });
    var basis = U.el('input', { type: 'text', value: init.confirm_basis || '', placeholder: '例：email 主旨「10/27 複測結果」／iForm 編號', style: CS });
    var box = U.el('div', { style: 'display:none;margin:-4px 0 12px;padding:10px 12px;border:1px solid #9fd6c8;background:#f1fbf8;border-radius:8px;text-align:left' }, [
      U.el('div', { style: 'font-weight:700;color:#0b6e5f;margin-bottom:4px', text: '資安已確認結案的證據（三項都要填）' }),
      U.el('div', { class: 'empty-hint', style: 'margin:0 0 6px', text: '系統會把這筆當已結案（不算未結／逾期／需申請）；Excel 不會被改，Excel 更新為結案後匯入時自動解除。' }),
      U.el('label', { text: '確認人' }), by, U.el('label', { text: '確認日期（不能晚於今天）' }), dt, U.el('label', { text: '依據' }), basis]);
    return {
      box: box, by: by, date: dt, basis: basis,
      show: function (on) { box.style.display = on ? 'block' : 'none'; },
      missing: function () {
        var m = [];
        if (!by.value.trim()) m.push('確認人'); if (!dt.value) m.push('確認日期'); if (!basis.value.trim()) m.push('依據');
        return m;
      },
      values: function () { return { confirm_by: by.value.trim(), confirm_date: dt.value, confirm_basis: basis.value.trim() }; },
    };
  }

  var BATCH_MAX = 1000;   // 跟後端 batchedit.MAX_ITEMS 一致

  // 批次視窗最上面的「選了幾筆幾台」；有被到期篩選藏起來的，要勾「我知道」才能做
  function selectionNotice(box, ids, info) {
    info = info || { hosts: 0, hidden: 0 };
    box.appendChild(U.el('p', { style: 'font-weight:700;margin:0 0 6px', text: '已選 ' + ids.length + ' 筆／' + info.hosts + ' 台' +
      (info.hidden ? ('；另有 ' + info.hidden + ' 筆符合搜尋但被到期篩選隱藏') : '') }));
    if (info.outside) box.appendChild(U.el('p', { style: 'color:#c0392b;font-weight:700;margin:0 0 6px', text: '其中 ' + info.outside + ' 筆不在目前搜尋範圍內（之前勾的還留著），不要改到它們請回清單按「全不選」重選。' }));
    if (!info.hidden) return function () { return true; };
    var ack = U.el('input', { type: 'checkbox' });
    box.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;border-radius:6px;padding:6px 10px;margin:0 0 8px' },
      [ack, U.el('span', { text: '我知道那 ' + info.hidden + ' 筆這次不會改到' })]));
    return function () {
      if (ack.checked) return true;
      UI.toast('有 ' + info.hidden + ' 筆被到期篩選隱藏，請先勾「我知道」（或回清單取消到期篩選再重選）', 'error');
      return false;
    };
  }

  function plainTable(heads, rows) {
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (cells) {
      tb.appendChild(U.el('tr', { class: 'wx-pgu' }, cells.map(function (c) {
        return (c && c.nodeType) ? U.el('td', {}, [c]) : U.el('td', { text: c == null ? '' : String(c), style: 'white-space:pre-wrap;text-align:left' });
      })));
    });
    table.appendChild(tb); makeSortable(table);
    return U.el('div', {}, [U.el('div', { class: 'table-scroll' }, [table]), pager(table)]);
  }

  function changeText(changes) {
    return changes.length ? changes.map(function (c) { return c.label + '：' + c.old + ' → ' + c.new; }).join('\n') : '（沒有變化）';
  }

  // 預檢結果：原值 → 新值摘要、沒權限／找不到幾筆、逐筆明細
  function renderPreview(host, p) {
    host.innerHTML = '';
    host.appendChild(U.el('div', { style: 'font-weight:700;color:#1a7f4b;margin:10px 0 4px', text: '預檢結果（還沒有改任何資料）：' + p.unique + ' 筆弱點／' + p.hosts + ' 台' }));
    host.appendChild(U.el('div', { text: '會改 ' + p.will_change + ' 筆、沒有變化 ' + p.unchanged + ' 筆、沒權限 ' + p.no_permission + ' 筆、不存在 ' + p.missing + ' 筆、欄位不合格 ' + (p.failed.length - p.missing) + ' 筆。' }));
    var errs = {};
    p.failed.forEach(function (f) { errs[f.error] = (errs[f.error] || 0) + 1; });
    Object.keys(errs).forEach(function (e) { host.appendChild(U.el('div', { style: 'color:#c0392b', text: e + '（' + errs[e] + ' 筆，不會改）' })); });
    if (p.summary.length) {
      host.appendChild(U.el('div', { style: 'font-weight:600;margin:8px 0 2px', text: '改什麼' }));
      host.appendChild(plainTable(['欄位', '原值', '新值', '筆數'], p.summary.map(function (s) { return [s.label, s.old, s.new, s.count]; })));
    }
    if (p.items.length) {
      host.appendChild(U.el('div', { style: 'font-weight:600;margin:8px 0 2px', text: '逐筆明細' }));
      host.appendChild(plainTable(['項次', '主機', '弱點', '原值 → 新值'], p.items.map(function (it, i) { return [i + 1, it.host, it.name, changeText(it.changes)]; })));
    }
  }

  // 批次改狀態：對已勾選 N 筆套同一組疊加欄（負責人／部門／進度／預計完成日／備註）。先預檢、看過才套。
  async function openBatchStatus(ids, onDone, info) {
    await ensureLists();
    var box = U.el('div');
    var acked = selectionNotice(box, ids, info);
    box.appendChild(U.el('p', { class: 'empty-hint', text: '只勾「要改」的欄位才會套用；其餘保持不動。' }));
    var FS = 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;width:100%';
    function rowField(labelText, inputEl, keepStyle) {
      var use = U.el('input', { type: 'checkbox' });
      if (!keepStyle) inputEl.style.cssText = FS;
      var r = U.el('div', { style: 'display:grid;grid-template-columns:20px 120px 1fr;gap:8px;align-items:center;margin:6px 0' }, [
        use, U.el('span', { text: labelText, style: 'font-weight:600' }), inputEl]);
      box.appendChild(r);
      return { use: use, el: inputEl };
    }
    var bOwnerP = dirPicker({ initial: '', placeholder: (_dirStatus || {}).active ? '打 2 個字以上搜尋 AD 名錄' : '改負責人為…（尚未匯入 AD 名單，可自由輸入）' });
    if (!(_dirStatus || {}).active) bOwnerP.input.setAttribute('list', 'webext-owners');
    bOwnerP.wrap.style.margin = '0';
    var fOwner = rowField('負責人', bOwnerP.wrap, true);
    fOwner.el = bOwnerP.input;
    var bDeptC = deptChooser('');
    var fDept = rowField('部門', bDeptC.el);
    if (!canTransfer()) [fOwner, fDept].forEach(function (f) { f.use.disabled = true; f.use.title = '負責人和部門只有部門窗口或弱點管理員能改'; });
    box.appendChild(U.el('p', { class: 'empty-hint', style: 'margin:0 0 6px;text-align:left', text: '這裡只能換同部門的負責人。要換到別部門請用清單上的「轉單」（負責人和部門一起換）。' }));
    var progSel = U.el('select'); PROGRESS_OPTS.forEach(function (o) { progSel.appendChild(U.el('option', { value: o[0], text: o[1] })); });
    var fProg = rowField('處理進度', progSel);
    // 選「資安已確認結案」→ 證據欄出現一次，套到全部勾選的列（2026-10-28）
    var bConf = confirmFields(); box.appendChild(bConf.box);
    function updBConf() { bConf.show(fProg.use.checked && progSel.value === CONF_PROG); }
    progSel.addEventListener('change', updBConf); fProg.use.addEventListener('change', updBConf);
    var fTarget = rowField('預計完成日', U.el('input', { type: 'date' }));
    var noteInput = U.el('input', { placeholder: '管理追蹤備註', style: FS });
    var noteMode = U.el('select', { style: FS + ';width:auto' }, [
      U.el('option', { value: 'append', text: '接在舊備註後面（加日期）' }), U.el('option', { value: 'replace', text: '取代舊備註' })]);
    var fNote = rowField('追蹤備註', U.el('div', { style: 'display:flex;gap:6px' }, [noteInput, noteMode]), true);
    fNote.el = noteInput;
    box.appendChild(_datalist('webext-owners', _ownerList));
    box.appendChild(_datalist('webext-depts', _deptList));
    var preview = U.el('div', { class: 'empty-hint', style: 'margin-top:8px' });
    box.appendChild(preview);

    function collect() {
      var body = { ids: ids };
      var changes = [];
      if (fOwner.use.checked) {
        body.set_owner = true; body.owner = bOwnerP.value(); body.owner_pick = bOwnerP.pick();
        changes.push('負責人 → ' + (body.owner || '（清除）') + (bOwnerP.valid() ? '' : '　⚠ 須從名錄點選'));
      }
      if (fDept.use.checked) { body.set_department = true; body.department = bDeptC.value(); changes.push('部門 → ' + (body.department || '（清除）')); }
      // 下拉停在「（不變）」＝不改（2026-10-19：原本勾了就送空字串，等於把進度清掉）；只有「清除進度」才清
      if (fProg.use.checked && progSel.value) {
        body.set_progress = true; body.progress = progSel.value === '__clear__' ? '' : progSel.value;
        var _po = PROGRESS_OPTS.filter(function (o) { return o[0] === progSel.value; })[0];
        changes.push('處理進度 → ' + (body.progress ? (_po ? _po[1] : body.progress) : '（清除）'));
        if (body.progress === CONF_PROG) {
          Object.assign(body, bConf.values());
          changes.push('　證據：' + [body.confirm_by || '（缺確認人）', body.confirm_date || '（缺日期）', body.confirm_basis || '（缺依據）'].join('／'));
        }
      }
      if (fTarget.use.checked) { body.set_target = true; body.target_date = fTarget.el.value; changes.push('預計完成日 → ' + (body.target_date || '（清除）')); }
      // 接在後面但沒打字＝不改；要清除備註得選「取代」
      if (fNote.use.checked && (noteMode.value === 'replace' || noteInput.value.trim())) {
        body.set_note = true; body.note = noteInput.value; body.note_mode = noteMode.value;
        changes.push(noteMode.value === 'replace' ? ('追蹤備註取代為 → ' + (body.note.trim() || '（清除）')) : ('追蹤備註後面加上 → ' + body.note.trim()));
      }
      return { body: body, changes: changes };
    }
    var checked = null, checkedKey = '';   // 預檢回傳與當時的欄位內容；欄位一改就作廢
    var result = U.el('div'); box.appendChild(result);
    var apply = U.el('button', { class: 'btn btn-primary', text: '預檢（先看會改什麼）' });
    function reset() { checked = null; result.innerHTML = ''; apply.disabled = false; apply.textContent = '預檢（先看會改什麼）'; }
    function refresh() {
      reset();
      var c = collect();
      preview.innerHTML = '';
      if (!c.changes.length) { preview.textContent = '尚未勾選要改的欄位。'; return; }
      preview.appendChild(U.el('div', { style: 'font-weight:600;color:#1a7f4b' }, [U.el('span', { text: '即將對 ' + ids.length + ' 筆套用：' })]));
      c.changes.forEach(function (t) { preview.appendChild(U.el('div', { text: '· ' + t })); });
      preview.appendChild(U.el('div', { class: 'empty-hint', style: 'margin-top:4px', text: '（無權限的筆數會自動略過並列出）' }));
    }
    [fOwner, fDept, fProg, fTarget, fNote].forEach(function (f) { f.use.addEventListener('change', refresh); f.el.addEventListener('input', refresh); f.el.addEventListener('change', refresh); });
    noteMode.addEventListener('change', refresh);
    [bConf.by, bConf.date, bConf.basis].forEach(function (el) { el.addEventListener('input', refresh); el.addEventListener('change', refresh); });
    refresh();
    function key() { return JSON.stringify(collect().body); }
    // 名錄下拉這類用點的也會改值：任何操作後欄位內容跟預檢時不同就作廢
    ['input', 'change', 'click'].forEach(function (ev) {
      box.addEventListener(ev, function () { setTimeout(function () { if (checked && key() !== checkedKey) refresh(); }, 0); });
    });

    async function post(url, body) {
      var r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      var j = await r.json();
      return { ok: r.ok, status: r.status, data: j };
    }
    apply.addEventListener('click', async function () {
      var c = collect();
      if (!c.changes.length) { UI.toast('請至少勾一個要改的欄位', 'error'); return; }
      if (fOwner.use.checked && !bOwnerP.valid()) { UI.toast('負責人須從名錄選擇：請打字搜尋後點選一筆', 'error'); return; }
      if (c.body.progress === CONF_PROG && bConf.missing().length) { UI.toast('資安已確認結案要附證據，缺：' + bConf.missing().join('、'), 'error'); return; }
      if (!acked()) return;
      apply.disabled = true;
      try {
        if (!checked) {
          apply.textContent = '預檢中…';
          var sent = JSON.stringify(c.body);
          var pv = await post('/api/findings/bulk-overlay/preview', c.body);
          if (!pv.ok) { UI.toast(pv.data.detail || '預檢失敗', 'error'); reset(); return; }
          if (key() !== sent) { refresh(); UI.toast('預檢期間欄位改過了，請重新預檢', 'error'); return; }
          checked = pv.data; checkedKey = sent;
          renderPreview(result, checked);
          apply.textContent = '確定套用（改 ' + checked.will_change + ' 筆）';
          apply.disabled = !checked.will_change;
          result.scrollIntoView({ block: 'nearest' });
          return;
        }
        if (key() !== checkedKey) { refresh(); UI.toast('欄位改過了，請重新預檢', 'error'); return; }
        if (!window.confirm('套用後會改 ' + checked.will_change + ' 筆：\n' + c.changes.join('\n') + '\n\n確定？')) { apply.disabled = false; return; }
        apply.textContent = '套用中…';
        var res = await post('/api/findings/bulk-overlay', Object.assign({ expect: checked.expect }, c.body));
        var j = res.data;
        if (!res.ok) { UI.toast(j.detail || '失敗', 'error'); reset(); return; }
        if (j.partial) { UI.toast(j.message, 'error'); UI.closeModal(); if (onDone) onDone(); return; }
        UI.toast((j.batch_no ? ('批次號 ' + j.batch_no + '（改錯可到「批次修改紀錄」整批復原）。') : '') +
          '送出 ' + j.requested + ' 筆（弱點 ' + j.unique + '）：有變更 ' + j.changed + '、沒變 ' + j.unchanged + (j.skipped.length ? ('、略過 ' + j.skipped.length + '（無權限）') : '') + (j.failed.length ? ('、失敗 ' + j.failed.length + '：' + (j.failed[0].error || '')) : ''), j.failed.length ? 'error' : 'success');
        UI.closeModal(); if (onDone) onDone();
      } catch (e) { UI.toast('套用時發生錯誤', 'error'); reset(); }
    });
    UI.openModal('批次改狀態', box, { footer: apply, stack: true, sticky: true, wide: true });
  }

  // 批次修改紀錄：可排序、點批次號看逐筆、可整批復原（自己的；Super Admin 看得到全部）
  async function openBatchEdits(onDone) {
    var data;
    try { data = await jget('/api/batch-edits'); }
    catch (e) { UI.toast('讀取批次修改紀錄失敗', 'error'); return; }
    var box = U.el('div');
    box.appendChild(U.el('p', { class: 'empty-hint', text: '範圍：' + data.scope + '　·　共 ' + data.items.length + ' 次。點批次號看改了哪幾筆、或整批復原。' }));
    if (!data.items.length) box.appendChild(U.el('p', { class: 'empty-hint', text: '還沒有批次修改。' }));
    else box.appendChild(plainTable(['批次號', '時間', '誰', '類型', '改了什麼', '筆數', '台數', '狀態'], data.items.map(function (b) {
      var no = U.el('button', { class: 'btn btn-secondary btn-sm', text: String(b.no) });
      no.addEventListener('click', function () { openBatchEdit(b.no, onDone); });
      return [no, fmtMin(b.at), b.username || '', b.kind, b.summary || '', b.count, b.hosts, b.status];
    })));
    UI.openModal('批次修改紀錄', box, { stack: true, sticky: true, wide: true });
  }

  async function openBatchEdit(no, onDone) {
    var d;
    try { d = await jget('/api/batch-edits/' + no); }
    catch (e) { UI.toast('讀取失敗', 'error'); return; }
    var box = U.el('div');
    box.appendChild(U.el('p', { class: 'empty-hint', text: fmtMin(d.at) + '　' + (d.username || '') + '　' + d.kind + '：' + (d.summary || '') + '　共 ' + d.count + ' 筆／' + d.hosts + ' 台　' + d.status +
      (d.reverted_at && d.reverted ? ('（' + fmtMin(d.reverted_at) + ' ' + (d.reverted_by || '') + ' 復原）') : '') }));
    box.appendChild(plainTable(['項次', '主機', '弱點', '原值 → 新值', '結果'], d.items.map(function (it) {
      return [it.seq, it.host, it.name, changeText(it.changes), it.status];
    })));
    var opts = { stack: true, sticky: true, wide: true };
    if (canWrite() && d.reverted < d.count) {
      var btn = U.el('button', { class: 'btn btn-primary', text: '整批復原' });
      btn.addEventListener('click', async function () {
        if (!window.confirm('把第 ' + no + ' 號改過的 ' + (d.count - d.reverted) + ' 筆改回原值？\n之後又被改過的不會覆蓋，會列出來。')) return;
        btn.disabled = true; btn.textContent = '復原中…';
        try {
          var r = await fetch('/api/batch-edits/' + no + '/undo', { method: 'POST' });
          var j = await r.json();
          if (!r.ok) { UI.toast(j.detail || '復原失敗', 'error'); btn.disabled = false; btn.textContent = '整批復原'; return; }
          if (j.partial) UI.toast(j.message, 'error');
          else UI.toast('第 ' + no + ' 號：已復原 ' + j.reverted + ' 筆' +
            (j.partial_count ? ('、部分復原 ' + j.partial_count + ' 筆（負責人／部門沒有權限改，其他欄位已還原）') : '') +
            '、沒復原 ' + (j.kept.length - (j.partial_count || 0)) + ' 筆', j.kept.length ? 'error' : 'success');
          UI.closeModal(); UI.closeModal();   // 這一層＋紀錄清單
          if (onDone) onDone();
          if (j.kept.length) {
            var left = U.el('div', {}, [U.el('p', { text: j.partial_count ? '下面這幾筆沒有復原或只復原一部分，請人工確認：' : '下面這幾筆沒有復原，請人工確認：' }),
              plainTable(['項次', '主機', '弱點', '原因'], j.kept.map(function (k, i) { return [i + 1, k.host, k.name, k.reason]; }))]);
            UI.openModal((j.partial_count ? '沒全部復原的項目（第 ' : '沒復原的項目（第 ') + no + ' 號）', left, { stack: true, sticky: true, wide: true });
          }
        } catch (e) { UI.toast('復原時發生錯誤', 'error'); btn.disabled = false; btn.textContent = '整批復原'; }
      });
      opts.footer = btn;
    }
    UI.openModal('批次修改第 ' + no + ' 號', box, opts);
  }

  /* ---- 整批轉單（W26）：負責人與部門一起換、轉單紀錄、整批收回 ---- */
  // 管理員與部門窗口可以轉（免登入模式比照管理員）；真正的權限由後端檢查
  function canTransfer() { return !!(me.authenticated ? me.can_send : me.open_write); }

  async function postJson(url, body) {
    var r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    var j = await r.json().catch(function () { return {}; });
    return { ok: r.ok, status: r.status, data: j };
  }

  async function openTransfer(ids, onDone, info) {
    await ensureLists();
    var box = U.el('div');
    var acked = selectionNotice(box, ids, info);
    box.appendChild(U.el('p', { class: 'empty-hint', style: 'text-align:left', text: '負責人和部門會一起換，立即生效，不需要對方按接受。處理進度、預計完成日、追蹤備註、附件都會跟著走。系統不會自動寄信。' }));
    var FS = 'display:block;width:100%;padding:8px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;box-sizing:border-box;margin:4px 0 12px';
    var dept = deptChooser('');
    dept.el.style.cssText = FS;
    if (dept.el.tagName === 'SELECT') dept.el.options[0].textContent = '（請選新部門）';
    var owner = dirPicker({ initial: '', onPick: function (it) {
      if (it.department) { dept.el.value = it.department; reset(); }
    } });
    if (!(_dirStatus || {}).active) owner.input.setAttribute('list', 'webext-owners');
    var reason = U.el('textarea', { rows: '2', maxlength: '300' });
    reason.style.cssText = FS + ';font-family:inherit';
    var clearT = U.el('input', { type: 'checkbox' });
    box.appendChild(U.el('b', { text: '新負責人' })); box.appendChild(owner.wrap);
    box.appendChild(U.el('b', { text: '新部門（挑了名錄的人會自動帶入，可以改）' })); box.appendChild(dept.el);
    box.appendChild(U.el('b', { text: '轉單原因（必填，會附加到追蹤備註）' })); box.appendChild(reason);
    box.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin:0 0 8px' }, [clearT, U.el('span', { text: '預計完成日清空，請新負責人重填' })]));
    box.appendChild(_datalist('webext-owners', _ownerList));
    box.appendChild(_datalist('webext-depts', _deptList));
    var result = U.el('div'); box.appendChild(result);
    var apply = U.el('button', { class: 'btn btn-primary', text: '預覽（先看會改什麼）' });
    var checked = null, checkedKey = '', sameAck = null;
    function body() {
      return { ids: ids, owner: owner.value(), owner_pick: owner.pick(), department: dept.value(),
        reason: reason.value.trim(), clear_target: clearT.checked };
    }
    function reset() { checked = null; sameAck = null; result.innerHTML = ''; apply.disabled = false; apply.textContent = '預覽（先看會改什麼）'; }
    ['input', 'change', 'click'].forEach(function (ev) {
      box.addEventListener(ev, function () { setTimeout(function () { if (checked && JSON.stringify(body()) !== checkedKey) reset(); }, 0); });
    });
    function show(p) {
      result.innerHTML = '';
      result.appendChild(U.el('div', { style: 'font-weight:700;color:#1a7f4b;margin:10px 0 4px', text: '預覽（還沒有改任何資料）：會轉 ' + p.will_change + ' 筆／' + p.hosts + ' 台' }));
      result.appendChild(U.el('div', { text: '本來就是這位負責人與部門 ' + p.unchanged + ' 筆、沒權限 ' + p.no_permission + ' 筆、找不到 ' + p.failed.length + ' 筆。' }));
      result.appendChild(U.el('div', { style: 'background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;border-radius:6px;padding:6px 10px;margin:8px 0;text-align:left', text: p.notice }));
      if (p.no_mail_notice) result.appendChild(U.el('div', { style: 'color:#c0392b;font-weight:700;margin:0 0 8px;text-align:left', text: p.no_mail_notice }));
      if (p.same_name_warning) {
        sameAck = U.el('input', { type: 'checkbox' });
        result.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;color:#c0392b;font-weight:700;margin:0 0 8px' },
          [sameAck, U.el('span', { text: p.same_name_warning + '。我確認要轉' })]));
      }
      if (p.items.length) result.appendChild(plainTable(['項次', '主機', '弱點', '原部門／原負責人', '新部門／新負責人', '處理進度', '預計完成日'],
        p.items.map(function (it, i) { return [i + 1, it.host, it.name, it.from, it.to, it.progress, it.target_date || '']; })));
    }
    apply.addEventListener('click', async function () {
      var b = body();
      if (!b.owner || !owner.valid()) { UI.toast('請選新負責人（名錄啟用時要從清單點選）', 'error'); return; }
      if (!b.department) { UI.toast('請選新部門', 'error'); return; }
      if (!b.reason) { UI.toast('轉單原因必填', 'error'); return; }
      if (!acked()) return;
      apply.disabled = true;
      try {
        if (!checked) {
          var pv = await postJson('/api/transfers/preview', b);
          if (!pv.ok) { UI.toast(pv.data.detail || '預覽失敗', 'error'); reset(); return; }
          checked = pv.data; checkedKey = JSON.stringify(b);
          show(checked);
          apply.textContent = '確定轉單（' + checked.will_change + ' 筆）';
          apply.disabled = !checked.will_change;
          return;
        }
        if (JSON.stringify(b) !== checkedKey) { reset(); UI.toast('欄位改過了，請重新預覽', 'error'); return; }
        if (sameAck && !sameAck.checked) { UI.toast('請先勾選同名確認', 'error'); apply.disabled = false; return; }
        if (!window.confirm('把 ' + checked.will_change + ' 筆轉給 ' + b.department + '／' + b.owner + '？')) { apply.disabled = false; return; }
        apply.textContent = '轉單中…';
        var res = await postJson('/api/transfers', Object.assign({ expect: checked.expect, confirm_same_name: !!(sameAck && sameAck.checked) }, b));
        var j = res.data;
        if (!res.ok) { UI.toast(j.detail || '轉單失敗', 'error'); reset(); return; }
        if (j.partial) UI.toast(j.message, 'error');
        else UI.toast((j.transfer_no ? '轉單第 ' + j.transfer_no + ' 號：' : '') + '已轉 ' + j.changed + ' 筆' +
          (j.failed.length ? ('，沒轉 ' + j.failed.length + ' 筆：' + (j.failed[0].error || '')) : '') + '。' + j.notice + (j.no_mail_notice ? ('。' + j.no_mail_notice) : ''), j.failed.length || j.no_mail_notice ? 'error' : 'success');
        UI.closeModal(); if (onDone) onDone();
      } catch (e) { UI.toast('轉單時發生錯誤', 'error'); reset(); }
    });
    UI.openModal('轉單（負責人和部門一起換）', box, { footer: apply, stack: true, sticky: true, wide: true });
  }

  // 轉單紀錄：可排序、點轉單號看逐筆、可整批收回；與 Excel 不一致的在最上面由人選
  async function openTransfers(onDone) {
    var data, cf;
    try { data = await jget('/api/transfers'); cf = await jget('/api/transfers/conflicts'); }
    catch (e) { UI.toast('讀取轉單紀錄失敗', 'error'); return; }
    var box = U.el('div');
    if (cf.items.length) {
      box.appendChild(U.el('p', { style: 'color:#c0392b;font-weight:700;text-align:left', text: '有 ' + cf.items.length + ' 筆跟資安 Excel 不一致（目前維持系統的值），請勾選後選用哪一個：' }));
      var picks = [];
      box.appendChild(plainTable(['選', '項次', '轉單號', '主機', '弱點', '系統的部門／負責人', 'Excel 的部門／負責人'], cf.items.map(function (x) {
        var cb = U.el('input', { type: 'checkbox' }); picks.push([cb, x.item_id]);
        return [cb, x.seq, x.no, x.host, x.name, x.system, x.excel];
      })));
      var choose = function (choice, label) {
        var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: label, style: 'margin:0 8px 14px 0' });
        b.addEventListener('click', async function () {
          var idsSel = picks.filter(function (p) { return p[0].checked; }).map(function (p) { return p[1]; });
          if (!idsSel.length) { UI.toast('請先勾選項目', 'error'); return; }
          if (!window.confirm(label + '：' + idsSel.length + ' 筆，確定？')) return;
          b.disabled = true;
          var r = await postJson('/api/transfers/conflicts/resolve', { item_ids: idsSel, choice: choice });
          if (!r.ok) { UI.toast(r.data.detail || '處理失敗', 'error'); b.disabled = false; return; }
          UI.toast('已處理 ' + r.data.done + ' 筆' + (r.data.failed.length ? '，失敗 ' + r.data.failed.length + ' 筆' : ''), r.data.failed.length ? 'error' : 'success');
          UI.closeModal(); if (onDone) onDone(); openTransfers(onDone);
        });
        return b;
      };
      box.appendChild(choose('system', '維持系統的'));
      box.appendChild(choose('excel', '改用 Excel 的'));
    }
    box.appendChild(U.el('p', { class: 'empty-hint', text: '範圍：' + data.scope + '　·　共 ' + data.items.length + ' 次。點轉單號看逐筆、或整批收回。' }));
    if (!data.items.length) box.appendChild(U.el('p', { class: 'empty-hint', text: '還沒有轉單紀錄。' }));
    else box.appendChild(plainTable(['轉單號', '時間', '誰', '原部門／原負責人', '新部門／新負責人', '原因', '筆數', '台數', '狀態'], data.items.map(function (t) {
      var a = U.el('button', { class: 'btn btn-sm btn-secondary', text: String(t.no) });
      a.addEventListener('click', function () { openTransferDetail(t.no, onDone); });
      return [a, fmtMin(t.at), t.by, t.from, t.to, t.reason, t.count, t.hosts, t.status + (t.conflicts ? '（' + t.conflicts + ' 筆與 Excel 不一致）' : '')];
    })));
    UI.openModal('轉單紀錄', box, { stack: true, sticky: true, wide: true });
  }

  async function openTransferDetail(no, onDone) {
    var d;
    try { d = await jget('/api/transfers/' + no); }
    catch (e) { UI.toast('讀取轉單明細失敗', 'error'); return; }
    var box = U.el('div');
    box.appendChild(U.el('p', { style: 'text-align:left', text: fmtMin(d.at) + '　' + (d.by || '') + '　轉給 ' + d.to + '　原因：' + d.reason }));
    box.appendChild(U.el('p', { class: 'empty-hint', style: 'text-align:left', text: d.notice }));
    box.appendChild(plainTable(['項次', '主機', '弱點', '原部門／原負責人', '新部門／新負責人', '狀態'],
      d.items.map(function (it) { return [it.seq, it.host, it.name, it.from, it.to, it.status]; })));
    var opts = { stack: true, sticky: true, wide: true };
    if (d.status !== '已收回' && d.can_undo) {
      var btn = U.el('button', { class: 'btn btn-primary', text: '整批收回' });
      btn.addEventListener('click', async function () {
        if (!window.confirm('把轉單第 ' + no + ' 號收回？\n轉單後被動過的不會收回，會列出來。')) return;
        btn.disabled = true; btn.textContent = '收回中…';
        var r = await postJson('/api/transfers/' + no + '/undo');
        var j = r.data;
        if (!r.ok) { UI.toast(j.detail || '收回失敗', 'error'); btn.disabled = false; btn.textContent = '整批收回'; return; }
        if (j.partial) UI.toast(j.message, 'error');
        else UI.toast('轉單第 ' + no + ' 號：收回 ' + j.reverted + ' 筆、沒收回 ' + j.kept.length + ' 筆', j.kept.length ? 'error' : 'success');
        UI.closeModal(); UI.closeModal();
        if (onDone) onDone();
        if (j.kept.length) {
          var left = U.el('div', {}, [U.el('p', { text: '下面這幾筆沒有收回，請最高管理員處理：' }),
            plainTable(['項次', '主機', '弱點', '原因'], j.kept.map(function (k, i) { return [i + 1, k.host, k.name, k.reason]; }))]);
          UI.openModal('沒收回的項目（轉單第 ' + no + ' 號）', left, { stack: true, sticky: true, wide: true });
        }
      });
      opts.footer = btn;
    } else if (d.status !== '已收回') {
      box.appendChild(U.el('p', { class: 'empty-hint', style: 'text-align:left', text: '不能在這裡收回：' + d.undo_blocked }));
    }
    UI.openModal('轉單第 ' + no + ' 號', box, opts);
  }

  // 批次上傳佐證：一份檔案掛已勾選的 N 筆（實體檔去重只存一份）。
  function openBatchAttach(ids, onDone, info) {
    var box = U.el('div');
    var acked = selectionNotice(box, ids, info);
    box.appendChild(U.el('p', { class: 'empty-hint', text: '選一個檔案，掛到已勾選的 ' + ids.length + ' 筆弱點（只上傳一次、系統建 ' + ids.length + ' 筆關聯、硬碟只存一份）。' }));
    var kindSel = U.el('select', { style: 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px' });
    ATTACH_KINDS.forEach(function (k) { kindSel.appendChild(U.el('option', { value: k, text: k })); });
    var fileInp = U.el('input', { type: 'file' });
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0' }, [
      U.el('span', { text: '類型', style: 'font-weight:600' }), kindSel, fileInp]));
    var apply = U.el('button', { class: 'btn btn-primary', text: '上傳並掛到 ' + ids.length + ' 筆' });
    apply.addEventListener('click', async function () {
      var f = fileInp.files && fileInp.files[0];
      if (!f) { UI.toast('請先選檔案', 'error'); return; }
      if (!acked()) return;
      if (!window.confirm('把「' + f.name + '」掛到已勾選的 ' + ids.length + ' 筆？')) return;
      apply.disabled = true; apply.textContent = '上傳中…';
      try {
        var buf = await f.arrayBuffer();
        var url = '/api/attachments/bulk?ids=' + ids.join(',') + '&name=' + encodeURIComponent(f.name) + '&kind=' + encodeURIComponent(kindSel.value);
        var r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: buf });
        var j = await r.json();
        if (!r.ok) { UI.toast(j.detail || '上傳失敗', 'error'); apply.disabled = false; apply.textContent = '上傳並掛到 ' + ids.length + ' 筆'; return; }
        if (j.partial) { UI.toast(j.message, 'error'); UI.closeModal(); if (onDone) onDone(); return; }
        UI.toast((j.batch_no ? ('批次號 ' + j.batch_no + '。') : '') + '已掛到 ' + j.applied + ' 筆' + (j.skipped.length ? ('，略過 ' + j.skipped.length + '（無權限）') : '') + (j.failed.length ? ('，失敗 ' + j.failed.length) : ''), j.failed.length ? 'error' : 'success');
        UI.closeModal(); if (onDone) onDone();
      } catch (e) { UI.toast('上傳時發生錯誤', 'error'); apply.disabled = false; apply.textContent = '上傳並掛到 ' + ids.length + ' 筆'; }
    });
    UI.openModal('批次上傳佐證', box, { footer: apply, stack: true, sticky: true });
  }

  // 既有部門/負責人清單(可搜尋下拉用)；開一次抓、之後快取
  var _deptList = null, _ownerList = null;

  // ---- 員工名錄挑選（V2.113）：負責人／部門窗口只能從 AD 名錄挑，打錯字＝沒信箱＝掉球 ----
  // _dirStatus.failed＝狀態讀不到（跟「還沒匯入」分開：讀不到時不退回自由輸入，給重試）
  var _dirStatus = null, _dirDepts = null;
  async function ensureDir(force) {
    if (_dirStatus && !_dirStatus.failed && !force) return _dirStatus;
    try { _dirStatus = await jget('/api/directory/status'); }
    catch (e) { _dirStatus = { active: false, failed: true, warning: '名錄狀態讀取失敗' }; }
    try { var dd = me.personal_only ? null : await jget('/api/directory/departments'); _dirDepts = dd && (dd.items || []); } catch (e) { _dirDepts = null; }
    return _dirStatus;
  }
  // opts: {initial, placeholder, groups(預設 true), onPick}
  // 回 {wrap, input, value(), pick(), changed(), valid()}：名錄啟用（或狀態讀不到）時，改過的值一定要是挑出來的那一筆
  function dirPicker(opts) {
    opts = opts || {};
    var st = _dirStatus || { active: false, failed: true };
    var strict = st.active || st.failed;   // 讀不到狀態也不准自由輸入
    var initial = (opts.initial || '').trim();
    var wrap = U.el('div', { style: 'position:relative;margin:4px 0 12px' });
    var input = U.el('input', { type: 'text', value: initial, autocomplete: 'off',
      placeholder: opts.placeholder || (st.active ? '打 2 個字以上搜尋 AD 名錄（姓名／部門），↑↓ 選、Enter 確定' : (st.failed ? '名錄讀取失敗' : '自由輸入')) });
    input.style.cssText = 'display:block;width:100%;padding:8px;border:1px solid #e3e6ea;border-radius:6px;font-size:14px;font-family:inherit;box-sizing:border-box';
    var list = U.el('div', { style: 'display:none;position:absolute;z-index:60;left:0;right:0;top:100%;max-height:260px;overflow:auto;background:#fff;border:1px solid #cdd5dd;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.12);text-align:left' });
    var hint = U.el('div', { style: 'font-size:12px;margin-top:2px' });
    wrap.appendChild(input); wrap.appendChild(list); wrap.appendChild(hint);
    var picked = null, seq = 0, timer = null, items = [], hi = -1;
    function setHint() {
      hint.innerHTML = '';
      if (st.failed) {
        hint.style.color = '#c0392b';
        hint.appendChild(U.el('span', { text: '⚠ 名錄狀態讀取失敗，暫時不能改負責人 ' }));
        var rb = U.el('button', { class: 'btn btn-sm btn-secondary', text: '重試', style: 'font-size:12px;padding:1px 8px' });
        rb.addEventListener('click', async function (ev) {
          ev.preventDefault();
          await ensureDir(true); st = _dirStatus || st; strict = st.active || st.failed;
          if (!st.active && !st.failed) input.setAttribute('list', 'webext-owners');
          setHint();
        });
        hint.appendChild(rb);
        return;
      }
      if (!st.active) { if (opts.quietWarn) { hint.textContent = ''; return; }  /* 自動寄信頁表格上方已統一提示一次 */ hint.style.color = '#b9770e'; hint.textContent = '⚠ ' + (st.warning || '尚未匯入 AD 名單，負責人無法驗證'); return; }
      var v = input.value.trim();
      if (st.stale_warning && !picked && !v) { hint.style.color = '#b9770e'; hint.textContent = '⚠ ' + st.stale_warning; return; }
      hint.textContent = picked ? ('已選：' + picked.name + '｜' + (picked.department || '—') + (picked.kind === 'group' ? '｜群組' : (picked.employee_id ? '｜員編末4碼 ' + picked.employee_id.slice(-4) : ''))) :
        (!v || v === initial ? (v ? '（未變更）' : '') : '⚠ 請從清單點選一筆（不能自由輸入）');
      hint.style.color = (!picked && v && v !== initial) ? '#c0392b' : '#6b7a73';
    }
    function hide() { list.style.display = 'none'; list.innerHTML = ''; items = []; hi = -1; }
    function choose(it) {
      picked = it; input.value = it.name; hide(); setHint();
      if (opts.onPick) opts.onPick(it);
    }
    function highlight() {
      Array.prototype.forEach.call(list.children, function (c, i) { c.style.background = i === hi ? '#e8f5ef' : ''; });
      if (hi >= 0 && list.children[hi]) list.children[hi].scrollIntoView({ block: 'nearest' });
    }
    async function doSearch(q, my) {
      var j; try { j = await jget('/api/directory/search?q=' + encodeURIComponent(q)); } catch (e) { if (my === seq) { hide(); hint.textContent = '⚠ 搜尋失敗：' + (e.message || e); hint.style.color = '#c0392b'; } return; }
      if (my !== seq || input.value.trim() !== q) return;   // 只認最後一次搜尋（中途改字的舊結果丟掉）
      items = (j.items || []).filter(function (it) { return opts.groups !== false || it.kind !== 'group'; });
      list.innerHTML = ''; hi = -1;
      if (!items.length) list.appendChild(U.el('div', { style: 'padding:6px 10px;color:#888', text: (st.not_found_hint || '名錄查無此人。新進同仁：請他用 AD 登入一次，或請最高管理員在員工名錄手動新增') + '（搜尋：' + q + '）' }));
      items.forEach(function (it, i) {
        var line = it.kind === 'group' ? (it.name + '｜' + (it.department || '—') + '｜群組信箱') :
          (it.name + '｜' + (it.department || '—') + '｜' + (it.employee_id ? it.employee_id.slice(-4) : '—'));
        var row = U.el('div', { style: 'padding:6px 10px;cursor:pointer;border-bottom:1px solid #f0f2f4', text: (i + 1) + '. ' + line });
        row.addEventListener('mousedown', function (ev) { ev.preventDefault(); choose(it); });
        list.appendChild(row);
      });
      list.style.display = 'block';
    }
    input.addEventListener('input', function () {
      picked = null; hide(); setHint();
      var my = ++seq;   // 讓進行中的舊回應作廢
      if (timer) clearTimeout(timer);
      if (!st.active) return;
      var q = input.value.trim();
      if (q.length < 2) return;
      timer = setTimeout(function () { doSearch(q, my); }, 250);   // debounce
    });
    input.addEventListener('keydown', function (ev) {
      if (list.style.display === 'none' || !items.length) return;
      if (ev.key === 'ArrowDown') { ev.preventDefault(); hi = Math.min(items.length - 1, hi + 1); highlight(); }
      else if (ev.key === 'ArrowUp') { ev.preventDefault(); hi = Math.max(0, hi - 1); highlight(); }
      else if (ev.key === 'Enter') { if (hi >= 0) { ev.preventDefault(); choose(items[hi]); } }
      else if (ev.key === 'Escape') { hide(); }
    });
    input.addEventListener('blur', function () { seq++; if (timer) clearTimeout(timer); setTimeout(hide, 150); });
    setHint();
    return {
      wrap: wrap, input: input,
      value: function () { return input.value.trim(); },
      pick: function () { return picked ? picked.pick_id : null; },
      picked: function () { return picked; },
      changed: function () { return input.value.trim() !== initial; },
      valid: function () { var v = input.value.trim(); return !strict || !v || v === initial || !!picked; },
      clear: function () { picked = null; input.value = ''; hide(); setHint(); },
    };
  }
  // 部門：名錄啟用時只能從清單選（下拉）；未啟用時維持舊的可搜尋輸入
  function deptChooser(initial) {
    var st = _dirStatus || { active: false };
    initial = (initial || '').trim();
    if (!st.active || !_dirDepts) {
      var inp = U.el('input', { type: 'text', value: initial, list: 'webext-depts', autocomplete: 'off', placeholder: '從清單選（避免打錯新增部門）' });
      return { el: inp, value: function () { return inp.value.trim(); } };
    }
    var sel = U.el('select');
    sel.appendChild(U.el('option', { value: '', text: '（留空＝回到 Excel 值）' }));
    var opts = _dirDepts.slice();
    if (initial && opts.indexOf(initial) < 0) opts.unshift(initial);
    opts.forEach(function (d) { sel.appendChild(U.el('option', { value: d, text: d + (d === initial ? '（目前）' : '') })); });
    sel.value = initial;
    return { el: sel, value: function () { return sel.value; } };
  }

  async function ensureLists() {
    await ensureDir();
    if (_deptList && _ownerList) return;
    try { _deptList = await jget('/api/departments'); } catch (e) { _deptList = _deptList || []; }
    try { _ownerList = await jget('/api/owners'); } catch (e) { _ownerList = _ownerList || []; }
  }
  function _datalist(id, items) {
    return U.el('datalist', { id: id }, (items || []).map(function (v) { return U.el('option', { value: v }); }));
  }

  // 申請佐證文件面板（展延／例外的 WBS、理由說明…）：列出／下載／上傳／刪除。掛此弱點、重匯不洗。
  var ATTACH_KINDS = ['展延申請書', '例外申請書', 'WBS', '佐證', '其他'];
  function fmtSize(n) { n = n || 0; if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB'; if (n >= 1024) return Math.round(n / 1024) + ' KB'; return n + ' B'; }
  function attachPanel(row) {
    var wrap = U.el('div', { style: 'margin:2px 0 12px' });
    var listBox = U.el('div'); wrap.appendChild(listBox);
    var writable = canWrite();
    async function draw() {
      listBox.innerHTML = '';
      var atts;
      try { atts = await jget('/api/findings/' + row.id + '/attachments'); }
      catch (e) { listBox.appendChild(U.el('p', { class: 'empty-hint', text: / 403$/.test(e.message) ? '你沒有權限看這筆弱點的附件。' : '讀取附件失敗（可能需登入）。' })); return; }
      if (!atts.length) { listBox.appendChild(U.el('p', { class: 'empty-hint', text: '尚無佐證文件。' })); return; }
      var t = U.el('table', { class: 'tracking-table', style: 'margin:0' });
      t.appendChild(U.el('thead', {}, [U.el('tr', {}, ['類型', '檔名', '大小', '上傳者', '時間', '操作'].map(function (h) { return U.el('th', { text: h }); }))]));
      var tb = U.el('tbody');
      atts.forEach(function (a) {
        var dl = U.el('a', { href: '/api/attachments/' + a.id + '/download', text: '下載', style: 'color:#1a7f4b;font-weight:600' });
        var ops = U.el('div', { style: 'display:flex;gap:10px;justify-content:center;align-items:center' }, [dl]);
        if (writable) {
          var del = U.el('button', { class: 'btn btn-sm', text: '刪', title: '刪除此附件' });
          del.addEventListener('click', async function () {
            if (!window.confirm('刪除附件「' + a.orig_name + '」？')) return;
            var r = await fetch('/api/attachments/' + a.id, { method: 'DELETE' });
            if (!r.ok) { var e = await r.json().catch(function () { return {}; }); UI.toast('刪除失敗：' + (e.detail || r.status), 'error'); return; }
            UI.toast('已刪除', 'success'); draw();
          });
          ops.appendChild(del);
        }
        tb.appendChild(U.el('tr', {}, [
          U.el('td', { text: a.kind }), U.el('td', { text: a.orig_name, style: 'text-align:left' }),
          U.el('td', { text: fmtSize(a.size) }), U.el('td', { text: a.uploaded_by || '' }),
          U.el('td', { text: fmtMin(a.uploaded_at).slice(0, 16) }), ops,
        ]));
      });
      t.appendChild(tb); listBox.appendChild(t);
    }
    if (writable) {
      var kindSel = U.el('select', {}, ATTACH_KINDS.map(function (k) { return U.el('option', { value: k, text: k }); }));
      kindSel.value = '展延申請書';
      var fileInput = U.el('input', { type: 'file', multiple: 'multiple' });
      var up = U.el('button', { class: 'btn btn-secondary btn-sm', text: '上傳' });
      up.addEventListener('click', async function () {
        var files = fileInput.files; if (!files || !files.length) { UI.toast('請先選檔案', 'error'); return; }
        up.disabled = true; up.textContent = '上傳中…';
        for (var i = 0; i < files.length; i++) {
          var f = files[i];
          try {
            var r = await fetch('/api/findings/' + row.id + '/attachments?name=' + encodeURIComponent(f.name) + '&kind=' + encodeURIComponent(kindSel.value), { method: 'POST', body: f });
            if (!r.ok) { var e = await r.json().catch(function () { return {}; }); UI.toast(f.name + '：' + (e.detail || r.status), 'error'); }
          } catch (err) { UI.toast(f.name + ' 上傳失敗', 'error'); }
        }
        up.disabled = false; up.textContent = '上傳'; fileInput.value = ''; draw();
        if (row) row.att_count = (row.att_count || 0) + 0;   // 標記已變動（清單重繪時會更新）
      });
      wrap.appendChild(U.el('div', { style: 'display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px' }, [kindSel, fileInput, up]));
    }
    draw();
    return wrap;
  }

  // 管理員編輯一筆弱點的可寫欄位：開視窗、存系統疊加層、重匯不洗掉、不動 Excel
  async function editOverlay(row, done) {
    await ensureLists();
    var title = (row.host || '') + ' / ' + (row.name || row.plugin_id || '');
    // 負責人：名錄啟用時只能從 AD 名錄挑（V2.113）；未匯入 AD 名單時維持舊的自由輸入＋提醒
    var ownerP = dirPicker({ initial: row.owner || '' });
    if (!(_dirStatus || {}).active) ownerP.input.setAttribute('list', 'webext-owners');
    var owner = ownerP.input;
    // 部門：只能從清單選
    var deptC = deptChooser(row.department || '');
    var dept = deptC.el;
    if (!canTransfer()) { owner.disabled = dept.disabled = true; owner.title = dept.title = '負責人和部門只有部門窗口或弱點管理員能改'; }
    var target = U.el('input', { type: 'date', value: row.target_date || '' });
    var progress = U.el('select', {}, [
      U.el('option', { value: '', text: '未標記' }),
      U.el('option', { value: '處理中', text: '處理中（修補中）' }),
      U.el('option', { value: '要申請展延', text: '要申請展延（第一次做不完）' }),
      U.el('option', { value: '要申請例外', text: '要申請例外（展延後還做不完）' }),
      U.el('option', { value: '展延送審中', text: '展延送審中（等核准）（已送資安、Excel 還沒更新）' }),
      U.el('option', { value: '例外送審中', text: '例外送審中（等核准）（已送資安、Excel 還沒更新）' }),
      U.el('option', { value: '等複掃', text: '結案申請中（承辦回報做完、等資安複掃確認結案）' }),
      U.el('option', { value: CONF_PROG, text: '資安已確認結案（待 Excel 更新）（要附證據）' }),
    ]);
    progress.value = row.progress || '';
    var conf = confirmFields(row);   // 選「資安已確認結案」才出現（2026-10-28）
    var sentCb = U.el('input', { type: 'checkbox' }); sentCb.checked = !!row.rescan_sent;   // 已送複掃（W15）
    var sentBox = U.el('label', { style: 'display:block;margin:-6px 0 12px;font-size:14px;text-align:left' }, [sentCb, U.el('span', { text: ' 已送複掃（已經送資安複掃才勾）' })]);
    var note = U.el('textarea', { rows: '4' });
    note.value = row.track_note || '';
    [dept, target, progress, note].forEach(function (i) { i.style.cssText = 'display:block;width:100%;margin:4px 0 12px;padding:8px;border:1px solid #e3e6ea;border-radius:6px;font-size:14px;font-family:inherit'; });
    // V3.001（U18）：頂端資訊卡——改進度時看得到到期日、逾期、處置階段、工作表；欄位標題縮短、說明改小字
    function lb(t, h) { return U.el('label', {}, [U.el('b', { text: t }), h ? U.el('span', { text: '　' + h, style: 'font-size:12.5px;color:#7a8681;font-weight:400' }) : null].filter(Boolean)); }
    var od = row.overdue_days != null && row.overdue_days > 0;
    var left = (!od && row.effective_due) ? Math.round((new Date(String(row.effective_due).slice(0, 10) + 'T00:00:00') - new Date(new Date().toDateString())) / 86400000) : null;
    var info = U.el('div', { style: 'background:#f4f8f6;border:1px solid #dbe7e0;border-radius:8px;padding:8px 12px;margin:0 0 12px;font-size:13.5px;line-height:1.7' }, [
      U.el('div', { style: 'font-weight:700;font-size:14.5px' }, [U.el('span', { text: title })]),
      U.el('div', {}, [U.el('span', { text: '工作表：' + (row.sheet_key || '—') + '　處置階段：' + (row.stage || '—') + '　到期日：' }),
        U.el('b', { text: row.effective_due || '—', style: od ? 'color:#c0392b' : '' }),
        U.el('span', { text: od ? '（已逾期 ' + row.overdue_days + ' 天）' : (left != null && left <= 14 ? '（剩 ' + left + ' 天）' : ''), style: 'color:#c0392b;font-weight:700' })]),
      U.el('div', { style: 'font-size:12px;color:#7a8681' }, [U.el('span', { text: '這裡改的只存在系統，結論仍以資安 Excel 為主；欄位留空＝清除。' })])]);
    var body = U.el('div', {}, [
      info,
      lb('負責人', '留空＝回到 Excel 的負責人'), ownerP.wrap,
      lb('部門', '留空＝回到 Excel 的部門'), dept,
      lb('處理進度', '系統內自己標，不改 Excel'), progress, sentBox, conf.box,
      lb('預計完成日', '承辦回報哪天做完'), target,
      lb('追蹤備註', '只存系統，不改 Excel 原備註'), note,
      _datalist('webext-owners', _ownerList),
      _datalist('webext-depts', _deptList),
    ]);
    // 申請佐證文件（展延／例外的 WBS、理由說明…）
    var attHint = U.el('p', { class: 'empty-hint', style: 'color:#c0392b;margin:0 0 4px' });
    function updAttHint() {
      var v = progress.value;
      attHint.textContent = (v === '要申請展延' || v === '要申請例外') ? '⚠ 要申請展延／例外：請附上 WBS 或展延理由說明等佐證文件。'
        : (SUBMIT_SET.indexOf(v) >= 0) ? '⚠ 送審中（等核准）：資安核准前到期日不變、仍算未結／逾期；請附上已送出的申請單或 iForm 截圖。資安 Excel 更新後系統會自動解除。' : '';
    }
    progress.addEventListener('change', updAttHint); updAttHint();
    function updConf() { conf.show(progress.value === CONF_PROG); }
    progress.addEventListener('change', updConf); updConf();
    function updSent() { sentBox.style.display = progress.value === '等複掃' ? 'block' : 'none'; }
    progress.addEventListener('change', updSent); updSent();
    // 防呆：這筆已在首次展延中又選「要申請展延」→ 展延只能一次，下一步應申請例外（使用者 2026-10-06）
    // 送審中比照要申請（2026-10-19）：展延送審中≈要申請展延、例外送審中≈要申請例外
    var stageHint = U.el('div', { style: 'display:none;margin:-6px 0 12px;padding:8px 10px;border:1px solid #f0c27b;background:#fff8ec;border-radius:6px;font-size:13.5px;text-align:left' });
    function stageConflict() {
      var v = progress.value;
      var isExt = v === '要申請展延' || v === '展延送審中', isExc = v === '要申請例外' || v === '例外送審中';
      if (isExt && row.stage === '首次展延中') return 'ext';
      if ((isExt || isExc) && row.stage === '例外管理中') return 'exc';
      return '';
    }
    function updStageHint() {
      var c = stageConflict(); stageHint.innerHTML = '';
      if (!c) { stageHint.style.display = 'none'; return; }
      stageHint.style.display = 'block';
      if (c === 'ext') {
        var toExc = progress.value === '展延送審中' ? '例外送審中' : '要申請例外';
        stageHint.appendChild(U.el('span', { text: '⚠ 這筆已在「首次展延中」（Excel 已有展延紀錄）。展延只能一次，下一步應申請例外。 ', style: 'color:#9a5b00;font-weight:600' }));
        var fix = U.el('button', { class: 'btn btn-primary btn-sm', text: '改成「' + toExc + '」' });
        fix.addEventListener('click', function () { progress.value = toExc; updAttHint(); updStageHint(); });
        stageHint.appendChild(fix);
      } else {
        stageHint.appendChild(U.el('span', { text: '⚠ 這筆已在「例外管理中」（Excel 已有例外紀錄），通常不需要再申請。確定的話照常存檔即可。', style: 'color:#9a5b00;font-weight:600' }));
      }
    }
    progress.addEventListener('change', updStageHint);
    body.insertBefore(stageHint, progress.nextSibling); updStageHint();
    var _stageAck = false;   // 已提醒過一次；再按存檔就照使用者的選擇存
    body.appendChild(U.el('label', { text: '申請佐證文件（展延／例外的 WBS、理由說明等；掛在此弱點、重匯不洗；下載需登入）' }));
    body.appendChild(attHint);
    body.appendChild(attachPanel(row));
    var save = U.el('button', { class: 'btn btn-primary', text: '存檔' });
    // 防呆：追蹤備註有寫、處理進度空白 → 先提醒（寫了「修補完畢」卻忘了設等複掃，狀態就不會轉）
    var warnBox = U.el('div', { style: 'display:none;margin:4px 0 12px;padding:10px 12px;border:1px solid #f0c27b;background:#fff8ec;border-radius:8px;text-align:left' });
    body.insertBefore(warnBox, body.firstChild.nextSibling);
    var DONE_RE = /完畢|完成|已修補|修補好|已修復|已更新|已升級|已關閉|已處理|處理完/;
    function showWarn() {
      warnBox.innerHTML = '';
      var looksDone = DONE_RE.test(note.value);
      warnBox.appendChild(U.el('div', { style: 'font-weight:600;color:#9a5b00;margin-bottom:6px', text: '⚠ 追蹤備註有寫，但處理進度是空白。這樣狀態會一直是「尚未修補」，要不要順手設？' }));
      if (looksDone) warnBox.appendChild(U.el('div', { style: 'font-size:13px;color:#6b7a73;margin-bottom:6px', text: '備註看起來是「已經做完」→ 建議設「結案申請中」（等資安複掃確認結案）。' }));
      var bR = U.el('button', { class: 'btn ' + (looksDone ? 'btn-primary' : 'btn-secondary') + ' btn-sm', text: '設為「結案申請中」並存檔' + (looksDone ? '（建議）' : '') });
      var bW = U.el('button', { class: 'btn btn-secondary btn-sm', text: '設為「處理中」並存檔' });
      var bK = U.el('button', { class: 'btn btn-secondary btn-sm', text: '不用，照原樣存檔' });
      bR.addEventListener('click', function () { progress.value = '等複掃'; updAttHint(); updSent(); doSave(); });
      bW.addEventListener('click', function () { progress.value = '處理中'; updAttHint(); doSave(); });
      bK.addEventListener('click', function () { doSave(); });
      warnBox.appendChild(U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap' }, [bR, bW, bK]));
      warnBox.style.display = 'block';
      warnBox.scrollIntoView({ block: 'nearest' });
    }
    save.addEventListener('click', function () {
      // 部門只能選現有(避免打錯多出部門)；留空＝清除回 Excel 值
      if (!ownerP.valid()) { UI.toast('負責人須從名錄選擇：請打字搜尋後點選一筆', 'error'); owner.focus(); return; }
      var dv = deptC.value();
      if (dv && dv !== (row.department || '') && ((_dirStatus || {}).active ? (_dirDepts || []) : (_deptList || [])).indexOf(dv) < 0) {
        UI.toast('部門「' + dv + '」不在清單中。請從既有部門選擇（避免打錯新增部門）；留空＝回到 Excel 值。', 'error');
        dept.focus(); return;
      }
      if (stageConflict() === 'ext' && !_stageAck) {
        _stageAck = true; updStageHint(); stageHint.scrollIntoView({ block: 'nearest' });
        UI.toast('這筆已在展延中，建議改成「' + (progress.value === '展延送審中' ? '例外送審中' : '要申請例外') + '」；確定要照原樣存，再按一次存檔', 'error');
        return;
      }
      if (progress.value === CONF_PROG && conf.missing().length) {
        UI.toast('資安已確認結案要附證據，缺：' + conf.missing().join('、'), 'error'); conf.box.scrollIntoView({ block: 'nearest' }); return;
      }
      if (String(note.value || '').trim() && !progress.value) { showWarn(); return; }
      doSave();
    });
    async function doSave() {
      var r = await fetch('/api/findings/' + row.id + '/overlay', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({ set_owner: true, owner: ownerP.value(), owner_pick: ownerP.pick(), set_department: true, department: deptC.value(), set_target: true, target_date: target.value, set_progress: true, progress: progress.value, set_note: true, note: note.value },
          progress.value === CONF_PROG ? conf.values() : {},
          progress.value === '等複掃' ? { rescan_sent: sentCb.checked } : {}))
      });
      if (!r.ok) { var e = await r.json().catch(function () { return {}; }); UI.toast('存失敗：' + (e.detail || r.status), 'error'); return; }
      UI.closeModal(); UI.toast('已更新', 'success'); if (done) done();
    }
    UI.openModal('編輯弱點（承辦管理）', body, { footer: save });
    setTimeout(function () { owner.focus(); }, 0);
  }
  var editOwner = editOverlay;  // 相容舊呼叫名

  // 看這一筆的「原始資料」(原始 Excel 整列，26~28 欄；資安維護，唯讀)
  function showRawModal(row) {
    // row.fields＝[[欄名, 值]]（伺服器給的，保留 Excel 欄序）；沒有就用 row.raw
    var raw = (row && row.raw) ? row.raw : {};
    var pairs = (row && row.fields) || Object.keys(raw).map(function (k) { return [k, raw[k]]; });
    var keys = pairs.map(function (p) { return p[0]; });
    var box = U.el('div');
    if (!keys.length) {
      box.appendChild(U.el('p', { class: 'empty-hint', text: '這筆沒有原始資料（可能是舊批次匯入前的資料）。' }));
    } else {
      box.appendChild(U.el('p', { class: 'empty-hint', text: '原始 Excel 整列，共 ' + keys.length + ' 欄（資安維護，唯讀）。' }));
      var table = U.el('table', { class: 'tracking-table' });
      table.appendChild(U.el('thead', {}, [U.el('tr', {}, [U.el('th', { text: '欄位' }), U.el('th', { text: '值' })])]));
      var tb = U.el('tbody');
      pairs.forEach(function (p) {
        tb.appendChild(U.el('tr', {}, [
          U.el('td', { text: p[0], style: 'white-space:nowrap;font-weight:600;color:#355' }),
          U.el('td', { text: p[1] == null ? '' : String(p[1]), style: 'white-space:pre-wrap;word-break:break-word' }),
        ]));
      });
      table.appendChild(tb); box.appendChild(table);
    }
    if (row && row.note) box.insertBefore(U.el('p', { class: 'empty-hint', text: row.note }), box.firstChild);
    // 這筆的歷程（匯入變化＋系統操作），放在原始資料上面（2026-10-07）
    if (row && row.id && !row.readonly) {
      var hb = U.el('div', { style: 'margin-bottom:12px' }, [U.el('div', { text: '歷程', style: 'font-weight:700;color:#0f5f35;margin-bottom:4px' }),
        U.el('div', { text: '讀取中…', style: 'color:#6b7a73' })]);
      box.insertBefore(hb, box.firstChild);
      jget('/api/findings/' + row.id + '/history').then(function (h) {
        hb.removeChild(hb.lastChild);
        var t = U.el('table', { class: 'tracking-table', style: 'margin:0' });
        var tb = U.el('tbody');
        (h.items || []).forEach(function (it) {
          tb.appendChild(U.el('tr', {}, [U.el('td', { text: fmtMin(it.at), style: 'white-space:nowrap' }),
            U.el('td', { text: it.src, style: 'white-space:nowrap;color:' + (it.src === '系統' ? '#1565c0' : '#6b7a73') }),
            U.el('td', { text: it.text, style: 'text-align:left' })]));
        });
        if (!(h.items || []).length) tb.appendChild(U.el('tr', {}, [U.el('td', { text: '沒有紀錄' })]));
        t.appendChild(tb); hb.appendChild(t);
      }).catch(function (e) { hb.lastChild.textContent = / 401$/.test(e.message) ? '請先登入才能看歷程。' : '讀取失敗'; });
    }
    UI.openModal('原始資料 — ' + (row.host || '') + ' / ' + (row.name || row.plugin_id || ''), box, { stack: true });
  }
  // 查詢／下鑽清單點一列（ui-common.js buildDetailTable）：原始資料一律向伺服器要，看得到哪些欄由伺服器決定
  async function openRawRecord(rec) {
    if (!rec || rec.fid == null) { UI.toast('這份畫面資料是剛從本機檔案讀的，重新整理頁面後即可查看原始資料', 'info'); return; }
    try {
      var r = await fetch('/api/findings/' + rec.fid + '/raw', { cache: 'no-store' });
      var j = await r.json().catch(function () { return {}; });
      if (!r.ok) { UI.toast(r.status === 401 ? '請先登入才能看原始資料' : (j.detail || '讀取失敗（' + r.status + '）'), 'error'); return; }
      var masked = (j.masked || []).length;
      showRawModal({ host: j.host, name: j.name, plugin_id: j.plugin_id, fields: j.fields,
        id: masked ? null : j.id,   // 歷程含備註內容：非本人名下的列不帶
        note: masked ? '這筆不在你名下，有 ' + masked + ' 個欄位（描述、掃描佐證、備註等）不顯示。' : '' });
    } catch (e) { UI.toast('讀取失敗，請稍後再試', 'error'); }
  }
  UI.openRawRecord = openRawRecord;
  // 一列「操作」欄：固定有 🔍(看原始)，可寫入時再加 ✏️(編輯)
  function opsCell(row, onEditDone) {
    var ops = U.el('td', { style: 'white-space:nowrap' });   // 🔍 ✏️ 並排，不疊兩行
    if (row && row.att_count) {   // 有申請佐證文件：顯示 📎N（點 ✏️ 進編輯看/下載）
      ops.appendChild(U.el('span', { text: '📎' + row.att_count, title: row.att_count + ' 份申請佐證文件（點 ✏️ 查看／下載）', style: 'margin-right:4px;font-size:13px;color:#1a7f4b;font-weight:700' }));
    }
    var rawBtn = U.el('button', { class: 'btn btn-sm', text: '🔍', title: '看原始資料', style: 'margin-right:4px' });
    rawBtn.addEventListener('click', function () { showRawModal(row); });
    ops.appendChild(rawBtn);
    if (canWrite() && !(row && row.readonly)) {   // readonly＝只存在上一批的列（目前資料沒有它），不能編輯
      var eb = U.el('button', { class: 'btn btn-sm', text: '✏️', title: '編輯' });
      eb.addEventListener('click', function () { editOverlay(row, onEditDone); });
      ops.appendChild(eb);
    }
    return ops;
  }

  // ---- 登入 ----
  // <wxAuth>（測試會單獨拿這段用 node 跑）
  // W29：任何資料請求收到 401，向 /api/me 確認真的沒登入（且不是免登入模式）才算過期，只處理一次
  function authGuard(rawFetch, onExpired) {
    var gone = false;
    async function check() {
      if (gone) return true;
      var who = null;
      try { var r = await rawFetch('/api/me', { cache: 'no-store' }); if (r.ok) who = await r.json(); } catch (e) {}
      if (!who || who.authenticated || who.open_write) return false;
      if (!gone) { gone = true; await onExpired(); }
      return true;
    }
    return {
      check: check,
      fetch: async function (url, opts) {
        var r = await rawFetch(url, opts);
        if (r.status === 401 && /^\/api\//.test(String(url)) && !/^\/api\/(login|logout|me)\b/.test(String(url))) await check();
        return r;
      }
    };
  }
  // </wxAuth>
  var EXPIRED_KEY = 'wx_expired';
  var _auth = null;
  if (global.fetch) {
    _auth = authGuard(global.fetch.bind(global), async function () {
      try { sessionStorage.setItem(EXPIRED_KEY, '1'); } catch (e) {}
      await clearLocalData();
      location.reload();   // 整頁重載＝畫面上的資料一起清掉，回到登入畫面
    });
    global.fetch = _auth.fetch;
  }
  // 直接導頁下載（匯出、附件）不經過 fetch：先確認登入還在，過期就回登入畫面
  async function downloadIfAlive(url) {
    if (_auth && await _auth.check()) return;
    window.location = url;
  }
  // <wxLink>（測試會單獨拿這段用 node 跑）
  // 點指向 /api/ 的連結先確認登入還在。連結自己有 target、或按著 Ctrl／Meta／Shift／中鍵：只做檢查，開啟方式不動
  function apiLinkClick(e, check, download) {
    var a = e.target && e.target.closest ? e.target.closest('a[href^="/api/"]') : null;
    if (!a) return;
    if (a.getAttribute('target') || e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) { check(); return; }
    e.preventDefault();
    download(a.getAttribute('href'));
  }
  // </wxLink>
  function onApiLink(e) { apiLinkClick(e, function () { if (_auth) _auth.check(); }, downloadIfAlive); }
  document.addEventListener('click', onApiLink);
  document.addEventListener('auxclick', function (e) { if (e.button === 1) onApiLink(e); });   // 中鍵不會觸發 click
  async function refreshMe() {
    try { me = await jget('/api/me'); } catch (e) { me = { authenticated: false }; }
    // 全公司唯讀（R2）不預設自己部門；看得到的部門不含自己部門（主管管別的部門）也不預設（W23）
    if (me.authenticated && me.department && _lsGet('wx_dept') === null && !_deptPick && (me.roles || []).indexOf('R2') < 0
        && (!me.read_departments || !me.read_departments.length || me.read_departments.indexOf(me.department) >= 0)) { _deptPick = me.department; }
    _headInfo();
    renderTodo();
    var who = document.getElementById('webext-whoami');
    var span = document.getElementById('webext-user');   // 原生 header 的使用者區(保留，隱藏)
    var btn = document.getElementById('webext-login-btn');
    if (span) span.classList.add('hidden');              // 改用 whoami 行，原 span 不用
    var online = (me.online != null) ? ('　·　目前登入 ' + me.online + ' 人') : '';
    if (who) {
      if (me.authenticated) {
        // 看得到的範圍跟著角色（後端 VIEW_SCOPE 擋），這裡講清楚，免得以為資料少了
        var scopeTxt = me.personal_only ? '；只顯示你名下的弱點' : !me.read_departments ? '' : (me.read_departments.length ? '；只顯示 ' + me.read_departments.join('、') + ' 的弱點'
          : '；清單與統計只算你名下的，同部門別人的請用「查同部門落點」');
        who.textContent = '歡迎 ' + (me.display_name || me.username) + '（' + _roleLabel(me.roles) + '）登入' + scopeTxt + online;
      } else if (me.open_write) {
        who.textContent = '免登入模式（最高權限）' + online;
      } else {
        who.textContent = '尚未登入，請先登入' + online;
      }
    }
    if (btn) {
      // 已登入→顯示登出；其餘(含免登入模式，方便切換帳號測試)→顯示登入
      btn.classList.remove('hidden');
      btn.textContent = me.authenticated ? '登出' : '登入';
    }
    refreshAutoMailAlert();   // Super Admin：自動寄信沒完成／告警寄不出 → 紅色橫幅（V2.109）
  }
  function openLogin() {
    var user = U.el('input', { type: 'text', id: 'wx-user', placeholder: '帳號', autocomplete: 'username' });
    var pass = U.el('input', { type: 'password', id: 'wx-pass', placeholder: '密碼', autocomplete: 'current-password' });
    var err = U.el('p', { class: 'empty-hint', style: 'color:#c0392b;display:none;font-size:15px;margin:6px 0 0' });
    // 小視窗、大字（使用者 2026-10-06：只有兩欄，不用拉滿版）
    [user, pass].forEach(function (i) { i.style.cssText = 'display:block;width:100%;margin:4px 0 12px;padding:10px 12px;border:1px solid #cdd5dd;border-radius:6px;font-size:17px;box-sizing:border-box'; });
    var LBL = 'font-size:16px;font-weight:600';
    var body = U.el('div', {}, [U.el('label', { text: '帳號（員編）', style: LBL }), user, U.el('label', { text: '密碼', style: LBL }), pass, err]);
    var submit = U.el('button', { class: 'btn btn-primary', text: '登入' });
    async function doLogin() {
      var r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: user.value.trim(), password: pass.value }) });
      if (!r.ok) {
        var e = await r.json().catch(function () { return {}; });
        // 沒帶原因（多半是伺服器出錯 5xx）也要講出狀態碼，不要只寫「登入失敗」讓人猜（2026-10-06 同事 AD 登入只看到這四個字）
        err.textContent = e.detail || ('登入失敗（' + (r.status >= 500 ? '伺服器錯誤 ' + r.status + '，請通知管理員查服務紀錄' : '狀態碼 ' + r.status) + '）');
        err.style.display = 'block'; return;
      }
      // 換了身分＝看得到的資料不同：清掉這台瀏覽器的暫存後整頁重載（W23）。
      // 部門預設成自己的部門（使用者 2026-10-06）；部門名對不上 Excel 時 main.js 會退回全部
      await clearLocalData();
      try { var u = await jget('/api/me'); if (u.department) localStorage.setItem('vulnDashboard.dept', u.department); } catch (e) {}
      location.reload();
    }
    submit.addEventListener('click', doLogin);
    pass.addEventListener('keydown', function (e) { if (e.key === 'Enter') doLogin(); });
    submit.style.cssText = 'font-size:16px;padding:8px 28px';
    UI.openModal('登入', body, { footer: submit, narrow: true });
    try {
      if (sessionStorage.getItem(EXPIRED_KEY)) {
        sessionStorage.removeItem(EXPIRED_KEY);
        err.textContent = '登入已過期，請重新登入'; err.style.display = 'block';
      }
    } catch (e) {}
    setTimeout(function () { user.focus(); }, 0);
  }
  async function doLogout() { await fetch('/api/logout', { method: 'POST' }); await clearLocalData(); location.reload(); }
  // 上一位使用者看過的資料不能留在這台瀏覽器
  async function clearLocalData() {
    try { var db = await idbOpen(); await new Promise(function (res) {
      var t = db.transaction(_IDB_STORE, 'readwrite'); t.objectStore(_IDB_STORE).clear(); t.oncomplete = t.onerror = function () { res(); }; }); } catch (e) {}
    ['vulnDashboard.v2', 'vulnDashboard.history', 'vulnDashboard.activeIdx', 'vulnDashboard.dept', 'wx_dept', 'wx_sheet'].forEach(function (k) {
      try { localStorage.removeItem(k); } catch (e) {} });
  }

  // ---- 承辦管線 ----
  async function transition(id, to, rerender) {
    var r = await fetch('/api/cases/' + id + '/transition', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ to: to }) });
    if (!r.ok) { var e = await r.json().catch(function () { return {}; }); UI.toast('失敗：' + (e.detail || r.status), 'error'); return; }
    UI.toast('已更新狀態', 'success'); if (rerender) rerender();
  }
  // 清除「已消失」案件（來源已無的 orphan case）；需寫入權限，後端 require_write_role
  // 用於 D 查核 › 對帳健檢 的維護區（原「送審進度」頁已併入主管週報/查核）
  async function purgeOrphans(done) {
    if (!window.confirm('確定清除所有「已消失」案件？此動作會刪掉來源已不存在的舊案件紀錄（不影響現有弱點）。')) return;
    try {
      var r = await fetch('/api/cases/purge-orphans', { method: 'POST' });
      if (!r.ok) { var e = await r.json().catch(function () { return {}; }); UI.toast('清除失敗：' + (e.detail || r.status), 'error'); return; }
      var j = await r.json();
      UI.toast('已清除 ' + (j.deleted || 0) + ' 筆已消失案件', 'success');
      if (done) done();
    } catch (e) { UI.toast('清除失敗', 'error'); }
  }

  // 下鑽：開視窗顯示 /api/cases 某關卡的案件（可排序）
  async function openCasesModal(title, params) {
    var box = U.el('div');
    var cols = [['host', '主機'], ['plugin_id', 'Plugin'], ['owner', '負責人'], ['department', '部門'], ['status', '狀態'], ['source_closed', '來源']];
    var curRows = [];
    var exportBtn = U.el('button', { class: 'btn btn-secondary', text: '匯出此清單 (CSV)' });
    exportBtn.addEventListener('click', function () {
      if (!curRows.length) { UI.toast('沒有可匯出的資料', 'error'); return; }
      exportRowsCSV(cols.map(function (c) { return [c[0], c[1]]; }),
        curRows.map(function (r) { return Object.assign({}, r, { source_closed: r.source_closed ? '已結' : '未結', owner: r.owner || '未指派' }); }),
        title);
    });
    UI.openModal(title, box, { footer: exportBtn });
    var rows;
    try { rows = await jget('/api/cases?' + qd(params || {})); }
    catch (e) { box.appendChild(U.el('p', { class: 'empty-hint', text: '讀取失敗' })); return; }
    if (!rows.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: '無案件' })); return; }
    curRows = rows;
    box.appendChild(U.el('p', { class: 'empty-hint', text: '共 ' + rows.length + ' 筆（點欄位排序）' }));
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, cols.map(function (c) { return U.el('th', { text: c[1] }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (r) {
      tb.appendChild(U.el('tr', {}, cols.map(function (c) {
        var v = c[0] === 'source_closed' ? (r[c[0]] ? '已結' : '未結') : (r[c[0]] == null ? (c[0] === 'owner' ? '未指派' : '') : String(r[c[0]]));
        return U.el('td', { text: v });
      })));
    });
    table.appendChild(tb); box.appendChild(table); makeSortable(table);
  }

  // ---- 到期倒數（依倒數天數分桶：已逾期／30天內／31–60／61–90／90天以上）----
  // 可切「含申請提前量」：行動期限＝到期日 − 提前量(14天)，因為申請本身要時間，到期才動就來不及。
  var DUE_LEAD_DAYS = 14;
  var _dueLeadOn = false;  // 預設不含提前量：「30 天內」就是字面上實際到期日 30 天內（2026-10-05 使用者要求）；要追申請時機再勾
  function leadToggle(onChange) {
    var wrap = U.el('label', { style: 'display:inline-flex;align-items:center;gap:6px;font-size:14px;cursor:pointer;margin:0 0 8px' });
    var chk = U.el('input', { type: 'checkbox' }); chk.checked = _dueLeadOn;
    chk.addEventListener('change', function () { _dueLeadOn = chk.checked; onChange(); });
    wrap.appendChild(chk);
    wrap.appendChild(U.el('span', { text: '含申請提前量（' + DUE_LEAD_DAYS + ' 天緩衝）——用「行動期限＝到期−' + DUE_LEAD_DAYS + '天」倒數' }));
    return wrap;
  }
  async function renderDueSoonInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    var lead = _dueLeadOn ? DUE_LEAD_DAYS : 0;
    var s;
    try { s = await jget('/api/summary?' + qd(lead ? { lead: lead } : {})); }
    catch (e) { host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無資料，請先匯入。' })); return; }
    var d = s.due_buckets || {};
    var basis = _dueLeadOn ? '行動期限（到期日 − ' + DUE_LEAD_DAYS + ' 天申請緩衝）' : '實際到期日';
    host.appendChild(U.el('p', { class: 'empty-hint', text: '依「' + basis + '」倒數分桶（未結案）；無到期日者不列。' }));
    host.appendChild(leadToggle(function () { renderDueSoonInto(host); }));
    var pm = function (extra) { var p = Object.assign({}, extra); if (lead) p.lead = lead; return p; };
    // 累計三顆：30／60／90 天內（從今天起算，不含已逾期）。下面的分段頁籤是互斥的(31–60 不含 30 內)，這三顆才是「N 天內全部」
    var cum = [[30, d.d30 || 0], [60, (d.d30 || 0) + (d.d31_60 || 0)], [90, (d.d30 || 0) + (d.d31_60 || 0) + (d.d61_90 || 0)]];
    var cumRow = U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:4px 0 14px' },
      [U.el('span', { style: 'font-weight:600', text: '累計（今天起，不含已逾期）：' })]);
    cum.forEach(function (c) {
      var b = U.el('button', { class: 'btn btn-primary', text: c[0] + ' 天內（' + c[1] + '）', style: 'min-width:130px' });
      if (!c[1]) b.disabled = true;
      b.addEventListener('click', function () {
        openFindings(c[0] + ' 天內到期（' + (_dueLeadOn ? '依行動期限' : '依實際到期日') + '，累計）', pm({ due_min: '0', due_max: String(c[0]) }));
      });
      cumRow.appendChild(b);
    });
    host.appendChild(cumRow);
    // 長條圖：各到期桶數量一眼看出近期壓力（紅＝已逾期），點長條下鑽該桶明細。
    var bparam = { overdue: { due_max: '-1' }, d30: { due_min: '0', due_max: '30' },
      d31_60: { due_min: '31', due_max: '60' }, d61_90: { due_min: '61', due_max: '90' }, d90plus: { due_min: '91' } };
    var blabel = { overdue: _dueLeadOn ? '已過行動期限' : '已逾期', d30: '30 天內', d31_60: '31–60 天', d61_90: '61–90 天', d90plus: '90 天以上' };
    hbarChart(host, dueBucketItems(d, function (key) {
      openFindings(blabel[key] + '（到期倒數）', pm(bparam[key]));
    }));
    renderTabs(host, [
      { label: '已逾期（' + (d.overdue || 0) + '）', render: function (c) { renderActionListInto(c, _dueLeadOn ? '已過行動期限' : '已逾期', pm({ due_max: '-1' })); } },
      { label: '30天內（' + (d.d30 || 0) + '）', render: function (c) { renderActionListInto(c, '30 天內', pm({ due_min: '0', due_max: '30' })); } },
      { label: '31–60天（' + (d.d31_60 || 0) + '）', render: function (c) { renderActionListInto(c, '31–60 天', pm({ due_min: '31', due_max: '60' })); } },
      { label: '61–90天（' + (d.d61_90 || 0) + '）', render: function (c) { renderActionListInto(c, '61–90 天', pm({ due_min: '61', due_max: '90' })); } },
      { label: '90天以上（' + (d.d90plus || 0) + '）', render: function (c) { renderActionListInto(c, '90 天以上', pm({ due_min: '91' })); } },
    ], 'duesoon');
  }

  // 視覺長條排行：橫條長度＝數量、紅段＝逾期，一眼看出誰多少(直白)。rows 需含 owner/total/overdue。
  function ensureBarStyle() {
    if (document.getElementById('webext-bar-style')) return;
    var st = U.el('style', { id: 'webext-bar-style' });
    st.textContent =
      '.obar-row{display:flex;align-items:center;gap:10px;margin:5px 0}'
      + '.obar-name{width:120px;flex:0 0 auto;text-align:right;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
      + '.obar-name.clk{color:#1a7f4b;cursor:pointer}'
      + '.obar-track{position:relative;flex:1;height:24px;background:#eef3f0;border-radius:5px;overflow:hidden;min-width:60px}'
      + '.obar-fill{position:absolute;left:0;top:0;height:100%;background:#1a7f4b}'
      + '.obar-od{position:absolute;left:0;top:0;height:100%;background:#c0392b}'
      + '.obar-num{flex:0 0 auto;min-width:130px;font-weight:700}'
      + '.obar-num .od{color:#c0392b}';
    document.head.appendChild(st);
  }
  function ownerBars(host, rows, onClick) {
    ensureBarStyle();
    if (!rows || !rows.length) { host.appendChild(U.el('p', { class: 'empty-hint', text: '無未結案。' })); return; }
    var max = Math.max.apply(null, rows.map(function (r) { return r.total || 0; })) || 1;
    rows.forEach(function (r) {
      var row = U.el('div', { class: 'obar-row' });
      var named = r.owner && r.owner !== '— 未指派';
      var name = U.el('div', { class: 'obar-name' + (named && onClick ? ' clk' : ''), text: r.owner, title: r.owner });
      var track = U.el('div', { class: 'obar-track' }, [
        U.el('div', { class: 'obar-fill', style: 'width:' + Math.max(Math.round((r.total || 0) / max * 100), 2) + '%' }),
        U.el('div', { class: 'obar-od', style: 'width:' + Math.round((r.overdue || 0) / max * 100) + '%' }),
      ]);
      var num = U.el('div', { class: 'obar-num' });
      num.appendChild(U.el('span', { text: String(r.total || 0) + ' 支' }));
      if (r.overdue) num.appendChild(U.el('span', { class: 'od', text: '（逾期 ' + r.overdue + '）' }));
      row.appendChild(name); row.appendChild(track); row.appendChild(num);
      if (named && onClick) { name.addEventListener('click', function () { onClick(r); }); track.style.cursor = 'pointer'; track.addEventListener('click', function () { onClick(r); }); }
      host.appendChild(row);
    });
  }

  // ===== 圖表元件（純 CSS/conic-gradient，穩健、可列印、重繪不漏）=====
  // 顏色表：嚴重度／到期倒數桶／處置階段（與系統既有色系一致）
  var SEV_COLOR = { Critical: '#b71c1c', High: '#e64a19', Medium: '#f9a825', Low: '#43a047', Unknown: '#90a4ae' };
  var DUE_COLOR = { overdue: '#c0392b', d30: '#e64a19', d31_60: '#f9a825', d61_90: '#7cb342', d90plus: '#90a4ae' };
  function ensureChartStyle() {
    if (document.getElementById('webext-chart-style')) return;
    var st = U.el('style', { id: 'webext-chart-style' });
    st.textContent =
      '.wx-chart{display:flex;align-items:center;gap:22px;flex-wrap:wrap;margin:8px 0 18px}'
      + '.wx-donut{width:150px;height:150px;border-radius:50%;flex:0 0 auto;position:relative}'
      + '.wx-donut::after{content:"";position:absolute;inset:30%;background:#fff;border-radius:50%}'
      + '.wx-donut .wx-mid{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;z-index:1;pointer-events:none}'
      + '.wx-donut .wx-mid b{font-size:26px;line-height:1;color:#1a1a1a}'
      + '.wx-donut .wx-mid span{font-size:12px;color:#777}'
      + '.wx-legend{display:flex;flex-direction:column;gap:5px;font-size:14px}'
      + '.wx-leg{display:flex;align-items:center;gap:8px;cursor:default}'
      + '.wx-leg.clk{cursor:pointer}.wx-leg.clk:hover{text-decoration:underline}'
      + '.wx-sw{width:14px;height:14px;border-radius:3px;flex:0 0 auto;display:inline-block}'
      + '.wx-leg .n{color:#777;margin-left:2px}'
      // 緊湊 KPI 卡片格（用格線：各組同寬、欄位對齊）
      + '.wx-kpi-grp{margin:12px 0 5px;font-size:13px;font-weight:700;color:#555;border-left:3px solid #1a7f4b;padding-left:7px}'
      + '.wx-kpi-row{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}'
      + '.wx-kpi{background:#f6f8f7;border:1px solid #e3e6ea;border-radius:8px;padding:7px 8px;text-align:center}'
      + '.wx-kpi .v{font-size:21px;font-weight:700;line-height:1.1;color:#1a1a1a}'
      + '.wx-kpi .v.danger{color:#c0392b}'
      + '.wx-kpi .l{font-size:12.5px;color:#55625c;margin-top:3px;line-height:1.3}'   // V3.001（U8）：最小 12px
      + '.wx-kpi.clk{cursor:pointer}.wx-kpi.clk .v{color:#1a7f4b}.wx-kpi.clk:hover{border-color:#1a7f4b;background:#eef5f1}'
      + '.wx-kpi.clk.danger .v{color:#c0392b}'
      // 白話總結句
      + '.wx-summary{background:#f0f6f3;border:1px solid #cfe3d8;border-radius:10px;padding:12px 16px;font-size:16px;line-height:1.9;margin:4px 0 12px}'
      + '.wx-summary .wx-hot{font-size:1.2em;color:#1a7f4b;padding:0 1px}'
      + '.wx-summary .wx-hot.danger{color:#c0392b}'
      + '.wx-summary .wx-hot.clk{cursor:pointer;text-decoration:underline dotted}'
      // 堆疊比例條（把母體關係用看的講清楚）
      + '.wx-sbar-wrap{margin:8px 0 14px}'
      + '.wx-sbar-head{display:flex;justify-content:space-between;align-items:baseline;font-size:13px;color:#555;font-weight:700;margin-bottom:4px}'
      + '.wx-sbar{display:flex;height:30px;border-radius:6px;overflow:hidden;background:#eef3f0}'
      + '.wx-sseg{display:flex;align-items:center;justify-content:center;color:#fff;font-size:13px;font-weight:700;white-space:nowrap;min-width:2px;overflow:hidden}'
      + '.wx-sseg.clk{cursor:pointer}.wx-sseg.clk:hover{filter:brightness(1.08)}'
      + '.wx-sbar-legend{display:flex;gap:16px;margin-top:5px;font-size:13px;flex-wrap:wrap;color:#444}'
      + '@media print{.wx-donut,.wx-sseg{-webkit-print-color-adjust:exact;print-color-adjust:exact}}';
    document.head.appendChild(st);
  }
  // 甜甜圈：items=[{label,value,color,onClick?}]；中心顯示總數。總數 0 時顯示灰圈。
  function donutChart(host, items, centerLabel) {
    ensureChartStyle();
    var total = items.reduce(function (s, i) { return s + (i.value || 0); }, 0);
    var wrap = U.el('div', { class: 'wx-chart' });
    var stops = [], acc = 0;
    items.forEach(function (it) {
      if (!it.value) return;
      var frac = total ? it.value / total * 100 : 0;
      stops.push(it.color + ' ' + acc.toFixed(3) + '% ' + (acc + frac).toFixed(3) + '%');
      acc += frac;
    });
    var bg = stops.length ? 'conic-gradient(' + stops.join(',') + ')' : '#eef3f0';
    var donut = U.el('div', { class: 'wx-donut', style: 'background:' + bg });
    donut.appendChild(U.el('div', { class: 'wx-mid' }, [
      U.el('b', { text: String(total) }), U.el('span', { text: centerLabel || '總數' }),
    ]));
    wrap.appendChild(donut);
    var legend = U.el('div', { class: 'wx-legend' });
    items.forEach(function (it) {
      var pct = total ? Math.round((it.value || 0) / total * 100) : 0;
      var row = U.el('div', { class: 'wx-leg' + (it.onClick && it.value ? ' clk' : '') }, [
        U.el('span', { class: 'wx-sw', style: 'background:' + it.color }),
        U.el('span', { text: it.label }),
        U.el('span', { class: 'n', text: '　' + (it.value || 0) + '（' + pct + '%）' }),
      ]);
      if (it.onClick && it.value) row.addEventListener('click', it.onClick);
      legend.appendChild(row);
    });
    wrap.appendChild(legend);
    host.appendChild(wrap);
  }
  // 彩色水平長條：items=[{label,value,color,onClick?}]；長度＝數量占最大值比例。
  function hbarChart(host, items) {
    ensureBarStyle();
    var max = Math.max.apply(null, items.map(function (i) { return i.value || 0; })) || 1;
    var box = U.el('div', { style: 'margin:6px 0 16px' });
    items.forEach(function (it) {
      var row = U.el('div', { class: 'obar-row' });
      var name = U.el('div', { class: 'obar-name' + (it.onClick && it.value ? ' clk' : ''), text: it.label, title: it.label });
      var fill = U.el('div', { class: 'obar-fill', style: 'width:' + Math.max(Math.round((it.value || 0) / max * 100), it.value ? 2 : 0) + '%' + (it.color ? ';background:' + it.color : '') });
      var track = U.el('div', { class: 'obar-track' }, [fill]);
      var num = U.el('div', { class: 'obar-num', text: String(it.value || 0) + ' 支' });
      if (it.onClick && it.value) {
        name.addEventListener('click', it.onClick);
        track.style.cursor = 'pointer'; track.addEventListener('click', it.onClick);
      }
      row.appendChild(name); row.appendChild(track); row.appendChild(num);
      box.appendChild(row);
    });
    host.appendChild(box);
  }
  // 由 due_buckets 物件組出到期倒數的長條 items（含下鑽），basisLead 決定下鑽是否帶提前量。
  function dueBucketItems(d, onBucket) {
    d = d || {};
    return [
      { label: '已逾期', value: d.overdue || 0, color: DUE_COLOR.overdue, key: 'overdue' },
      { label: '30 天內', value: d.d30 || 0, color: DUE_COLOR.d30, key: 'd30' },
      { label: '31–60 天', value: d.d31_60 || 0, color: DUE_COLOR.d31_60, key: 'd31_60' },
      { label: '61–90 天', value: d.d61_90 || 0, color: DUE_COLOR.d61_90, key: 'd61_90' },
      { label: '90 天以上', value: d.d90plus || 0, color: DUE_COLOR.d90plus, key: 'd90plus' },
    ].map(function (it) { if (onBucket) it.onClick = function () { onBucket(it.key, it.label); }; return it; });
  }
  // 內嵌 SVG 折線圖：labels=X 軸字串；lines=[{name,color,values[]}]。可列印、無外部庫。
  // 1 點時只畫點；2 點以上連線。數字直接標在點上(主管一眼看走勢)。
  function svgLineChart(host, labels, lines, title) {
    ensureChartStyle();
    if (title) host.appendChild(U.el('div', { class: 'panel-head' }, [U.el('h3', { text: title })]));
    var n = labels.length;
    var W = 640, H = 190, padL = 44, padR = 14, padT = 16, padB = 34;
    var plotW = W - padL - padR, plotH = H - padT - padB;
    var maxV = 1; lines.forEach(function (ln) { ln.values.forEach(function (v) { if (v > maxV) maxV = v; }); });
    function xFor(i) { return n <= 1 ? padL + plotW / 2 : padL + i * plotW / (n - 1); }
    function yFor(v) { return padT + (1 - v / maxV) * plotH; }
    var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]; }); };
    var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" style="max-width:680px;height:auto;font-family:inherit" xmlns="http://www.w3.org/2000/svg">';
    svg += '<line x1="' + padL + '" y1="' + yFor(0) + '" x2="' + (W - padR) + '" y2="' + yFor(0) + '" stroke="#e3e6ea"/>';
    svg += '<line x1="' + padL + '" y1="' + yFor(maxV) + '" x2="' + (W - padR) + '" y2="' + yFor(maxV) + '" stroke="#eef3f0"/>';
    svg += '<text x="' + (padL - 6) + '" y="' + (yFor(maxV) + 4) + '" text-anchor="end" font-size="11" fill="#999">' + maxV + '</text>';
    svg += '<text x="' + (padL - 6) + '" y="' + (yFor(0) + 4) + '" text-anchor="end" font-size="11" fill="#999">0</text>';
    labels.forEach(function (lb, i) { svg += '<text x="' + xFor(i) + '" y="' + (H - 12) + '" text-anchor="middle" font-size="11" fill="#777">' + esc(lb) + '</text>'; });
    lines.forEach(function (ln) {
      if (n >= 2) { var pts = ln.values.map(function (v, i) { return xFor(i) + ',' + yFor(v); }).join(' '); svg += '<polyline fill="none" stroke="' + ln.color + '" stroke-width="2.5" points="' + pts + '"/>'; }
      ln.values.forEach(function (v, i) {
        svg += '<circle cx="' + xFor(i) + '" cy="' + yFor(v) + '" r="3.5" fill="' + ln.color + '"/>';
        svg += '<text x="' + xFor(i) + '" y="' + (yFor(v) - 7) + '" text-anchor="middle" font-size="11" font-weight="700" fill="' + ln.color + '">' + v + '</text>';
      });
    });
    svg += '</svg>';
    var box = U.el('div', { style: 'margin:6px 0 8px' }); box.innerHTML = svg; host.appendChild(box);
    var lg = U.el('div', { class: 'wx-legend', style: 'flex-direction:row;gap:16px;margin-bottom:12px' });
    lines.forEach(function (ln) { lg.appendChild(U.el('div', { class: 'wx-leg' }, [U.el('span', { class: 'wx-sw', style: 'background:' + ln.color }), U.el('span', { text: ln.name })])); });
    host.appendChild(lg);
  }

  // 堆疊比例條：把「母體＝子項相加」用一條 bar 的分段畫出來，避免被誤加到別的母體。
  // segments=[{label,value,color,onClick?}]；寬度∝value；段夠寬就寫「標籤 值」，窄就只寫值。
  function stackedBar(host, title, total, segments) {
    ensureChartStyle();
    var wrap = U.el('div', { class: 'wx-sbar-wrap' });
    wrap.appendChild(U.el('div', { class: 'wx-sbar-head' }, [
      U.el('span', { text: title }), U.el('b', { text: String(total) }),
    ]));
    var sum = segments.reduce(function (s, x) { return s + (x.value || 0); }, 0) || 1;
    var bar = U.el('div', { class: 'wx-sbar' });
    segments.forEach(function (sg) {
      var w = (sg.value || 0) / sum * 100;
      var seg = U.el('div', { class: 'wx-sseg' + (sg.onClick && sg.value ? ' clk' : ''),
        style: 'width:' + w + '%;background:' + sg.color, title: sg.label + '：' + (sg.value || 0) });
      if (sg.value) seg.appendChild(U.el('span', { text: w >= 14 ? (sg.label.split('（')[0] + ' ' + sg.value) : String(sg.value) }));
      if (sg.onClick && sg.value) seg.addEventListener('click', sg.onClick);
      bar.appendChild(seg);
    });
    wrap.appendChild(bar);
    var lg = U.el('div', { class: 'wx-sbar-legend' });
    segments.forEach(function (sg) {
      lg.appendChild(U.el('span', { class: 'wx-leg' + (sg.onClick && sg.value ? ' clk' : '') }, [
        U.el('span', { class: 'wx-sw', style: 'background:' + sg.color }),
        U.el('span', { text: sg.label + ' ' + (sg.value || 0) }),
      ]));
    });
    wrap.appendChild(lg);
    host.appendChild(wrap);
  }

  // 由 severity 物件組出嚴重度圓餅 items（含下鑽）
  function severityItems(sev, onSev) {
    sev = sev || {};
    return ['Critical', 'High', 'Medium', 'Low'].map(function (k) {
      var it = { label: k, value: sev[k] || 0, color: SEV_COLOR[k] };
      if (onSev) it.onClick = function () { onSev(k); };
      return it;
    }).filter(function (it) { return it.value > 0; });
  }

  // 到期範圍膠囊頁籤：統一用「到期倒數」那款綠色 pill 風格(取代下拉)。onPick(value)；value ''＝全部。
  var RANGE_OPTS = [['14', '14 天內'], ['30', '30 天內'], ['60', '60 天內'], ['90', '90 天內'], ['', '全部']];
  function rangePills(current, onPick) {
    var nav = U.el('nav', { class: 'subtabs', style: 'margin:4px 0 12px' });
    var btns = [];
    RANGE_OPTS.forEach(function (o) {
      var b = U.el('button', { class: 'subtab-btn' + (o[0] === current ? ' active' : ''), text: o[1] });
      b.addEventListener('click', function () {
        btns.forEach(function (x) { x.classList.remove('active'); });
        b.classList.add('active');
        onPick(o[0]);
      });
      btns.push(b); nav.appendChild(b);
    });
    return nav;
  }

  // ---- 負責人追蹤（主管角度：誰還有幾隻＋狀態分佈；可選到期範圍）----
  async function renderOwnerInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    host.appendChild(U.el('p', { class: 'empty-hint', text: '各負責人於所選到期範圍內的未結數（含逾期）。點負責人查看明細。' }));
    // 到期範圍：統一用膠囊頁籤(同「到期倒數」)，預設聚焦近期 90 天
    var curRange = '90';
    host.appendChild(U.el('div', {}, [U.el('label', { text: '到期範圍　', style: 'font-size:14px' }),
      rangePills(curRange, function (v) { curRange = v; draw(); })]));
    host.appendChild(leadToggle(function () { draw(); }));   // 含申請提前量開關(與到期倒數共用狀態)
    var box = U.el('div'); host.appendChild(box);
    var cols = [['owner', '負責人'], ['department', '部門'], ['total', '未結'], ['original', '原始'],
      ['extension', '首次展延'], ['exception', '例外管理'], ['rescan', '結案申請中'], ['rescan_sent', '其中已送複掃'], ['overdue', '逾期']];
    async function draw() {
      box.innerHTML = '';
      var lead = _dueLeadOn ? DUE_LEAD_DAYS : 0;
      var p = {}; if (curRange) p.due_max = curRange; if (lead) p.lead = lead;
      var rows;
      try { rows = await jget('/api/owner-summary?' + qd(p)); }
      catch (e) { box.appendChild(U.el('p', { class: 'empty-hint', text: '讀取失敗' })); return; }
      var label = curRange ? ('（' + curRange + ' 天內到期，' + rows.length + ' 人）') : ('（' + rows.length + ' 人）');
      box.appendChild(headWithExport('負責人追蹤' + label, cols, function () { return rows; }));
      if (!rows.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: curRange ? '此範圍內無未結案。' : '無未結案。' })); return; }
      // 視覺排行：橫條長度＝未結數、紅段＝逾期，一眼看出誰多少(點進去看他全部)
      var barsBox = U.el('div', { style: 'margin:4px 0 16px' }); box.appendChild(barsBox);
      ownerBars(barsBox, rows, function (r) {
        var d = { owner: r.owner }; if (curRange) d.due_max = curRange; if (lead) d.lead = lead;
        openFindings(r.owner + ' · 全部未結', d);
      });
      box.appendChild(U.el('div', { class: 'panel-head' }, [U.el('h3', { text: '明細（點數字下鑽各狀態）' })]));
      // 每個數字欄對應的下鑽條件(帶 owner＋目前到期範圍/提前量)
      var DRILL = {
        total: {}, original: { stage: '原始修補期限' }, extension: { stage: '首次展延中' },
        exception: { stage: '例外管理中' }, rescan: { progress: '等複掃' }, overdue: { band: '已逾期' },
        rescan_sent: { progress: '等複掃', _stat: 'rescansent' },
      };
      var table = U.el('table', { class: 'tracking-table' });
      table.appendChild(U.el('thead', {}, [U.el('tr', {}, cols.map(function (c) { return U.el('th', { text: c[1] }); }))]));
      var tb = U.el('tbody');
      rows.forEach(function (r) {
        var tds = cols.map(function (c) {
          var key = c[0];
          var td = U.el('td', { text: r[key] == null ? '' : String(r[key]) });
          var named = r.owner && r.owner !== '— 未指派';
          // owner 欄、以及所有數字欄(有值)都可下鑽
          if ((key === 'owner' || DRILL[key]) && named && (key === 'owner' || r[key])) {
            td.style.cursor = 'pointer'; td.style.fontWeight = '600';
            td.style.color = (key === 'overdue' && r.overdue) ? '#c0392b' : '#1a7f4b';
            td.title = '點我看明細';
            var base = Object.assign({ owner: r.owner }, DRILL[key] || {});
            if (curRange) base.due_max = curRange;
            if (lead) base.lead = lead;
            var ttl = r.owner + ' · ' + (key === 'owner' || key === 'total' ? '全部未結' : c[1]);
            td.addEventListener('click', (function (p, t) { return function () { openFindings(t, p); }; })(base, ttl));
          } else if (key === 'overdue' && r.overdue) {
            td.style.color = '#c0392b';
          }
          return td;
        });
        tb.appendChild(U.el('tr', {}, tds));
      });
      table.appendChild(tb); box.appendChild(table); makeSortable(table);
    }
    draw();
  }

  // 待辦清單的單一清單：搜尋 + 可改(負責人/預計完成日/備註) + 完整/簡易匯出
  var _TODO_COLS = [['host', '主機'], ['owner', '負責人'], ['severity', '嚴重度'], ['name', '弱點'],
    ['plugin_id', 'Plugin'], ['effective_due', '到期日'], ['overdue_days', '逾期天數'],
    ['stage', '處置階段'], ['progress', '處理進度'], ['progress_state', '對帳狀態'],
    ['department', '部門'], ['target_date', '預計完成日'], ['track_note', '追蹤備註']];
  async function renderActionListInto(container, title, params) {
    container.innerHTML = '';
    var rows;
    try { rows = await jget('/api/findings?' + qd(Object.assign({ status: '未結案' }, params || {}))); }
    catch (e) { container.appendChild(U.el('p', { class: 'empty-hint', text: '讀取失敗' })); return; }
    var shown = rows.slice();
    container.appendChild(headWithListExport(title + '（' + rows.length + '）', function () { return shown; }));
    var search = U.el('input', { type: 'search', placeholder: '搜尋：負責人／主機 IP／弱點／逾期天數…（可空格分隔多字）' });
    search.style.cssText = 'width:100%;max-width:520px;margin:2px 0 8px;padding:8px 10px;border:1px solid #cdd5dd;border-radius:8px;font-size:14px';
    container.appendChild(search);
    var box = U.el('div'); container.appendChild(box);
    function matchRow(r, terms) {
      var hay = [r.owner, r.host, r.name, r.plugin_id, r.severity, r.effective_due,
        r.target_date, cellVal(r, 'overdue_days'), r.track_note, r.department].join(' ').toLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) >= 0; });
    }
    var refresh = function () { renderActionListInto(container, title, params); };
    function draw() {
      box.innerHTML = '';
      var terms = (search.value || '').toLowerCase().split(/\s+/).filter(function (t) { return t; });
      shown = terms.length ? rows.filter(function (r) { return matchRow(r, terms); }) : rows;
      if (!shown.length) {
        box.appendChild(U.el('p', { class: 'empty-hint', text: terms.length ? '查無符合「' + search.value.trim() + '」的項目。' : '目前無項目。' }));
        return;
      }
      // 以負責人分組(主角度)：先列每位負責人幾隻，點名字展開明細
      var groups = {};
      shown.forEach(function (r) { var k = ((r.owner || '').trim()) || '— 未指派'; (groups[k] = groups[k] || []).push(r); });
      var keys = Object.keys(groups).sort(function (a, b) { return groups[b].length - groups[a].length; });
      box.appendChild(U.el('p', { class: 'empty-hint', text: '共 ' + keys.length + ' 位負責人、' + shown.length + ' 筆；點負責人展開明細。' }));
      var table = U.el('table', { class: 'tracking-table' });
      table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['負責人', '筆數', '其中逾期'].map(function (h) { return U.el('th', { text: h }); }))]));
      var tb = U.el('tbody');
      keys.forEach(function (k) {
        var grp = groups[k];
        var od = grp.filter(function (r) { return r.overdue_days != null && r.overdue_days > 0; }).length;
        var nameTd = U.el('td', { text: '▸ ' + k, style: 'font-weight:600;color:#1a7f4b;cursor:pointer' });
        var head = U.el('tr', { style: 'cursor:pointer' }, [nameTd,
          U.el('td', { text: String(grp.length) }),
          U.el('td', { text: od ? String(od) : '—', style: od ? 'color:#c0392b;font-weight:600' : '' })]);
        // 展開的明細(該負責人的清單，含 🔍/✏️)
        var inner = U.el('table', { class: 'tracking-table', style: 'margin:0' });
        var ih = _TODO_COLS.map(function (c) { return c[1]; }); ih.push('操作');
        inner.appendChild(U.el('thead', {}, [U.el('tr', {}, ih.map(function (h) { return U.el('th', { text: h }); }))]));
        var itb = U.el('tbody');
        grp.forEach(function (r) {
          var tds = _TODO_COLS.map(function (c) { return U.el('td', { text: cellVal(r, c[0]) }); });
          tds.push(opsCell(r, refresh));
          itb.appendChild(U.el('tr', {}, tds));
        });
        inner.appendChild(itb);
        var detail = U.el('tr', { class: 'hidden' }, [U.el('td', { colspan: '3', style: 'background:#f6f8f7;padding:6px' }, [inner])]);
        head.addEventListener('click', function () {
          var hid = detail.classList.toggle('hidden');
          nameTd.textContent = (hid ? '▸ ' : '▾ ') + k;
        });
        tb.appendChild(head); tb.appendChild(detail);
      });
      table.appendChild(tb); box.appendChild(table);
    }
    search.addEventListener('input', draw);
    draw();
  }

  // ---- 結案統計 ----
  async function renderCloseInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    var s;
    try { s = await jget('/api/close-stats?' + qd()); } catch (e) { host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無資料。' })); return; }
    function overviewTab(c0) {
      c0.appendChild(group('結案統計（快照比對）', [
        card(s.new_closed, '本期新結案'),
        card(s.source_confirmed, '來源（Excel）確認'),
        card(s.claimed_unconfirmed, '聲稱完成·來源未確認', true),
      ]));
      c0.appendChild(U.el('p', { class: 'empty-hint', text: '本期新結案＝上期未結、本期已結（快照比對）；聲稱完成·來源未確認＝已標記完成但來源仍未結案，需查核。' }));
    }
    function byCloserTab(c0) {
      if (!(s.by_closer && s.by_closer.length)) { c0.appendChild(U.el('p', { class: 'empty-hint', text: '本期無新結案。' })); return; }
      c0.appendChild(headWithExport('本期結案（依結案人）',
        [['name', '結案人'], ['closed', '本期結案']], function () { return s.by_closer; }));
      // 長條圖：誰本期結最多，一眼看出(由多到少)
      var sorted = s.by_closer.slice().sort(function (a, b) { return (b.closed || 0) - (a.closed || 0); });
      hbarChart(c0, sorted.map(function (r) { return { label: r.name || '（未填）', value: r.closed || 0, color: '#1a7f4b' }; }));
      var table = U.el('table', { class: 'tracking-table' });
      table.appendChild(U.el('thead', {}, [U.el('tr', {}, [U.el('th', { text: '結案人' }), U.el('th', { text: '本期結案' })])]));
      var tb = U.el('tbody');
      s.by_closer.forEach(function (r) { tb.appendChild(U.el('tr', {}, [U.el('td', { text: r.name }), U.el('td', { text: String(r.closed) })])); });
      table.appendChild(tb); c0.appendChild(table); makeSortable(table);
    }
    renderTabs(host, [
      { label: '結案總覽', render: overviewTab },
      { label: '依結案人（' + ((s.by_closer && s.by_closer.length) || 0) + '）', render: byCloserTab },
    ], 'close');
  }

  // ---- 對帳健檢（讓操作者不靠 AI 也能確認數字正確）----
  async function renderReconcileInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    var s;
    try { s = await jget('/api/reconcile?' + qd()); }
    catch (e) { host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無資料，請先匯入。' })); return; }
    var sum = null; try { sum = await jget('/api/summary?' + qd()); } catch (e) { }
    // 總覽（瀏覽器端照原始列算）vs 週報（伺服器算）：四個數字要一樣（使用者 2026-10-06：數字要對得上才有說服力）
    try {
      var rep = await jget('/api/report?' + qd());
      var st = global.App && global.App.getState && global.App.getState();
      var shs = (st && st.sheets) || [];
      var sh = curSheet(); if (sh) shs = shs.filter(function (x) { return x.name === sh; });
      if (shs.length && global.Summary && global.Summary.overall) {
        var ov = global.Summary.overall(shs, curDept() || '__all__').totals;
        [['未結案', ov.open, rep.unresolved], ['已逾期', ov.overdue, rep.overdue],
         ['近期到期（30 天內）', ov.soon, rep.soon], ['高風險未結（不含逾期、近期）', ov.high, rep.high_risk_only]].forEach(function (x) {
          var ok = x[1] === x[2];
          s.checks.push({ name: '總覽 ＝ 主管週報：' + x[0], a_label: '總覽', a: x[1], b_label: '主管週報', b: x[2], ok: ok });
          if (!ok) s.all_ok = false;
        });
      }
    } catch (e) { }
    // 大橫幅：全綠或有問題
    var banner = U.el('div', { style: 'padding:12px 16px;border-radius:8px;font-size:16px;font-weight:700;margin:4px 0 12px;'
      + (s.all_ok ? 'background:#e8f5e9;color:#1a7f4b;border:1px solid #1a7f4b' : 'background:#fdecea;color:#c0392b;border:1px solid #c0392b') },
      [U.el('span', { text: s.all_ok ? '✅ 對帳一致：各項數字相符。' : '⚠️ 發現不一致，詳見下方紅色項目。' })]);
    host.appendChild(banner);
    // 來源
    host.appendChild(U.el('p', { class: 'empty-hint', text:
      '範圍：' + s.scope + '　·　來源檔：' + (s.source_file || '（未知）') + '　·　匯入時間：' + fmtMin(s.imported_at)
      + '　·　匯入列數：' + s.import_rows + '　·　目前資料列數：' + s.latest_rows }));
    // 對帳表
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['對帳項目', '左邊', '＝?', '右邊（算式＝值）', '結果'].map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    s.checks.forEach(function (c) {
      var res = U.el('td', { text: c.ok ? '✓ 一致' : '✗ 不一致' });
      res.style.cssText = 'font-weight:700;color:' + (c.ok ? '#1a7f4b' : '#c0392b');
      tb.appendChild(U.el('tr', {}, [
        U.el('td', { text: c.name }),
        U.el('td', { text: c.a_label + '＝' + c.a }),
        U.el('td', { text: '＝' }),
        U.el('td', { text: c.b_label + '＝' + c.b }),
        res,
      ]));
    });
    table.appendChild(tb); host.appendChild(table);
    host.appendChild(U.el('p', { class: 'empty-hint', text:
      '核對方式：點數字展開清單、每列「🔍」查看原始整列；或以「完整匯出 (CSV)」與來源 Excel 逐列比對（匯入列數應等於來源資料列數）。' }));

    // 資料缺口（原在「待辦清單」，移來這裡集中「查」）：無人負責／無到期日，點數字看清單
    if (sum) {
      var g = sum.gaps || {};
      kpiCards(host, '資料缺口（應補齊；點數字看清單）', [
        { label: '無人負責', value: g.no_owner || 0, danger: (g.no_owner || 0) > 0, drill: function () { openFindings('無人負責', { no_owner: 'true' }); } },
        { label: '無到期日', value: g.no_due || 0, danger: (g.no_due || 0) > 0, drill: function () { openFindings('無到期日', { no_due: 'true' }); } },
      ]);
      if (!(g.no_owner || g.no_due)) host.appendChild(U.el('p', { class: 'empty-hint', text: '目前沒有缺口：每筆都有負責人與到期日。' }));
    }

    // 維護（需寫入權限）：清除來源已消失的追蹤紀錄（原在「送審進度」頁，移來這裡）
    if (canWrite()) {
      var m = U.el('div', { class: 'scope-info', style: 'margin-top:14px' }, [U.el('span', { text: '維護：來源已消失的追蹤紀錄可在此清除（不影響現有弱點）。' })]);
      var pb = U.el('button', { class: 'btn btn-sm', text: '清除已消失追蹤紀錄', style: 'margin-left:8px' });
      pb.addEventListener('click', function () { purgeOrphans(function () { renderReconcileInto(host); }); });
      m.firstChild.appendChild(document.createTextNode(' ')); m.firstChild.appendChild(pb);
      host.appendChild(m);
    }
  }

  // ---- D 查核（「查」：結案稽核＋對帳健檢兩分頁合一）----
  async function renderAuditInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    renderTabs(host, [
      { label: '結案稽核', render: renderCloseInto },   // 結案驗證／浮報
      { label: '對帳健檢', render: renderReconcileInto }, // 數字自我對帳＋資料缺口＋維護
    ], 'audit');
  }

  // ---- AD 登入設定（Super Admin）：所有欄位用填的、存 DB、可隨時改；含測試連線 ----
  async function openAdSettings() {
    var cfg;
    try { cfg = await jget('/api/ad-settings'); }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    var FS = 'display:block;width:100%;margin:0;padding:7px 8px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;font-family:inherit';
    // 區塊標題 + 回傳一個兩欄網格容器
    function section(title, hint) {
      box.appendChild(U.el('div', { style: 'margin:16px 0 6px;font-weight:700;font-size:15px;color:#1a7f4b;border-left:3px solid #1a7f4b;padding-left:8px' }, [U.el('span', { text: title })]));
      if (hint) box.appendChild(U.el('p', { class: 'empty-hint', style: 'margin:0 0 6px' , text: hint }));
      var g = U.el('div', { style: 'display:grid;grid-template-columns:1fr 1fr;gap:10px 16px' });
      box.appendChild(g); return g;
    }
    function fld(g, labelText, el, full) {
      var cell = U.el('div', full ? { style: 'grid-column:1 / -1' } : {});
      cell.appendChild(U.el('label', { text: labelText, style: 'display:block;margin:0 0 2px;font-weight:600;font-size:13px;color:#445' }));
      el.style.cssText = FS; cell.appendChild(el); g.appendChild(cell); return el;
    }
    // 啟用
    var enabled = U.el('input', { type: 'checkbox' }); enabled.checked = !!cfg.enabled;
    box.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin:2px 0;font-weight:600' }, [enabled, U.el('span', { text: '啟用 AD 登入（關閉＝維持目前本地／免登入）' })]));

    // ① 站點預設（可編輯，存 DB）
    var pg = section('站點預設（填一次，之後「使用站點」可選；IP 存你伺服器 DB，不進公開程式碼）');
    var presetInputs = [];
    (cfg.presets || []).forEach(function (p) {
      var ip = fld(pg, p.site + ' — LDAP IP（逗號分隔）', U.el('input', { value: (p.ips || []).join(', ') }));
      presetInputs.push({ site: p.site, el: ip });
    });

    // ② 連線
    var cg = section('連線');
    var useSel = fld(cg, '使用站點（選了帶入下面伺服器）', U.el('select'));
    useSel.appendChild(U.el('option', { value: '', text: '— 選站點 —' }));
    presetInputs.forEach(function (p) { useSel.appendChild(U.el('option', { value: p.site, text: p.site })); });
    var enc = fld(cg, '加密', U.el('select'));
    ['none', 'starttls', 'ldaps'].forEach(function (o) { enc.appendChild(U.el('option', { value: o, text: o })); }); enc.value = cfg.encryption || 'none';
    var servers = fld(cg, 'LDAP 伺服器（實際使用，逗號分隔，可手改）', U.el('input', { value: (cfg.servers || []).join(', ') }), true);
    useSel.addEventListener('change', function () {
      var p = presetInputs.filter(function (x) { return x.site === useSel.value; })[0];
      if (p && p.el.value.trim()) servers.value = p.el.value.trim();
    });

    // ③ 綁定
    var bg = section('綁定方式');
    var bindStyle = fld(bg, '方式', U.el('select'));
    [['upn', 'UPN（員編@後綴）'], ['nt', 'NT（網域\\員編）'], ['dn', 'DN 樣板']].forEach(function (o) { bindStyle.appendChild(U.el('option', { value: o[0], text: o[1] })); }); bindStyle.value = cfg.bind_style || 'upn';
    var upn = fld(bg, 'UPN 後綴（UPN 用，例 corp.example.com）', U.el('input', { value: cfg.upn_suffix || '' }));
    var ntd = fld(bg, 'NT 網域（NT 用，例 corp）', U.el('input', { value: cfg.nt_domain || '' }));

    // ④ 讀取屬性
    var ag = section('讀取屬性（綁定後向 AD 讀取）');
    var baseDn = fld(ag, '搜尋基準 base_dn', U.el('input', { value: cfg.base_dn || '' }), true);
    var nameAttr = fld(ag, '顯示名屬性（對 Excel 負責人名）', U.el('input', { value: cfg.name_attr || 'displayName' }));
    var deptAttr = fld(ag, '部門屬性', U.el('input', { value: cfg.dept_attr || 'department' }));
    var loginAttr = fld(ag, '員編比對屬性（搜尋用）', U.el('input', { value: cfg.login_attr || 'sAMAccountName' }));
    var empAttr = fld(ag, '員編屬性（AD 登入時寫進員工名錄；讀不到就不寫，「測試連線」會顯示讀到的員編）', U.el('input', { value: cfg.emp_attr || 'employeeID' }));

    // ⑤ 權限 / 對照
    var sg = section('權限與對照');
    var supers = fld(sg, 'Super Admin 員編（逗號分隔）', U.el('input', { value: (cfg.super_admins || []).join(', ') }), true);
    var empmap = fld(sg, '員編↔負責人名 對照（顯示名對不上時補；每行一筆 員編=負責人名）', U.el('textarea', { rows: '3' }), true);
    empmap.value = Object.keys(cfg.emp_to_owner || {}).map(function (k) { return k + '=' + cfg.emp_to_owner[k]; }).join('\n');

    function collect() {
      var m = {}; empmap.value.split(/\n/).forEach(function (l) { var i = l.indexOf('='); if (i > 0) { var k = l.slice(0, i).trim(), v = l.slice(i + 1).trim(); if (k) m[k] = v; } });
      return { enabled: enabled.checked, servers: servers.value.split(/[,\s]+/).filter(Boolean),
        encryption: enc.value, bind_style: bindStyle.value, upn_suffix: upn.value.trim(), nt_domain: ntd.value.trim(),
        base_dn: baseDn.value.trim(), name_attr: nameAttr.value.trim(), dept_attr: deptAttr.value.trim(), login_attr: loginAttr.value.trim(), emp_attr: empAttr.value.trim(),
        super_admins: supers.value.split(/[,\s]+/).filter(Boolean), emp_to_owner: m,
        presets: presetInputs.map(function (p) { return { site: p.site, ips: p.el.value.split(/[,\s]+/).filter(Boolean) }; }) };
    }

    // ⑥ 測試連線
    var tg = section('測試連線（不會儲存密碼；先測成功再啟用）');
    var tLogin = fld(tg, '員編', U.el('input', { placeholder: '員編' }));
    var tPw = fld(tg, '密碼', U.el('input', { type: 'password', placeholder: '只用於測試' }));
    var tBtn = U.el('button', { class: 'btn btn-secondary', text: '測試連線' });
    var tOut = U.el('span', { style: 'margin-left:10px;font-size:13px' });
    tBtn.addEventListener('click', async function () {
      tOut.textContent = '測試中…'; tOut.style.color = '#666';
      try {
        var r = await (await fetch('/api/ad-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ login: tLogin.value, password: tPw.value, config: collect() }) })).json();
        tOut.textContent = (r.ok ? '✅ ' : '⚠️ ') + (r.message || ''); tOut.style.color = r.ok ? '#1a7f4b' : '#c0392b';
      } catch (e) { tOut.textContent = '測試失敗'; tOut.style.color = '#c0392b'; }
    });
    box.appendChild(U.el('div', { style: 'display:flex;align-items:center;margin:8px 0' }, [tBtn, tOut]));

    var save = U.el('button', { class: 'btn btn-primary', text: '儲存設定' });
    save.addEventListener('click', async function () {
      var r = await fetch('/api/ad-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(collect()) });
      if (r.ok) { UI.toast('已儲存 AD 設定', 'success'); UI.closeModal(); } else { UI.toast('儲存失敗', 'error'); }
    });
    UI.openModal('AD 登入設定（Super Admin）', box, { footer: save, sticky: true, wide: true });
  }

  // ---- 匯入 AD 名單（V2.111，Super Admin）：負責人從沒登入也收得到催辦信 ----
  // 原則：寄錯人比沒寄到更糟。先預覽（不寫入）→ 看過再「確認套用」。
  // 瀏覽器解析 AD 匯出檔，只送 7 欄；電話／分機不送（後端也拒收）
  var AD_COLS = ['employeeID', 'SamAccountName', 'DisplayName', 'mail', 'department', 'manager', 'Enabled'];
  var AD_REQ = ['employeeID', 'DisplayName', 'mail', 'Enabled'];
  function adDecode(buf) {
    var text;
    try { text = new TextDecoder('utf-8', { fatal: true }).decode(buf); }
    catch (e) {
      try { text = new TextDecoder('big5', { fatal: true }).decode(buf); }   // Excel 另存的 Big5 CSV
      catch (e2) { throw new Error('檔案編碼無法辨識（不是 UTF-8 也不是 Big5），請另存成 UTF-8 CSV 或 xlsx'); }
    }
    if (text.indexOf('�') >= 0) throw new Error('檔案含無法辨識的字元（亂碼），請另存成 UTF-8 CSV 或 xlsx');
    return text.replace(/^﻿/, '');
  }
  async function readAdFile(file) {
    var buf = await file.arrayBuffer();
    var wb, isCsv = /\.(csv|txt)$/i.test(file.name);
    if (isCsv) wb = XLSX.read(adDecode(buf), { type: 'string', raw: true });   // raw：員編維持文字（保留開頭 0）
    else wb = XLSX.read(buf, { type: 'array' });
    var sheet = wb.SheetNames[0];
    var ws = wb.Sheets[sheet];
    var mat = XLSX.utils.sheet_to_json(ws, { header: 1, defval: '', raw: false, blankrows: false });
    var hi = -1, idx = {}, headers = [];
    for (var i = 0; i < Math.min(mat.length, 20) && hi < 0; i++) {
      var hs = (mat[i] || []).map(function (h) { return String(h).replace(/^﻿/, '').trim(); });
      var low = hs.map(function (h) { return h.toLowerCase(); });
      if (low.indexOf('displayname') >= 0 && low.indexOf('mail') >= 0) {
        hi = i; headers = hs.filter(Boolean);
        var seen = {};
        low.forEach(function (h, ci) {
          if (!h) return;
          if (seen[h]) throw new Error('標題列有重複欄位：' + hs[ci]);
          seen[h] = 1; idx[h] = ci;
        });
      }
    }
    if (hi < 0) throw new Error('找不到標題列（需要 DisplayName、mail 欄）');
    var miss = AD_REQ.filter(function (c) { return idx[c.toLowerCase()] == null; });
    if (miss.length) throw new Error('缺少必要欄位：' + miss.join('、'));
    var eci = idx.employeeid;
    var range = XLSX.utils.decode_range(ws['!ref']);
    var rows = [];
    mat.slice(hi + 1).forEach(function (r, k) {
      var o = { row_no: hi + k + 2 }, any = false;
      AD_COLS.forEach(function (c) {
        var ci = idx[c.toLowerCase()];
        var v = ci == null ? '' : String(r[ci] == null ? '' : r[ci]).trim();
        o[c] = v; if (v) any = true;
      });
      if (!isCsv && eci != null) {   // xlsx 數字格式的員編：送數字，後端標「員編格式需為文字」（不猜補 0）
        var cell = ws[XLSX.utils.encode_cell({ r: range.s.r + hi + 1 + k, c: range.s.c + eci })];
        if (cell && cell.t === 'n') o.employeeID = cell.v;
      }
      if (any) rows.push(o);
    });
    return { rows: rows, sheet: sheet, columns: headers.filter(function (h) { return AD_COLS.some(function (c) { return c.toLowerCase() === h.toLowerCase(); }); }) };
  }

  function adPost(body) {
    return fetch('/api/users/ad-import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { var e = new Error(typeof j.detail === 'string' ? j.detail : ('HTTP ' + r.status)); e.status = r.status; throw e; }
        return j;
      }); });
  }

  var _adReadVer = 0;
  function openAdImport() {
    var fb = U.el('div', { style: 'text-align:left;line-height:1.7' });
    fb.appendChild(U.el('p', { text: '上傳 AD 匯出檔（.csv 或 .xlsx）。先「預覽」看會改哪些信箱、誰的收件人會變，確認後再「確認套用」。' }));
    fb.appendChild(U.el('p', { class: 'empty-hint', text: '只送 員編、帳號、顯示名、信箱、部門、主管、啟用 7 欄；電話／分機不送、不存。同名（含已停用的同名者）一律要你確認；AD 部門跟弱點部門對不上的也要你確認；只有 AD 明確停用的人才清掉自動帶入的信箱；手填的信箱不動。' }));
    var fi = U.el('input', { type: 'file', accept: '.csv,.txt,.xlsx,.xls' });
    var info = U.el('p', { style: 'font-weight:600' });
    fb.appendChild(fi); fb.appendChild(info);
    var go = U.el('button', { class: 'btn btn-primary', text: '預覽（不寫入）' }); go.disabled = true;
    var cur = null;   // {ver, name, parsed}：檔名與解析結果綁在一起，只認最後一次選的檔
    fi.addEventListener('change', async function () {
      var ver = ++_adReadVer;
      cur = null; go.disabled = true; info.textContent = '';
      var f = fi.files && fi.files[0]; if (!f) return;
      info.style.color = ''; info.textContent = '讀取中…';
      try {
        var parsed = await readAdFile(f);
        if (ver !== _adReadVer) return;   // 期間又換了檔：丟掉舊結果
        cur = { ver: ver, name: f.name, parsed: parsed, mtime: f.lastModified ? new Date(f.lastModified).toISOString() : null };
        info.style.color = '#1a7f4b';
        info.textContent = '檔案「' + f.name + '」工作表「' + parsed.sheet + '」：讀到 ' + parsed.rows.length + ' 列，按「預覽」。';
        go.disabled = !parsed.rows.length;
      } catch (e) { if (ver === _adReadVer) { info.style.color = '#c0392b'; info.textContent = '✗ ' + (e.message || e); } }
    });
    go.addEventListener('click', async function () {
      var c = cur; if (!c || c.ver !== _adReadVer) return;
      go.disabled = true; go.textContent = '計算中…';
      var body = { file_name: c.name, sheet: c.parsed.sheet, columns: c.parsed.columns, rows: c.parsed.rows, apply: false, file_time: c.mtime };
      try {
        var pv = await adPost(body);
        UI.closeModal();
        showAdReport(pv, { preview: true, body: body });
      } catch (e) { UI.toast('預覽失敗：' + (e.message || e), 'error'); go.disabled = false; go.textContent = '預覽（不寫入）'; }
    });
    UI.openModal('匯入 AD 名單', fb, { footer: go, stack: true, sticky: true });
  }

  async function openAdReportLast() {
    try {
      var d = await jget('/api/users/ad-import/last');
      if (!d.report) { UI.toast('還沒匯入過 AD 名單', 'info'); return; }
      showAdReport(d.report, { history: d.history || [] });
    } catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); }
  }

  // 預覽／結果：數字可點、表格可排序、每列有項次
  function showAdReport(rep, opt) {
    opt = opt || {};
    var preview = !!opt.preview;
    var box = U.el('div', { style: 'text-align:left' });
    var ct = rep.counts || {};
    var L = function (k) { return rep[k] || []; };
    var matched = L('matched'), amb = L('ambiguous'), cf = L('conflicts'), nf = L('notfound'), ab = L('absent'), nm = L('nomail'),
      dep = L('departed'), mgr = L('managers'), refreshed = L('refreshed'), errs = L('errors'), chg = L('recipient_changes'), dmap = L('dept_map'), dsug = L('dept_suggestions'), dcol = L('dept_collisions'), wchg = L('weekly_dept_changes');
    box.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;font-weight:600;color:' + (preview ? '#b9770e' : '#1a7f4b') }, [U.el('span', { text:
      (preview ? '【預覽，尚未寫入】' : '【已套用｜第 ' + (rep.batch_id || '?') + ' 次匯入】') + '檔案：' + (rep.file || '（未記錄）') +
      (rep.sheet ? '（工作表 ' + rep.sheet + '）' : '') + '　·　' + fmtMin(rep.at) + '　·　操作者：' + (rep.by || '') })]));
    var host = U.el('div'); box.appendChild(host);
    var selectTab = function (i) { var bs = host.querySelectorAll('.subtab-btn'); if (bs[i]) bs[i].click(); };
    var mgrOk = mgr.filter(function (m) { return m.manager_email; }).length;
    var mgrTxt = function (r) { return r.manager_email ? (r.manager_name || '') + '（' + r.manager_email + '）' : (r.manager_status || '—'); };
    function pickTable(list, prefix) {
      var flat = [];
      list.forEach(function (a, ai) { (a.candidates || []).forEach(function (c, ci) { flat.push({ no: prefix + (ai + 1) + '-' + (ci + 1), a: a, c: c }); }); });
      return amTable([['項次', function (x) { return x.no; }], ['負責人', function (x) { return x.a.name; }], ['原因', function (x) { return x.a.reason || ''; }],
        ['員編', function (x) { return x.c.employee_id; }], ['AD 顯示名', function (x) { return x.c.display_name; }],
        ['AD 部門', function (x) { return x.c.department; }], ['信箱', function (x) { return x.c.mail; }], ['AD 狀態', function (x) { return x.c.status_label || ''; }],
        ['AD 主管', function (x) { return mgrTxt(x.c); }], ['目前寄給', function (x) { return x.a.note || (x.a.accounts || []).map(function (u) { return u.username + ' ' + (u.email || ''); }).join('；'); }],
        ['指定', function (x) {
          if (preview) return '套用後才能指定';
          if (x.c.pickable === false) return '不可指定';
          var b = U.el('button', { class: 'btn btn-sm btn-primary', text: '選這位' });
          b.addEventListener('click', async function () {
            if (!confirm('確定負責人「' + x.a.name + '」＝員編 ' + x.c.employee_id + '（' + x.c.department + '，' + x.c.mail + '）？\n之後再匯入只認這個員編。')) return;
            b.disabled = true;
            try {
              var r = await fetch('/api/users/ad-import/confirm', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: x.a.name, employee_id: x.c.employee_id, batch_id: rep.batch_id }) });
              var j = await r.json().catch(function () { return {}; });
              if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : ('HTTP ' + r.status));
              UI.toast('已指定「' + x.a.name + '」＝' + x.c.employee_id, 'success');
              UI.closeModal(); showAdReport(j.report, {});
            } catch (e) { UI.toast('指定失敗：' + (e.message || e), 'error'); b.disabled = false; }
          });
          return b;
        }]], flat);
    }
    var dirInfo = rep.directory || {}, toDis = dirInfo.to_disable || [];
    var T = [
      ['摘要', null], ['收件人變動', chg], ['已對上', matched], ['同名／部門待確認', amb], ['身分衝突', cf], ['查無', nf],
      ['名單缺席', ab], ['在職但無信箱', nm], ['已停用（清信箱）', dep], ['主管對應', mgr], ['資料錯誤', errs], ['部門對應', dmap], ['部門變動且有開週報', wchg], ['名錄將停用', toDis],
      ['手動新增／AD 登入名錄', (dirInfo.manual_confirmed || []).concat(dirInfo.manual_absent || [], dirInfo.login_absent || [])]];
    if (rep.role_changes) T.push(['角色暫停／恢復', rep.role_changes]);   // P21：預覽只試算，套用才真的暫停
    var tabs = T.map(function (t, ti) {
      return { label: t[1] ? t[0] + '（' + (ti === 9 ? mgrOk + '/' + mgr.length : t[1].length) + '）' : t[0], render: function (h) {
        if (ti === 0) {
          var lines = [['名單列數', rep.rows, -1], ['可用（啟用＋員編＋有效信箱＋中文名）', ct.ok || 0, -1], ['AD 已停用的列', ct.disabled || 0, -1],
            ['沒有員編的列（服務帳號）', ct.no_employee_id || 0, -1], ['在職但沒有信箱的列', ct.no_mail || 0, -1], ['顯示名不是中文名的列', ct.no_name || 0, -1],
            ['重複但內容相同（算一列）', ct.duplicate_same || 0, -1], ['最新資料的負責人', rep.owners, -1]];
          T.forEach(function (x, xi) { if (xi) lines.push([x[0], xi === 9 ? mgrOk + ' / ' + mgr.length : x[1].length, xi]); });
          lines.push(['其他帳號同步（以員編／登入帳號對）', refreshed.length, 2]);
          h.appendChild(amTable([['項次', function (l, i) { return 'S' + (i + 1); }], ['項目', function (l) { return l[0]; }],
            ['數量', function (l) { return l[2] > 0 ? amLink(l[1], function () { selectTab(l[2]); }) : l[1]; }]], lines));
          h.appendChild(U.el('p', { class: 'empty-hint', text: '前面幾列是檔案統計（不存明細）；有問題的列在「資料錯誤」。' }));
          if (amb.length || cf.length) h.appendChild(U.el('p', { style: 'color:#b9770e;font-weight:700', text: '有 ' + (amb.length + cf.length) + ' 個負責人要你確認；確認前催辦信照舊（身分衝突的轉部門窗口）。' }));
          return;
        }
        var rows = t[1];
        if (!rows.length) { h.appendChild(U.el('p', { class: 'empty-hint', text: '沒有。' })); return; }
        if (ti === 1) h.appendChild(amTable([['項次', function (r, i) { return 'C' + (i + 1); }], ['負責人', function (r) { return r.name; }],
          ['原本 To', function (r) { return r.before_to; }], ['原本主管 CC', function (r) { return r.before_cc || '—'; }],
          ['之後 To', function (r) { return r.after_to; }], ['之後主管 CC', function (r) { return r.after_cc || '—'; }],
          ['To 原因', function (r) { return r.to_why; }], ['CC 原因', function (r) { return r.cc_why; }]], rows));
        if (ti === 2) {
          h.appendChild(amTable([['項次', function (r, i) { return 'M' + (i + 1); }], ['負責人', function (r) { return r.name; }],
            ['員編', function (r) { return r.employee_id; }], ['信箱', function (r) { return r.mail; }], ['AD 部門', function (r) { return r.department; }],
            ['AD 主管', mgrTxt], ['動作', function (r) { return r.action; }], ['依據', function (r) { return r.via; }]], rows));
          if (refreshed.length) {
            h.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '其他帳號同步（' + refreshed.length + '）' })]));
            h.appendChild(amTable([['項次', function (r, i) { return 'R' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
              ['顯示名', function (r) { return r.name; }], ['員編', function (r) { return r.employee_id; }], ['信箱', function (r) { return r.mail; }],
              ['動作', function (r) { return r.action; }]], refreshed));
          }
        }
        if (ti === 3) h.appendChild(pickTable(rows, 'A'));
        if (ti === 4) { h.appendChild(U.el('p', { class: 'empty-hint', text: '系統帳號已綁的員編跟 AD 唯一同名者不同：不覆蓋，這個名字的催辦信先轉部門窗口，請指定正確的員編。' })); h.appendChild(pickTable(rows, 'X')); }
        if (ti === 5) h.appendChild(amTable([['項次', function (r, i) { return 'N' + (i + 1); }], ['負責人', function (r) { return r.name; }],
          ['原因', function (r) { return r.reason || 'AD 名單查無此名（或為群組名）'; }], ['目前寄給', function (r) { return r.note || ''; }]], rows));
        if (ti === 6) h.appendChild(amTable([['項次', function (r, i) { return 'B' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
          ['顯示名', function (r) { return r.name; }], ['員編', function (r) { return r.employee_id; }], ['目前信箱', function (r) { return r.email || '（無）'; }],
          ['說明', function (r) { return r.note; }]], rows));
        if (ti === 7) h.appendChild(amTable([['項次', function (r, i) { return 'E' + (i + 1); }], ['負責人／帳號', function (r) { return r.name || r.username; }],
          ['員編', function (r) { return r.employee_id; }], ['AD 顯示名', function (r) { return r.display_name; }], ['說明', function (r) { return r.status + (r.note ? '；' + r.note : ''); }]], rows));
        if (ti === 8) h.appendChild(amTable([['項次', function (r, i) { return 'D' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
          ['顯示名', function (r) { return r.name; }], ['員編', function (r) { return r.employee_id; }], ['原信箱', function (r) { return r.old_email || '（無）'; }],
          ['原因', function (r) { return r.reason; }], [preview ? '會清' : '已清', function (r) { return r.cleared ? '是' : '否'; }]], rows));
        if (ti === 9) h.appendChild(amTable([['項次', function (r, i) { return 'G' + (i + 1); }], ['負責人', function (r) { return r.name; }],
          ['員編', function (r) { return r.employee_id; }], ['AD 主管', function (r) { return r.manager_name || '—'; }],
          ['主管信箱', function (r) { return r.manager_email || '—'; }], ['狀態', function (r) { return r.manager_email ? '已對上' : (r.status || '') + ' → 用部門設定'; }]], rows));
        if (ti === 11) {   // V2.112：AD 部門 → Excel 部門短名
          h.appendChild(U.el('p', { class: 'empty-hint', text: 'AD 部門（去掉結尾代碼）等於或以某個 Excel 部門結尾就對應，取最長的；同長度有兩個就不對應。對到的部門只會寫進「部門空白或上次也是自動對應」的帳號，手填的不動；不會自動給部門窗口角色。' }));
          h.appendChild(amTable([['項次', function (r, i) { return 'P' + (i + 1); }], ['AD 部門（原始）', function (r) { return r.raw; }],
            ['對應到', function (r) { return r.mapped || (r.reason === '多於一個' ? '多於一個' : (r.reason || '對不到')); }],
            ['候選', function (r) { return (r.candidates || []).join('、'); }], ['筆數', function (r) { return r.count; }]], rows));
          if (dcol.length) {
            h.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#c0392b' }, [U.el('span', { text: '多個 AD 部門對到同一個短名（這次都不寫入，' + dcol.length + '）' })]));
            h.appendChild(amTable([['項次', function (r, i) { return 'K' + (i + 1); }], ['短名', function (r) { return r.mapped; }],
              ['AD 部門', function (r) { return (r.ad_departments || []).join('、'); }]], dcol));
          }
          if (dsug.length) {
            h.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#b9770e' }, [U.el('span', { text: '建議部門（部門窗口／最高管理員，系統不自動改，' + dsug.length + '）' })]));
            h.appendChild(amTable([['項次', function (r, i) { return 'Q' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
              ['顯示名', function (r) { return r.name; }], ['目前部門', function (r) { return r.current || '（空）'; }],
              ['建議部門', function (r) { return r.suggestion; }], ['AD 部門', function (r) { return r.ad_department; }]], dsug));
          }
        }
        if (ti === 15) {
          h.appendChild(U.el('p', { class: 'empty-hint', text: '套用後會發生的事（預覽只試算，還沒改）。暫停的角色不會自動恢復，要到角色設定重新確認。' }));
          h.appendChild(amTable([['項次', function (r, i) { return 'O' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
            ['角色', function (r) { return r.role_label; }],
            ['套用後', function (r) { return { suspend: '暫停', review: '保留、請確認', restore: '恢復可用' }[r.change] || r.change; }],
            ['原因', function (r) { return r.reason; }]], rows));
        }
        if (ti === 14) {
          var mc = dirInfo.manual_confirmed || [], ma = dirInfo.manual_absent || [], la = dirInfo.login_absent || [];
          [['手動新增已由 AD 確認', mc, 'H'], ['手動新增、AD 名單查無（不自動停用）', ma, 'J'], ['AD 登入加入、AD 名單查無（不自動停用）', la, 'L']].forEach(function (sec) {
            h.appendChild(U.el('div', { style: 'margin:10px 0 4px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: sec[0] + '（' + sec[1].length + '）' })]));
            if (sec[1].length) h.appendChild(amTable([['項次', function (r, i) { return sec[2] + (i + 1); }], ['姓名', function (r) { return r.name; }],
              ['員編', function (r) { return r.employee_id; }]], sec[1]));
            else h.appendChild(U.el('p', { class: 'empty-hint', text: '沒有。' }));
          });
        }
        if (ti === 13) {
          h.appendChild(U.el('p', { class: 'empty-hint', text: '名錄裡在職、但這次檔案沒有的人（套用後標停用，不刪）。上限 ' + (dirInfo.disable_limit || 0) + ' 人；超過要勾「確認停用」才會停用。' }));
          h.appendChild(amTable([['項次', function (r, i) { return 'Y' + (i + 1); }], ['姓名', function (r) { return r.name; }],
            ['員編', function (r) { return r.employee_id; }], ['部門', function (r) { return r.department || '—'; }]], rows));
        }
        if (ti === 12) {
          h.appendChild(U.el('p', { class: 'empty-hint', text: '這些帳號有開「每週部門週報」，套用後部門會改，週報內容會跟著換成新部門。' }));
          h.appendChild(amTable([['項次', function (r, i) { return 'W' + (i + 1); }], ['登入帳號', function (r) { return r.username; }],
            ['顯示名', function (r) { return r.name; }], ['原部門', function (r) { return r.before || '（空）'; }], ['新部門', function (r) { return r.after || '（空）'; }]], rows));
        }
        if (ti === 10) h.appendChild(amTable([['項次', function (r, i) { return 'Z' + (i + 1); }], ['檔案列號', function (r) { return r.row_no; }],
          ['員編', function (r) { return r.employee_id; }], ['顯示名', function (r) { return r.display_name; }], ['問題', function (r) { return r.error; }]], rows));
      } };
    });
    renderTabs(host, tabs, null);
    if ((opt.history || []).length > 1) box.appendChild(U.el('p', { class: 'empty-hint', text: '最近匯入：' + opt.history.slice().reverse().map(function (x) { return '#' + x.batch_id + ' ' + fmtMin(x.at) + ' ' + (x.by || '') + ' ' + (x.file || ''); }).join('　|　') }));
    var foot = null;
    if (preview && (dirInfo.identity_conflicts || []).length) {   // 手動／登入加入的人跟 AD 名單同員編、名字不同
      var cid = U.el('input', { type: 'checkbox' }); cid.checked = !!dirInfo.identity_confirmed;
      cid.addEventListener('change', async function () {
        try {
          var nb = Object.assign({}, opt.body, { apply: false, confirm_identity: cid.checked });
          var pv2 = await adPost(nb);
          UI.closeModal(); showAdReport(pv2, { preview: true, body: nb });
        } catch (e) { UI.toast('重新預覽失敗：' + (e.message || e), 'error'); cid.checked = !cid.checked; }
      });
      box.insertBefore(U.el('div', { style: 'color:#c0392b;font-weight:700;margin:6px 0' }, [
        U.el('label', { style: 'display:flex;gap:6px;align-items:center' }, [cid, U.el('span', { text: '確認合併：以下 ' + dirInfo.identity_conflicts.length + ' 位同員編但名字不同，以 AD 名單為準' })]),
        U.el('div', { style: 'font-weight:400;font-size:13px', text: dirInfo.identity_conflicts.map(function (x, i) { return (i + 1) + '. ' + x.employee_id + '：' + x.old_name + ' → ' + x.new_name; }).join('　') })]), host);
    }
    if (preview && dirInfo.needs_confirm) {   // 將停用人數超過上限：要勾才停用（勾選會重新預覽，綁進確認碼）
      var cdis = U.el('input', { type: 'checkbox' }); cdis.checked = !!dirInfo.confirmed;
      cdis.addEventListener('change', async function () {
        try {
          var nb = Object.assign({}, opt.body, { apply: false, confirm_disable: cdis.checked });
          var pv2 = await adPost(nb);
          UI.closeModal(); showAdReport(pv2, { preview: true, body: nb });
        } catch (e) { UI.toast('重新預覽失敗：' + (e.message || e), 'error'); cdis.checked = !cdis.checked; }
      });
      box.insertBefore(U.el('label', { style: 'display:flex;gap:6px;align-items:center;color:#c0392b;font-weight:700;margin:6px 0' },
        [cdis, U.el('span', { text: '確認停用名錄裡 ' + toDis.length + ' 位這次檔案沒有的人（超過上限 ' + dirInfo.disable_limit + '，可能是部分名單）' })]), host);
    }
    if (preview) {
      foot = U.el('button', { class: 'btn btn-primary', text: '確認套用' });
      foot.addEventListener('click', async function () {
        if (!confirm('確定套用這份預覽？（收件人變動 ' + chg.length + '、清信箱 ' + dep.filter(function (d) { return d.cleared; }).length + '）')) return;
        foot.disabled = true; foot.textContent = '套用中…';
        try {
          var j = await adPost(Object.assign({}, opt.body, { apply: true, token: rep.token }));
          UI.closeModal(); UI.toast('已套用 AD 名單（第 ' + j.batch_id + ' 次）', 'success');
          showAdReport(j, {});
        } catch (e) {
          UI.toast((e.status === 409 ? '' : '套用失敗：') + (e.message || e), 'error');
          foot.disabled = false; foot.textContent = '確認套用';
        }
      });
    }
    UI.openModal(preview ? 'AD 名單匯入預覽（尚未寫入）' : 'AD 名單匯入結果', box, { wide: true, sticky: true, stack: true, footer: foot });
  }


  // ---- 群組信箱／員工名錄（V2.113，Super Admin）----
  async function openDirectoryAdmin(fromStack) {
    var d;
    try { d = await jget('/api/directory'); } catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    await ensureDir(true);
    var items = d.items || [];
    var groups = items.filter(function (x) { return x.kind === 'group'; });
    var persons = items.filter(function (x) { return x.kind === 'person'; });
    var box = U.el('div', { style: 'text-align:left' });
    var adI = U.el('button', { class: 'btn btn-primary btn-sm', text: '匯入 AD 名單' }); adI.addEventListener('click', openAdImport);
    var adR = U.el('button', { class: 'btn btn-secondary btn-sm', text: '上次 AD 名單匯入結果' }); adR.addEventListener('click', openAdReportLast);
    box.appendChild(U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap;margin:0 0 10px' }, [adI, adR]));   // V3.001（U15）
    var host = U.el('div'); box.appendChild(host);
    function groupForm(g) {
      g = g || {};
      var FS = 'display:block;width:100%;margin:4px 0 10px;padding:7px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px';
      var nm = U.el('input', { value: g.name || '', placeholder: '群組名（＝弱點的負責人欄，例：DBA、主機組）', style: FS });
      var em = U.el('input', { value: g.email || '', placeholder: '群組信箱', style: FS });
      var dc = deptChooser(g.department || ''); dc.el.style.cssText = FS;
      var en = U.el('input', { type: 'checkbox' }); en.checked = g.enabled !== false;
      var fb = U.el('div', {}, [U.el('label', { text: '群組名' }), nm, U.el('label', { text: '群組信箱' }), em,
        U.el('label', { text: '部門（選填）' }), dc.el, U.el('label', { style: 'display:flex;gap:6px;align-items:center' }, [en, U.el('span', { text: '啟用' })])]);
      var go = U.el('button', { class: 'btn btn-primary', text: '儲存' });
      go.addEventListener('click', async function () {
        var r = await fetch('/api/directory/groups', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: g.id || null, name: nm.value, email: em.value, department: dc.value() || null, enabled: en.checked }) });
        var j = await r.json().catch(function () { return {}; });
        if (!r.ok) { UI.toast(typeof j.detail === 'string' ? j.detail : '儲存失敗', 'error'); return; }
        UI.toast('已儲存群組 ' + j.name, 'success'); UI.closeModal(); UI.closeModal(); openDirectoryAdmin();
      });
      UI.openModal(g.id ? '編輯群組信箱' : '新增群組信箱', fb, { footer: go, stack: true, sticky: true });
    }
    function personForm(x) {
      x = x || {};
      var FS = 'display:block;width:100%;margin:4px 0 10px;padding:7px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px';
      var nm = U.el('input', { value: x.name || '', placeholder: '中文姓名（只填中文；外籍同仁可填純英文名，需跟 Excel 負責人完全相同）', style: FS });
      var ep = U.el('input', { value: x.employee_id || '', placeholder: '員編（英數字，不可重複；建立後不能改）', style: FS });
      if (x.id) ep.disabled = true;
      var em = U.el('input', { value: x.email || '', placeholder: '信箱（一個）', style: FS });
      var dc = deptChooser(x.department || ''); dc.el.style.cssText = FS;
      var en = U.el('input', { type: 'checkbox' }); en.checked = x.enabled !== false;
      var fb = U.el('div', {}, [U.el('p', { class: 'empty-hint', text: '新進同仁還沒出現在 AD 匯出檔時用。下次匯入 AD 名單有同員編的人，會自動改成以 AD 為準。' }),
        U.el('label', { text: '姓名' }), nm, U.el('label', { text: '員編' }), ep, U.el('label', { text: '部門' }), dc.el,
        U.el('label', { text: '信箱' }), em, U.el('label', { style: 'display:flex;gap:6px;align-items:center' }, [en, U.el('span', { text: '在職（取消＝停用）' })])]);
      var go = U.el('button', { class: 'btn btn-primary', text: '儲存' });
      go.addEventListener('click', async function () {
        var payload = { id: x.id || null, name: nm.value, employee_id: ep.value.trim(), department: dc.value(), email: em.value, enabled: en.checked };
        var r = await fetch('/api/directory/persons', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        var j = await r.json().catch(function () { return {}; });
        if (r.status === 409) {   // 既有同名在職者：講清楚影響，確認才存
          if (!confirm((j.detail || '既有同名') + '\n\n確定還是要存？')) return;
          payload.confirm_same_name = true;
          r = await fetch('/api/directory/persons', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
          j = await r.json().catch(function () { return {}; });
        }
        if (!r.ok) { UI.toast(typeof j.detail === 'string' ? j.detail : '儲存失敗', 'error'); return; }
        UI.toast('已儲存名錄人員 ' + j.name, 'success'); UI.closeModal(); UI.closeModal(); openDirectoryAdmin();
      });
      UI.openModal(x.id ? '編輯名錄人員（手動新增）' : '手動新增名錄人員', fb, { footer: go, stack: true, sticky: true });
    }
    renderTabs(host, [
      { label: '群組信箱（' + groups.length + '）', render: function (h) {
        h.appendChild(U.el('p', { class: 'empty-hint', text: '弱點的負責人是群組名（如 DBA、主機組）時，催辦信寄到這裡設定的群組信箱（找不到本人時、轉部門窗口之前）。' }));
        var add = U.el('button', { class: 'btn btn-primary btn-sm', text: '新增群組信箱' });
        add.addEventListener('click', function () { groupForm(null); });
        h.appendChild(add);
        h.appendChild(amTable([['項次', function (g, i) { return 'G' + (i + 1); }], ['群組名', function (g) { return g.name; }],
          ['信箱', function (g) { return g.email; }], ['部門', function (g) { return g.department || '—'; }],
          ['狀態', function (g) { return g.enabled ? '啟用' : '停用'; }],
          ['操作', function (g) {
            var e = U.el('button', { class: 'btn btn-sm btn-secondary', text: '編輯' }); e.addEventListener('click', function () { groupForm(g); });
            var del = U.el('button', { class: 'btn btn-sm', text: '刪除', style: 'margin-left:6px;border:1px solid #d9534f;color:#c0392b;background:#fff' });
            del.addEventListener('click', async function () {
              if (!confirm('刪除群組信箱「' + g.name + '」？負責人是這個群組名的催辦信會改轉部門窗口。')) return;
              var r = await fetch('/api/directory/groups/' + g.id, { method: 'DELETE' });
              if (!r.ok) { UI.toast('刪除失敗', 'error'); return; }
              UI.toast('已刪除', 'success'); UI.closeModal(); openDirectoryAdmin();
            });
            return U.el('span', {}, [e, del]);
          }]], groups));
      } },
      { label: '員工名錄（' + persons.length + '）', render: function (h) {
        var ds = _dirStatus || {};
        h.appendChild(U.el('p', { class: 'empty-hint', text: '由「匯入 AD 名單」確認套用時自動刷新（含停用者）；AD 登入過的人也會自動加入；不存電話／分機。負責人與部門窗口只能從這裡的人挑。'
          + (ds.last_import_at ? '　上次匯入 AD 名單：' + ds.last_import_at.replace('T', ' ') : '　尚未匯入 AD 名單') }));
        if (ds.stale_warning) h.appendChild(U.el('p', { style: 'color:#b9770e;font-weight:700', text: '⚠ ' + ds.stale_warning }));
        if (ds.login_write_failures) h.appendChild(U.el('p', { style: 'color:#c0392b;font-weight:700', text: '⚠ AD 登入寫入名錄失敗 ' + ds.login_write_failures + ' 次（最近：' + (ds.login_write_last_error || '') + '）' }));
        var conf = persons.filter(function (x) { return x.login_conflict; });
        if (conf.length) h.appendChild(U.el('p', { style: 'color:#b9770e;font-weight:700', text: '⚠ ' + conf.length + ' 位 AD 登入與名錄對不上（看「待確認」欄）' }));
        var addP = U.el('button', { class: 'btn btn-primary btn-sm', text: '手動新增名錄人員' });
        addP.addEventListener('click', function () { personForm(null); });
        h.appendChild(addP);
        h.appendChild(amTable([['項次', function (x, i) { return 'E' + (i + 1); }], ['員編', function (x) { return x.employee_id; }],
          ['姓名', function (x) { return x.name; }], ['部門', function (x) { return x.department || '—'; }], ['AD 部門', function (x) { return x.ad_department || ''; }],
          ['信箱', function (x) { return x.email || '（無）'; }], ['主管', function (x) { return x.manager_name || ''; }],
          ['狀態', function (x) { return x.enabled ? '在職' : '停用'; }],
          ['來源', function (x) { return { ad_import: 'AD 名單', ad_login: 'AD 登入', manual: '手動新增' }[x.source] || (x.source || ''); }],
          ['最近 AD 登入', function (x) { return fmtMin(x.last_seen); }],
          ['待確認', function (x) { return [x.login_conflict || '', x.same_name ? '同名在職另有 ' + x.same_name + ' 位（催辦轉窗口）' : '',
            !x.enabled && x.disabled_reason ? '停用原因：' + ({ ad_disabled: 'AD 名單停用', absent: '名單缺席', manual: '管理者停用' }[x.disabled_reason] || x.disabled_reason) : ''].filter(Boolean).join('；'); }],
          ['更新', function (x) { return fmtMin(x.updated_at); }],
          ['操作', function (x) {
            if (x.source !== 'manual') return '';
            var b = U.el('button', { class: 'btn btn-sm btn-secondary', text: '編輯' }); b.addEventListener('click', function () { personForm(x); });
            return b;
          }]], persons));
      } }], null);
    UI.openModal('群組信箱／員工名錄', box, { wide: true, sticky: true, stack: fromStack === true });
  }

  // ---- 帳號與權限（Super Admin）：指定部門窗口及其部門 ----
  async function openUserAdmin() {
    var users;
    try { users = await jget('/api/users'); }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    box.appendChild(U.el('p', { class: 'empty-hint', text: '新增：下方「新增／重設本地帳號」；修改：改該列欄位後按「儲存」；刪除：該列「刪除」。AD 員工登入一次會自動建立，可再在此調整角色/部門。信箱供一鍵發送用，可手補。' }));

    // 收件人涵蓋率：從 AD 一次撈齊所有負責人信箱（很多負責人從沒登入、沒信箱）
    var fetchOut = U.el('span', { style: 'margin-left:10px;font-size:13px' });
    var fetchBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '從 AD 補負責人信箱' });
    fetchBtn.addEventListener('click', function () {
      var fb = U.el('div');
      var li = U.el('input', { placeholder: '員編', style: 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;width:100%;margin:4px 0' });
      var pw = U.el('input', { type: 'password', placeholder: '密碼（只用於這次 AD 查詢，不儲存）', style: 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;width:100%;margin:4px 0' });
      fb.appendChild(U.el('p', { class: 'empty-hint', text: '用你的 AD 帳密綁定，依負責人顯示名向 AD 搜 mail，補進對應帳號。' }));
      fb.appendChild(li); fb.appendChild(pw);
      var go = U.el('button', { class: 'btn btn-primary', text: '開始補' });
      go.addEventListener('click', async function () {
        go.disabled = true; go.textContent = '查詢中…';
        try {
          var r = await fetch('/api/users/fetch-ad-mails', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ login: li.value, password: pw.value }) });
          var j = await r.json();
          if (!r.ok) { UI.toast(j.detail || '查詢失敗', 'error'); go.disabled = false; go.textContent = '開始補'; return; }
          UI.toast('負責人 ' + j.names + '：查到 ' + j.found + '，更新 ' + j.updated + '、新建 ' + j.created, 'success');
          UI.closeModal(); openUserAdmin();
        } catch (e) { UI.toast('查詢失敗', 'error'); go.disabled = false; go.textContent = '開始補'; }
      });
      UI.openModal('從 AD 補負責人信箱', fb, { footer: go, stack: true, sticky: true });
    });

    // 本地測試帳號：Super Admin 自建，供測試不同角色（AD 啟用時也能用；本地優先）
    function openLocalUserForm() {
      var fb = U.el('div');
      fb.appendChild(U.el('p', { class: 'empty-hint', text: '建立／重設一個本地帳號（有密碼）。同帳號再存＝更新密碼／角色。本地帳號即使啟用 AD 也能登入。' }));
      var FS = 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;width:100%;margin:4px 0';
      var un = U.el('input', { placeholder: '帳號（如 user / admin / superadmin）' }); un.style.cssText = FS;
      var pw = U.el('input', { type: 'text', placeholder: '密碼（至少 4 碼）' }); pw.style.cssText = FS;
      var dn = U.el('input', { placeholder: '顯示名（一般使用者要對應某負責人就填那個人名，如 王小明）' }); dn.style.cssText = FS;
      var dp = U.el('input', { placeholder: '部門（部門窗口要管的部門，需同 Excel 短名）' }); dp.style.cssText = FS;
      var nt = U.el('input', { placeholder: '註解（員編_姓名_部門_用途，例 01000000_某某_某部_系統代號）' }); nt.style.cssText = FS;
      var rl = U.el('select'); rl.style.cssText = FS;
      [['user', '一般'], ['dept_admin', '部門窗口'], ['super_admin', 'Super Admin']].forEach(function (o) { rl.appendChild(U.el('option', { value: o[0], text: o[1] })); });
      fb.appendChild(U.el('label', { text: '帳號', style: 'font-weight:600' })); fb.appendChild(un);
      fb.appendChild(U.el('label', { text: '密碼', style: 'font-weight:600' })); fb.appendChild(pw);
      fb.appendChild(U.el('label', { text: '角色', style: 'font-weight:600' })); fb.appendChild(rl);
      fb.appendChild(U.el('label', { text: '顯示名', style: 'font-weight:600' })); fb.appendChild(dn);
      fb.appendChild(U.el('label', { text: '部門', style: 'font-weight:600' })); fb.appendChild(dp);
      fb.appendChild(U.el('label', { text: '註解', style: 'font-weight:600' })); fb.appendChild(nt);
      var go = U.el('button', { class: 'btn btn-primary', text: '建立／重設' });
      go.addEventListener('click', async function () {
        if (!un.value.trim() || pw.value.length < 4) { UI.toast('帳號必填、密碼至少 4 碼', 'error'); return; }
        var ap = askApproval(rl.value);
        if (ap === null) return;
        try {
          var r = await fetch('/api/users/local', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ username: un.value.trim(), password: pw.value, role: rl.value, display_name: dn.value, department: dp.value, note: nt.value }, ap)) });
          var j = await r.json();
          if (!r.ok) { UI.toast(j.detail || '失敗', 'error'); return; }
          UI.toast((j.created ? '已建立 ' : '已更新 ') + j.username + '（' + rl.value + '）', 'success');
          UI.closeModal(); openUserAdmin();
        } catch (e) { UI.toast('失敗', 'error'); }
      });
      UI.openModal('新增／重設本地帳號', fb, { footer: go, stack: true, sticky: true });
    }

    var localBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '新增／重設本地帳號' });
    localBtn.addEventListener('click', openLocalUserForm);
    var seedBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '一鍵建三個測試帳號' });
    seedBtn.addEventListener('click', async function () {
      var pwd = window.prompt('設定測試帳號（superadmin / admin / user）的共同密碼。\n※已存在的帳號會「略過、不覆蓋」，只建缺的。', 'test-1234');
      if (!pwd) return;
      if (pwd.length < 4) { UI.toast('密碼至少 4 碼', 'error'); return; }
      var ap = askApproval('super_admin');
      if (ap === null) return;
      try {
        var r = await fetch('/api/users/seed-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ password: pwd }, ap)) });
        var j = await r.json();
        if (!r.ok) { UI.toast(j.detail || '失敗', 'error'); return; }
        var exists = (j.accounts || []).filter(function (a) { return a.status === 'exists'; }).map(function (a) { return a.username; });
        var msg = '新建 ' + j.created + ' 個' + (exists.length ? ('；已建立（略過）：' + exists.join('、')) : '');
        if (j.created) msg += '，密碼：' + pwd;
        UI.toast(msg, 'success');
        openUserAdmin();
      } catch (e) { UI.toast('失敗', 'error'); }
    });
    var adImpBtn = U.el('button', { class: 'btn btn-primary btn-sm', text: '匯入 AD 名單' });
    adImpBtn.addEventListener('click', openAdImport);
    var adRepBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '上次 AD 名單匯入結果' });
    adRepBtn.addEventListener('click', openAdReportLast);
    var dirBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '群組信箱／員工名錄' });
    dirBtn.addEventListener('click', function () { openDirectoryAdmin(true); });
    // V3.001（U15）：名錄／AD 匯入在「其他功能」有自己的卡片；測試帳號收進「測試工具」，正式操作不會誤按
    var testBox = U.el('details', { style: 'display:inline-block;font-size:13px;color:#667;align-self:flex-start;margin-top:4px' }, [U.el('summary', { text: '測試工具', style: 'cursor:pointer' }), seedBtn]);
    box.appendChild(U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:0 0 10px' }, [adImpBtn, adRepBtn, dirBtn, fetchBtn, localBtn, testBox, fetchOut]));

    if (!users.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: '尚無帳號（AD 登入後會自動建立）。' })); UI.openModal('帳號與權限（Super Admin）', box, { sticky: true, wide: true }); return; }
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項次', '登入帳號', '員編', '顯示名', '角色', '部門', '信箱', 'AD 名單', '註解', '啟用', '操作'].map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    users.forEach(function (u, ui) {
      var roleSel = U.el('select', {}, [['super_admin', 'Super Admin'], ['dept_admin', '部門窗口'], ['user', '一般']].map(function (o) { return U.el('option', { value: o[0], text: o[1] }); }));
      roleSel.value = u.role;
      var deptInp = U.el('input', { type: 'text', value: u.department || '', style: 'padding:5px;border:1px solid #cdd5dd;border-radius:5px;width:110px' });
      var deptSrc = U.el('div', { style: 'font-size:12px;color:#6b7a73', text: u.department ? (u.department_source === 'ad_auto' ? '自動 AD' : '手填') : '' });
      if (u.department && u.department_source !== 'manual') {   // 舊資料（來源不明）／自動：可固定為手填，之後自動流程不改
        var lockB = U.el('button', { class: 'btn btn-sm', text: '固定為手填', style: 'margin-left:4px;font-size:12px;padding:1px 6px' });
        lockB.addEventListener('click', async function () {
          var r = await fetch('/api/users/' + u.id + '/dept-lock', { method: 'POST' });
          var j = await r.json().catch(function () { return {}; });
          if (!r.ok) { UI.toast(j.detail || '失敗', 'error'); return; }
          deptSrc.textContent = '手填'; UI.toast('已固定 ' + u.username + ' 的部門為手填', 'success');
        });
        deptSrc.appendChild(lockB);
      }
      var mailInp = U.el('input', { type: 'text', value: u.email || '', placeholder: '（無）', style: 'padding:5px;border:1px solid #cdd5dd;border-radius:5px;width:160px' });
      var noteInp = U.el('input', { type: 'text', value: u.note || '', placeholder: '員編_姓名_部門_用途', style: 'padding:5px;border:1px solid #cdd5dd;border-radius:5px;width:200px' });
      var act = U.el('input', { type: 'checkbox' }); act.checked = u.is_active;
      var sv = U.el('button', { class: 'btn btn-sm btn-primary', text: '儲存' });
      sv.addEventListener('click', async function () {
        var ap = roleSel.value !== u.role ? askApproval(roleSel.value) : {};
        if (ap === null) return;
        var r = await fetch('/api/users/' + u.id + '/role', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ role: roleSel.value, department: deptInp.value, email: mailInp.value, note: noteInp.value, is_active: act.checked }, ap)) });
        var j = await r.json().catch(function () { return {}; });
        if (r.ok) u.role = roleSel.value;
        UI.toast(r.ok ? '已更新 ' + u.username : ((typeof j.detail === 'string' && j.detail) || '更新失敗'), r.ok ? 'success' : 'error');
      });
      var del = U.el('button', { class: 'btn btn-sm', text: '刪除', style: 'margin-left:6px;background:#fff;border:1px solid #d9534f;color:#c0392b' });
      del.addEventListener('click', async function () {
        if (!window.confirm('確定刪除帳號「' + u.username + (u.display_name ? '（' + u.display_name + '）' : '') + '」？\nAD 帳號刪掉後下次登入會自動重建（回預設一般角色）。\n在 AD 設定 Super Admin 清單內的帳號不能刪除，要先從清單移除。')) return;
        var r = await fetch('/api/users/' + u.id, { method: 'DELETE' });
        var j = await r.json().catch(function () { return {}; });
        if (!r.ok) { UI.toast(j.detail || '刪除失敗', 'error'); return; }
        UI.toast('已刪除 ' + u.username, 'success'); openUserAdmin();
      });
      // AD 名單（V2.111）：員編、AD 主管、信箱來源；被清掉的寫原因
      var adInfo = [u.ad_conflict ? '⚠ 身分衝突：' + u.ad_conflict : '', u.ad_bound_by ? '人工指定：' + u.ad_bound_by : '', u.manager_name ? '主管 ' + u.manager_name + (u.manager_email ? '（' + u.manager_email + '）' : '') : '',
        u.email_source === 'manual' ? '信箱手填' : (u.email_source === 'ad_import' ? '信箱來自 AD 名單' : ''), u.email_note || ''].filter(Boolean).join('；');
      tb.appendChild(U.el('tr', {}, [U.el('td', { text: String(ui + 1) }), U.el('td', { text: u.username }), U.el('td', { text: u.employee_id || '' }), U.el('td', { text: u.display_name || '' }),
        U.el('td', {}, [roleSel]), U.el('td', {}, [deptInp, deptSrc]), U.el('td', {}, [mailInp]), U.el('td', { text: adInfo, style: 'white-space:normal;font-size:12px;max-width:240px' }),
        U.el('td', {}, [noteInp]), U.el('td', {}, [act]), U.el('td', {}, [sv, del])]));
    });
    table.appendChild(tb); makeSortable(table); box.appendChild(U.el('div', { class: 'table-scroll' }, [table]));
    UI.openModal('帳號與權限（Super Admin）', box, { sticky: true, wide: true });
  }

  // ---- 角色設定（W23）：指派、撤銷、暫停後重新確認、清單匯出 ----
  var ROLE_OPTS = [['manager', '主管（看勾選的部門、唯讀）'], ['dept_admin', '部門窗口'], ['company_ro', '全公司唯讀'], ['super_admin', '弱點管理員']];

  async function roleCall(url, body) {
    var r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    var j = await r.json().catch(function () { return {}; });
    if (!r.ok) { UI.toast((typeof j.detail === 'string' && j.detail) || '失敗', 'error'); return false; }
    return true;
  }

  // 改角色時要核准單號＋原因的兩種角色；按取消回 null
  function askApproval(role) {
    if (role !== 'super_admin' && role !== 'company_ro') return {};
    var no = window.prompt('核准單號（指派這個角色必填）');
    if (!no) return null;
    var why = window.prompt('指派原因');
    if (!why) return null;
    return { approval_no: no, reason: why };
  }

  async function openRoleAdmin() {
    var data, unknown;
    try { data = await jget('/api/roles'); unknown = (await jget('/api/roles/unresolved')).items; }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    async function reopen() { await refreshMe(); renderTodo(); UI.closeModal(); openRoleAdmin(); }
    box.appendChild(unresolvedSection(unknown, reopen));
    var FS = 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px';

    var userSel = U.el('select', { style: FS }, data.users.map(function (u) {
      return U.el('option', { value: String(u.id), text: (u.name || u.username) + '（' + u.username + (u.department ? '／' + u.department : '') + '）' }); }));
    var roleSel = U.el('select', { style: FS }, ROLE_OPTS.map(function (o) { return U.el('option', { value: o[0], text: o[1] }); }));
    var checks = data.departments.map(function (d) {
      var c = U.el('input', { type: 'checkbox', value: d });
      return { input: c, node: U.el('label', { style: 'margin-right:12px;white-space:nowrap' }, [c, U.el('span', { text: ' ' + d })]) };
    });
    var deptBox = U.el('div', { style: 'max-height:120px;overflow:auto;margin:6px 0' }, checks.map(function (c) { return c.node; }));
    var noInp = U.el('input', { placeholder: '核准單號', style: FS });
    var whyInp = U.el('input', { placeholder: '原因', style: FS + ';min-width:220px' });
    function sync() {
      var role = roleSel.value;
      deptBox.style.display = (role === 'manager' || role === 'dept_admin') ? '' : 'none';
      noInp.style.display = whyInp.style.display = (role === 'super_admin' || role === 'company_ro') ? '' : 'none';
    }
    roleSel.addEventListener('change', sync);
    var add = U.el('button', { class: 'btn btn-primary btn-sm', text: '指派' });
    add.addEventListener('click', async function () {
      var deps = checks.filter(function (c) { return c.input.checked; }).map(function (c) { return c.input.value; });
      if (await roleCall('/api/roles/grant', { user_id: Number(userSel.value), role: roleSel.value, departments: deps,
        approval_no: noInp.value, reason: whyInp.value })) { UI.toast('已指派', 'success'); reopen(); }
    });
    box.appendChild(U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap;align-items:center' }, [userSel, roleSel, noInp, whyInp, add]));
    box.appendChild(deptBox);
    sync();

    var waiting = data.grants.filter(function (g) { return g.status === 'suspended' || g.review_note; });
    if (waiting.length) box.appendChild(U.el('p', { style: 'color:#b0601a;font-weight:600', text: '有 ' + waiting.length + ' 筆因名錄異動待你確認（暫停中的要按「重新確認」才恢復）' }));
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項次', '帳號', '姓名', '角色', '部門', '狀態', '核准單號／原因', '指派', '操作'].map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    data.grants.forEach(function (g, i) {
      var ops = U.el('td');
      if (g.status === 'suspended' || g.review_note) {
        var ok = U.el('button', { class: 'btn btn-sm btn-primary', text: '重新確認' });
        ok.addEventListener('click', async function () {
          var ap = askApproval(g.role); if (ap === null) return;
          if (await roleCall('/api/roles/reconfirm', Object.assign({ grant_id: g.grant_id }, ap))) reopen();
        });
        ops.appendChild(ok);
      }
      var rm = U.el('button', { class: 'btn btn-sm', text: '撤銷', style: 'margin-left:6px' });
      rm.addEventListener('click', async function () {
        if (!window.confirm('撤銷「' + (g.name || g.username) + '」的' + g.role_label + '？')) return;
        if (await roleCall('/api/roles/revoke', { user_id: g.user_id, role: g.role })) reopen();
      });
      ops.appendChild(rm);
      tb.appendChild(U.el('tr', {}, [U.el('td', { text: String(i + 1) }), U.el('td', { text: g.username }), U.el('td', { text: g.name || '' }), U.el('td', { text: g.role_label }),
        U.el('td', { text: (g.departments || []).join('、') }),
        U.el('td', { text: g.status === 'suspended' ? '暫停：' + (g.suspend_reason || '') : (g.review_note || '生效') }),
        U.el('td', { text: [g.approval_no, g.reason].filter(Boolean).join('／') }),
        U.el('td', { text: (g.granted_by || '') + ' ' + (g.granted_at || '').slice(0, 10) }), ops]));
    });
    table.appendChild(tb); makeSortable(table);
    box.appendChild(U.el('div', { class: 'table-scroll' }, [table]));

    var exp = U.el('button', { class: 'btn btn-secondary btn-sm', text: '匯出權限清單（每季覆核）' });
    exp.addEventListener('click', function () { downloadIfAlive('/api/roles/export'); });
    box.appendChild(exp);
    if (data.suggestions.length) {
      box.appendChild(U.el('details', { style: 'margin-top:10px' }, [U.el('summary', { text: '建議的主管名單（名錄裡有直屬部屬，' + data.suggestions.length + ' 位；只是建議，不會自動給權限）', style: 'cursor:pointer' }),
        U.el('ul', {}, data.suggestions.map(function (s) { return U.el('li', { text: s.name + '（' + s.employee_id + '／' + (s.department || '') + '，直屬 ' + s.reports + ' 人）' }); }))]));
    }
    if (data.mismatches.length) {
      box.appendChild(U.el('details', { style: 'margin-top:10px' }, [U.el('summary', { text: '負責人部門與弱點負責單位不一致（' + data.mismatches.length + ' 組；個人待辦歸負責人、部門報表歸負責單位）', style: 'cursor:pointer' }),
        U.el('ul', {}, data.mismatches.map(function (x) { return U.el('li', { text: x.owner + '（名錄：' + x.owner_department + '）的弱點掛在 ' + x.finding_department + '，' + x.count + ' 筆' }); }))]));
    }
    UI.openModal('角色設定', box, { sticky: true, wide: true });
  }

  // ---- Email／SMTP 設定（Super Admin）：伺服器端寄信設定，存 DB、免重部署 ----
  // ---- 承辦狀態備份／還原（Super Admin）：把一台機器上標過的狀態帶到另一台 ----
  function openCaseBackup() {
    var box = U.el('div', { style: 'text-align:left;line-height:1.7' });
    box.appendChild(U.el('p', { text: '只帶「有人動過」的承辦資料：處理進度、預計完成日、追蹤備註、改過的負責人／部門。不含 Excel 內容與附件檔。', style: 'margin:0 0 10px' }));
    box.appendChild(U.el('p', { text: '⚠ 備份檔含負責人姓名與備註，屬公司內部資料，請依公司規定保管與傳遞。', style: 'margin:0 0 14px;color:#b9770e' }));
    // 1) 下載
    var bDl = U.el('button', { class: 'btn btn-primary', text: '下載備份檔' });
    bDl.addEventListener('click', async function () {
      bDl.disabled = true; bDl.textContent = '產生中…';
      try {
        var r = await fetch('/api/cases/backup');
        if (!r.ok) throw new Error(r.status);
        var blob = await r.blob();
        var cd = r.headers.get('Content-Disposition') || '';
        var m = cd.match(/filename\*=UTF-8''([^;]+)/);
        var a = document.createElement('a'); a.href = URL.createObjectURL(blob);
        a.download = m ? decodeURIComponent(m[1]) : '承辦狀態備份.json'; a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 5000);
        UI.toast('已下載備份檔', 'success');
      } catch (e) { UI.toast('下載失敗（需 Super Admin）', 'error'); }
      bDl.disabled = false; bDl.textContent = '下載備份檔';
    });
    box.appendChild(U.el('div', { style: 'margin-bottom:18px' }, [U.el('b', { text: '① 備份：' }), bDl]));
    // 2) 還原：選檔 → 預覽 → 確認
    var fi = U.el('input', { type: 'file', accept: '.json,application/json' });
    var ow = U.el('input', { type: 'checkbox' });
    var res = U.el('div', { style: 'margin-top:10px' });
    var bApply = U.el('button', { class: 'btn btn-primary', text: '確認匯入' }); bApply.disabled = true;
    var data = null;
    async function run(apply) {
      var r = await fetch('/api/cases/restore', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ data: data, overwrite: ow.checked, apply: apply }) });
      var j = await r.json().catch(function () { return {}; });
      if (!r.ok) { res.innerHTML = ''; res.appendChild(U.el('p', { text: '✗ ' + (j.detail || ('失敗 ' + r.status)), style: 'color:#c0392b' })); bApply.disabled = true; refreshAutoMailAlert(); return; }
      res.innerHTML = '';
      if (j.backup_source_file !== j.here_source_file) {
        res.appendChild(U.el('p', { style: 'color:#b9770e', text: '⚠ 兩台的資料檔不同（備份檔：' + (j.backup_source_file || '?') + '；這台：' + (j.here_source_file || '?') + '），對不到的會比較多。' }));
      }
      var lines = [['備份檔內筆數', j.total], ['會新增（這台還沒標過）', j.new], ['兩邊一樣（不動）', j.same],
        ['跟這台現有資料衝突', j.conflict], [ow.checked ? '其中會覆蓋' : '其中保留這台現有的', ow.checked ? j.overwritten : j.skipped_conflict],
        ['這台對不到這一列（不匯入）', j.unmatched]];
      var t = U.el('table', { class: 'tracking-table', style: 'max-width:520px' });
      var tb = U.el('tbody');
      lines.forEach(function (l) { tb.appendChild(U.el('tr', {}, [U.el('td', { text: l[0], style: 'text-align:left' }), U.el('td', { text: String(l[1] || 0), style: 'font-weight:700' })])); });
      t.appendChild(tb); res.appendChild(t);
      if (j.unmatched_samples && j.unmatched_samples.length) res.appendChild(U.el('p', { style: 'font-size:13px;color:#6b7a73', text: '對不到的例子：' + j.unmatched_samples.slice(0, 8).join('、') }));
      if (j.applied) {
        res.appendChild(U.el('p', { style: 'color:#1a7f4b;font-weight:600', text: '✅ 已匯入。匯入前的資料庫已備份：' + (j.db_backup || '（非 SQLite，未備份）') }));
        bApply.disabled = true;
      } else {
        res.appendChild(U.el('p', { style: 'font-size:13px;color:#6b7a73', text: '以上是預覽，尚未寫入。確認無誤再按「確認匯入」。' }));
        bApply.disabled = !(j.new || (ow.checked && j.overwritten));
      }
    }
    fi.addEventListener('change', async function () {
      data = null; bApply.disabled = true; res.innerHTML = '';
      var f = fi.files && fi.files[0]; if (!f) return;
      try { data = JSON.parse(await f.text()); } catch (e) { res.appendChild(U.el('p', { text: '✗ 不是有效的備份檔', style: 'color:#c0392b' })); return; }
      run(false);
    });
    ow.addEventListener('change', function () { if (data) run(false); });
    bApply.addEventListener('click', function () {
      if (!data) return;
      if (!confirm('確定要把備份檔的承辦狀態匯入這台？（匯入前會自動備份資料庫）')) return;
      bApply.disabled = true; run(true);
    });
    box.appendChild(U.el('div', {}, [U.el('b', { text: '② 還原：' }), fi]));
    box.appendChild(U.el('label', { style: 'display:inline-flex;gap:6px;align-items:center;margin-top:8px;cursor:pointer' },
      [ow, U.el('span', { text: '跟這台現有資料衝突時，用備份檔覆蓋（預設保留這台的）' })]));
    box.appendChild(res);
    UI.openModal('承辦狀態備份／還原（Super Admin）', box, { footer: bApply, sticky: true, wide: true });
  }

  async function openEmailSettings() {
    var cfg;
    try { cfg = await jget('/api/email-settings'); }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    var FS = 'display:block;width:100%;margin:0;padding:7px 8px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;font-family:inherit';
    function section(title, hint) {
      box.appendChild(U.el('div', { style: 'margin:16px 0 6px;font-weight:700;font-size:15px;color:#1a7f4b;border-left:3px solid #1a7f4b;padding-left:8px' }, [U.el('span', { text: title })]));
      if (hint) box.appendChild(U.el('p', { class: 'empty-hint', style: 'margin:0 0 6px', text: hint }));
      var g = U.el('div', { style: 'display:grid;grid-template-columns:1fr 1fr;gap:10px 16px' });
      box.appendChild(g); return g;
    }
    function fld(g, labelText, el, full) {
      var cell = U.el('div', full ? { style: 'grid-column:1 / -1' } : {});
      cell.appendChild(U.el('label', { text: labelText, style: 'display:block;margin:0 0 2px;font-weight:600;font-size:13px;color:#445' }));
      el.style.cssText = FS; cell.appendChild(el); g.appendChild(cell); return el;
    }
    function chk(labelText, on) {
      var c = U.el('input', { type: 'checkbox' }); c.checked = !!on;
      box.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin:4px 0;font-weight:600' }, [c, U.el('span', { text: labelText })]));
      return c;
    }

    var enabled = chk('啟用一鍵發送（關閉＝發送鈕擋下）', cfg.enabled);

    var sg = section('SMTP relay（公司內部免認證主機；不需帳密）');
    var host = fld(sg, 'SMTP 主機', U.el('input', { value: cfg.smtp_host || '', placeholder: '例 mailrelay.公司內網' }), true);
    var port = fld(sg, '埠', U.el('input', { type: 'number', value: String(cfg.smtp_port || 25) }));
    var tls = U.el('input', { type: 'checkbox' }); tls.checked = !!cfg.use_tls;
    var tlsCell = U.el('div'); tlsCell.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin-top:22px;font-weight:600' }, [tls, U.el('span', { text: 'STARTTLS 加密（內部 relay 多免）' })])); sg.appendChild(tlsCell);

    var fg = section('寄件與內容');
    var fromDef = fld(fg, '系統預設寄件人（操作者本人無信箱時用）', U.el('input', { value: cfg.from_default || '', placeholder: 'noreply@公司' }), true);
    var subj = fld(fg, '主旨前綴', U.el('input', { value: cfg.subject_prefix || '' }));
    var copyTo = fld(fg, '系統總備份信箱（每封密件備份一份，可核對有無寄出）', U.el('input', { value: cfg.copy_to || '', placeholder: '選填，建議填一個留底信箱' }));
    var siteUrl = fld(fg, '系統網址（每週報告信裡放直達連結用）', U.el('input', { value: cfg.site_url || '', placeholder: '例 http://10.30.0.1:3100' }), true);
    var ccSelf = U.el('input', { type: 'checkbox' }); ccSelf.checked = !!cfg.cc_self;
    var ccCell = U.el('div', { style: 'grid-column:1 / -1' }); ccCell.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;font-weight:600' }, [ccSelf, U.el('span', { text: '每封副本給操作者本人（登入者才有信箱）' })])); fg.appendChild(ccCell);

    var rg = section('收件人備援');
    var incOver = U.el('input', { type: 'checkbox' }); incOver.checked = cfg.include_overdue !== false;
    var incSoon = U.el('input', { type: 'checkbox' }); incSoon.checked = !!cfg.include_soon;
    var oCell = U.el('div'); oCell.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;font-weight:600' }, [incOver, U.el('span', { text: '逾期未結' })])); rg.appendChild(oCell);
    var sCell = U.el('div'); sCell.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;font-weight:600' }, [incSoon, U.el('span', { text: '近期到期' })])); rg.appendChild(sCell);
    var soon = fld(rg, '近期到期天數門檻', U.el('input', { type: 'number', value: String(cfg.soon_days || 30) }));
    var gfb = fld(rg, '查無負責人與窗口信箱時，統一轉寄給（選填）', U.el('input', { value: cfg.global_fallback || '', placeholder: '選填' }), true);
    // V3.001（U17）：一鍵發送改用「自動寄信排程 → 催辦天數」同一套規則，這裡的納入範圍不再使用（保留值、不顯示）
    [oCell, sCell, soon.parentNode].forEach(function (el) { if (el) el.style.display = 'none'; });
    rg.appendChild(U.el('div', { style: 'grid-column:1 / -1;font-size:12.5px;color:#6b7a73' },
      [U.el('span', { text: '一鍵發送與自動催辦信用同一套規則：到期天數請到「自動寄信排程 → 催辦天數」設定。' })]));

    function collect() {
      return { enabled: enabled.checked, smtp_host: host.value.trim(), smtp_port: parseInt(port.value, 10) || 25,
        use_tls: tls.checked, from_default: fromDef.value.trim(), subject_prefix: subj.value,
        copy_to: copyTo.value.trim(), site_url: siteUrl.value.trim(),
        cc_self: ccSelf.checked, include_overdue: incOver.checked, include_soon: incSoon.checked,
        soon_days: parseInt(soon.value, 10) || 30, global_fallback: gfb.value.trim() };
    }

    var tg = section('測試寄信（確認伺服器連得上 relay；預設寄給自己）');
    var tTo = fld(tg, '收件人（留空＝寄給自己）', U.el('input', { placeholder: '可留空' }), true);
    var tBtn = U.el('button', { class: 'btn btn-secondary', text: '寄測試信' });
    var tOut = U.el('span', { style: 'margin-left:10px;font-size:13px' });
    tBtn.addEventListener('click', async function () {
      tOut.textContent = '儲存設定並寄送中…'; tOut.style.color = '#666';
      try {
        await fetch('/api/email-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(collect()) });
        var r = await (await fetch('/api/email-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ to: tTo.value.trim() || null }) })).json();
        tOut.textContent = (r.ok ? '✅ ' : '⚠️ ') + (r.message || r.detail || ''); tOut.style.color = r.ok ? '#1a7f4b' : '#c0392b';
      } catch (e) { tOut.textContent = '測試失敗'; tOut.style.color = '#c0392b'; }
    });
    box.appendChild(U.el('div', { style: 'display:flex;align-items:center;margin:8px 0' }, [tBtn, tOut]));

    var save = U.el('button', { class: 'btn btn-primary', text: '儲存設定' });
    save.addEventListener('click', async function () {
      var r = await fetch('/api/email-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(collect()) });
      if (r.ok) { UI.toast('已儲存 Email 設定', 'success'); UI.closeModal(); } else { UI.toast('儲存失敗', 'error'); }
    });
    UI.openModal('Email／SMTP 設定（Super Admin）', box, { footer: save, sticky: true, wide: true });
  }

  // ---- 一鍵發送（Super Admin／部門窗口）：伺服器端寄催辦信。先預覽計畫，確認才寄 ----
  async function openSendReminders(notice) {
    var data;
    try { data = await jget('/api/send-reminders/preview?' + qd()); }
    catch (e) {
      var st = (e && e.message || '').indexOf(' 403') >= 0;
      UI.toast(st ? '需最高權限或部門窗口才能發送' : '讀取失敗', 'error'); return;
    }
    var box = U.el('div');
    if (typeof notice === 'string') showSendError(box, notice);   // 按鈕事件也會傳參數進來，只認文字
    (data.recent_runs || []).slice(0, 3).forEach(function (r) {
      var h = mailHead(r, mailNormal(r));
      box.appendChild(U.el('div', { class: 'empty-hint', style: 'margin:2px 0;text-align:left;color:' + h.color, text: '最近寄送 ' + fmtMin(r.at) + '　' + h.text }));
    });
    var plan = data.plan || [];
    var sendable = plan.filter(function (p) { return p.mode !== 'skip'; });
    var days0 = (plan[0] && plan[0].days) || data.dunning_days;
    box.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left' }, [U.el('span', {
      text: '寄送規則（跟每週自動催辦信同一套）：' + (days0 ? days0 + ' 天內' : 'N 天內') + '到期（含已逾期）＋期限待確認；送審中（等資安處理）不催。天數在「自動寄信排程 → 催辦天數」設定。' })]));
    var nFall = plan.filter(function (p) { return p.mode === 'fallback'; }).length;
    var nSkip = plan.filter(function (p) { return p.mode === 'skip'; }).length;

    // 狀態提示：未設定／未啟用時說清楚，並擋住送出
    var blocked = !data.configured || !data.enabled;
    if (!data.configured) {
      box.appendChild(U.el('div', { class: 'scope-info', style: 'color:#c0392b' }, [U.el('span', { text: '尚未設定寄信主機。請最高管理員到「其他功能 → Email／SMTP 設定」填寫並啟用。以下僅為預覽。' })]));
    } else if (!data.enabled) {
      box.appendChild(U.el('div', { class: 'scope-info', style: 'color:#c0392b' }, [U.el('span', { text: '一鍵發送尚未啟用。請最高管理員到「Email／SMTP 設定」開啟。以下僅為預覽。' })]));
    }
    box.appendChild(U.el('p', { class: 'empty-hint', text:
      '範圍：' + (data.scope || '全部') + '　·　寄件者：' + (data['from'] || '（未設定）') +
      (data.cc_self ? '（副本給自己）' : '') }));

    if (!plan.length) {
      box.appendChild(U.el('p', { class: 'empty-hint', text: '目前無逾期／近期到期的待催辦項目。' }));
      UI.openModal('一鍵發送', box, { sticky: true, wide: true }); return;
    }

    var checks = {};
    var sampleBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '看範例信' });
    sampleBtn.addEventListener('click', async function () {
      var first = plan.filter(function (p) { return p.mode !== 'skip'; })[0] || plan[0];
      try {
        var s = await jget('/api/send-reminders/sample?' + qd({ owner: first.owner }));
        if (!s.ok) { UI.toast(s.message || '無法產生範例', 'error'); return; }
        var sb = U.el('div', {}, [
          U.el('p', { class: 'empty-hint', text: '收件人：' + (s.to || '（查無，將轉窗口／略過）') + '　·　' + s.owner }),
          U.el('div', { style: 'font-weight:700;margin:4px 0' }, [U.el('span', { text: s.subject })]),
          U.el('pre', { style: 'white-space:pre-wrap;background:#f6f8f7;padding:10px;border-radius:6px;font-family:inherit;font-size:13px', text: s.body }),
        ]);
        UI.openModal('範例信（' + s.owner + '）', sb, { stack: true, sticky: true });
      } catch (e) { UI.toast('讀取範例失敗', 'error'); }
    });
    var tools = U.el('div', { class: 'batch-tools', style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap' }, [
      U.el('span', { class: 'batch-tools-label', text: '勾選要寄的負責人（可寄 ' + sendable.length + '　轉窗口 ' + nFall + '　查無信箱 ' + nSkip + '）' }),
      U.el('button', { class: 'btn btn-secondary btn-sm', text: '全選', onclick: function () { Object.keys(checks).forEach(function (k) { checks[k].checked = true; }); } }),
      U.el('button', { class: 'btn btn-secondary btn-sm', text: '全不選', onclick: function () { Object.keys(checks).forEach(function (k) { checks[k].checked = false; }); } }),
      sampleBtn,
    ]);
    box.appendChild(tools);

    var list = U.el('div', { style: 'max-height:46vh;overflow:auto;margin-top:8px' });
    plan.forEach(function (p) {
      var row = U.el('div', { style: 'display:flex;gap:10px;align-items:center;padding:5px 2px;border-bottom:1px solid #eef2f5' });
      var label;
      if (p.mode === 'send') label = '→ ' + p.to;
      else if (p.mode === 'fallback') label = '→ 轉窗口 ' + p.to + '（查無本人信箱）';
      else label = '查無信箱，略過';
      if (p.mode !== 'skip') {
        var cb = U.el('input', { type: 'checkbox' }); cb.checked = true; checks[p.owner] = cb;
        row.appendChild(cb);
      } else {
        row.appendChild(U.el('span', { style: 'width:13px' }));
      }
      row.appendChild(U.el('span', { style: 'font-weight:600;min-width:7em', text: p.owner }));
      row.appendChild(U.el('span', { class: 'empty-hint', style: 'margin:0;min-width:4em', text: p.count + ' 筆' }));
      row.appendChild(U.el('span', { class: 'empty-hint', style: 'margin:0;color:' + (p.mode === 'skip' ? '#c0392b' : '#445'), text: label }));
      list.appendChild(row);
    });
    box.appendChild(list);
    var result = U.el('div', { style: 'margin-top:10px' });
    box.appendChild(result);

    var sending = false;
    var sendBtn = U.el('button', { class: 'btn btn-primary', text: '確認寄出' });
    if (blocked) { sendBtn.disabled = true; sendBtn.title = '需先設定並啟用寄信'; }
    var req = newMailReq(data.last_run_id);
    sendBtn.addEventListener('click', async function () {
      if (sending || blocked || req.lock) return;
      var owners = Object.keys(checks).filter(function (k) { return checks[k].checked; });
      if (!owners.length) { UI.toast('請至少勾選一位', 'error'); return; }
      if (!confirm('確認寄出催辦信給 ' + owners.length + ' 位負責人？')) return;
      var first = !req.tried; req.tried = true;
      sending = true; sendBtn.disabled = true; sendBtn.textContent = '寄送中…'; result.innerHTML = '';
      try {
        var r = await fetch('/api/send-reminders?' + qd(), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ owners: owners, department: data.scope && data.scope !== '全部' ? data.scope : null, request_id: req.id, expected_last_run_id: req.expected }) });
        var j = await r.json().catch(function (e) { if (r.ok) throw e; return {}; });
        if (!r.ok) throw mailError(r, j, '寄送失敗');
        var head = mailHead(j, '完成：寄出 ' + j.sent + '　轉窗口 ' + j.fallback + '　略過 ' + j.skipped + '　' + mailFails(j));
        result.appendChild(U.el('div', { class: 'scope-info', style: 'font-weight:600;color:' + head.color }, [U.el('span', { text: head.text + (j.replayed ? '（沒有重寄，這是同一次寄送的結果）' : '') })]));
        var active = head.state === 'sending';
        (j.details || []).forEach(function (d) {
          var sent = d.status === 'ok' || d.status === 'confirmed' || d.status === 'partial';
          var txt = d.owner + '：' + mailStatusText(d.status, active) +
            (sent ? ' → ' + d.to + (d.mode === 'fallback' ? '（轉窗口）' : '') : '') +
            (d.status === 'skip' ? '（' + (d.error || '查無信箱') + '）' : (mailNote(d) ? '　' + mailNote(d) : ''));
          result.appendChild(U.el('div', { class: 'empty-hint', style: 'margin:2px 0;color:' + (d.status === 'ok' || d.status === 'confirmed' ? '#445' : '#c0392b'), text: txt }));
        });
        mailToast(j, '已寄出 ' + j.sent + ' 封');
        warnRecordPending(j, result);
        mailAfter(req, j);
        sendBtn.disabled = !!req.lock; sendBtn.textContent = req.lock || '確認寄出';
      } catch (e) {
        if (e.code === 'stale_view') { openSendReminders(MAIL_STALE); return; }
        await mailSendFailed(req, e, first, result);
        sendBtn.disabled = !!req.lock;
        sendBtn.textContent = req.lock || (e.code === 'busy_before_send' ? '確認寄出' : '寄送失敗，請先確認寄送紀錄');
      }
      finally { sending = false; }
    });
    UI.openModal('一鍵發送（催辦信）', box, { footer: sendBtn, sticky: true, wide: true });
  }

  // ---- 我的操作紀錄（本人自查：何時申請/上傳/變更了什麼）----
  async function openMyActivity() {
    var data;
    try { data = await jget('/api/my-activity'); }
    catch (e) { UI.toast('讀取失敗', 'error'); return; }
    var box = U.el('div');
    box.appendChild(U.el('p', { class: 'empty-hint', text: '範圍：' + (data.scope || '本人') + '　·　最近 ' + (data.items || []).length + ' 筆（新到舊）。' }));
    if (!data.items || !data.items.length) {
      box.appendChild(U.el('p', { class: 'empty-hint', text: '尚無紀錄。' }));
      UI.openModal('我的操作紀錄', box, { sticky: true, wide: true }); return;
    }
    var showUser = data.scope !== '本人';
    var table = U.el('table', { class: 'tracking-table' });
    var heads = ['時間'].concat(showUser ? ['員編'] : []).concat(['動作', '對象', '內容']);
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    data.items.forEach(function (a) {
      var tds = [U.el('td', { text: fmtMin(a.at), style: 'white-space:nowrap' })];
      if (showUser) tds.push(U.el('td', { text: a.username || '' }));
      tds.push(U.el('td', { text: a.action_label || a.action }));
      tds.push(U.el('td', { text: a.target || '', style: 'white-space:normal;text-align:left' }));
      tds.push(U.el('td', { text: a.detail || '', style: 'white-space:normal;text-align:left;color:#667' }));
      tb.appendChild(U.el('tr', {}, tds));
    });
    table.appendChild(tb); makeSortable(table);
    box.appendChild(U.el('div', { class: 'table-scroll' }, [table]));
    UI.openModal('我的操作紀錄', box, { sticky: true, wide: true });
  }

  // ---- 發信紀錄（Super Admin）：逐封寄送結果 ----
  async function openMailLog() {
    var rows;
    try { rows = await jget('/api/mail-log'); }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    if (!rows.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: '尚無發信紀錄。' })); UI.openModal('發信紀錄', box, { sticky: true, wide: true }); return; }
    var table = U.el('table', { class: 'tracking-table' });
    var cols = [['sent_at', '時間'], ['sender', '操作者'], ['owner', '負責人'], ['to', '收件人'], ['mode', '方式'], ['status', '狀態'], ['count', '筆數'], ['error', '錯誤']];
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, cols.map(function (c) { return U.el('th', { text: c[1] }); }))]));
    var tb = U.el('tbody');
    var modeLabel = { send: '寄本人', fallback: '轉窗口', skip: '略過', weekly: '每週', inventory: '自動·盤點週報', dunning: '自動·到期催辦', test: '測試（改寄）', alert: '自動·失敗告警' };
    rows.forEach(function (m) {
      var tr = U.el('tr', { class: (['failed', 'uncertain', 'pending', 'sending'].indexOf(m.status) >= 0 ? 'row-overdue' : '') });
      cols.forEach(function (c) {
        var v = m[c[0]];
        if (c[0] === 'sent_at') v = fmtMin(v);
        if (c[0] === 'mode') v = modeLabel[v] || v;
        if (c[0] === 'status') v = m.status === 'sending' ? '寄送中或不確定' : mailStatusText(m.status);   // 紀錄沒有輪狀態可判斷
        var td = U.el('td', { text: v == null ? '' : String(v) });
        if (c[0] === 'error' || c[0] === 'to') { td.style.whiteSpace = 'normal'; td.style.textAlign = 'left'; }
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    table.appendChild(tb); makeSortable(table);
    box.appendChild(U.el('div', { class: 'table-scroll' }, [table]));
    UI.openModal('發信紀錄（' + rows.length + ' 筆）', box, { sticky: true, wide: true });
  }

  // ---- 每週自動寄信排程（Super Admin；2026-10-27）：設定／預覽／紀錄 三個頁籤，不做一頁到底 ----
  // 以前的「每週一 08:00 自動寄」其實沒有任何排程在跑；現在由伺服器內建排程負責，這裡是它的控制台。
  var AM_WEEKDAYS = ['週一', '週二', '週三', '週四', '週五', '週六', '週日'];
  var AM_STATUS = { sent: '本週已寄出', test: '本週已用測試模式寄出', running: '本週寄送中', missed: '本週漏寄', error: '本週寄送出錯（寄出狀況請看寄送紀錄）',
    retry: '本週寄不出，補寄截止前每 10 分鐘自動重試', interrupted: '本週寄送中斷（未自動重寄，請看發信紀錄）' };
  var AM_TRIGGER = { schedule: '排程', run_now: '立即寄出', test_run: '完整測試' };
  async function amSend(method, url, body) {
    var r;
    try { r = await fetch(url, { method: method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }); }
    catch (x) { throw new Error(MAIL_NET); }       // 沒有 status＝網路中斷
    var j = await r.json().catch(function () { if (r.ok) throw new Error(MAIL_NET); return {}; });
    if (!r.ok) throw mailError(r, j, '伺服器發生錯誤');
    return j;
  }
  function amWeekStatus(d) {
    if (d.this_week_status === 'running' && d.this_week_stale) return '本週寄送停住了（寄出狀況請看寄送紀錄）';
    return AM_STATUS[d.this_week_status] || '本週寄送狀況請看寄送紀錄';
  }
  function amEmails(text) { return String(text || '').split(/[,;\s]+/).map(function (x) { return x.trim(); }).filter(Boolean); }
  function amBadEmails(list) { return list.filter(function (x) { return !/^[^@\s,;<>"']+@[^@\s,;<>"']+\.[^@\s,;<>"']+$/.test(x); }); }
  function amTable(cols, rows, onRow) {   // cols=[[標題, fn(row)→文字或節點]]；可排序
    var t = U.el('table', { class: 'tracking-table' });
    t.appendChild(U.el('thead', {}, [U.el('tr', {}, cols.map(function (c) { return U.el('th', { text: c[0] }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (r, i) {
      var tr = U.el('tr');
      cols.forEach(function (c) {
        var v = c[1](r, i); var td = U.el('td', { style: 'white-space:normal;text-align:left' });
        if (v && v.nodeType) td.appendChild(v); else td.textContent = v == null ? '' : String(v);
        tr.appendChild(td);
      });
      if (onRow) onRow(tr, r);
      tb.appendChild(tr);
    });
    t.appendChild(tb); makeSortable(t);
    return U.el('div', { class: 'table-scroll' }, [t]);
  }
  function amLink(text, fn) {
    var a = U.el('span', { text: String(text), title: '點我看明細', style: 'color:#1a7f4b;font-weight:700;text-decoration:underline;cursor:pointer' });
    a.addEventListener('click', fn); return a;
  }

  // 自動寄信紅色橫幅（V2.109）：只給 Super Admin；本週排程沒完成、或告警信寄不出時顯示在畫面最上方
  function amAlertBox(items) {
    return U.el('div', { style: 'background:#fdecea;border:2px solid #c0392b;color:#8e1c12;font-weight:700;padding:8px 12px;border-radius:8px;margin:6px 0;text-align:left' },
      (items || []).map(function (a, i) { return U.el('div', { text: '⚠ ' + (i + 1) + '. ' + a.text }); }));
  }
  async function refreshAutoMailAlert() {
    var old = document.getElementById('wx-am-alert'); if (old) old.remove();
    if (!isSuper()) return;
    var j; try { j = await jget('/api/auto-mail/alerts'); } catch (e) { return; }
    var items = (j && j.items) || []; if (!items.length) return;
    var bar = amAlertBox(items); bar.id = 'wx-am-alert';
    bar.style.cssText += ';position:sticky;top:0;z-index:50;margin:0;border-radius:0;cursor:pointer';
    bar.title = '點我開「自動寄信排程」';
    bar.addEventListener('click', openAutoMail);
    document.body.insertBefore(bar, document.body.firstChild);
  }

  // 部門窗口（收件人）：名錄挑多位；只存員編（信箱由名錄刷新）；不改任何人的角色
  function windowsEditor(init, ph) {
    var cur = (init || []).map(function (w) { return { employee_id: w.employee_id, name: w.name, email: w.email, enabled: w.enabled !== false, status: w.status }; });
    var el = U.el('div', { style: 'min-width:220px' });
    var chips = U.el('div');
    function draw() {
      chips.innerHTML = '';
      cur.forEach(function (w, i) {
        var x = U.el('span', { text: ' ✕', style: 'cursor:pointer;color:#c0392b', title: '移除' });
        x.addEventListener('click', function () { cur.splice(i, 1); draw(); });
        chips.appendChild(U.el('div', { style: 'font-size:12.5px;margin:2px 0' + (w.enabled ? '' : ';color:#c0392b') },
          [U.el('span', { text: (i + 1) + '. ' + (w.name || '') + (w.dir_id ? '（' + (w.department || '新加入') + '）' : '（' + (w.email || '無信箱') + '）') + (w.enabled ? '' : '［' + (w.status || 'AD 已停用') + '，寄信會略過］') }), x]));
      });
    }
    var pk = dirPicker({ groups: false, quietWarn: true, placeholder: (_dirStatus || {}).active ? (ph || '搜尋名錄加入窗口') : '尚未匯入 AD 名單',
      onPick: function (it) {
        var did = parseInt(String(it.pick_id || '').replace('d:', ''), 10);
        if (!isFinite(did)) return;
        var dup = cur.some(function (w) { return w.dir_id === did || (it.employee_id && w.employee_id === it.employee_id); });
        if (!dup) cur.push({ dir_id: did, name: it.name, department: it.department, enabled: true });
        pk.clear(); draw();
      } });
    pk.wrap.style.margin = '4px 0';
    if (!(_dirStatus || {}).active) pk.input.disabled = true;   // 沒名錄（或讀不到）就不能加窗口
    el.appendChild(chips); el.appendChild(pk.wrap); draw();
    return { el: el, value: function () { return cur.map(function (w) { return w.dir_id ? { dir_id: w.dir_id } : { employee_id: w.employee_id }; }); },
      pending: function () { return String(pk.input.value || '').trim(); } };
  }

  async function openAutoMail() {
    await ensureDir(true);
    var data;
    try { data = await jget('/api/auto-mail'); }
    catch (e) { UI.toast('讀取失敗（需最高權限）', 'error'); return; }
    var box = U.el('div');
    var nowReq = newMailReq(data.last_run_id), nowNotice = '';   // 「立即寄出」這個視窗的寄送狀態
    UI.openModal('自動寄信排程（Super Admin）', box, { sticky: true, wide: true });
    function myTestAddr() { var s = data.settings || {}; return (s.test_addresses && s.test_addresses.length) ? s.test_addresses.join(', ') : (data.my_email || ''); }
    function redraw(d) { if (d) data = d; box.innerHTML = ''; build(); }
    var bannerHost = U.el('div');
    function refreshBanner() { bannerHost.innerHTML = ''; bannerHost.appendChild(banner()); }

    function banner() {
      var s = data.settings || {}; var wrap = U.el('div');
      var line = '伺服器現在時間：' + fmtMin(data.server_now) + '（' + (data.server_tz || '') + '）　·　' +
        (s.enabled ? ('下次寄送：' + (data.next_run ? data.next_run.replace('T', ' ') : '—')) : '排程未開啟') +
        (data.this_week_status ? '　·　' + amWeekStatus(data) : '') +
        '';
      wrap.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left' }, [U.el('span', { text: line })]));
      if ((data.alerts || []).length) wrap.appendChild(amAlertBox(data.alerts));
      if (s.paused_week) {   // 暫停中：看得到是哪一週，一鍵取消（2026-10-27 獨立測試回饋）
        var unp = U.el('button', { class: 'btn btn-secondary btn-sm', text: '取消暫停', style: 'margin-left:10px' });
        unp.addEventListener('click', async function () {
          try { var d = await amSend('POST', '/api/auto-mail/pause-week', { week: '' }); UI.toast('已取消暫停', 'success'); redraw(d); }
          catch (e) { UI.toast(e.message, 'error'); }
        });
        wrap.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;font-weight:700' }, [U.el('span', { text: '已暫停 ' + s.paused_week + '（這一週不自動寄信）' }), unp]));
      }
      if (s.test_mode) {
        wrap.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;font-weight:700' },
          [U.el('span', { text: '⚠ 測試模式開啟中：排程寄送的每一封都只會寄到 ' + (s.test_addresses || []).join('、') + '，正式收件人不會收到。確認沒問題後記得關閉。' })]));
      }
      var er = data.email_ready || {};
      if (!er.configured || !er.from_default || !er.enabled) {
        wrap.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;color:#c0392b' },
          [U.el('span', { text: '寄信尚未就緒：請先到「Email／SMTP 設定」' + (!er.configured ? '填 SMTP 主機、' : '') + (!er.from_default ? '填系統預設寄件人、' : '') + (!er.enabled ? '勾啟用、' : '') + '再回來。' })]));
      }
      return wrap;
    }

    // ── 設定 ──
    function renderSettings(host) {
      var s = data.settings || {};
      var FS = 'padding:6px 8px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;font-family:inherit';
      function row(label, el, hint) {   // V3.001（U16）：一列緊湊排，說明小字不撐高
        host.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center;margin:3px 0;flex-wrap:wrap' }, [
          U.el('span', { text: label, style: 'min-width:8em;font-weight:600' }), el].concat(hint ? [U.el('span', { style: 'margin:0;padding:0;font-size:12.5px;color:#6b7a73', text: hint })] : [])));
        return el;
      }
      var en = U.el('input', { type: 'checkbox' }); en.checked = !!s.enabled;
      host.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin:8px 0;font-weight:700;font-size:15px' }, [en, U.el('span', { text: '啟用每週自動寄信（總開關）' })]));
      var wd = U.el('select'); wd.style.cssText = FS;
      AM_WEEKDAYS.forEach(function (n, i) { var o = U.el('option', { value: String(i), text: n }); if (i === (s.weekday || 0)) o.selected = true; wd.appendChild(o); });
      row('每週幾', wd, '假日照寄');
      var tm = row('寄送時間', U.el('input', { type: 'time', value: s.time || '08:00' }), '伺服器時間');
      tm.style.cssText = FS;
      var cu = row('補寄截止', U.el('input', { type: 'time', value: s.catchup_until || '12:00' }), '寄送時間服務沒開、在這之前開起來仍會補寄；過了就記「漏寄」');
      cu.style.cssText = FS;
      var dd = row('催辦天數', U.el('input', { type: 'number', min: '1', max: '365', value: String(s.dunning_days || 60) }), '天內到期（含已逾期）未修補的，寄給負責人');
      dd.style.cssText = FS + ';width:90px';
      var ed = row('升級天數', U.el('input', { type: 'number', min: '0', max: '365', value: String(s.escalate_days != null ? s.escalate_days : 14) }),
        '已逾期，或這幾天內到期但沒填／已過預計完成日 → 催辦信副本該部門的「升級副本（主管）」；0＝只有已逾期');
      ed.style.cssText = FS + ';width:90px';
      // 啟用主管副本：總開關（預設關），專用按鈕＋確認，後端記稽核；一般「儲存」改不到
      var escOn = !!s.escalate_enabled;
      var escBtn = U.el('button', { class: 'btn btn-sm ' + (escOn ? 'btn-secondary' : 'btn-primary'), text: escOn ? '關閉主管副本' : '啟用主管副本' });
      escBtn.addEventListener('click', async function () {
        var msg = escOn ? '關閉後，催辦信不再副本主管（升級項目仍標 ★）。確定關閉？'
          : '開啟後，含升級項目的催辦信會「正式副本」各部門設定的主管。\n建議先用「完整測試寄送」確認內容。確定開啟？';
        if (!confirm(msg)) return;
        try { var d = await amSend('POST', '/api/auto-mail/escalate', { enabled: !escOn, confirm: true }); UI.toast(escOn ? '已關閉主管副本' : '已啟用主管副本', 'success'); redraw(d); }
        catch (e) { UI.toast(e.message, 'error'); }
      });
      row('主管副本', U.el('span', { style: 'display:flex;gap:8px;align-items:center' }, [
        U.el('span', { text: escOn ? '已啟用（正式寄送會副本主管）' : '尚未啟用（正式寄送不會副本主管；測試寄送照樣模擬）', style: 'font-weight:700;color:' + (escOn ? '#1a7f4b' : '#8a4b00') }), escBtn]));
      var alr = U.el('textarea', { rows: '2', placeholder: '告警收件人，可多個（逗號或換行分隔）；建議填系統管理者' });
      alr.value = (s.alert_recipients || []).join(', '); alr.style.cssText = FS + ';width:100%;max-width:520px';
      row('告警收件人', alr, '排程有信寄不到、漏寄、中斷時寄一封告警（測試模式時改寄測試信箱）');

      // 測試模式
      var tmode = U.el('input', { type: 'checkbox' }); tmode.checked = !!s.test_mode;
      var taddr = U.el('textarea', { rows: '2', placeholder: '測試收件信箱，可多個（逗號或換行分隔）' });
      taddr.value = myTestAddr(); taddr.style.cssText = FS + ';width:100%;max-width:520px';
      var warn = U.el('div', { class: 'scope-info', style: 'text-align:left;background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;font-weight:700;margin:4px 0' },
        [U.el('span', { text: '⚠ 測試模式開啟後，排程寄送的每一封都改寄到上面的信箱（信件開頭會註明正式收件人與 CC），正式收件人收不到。' })]);
      function syncWarn() { warn.style.display = tmode.checked ? '' : 'none'; }
      tmode.addEventListener('change', syncWarn); syncWarn();
      host.appendChild(U.el('div', { style: 'margin:12px 0 4px;padding:10px;border:1px dashed #f0a33a;border-radius:8px' }, [
        U.el('label', { style: 'display:flex;gap:8px;align-items:center;font-weight:700' }, [tmode, U.el('span', { text: '測試模式（全部改寄到：）' })]),
        taddr, warn]));

      // 部門表
      host.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '各部門收件人（窗口收盤點週報；催辦信寄負責人；CC 兩種信都套；升級副本只在催辦信有升級項目時才副本）' })]));
      if (!(_dirStatus || {}).active) host.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;color:#8a4b00;background:#fff4e5;border:1px solid #f0a33a' },
        [U.el('span', { text: (_dirStatus || {}).failed ? '⚠ 名錄狀態讀不到（網路或權限），下面暫時不能從名錄挑；請重新整理再試。'
          : '⚠ 尚未匯入 AD 名單：下面的窗口／CC／主管暫時不能從名錄挑。請先到「其他功能 → 員工名錄」匯入。' })]));
      var saved = {}; (s.departments || []).forEach(function (d) { saved[d.department] = d; });
      var names = (data.departments || []).slice();
      Object.keys(saved).forEach(function (n) { if (names.indexOf(n) < 0) names.push(n); });
      var inputs = [];
      function mark(cb) { var sp = U.el('span', { style: 'display:none' }); function f() { sp.textContent = cb.checked ? '1' : '0'; } cb.addEventListener('change', f); f(); return U.el('span', {}, [cb, sp]); }
      var tbl = amTable([
        ['項次', function (n, i) { return i + 1; }],
        ['寄送', function (n, i) { return mark(inputs[i].on); }],
        ['部門', function (n) { return n + ((data.departments || []).indexOf(n) < 0 ? '（最新匯入已無此部門）' : ''); }],
        // V2.115：CC、升級副本從名錄挑（寄送當下取信箱）；下面的手打欄只放群組信箱
        ['CC（從名錄挑；群組信箱手打）', function (n, i) { return U.el('div', {}, [inputs[i].ccp.el, inputs[i].cc]); }],
        ['升級副本（主管，從名錄挑）', function (n, i) { return U.el('div', {}, [inputs[i].escp.el, inputs[i].esc]); }],
        ['部門窗口（收件人，從名錄挑）', function (n, i) { return inputs[i].win.el; }],
        ['盤點週報', function (n, i) { return mark(inputs[i].inv); }],
        ['到期催辦', function (n, i) { return mark(inputs[i].dun); }],
      ], names.map(function (n) {
        var d = saved[n] || {};
        var on = U.el('input', { type: 'checkbox' }); on.checked = !!d.enabled;
        var cc = U.el('textarea', { rows: '1', placeholder: '群組信箱，或名錄還查不到的人（選填，逗號分隔）' }); cc.value = (d.cc || []).join(', '); cc.style.cssText = FS + ';width:100%;min-width:220px';
        var esc = U.el('textarea', { rows: '1', placeholder: '群組信箱，或名錄查不到的人；只有含升級項目的催辦信才副本' }); esc.value = (d.escalate_cc || []).join(', '); esc.style.cssText = FS + ';width:100%;min-width:200px';
        var inv = U.el('input', { type: 'checkbox' }); inv.checked = d.send_inventory !== false;
        var dun = U.el('input', { type: 'checkbox' }); dun.checked = d.send_dunning !== false;
        inputs.push({ name: n, on: on, cc: cc, esc: esc, inv: inv, dun: dun, win: windowsEditor(d.windows || []),
          ccp: windowsEditor(d.cc_people || [], '搜尋名錄加入 CC'), escp: windowsEditor(d.escalate_people || [], '搜尋名錄加入主管') });
        return n;
      }));
      host.appendChild(tbl);
      if (!names.length) host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無部門（請先匯入彙總表）。' }));

      var out = U.el('span', { style: 'margin-left:10px;font-size:13px' });
      var save = U.el('button', { class: 'btn btn-primary', text: '儲存' });
      save.addEventListener('click', async function () {
        var deps = []; var bad = [];
        // 名錄搜尋框打了字卻沒點選 → 不能默默存掉（掉球）
        var pend = [];
        inputs.forEach(function (x) { [x.win, x.ccp, x.escp].forEach(function (ed) { if (ed.pending()) pend.push(x.name + '：' + ed.pending()); }); });
        if (pend.length) { UI.toast('還有沒點選的名字（請從下拉選人，或清掉）：' + pend.slice(0, 3).join('、'), 'error'); return; }
        inputs.forEach(function (x) {
          var cc = amEmails(x.cc.value); bad = bad.concat(amBadEmails(cc));
          var ec = amEmails(x.esc.value); bad = bad.concat(amBadEmails(ec));
          var wins = x.win.value(), ccp = x.ccp.value(), escp = x.escp.value();
          if (x.on.checked || saved[x.name] || cc.length || ec.length || wins.length || ccp.length || escp.length) deps.push({ department: x.name, enabled: x.on.checked, cc: cc, escalate_cc: ec, windows: wins, cc_people: ccp, escalate_people: escp, send_inventory: x.inv.checked, send_dunning: x.dun.checked });
        });
        var ta = amEmails(taddr.value); bad = bad.concat(amBadEmails(ta));
        var al = amEmails(alr.value); bad = bad.concat(amBadEmails(al));
        if (bad.length) { UI.toast('信箱格式不正確：' + bad.slice(0, 3).join('、'), 'error'); return; }
        if (tmode.checked && !ta.length) { UI.toast('測試模式需填測試收件信箱', 'error'); return; }
        function intIn(el, lo, hi) { var t = String(el.value || '').trim(); if (!/^\d+$/.test(t)) return null; var n = parseInt(t, 10); return (n >= lo && n <= hi) ? n : null; }
        var ddN = intIn(dd, 1, 365), edN = intIn(ed, 0, 365);
        if (ddN === null) { UI.toast('催辦天數需為 1～365 的整數', 'error'); return; }
        if (edN === null) { UI.toast('升級天數需為 0～365 的整數（0＝只有已逾期）', 'error'); return; }
        save.disabled = true; out.textContent = '儲存中…'; out.style.color = '#666';
        try {
          var d = await amSend('PUT', '/api/auto-mail', { enabled: en.checked, weekday: parseInt(wd.value, 10), time: tm.value || '08:00',
            catchup_until: cu.value || '12:00', dunning_days: ddN, departments: deps,
            test_mode: tmode.checked, test_addresses: ta,
            escalate_days: edN, alert_recipients: al });
          UI.toast('已儲存自動寄信設定', 'success'); redraw(d);
        } catch (e) { out.textContent = '⚠️ ' + e.message; out.style.color = '#c0392b'; save.disabled = false; }
      });
      var curWeek = data.current_week; var paused = (s.paused_week === curWeek);
      var pause = U.el('button', { class: 'btn btn-secondary', text: paused ? '取消暫停本週' : '暫停本週（' + curWeek + '）' });
      pause.addEventListener('click', async function () {
        if (!paused && !confirm('本週（' + curWeek + '）不自動寄信？下週照常。')) return;
        try { var d = await amSend('POST', '/api/auto-mail/pause-week', { week: paused ? '' : curWeek }); UI.toast(paused ? '已取消暫停' : '本週已暫停', 'success'); redraw(d); }
        catch (e) { UI.toast(e.message, 'error'); }
      });
      host.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center;margin-top:12px;flex-wrap:wrap' }, [save, pause, out]));
    }

    // ── 預覽 ──
    async function renderPreview(host) {
      host.appendChild(U.el('p', { class: 'empty-hint', text: '計算中…' }));
      var pv;
      try { pv = await amSend('POST', '/api/auto-mail/preview', {}); }
      catch (e) { host.innerHTML = ''; host.appendChild(U.el('p', { class: 'empty-hint', text: '讀取失敗：' + e.message })); return; }
      host.innerHTML = '';
      var tt = pv.totals || {}; var jobs = pv.jobs || [];
      host.appendChild(U.el('div', { class: 'scope-info', style: 'text-align:left;font-weight:600' }, [U.el('span', { text:
        '預計寄出 ' + (tt.mails || 0) + ' 封（盤點週報 ' + (tt.inventory || 0) + '、到期催辦 ' + (tt.dunning || 0) + '）' +
        (tt.escalate_missing ? '；⚠ ' + tt.escalate_missing + ' 封應升級但未設定主管／寄不出' : '') +
        (tt.skipped ? '，另有 ' + tt.skipped + ' 封查無收件人會略過' : '') +
        (tt.escalated ? '；其中 ' + tt.escalated + ' 封催辦含升級項目、會副本主管' : '') +
        (tt.escalate_pending ? '；' + tt.escalate_pending + ' 封含升級項目（主管副本尚未啟用（測試通過後再開））' : '') +
        ((pv.alert_recipients || []).length ? '' : '　·　尚未設定告警收件人（寄不到時只有畫面紅色橫幅）') +
        (pv.test_mode ? '　·　⚠ 測試模式：全部改寄 ' + (pv.test_addresses || []).join('、') : '') })]));

      var tools = U.el('div', { style: 'display:flex;gap:10px;flex-wrap:wrap;margin:8px 0' });
      var bSample = U.el('button', { class: 'btn btn-secondary', text: '先寄一份給我（測試）' });
      var bFull = U.el('button', { class: 'btn btn-secondary', text: '完整測試寄送（全部改寄到我，' + (tt.mails || 0) + ' 封）' });
      var bNow = U.el('button', { class: 'btn btn-primary', text: '立即寄出一次' });
      tools.appendChild(bSample); tools.appendChild(bFull); tools.appendChild(bNow); host.appendChild(tools);
      var out = U.el('div', { style: 'margin:6px 0' }); host.appendChild(out);
      if (nowNotice) { showSendError(out, nowNotice); nowNotice = ''; }
      if (nowReq.lock) { bNow.disabled = true; bNow.textContent = nowReq.lock; }
      function showResult(j, title) {
        out.innerHTML = '';
        var active = mailState(j) === 'sending';
        out.appendChild(mailLine(j, title + '：', '寄出 ' + (j.sent || 0) + '　' + mailFails(j) + '　略過 ' + (j.skipped || 0) + (j.error ? '　' + j.error : '') + (j.note ? '　' + j.note : '') +
          (j.replayed ? '（沒有重寄，這是同一次寄送的結果）' : '')));
        if ((j.details || []).length) out.appendChild(amTable([
          ['項次', function (d, i) { return i + 1; }], ['部門', function (d) { return d.department; }],
          ['種類', function (d) { return d.kind === 'inventory' ? '盤點週報' : '到期催辦'; }], ['對象', function (d) { return d.label; }],
          ['寄到', function (d) { return d.status === 'pending' ? '' : d.to; }], ['結果', function (d) { return mailStatusText(d.status, active); }],
          ['說明', mailNote]], j.details));
      }
      // 測試收件人：自己填，可多個；預設帶本人信箱
      function askAddr(title, extra, onGo) {
        var fb = U.el('div');
        var ta = U.el('textarea', { rows: '2', style: 'width:100%;padding:6px 8px;border:1px solid #cdd5dd;border-radius:6px;font-family:inherit' });
        ta.value = myTestAddr();
        fb.appendChild(U.el('label', { text: '測試收件信箱（可多個，逗號或換行分隔）', style: 'font-weight:600;display:block;margin-bottom:4px' }));
        fb.appendChild(ta);
        var sel = null;
        if (extra === 'dept') {
          sel = U.el('select', { style: 'margin-top:8px;padding:6px 8px;border:1px solid #cdd5dd;border-radius:6px' });
          var en = ((data.settings || {}).departments || []).filter(function (d) { return d.enabled; }).map(function (d) { return d.department; });
          var all = en.concat((data.departments || []).filter(function (n) { return en.indexOf(n) < 0; }));
          all.forEach(function (n) { sel.appendChild(U.el('option', { value: n, text: n })); });
          fb.appendChild(U.el('label', { text: '用哪個部門的資料當範例', style: 'font-weight:600;display:block;margin-top:10px' }));
          fb.appendChild(sel);
        } else if (extra) { fb.appendChild(U.el('p', { class: 'empty-hint', text: extra })); }
        var err = U.el('div', { style: 'margin-top:10px' }); fb.appendChild(err);
        var go = U.el('button', { class: 'btn btn-primary', text: '寄出' });
        go.addEventListener('click', async function () {
          var list = amEmails(ta.value); var bad = amBadEmails(list);
          if (!list.length) { UI.toast('請填測試收件信箱', 'error'); return; }
          if (bad.length) { UI.toast('信箱格式不正確：' + bad.slice(0, 3).join('、'), 'error'); return; }
          if (sel && !sel.value) { UI.toast('請選部門', 'error'); return; }
          go.disabled = true; go.textContent = '寄送中…'; err.innerHTML = '';
          try { await onGo(list, sel && sel.value); UI.closeModal(); }
          catch (e) { showSendError(err, e.status ? e.message : MAIL_NET + '，請先看寄送紀錄'); go.disabled = false; go.textContent = '寄出'; }
        });
        UI.openModal(title, fb, { footer: go, stack: true, sticky: true });
      }
      bSample.addEventListener('click', function () {
        askAddr('先寄一份給我（測試）', 'dept', async function (list, dept) {
          var j = await amSend('POST', '/api/auto-mail/test', { to: list, department: dept });
          showResult(j, '範例測試（' + dept + '）'); mailToast(j, '已寄出測試信 ' + (j.sent || 0) + ' 封'); warnRecordPending(j, out);
        });
      });
      bFull.addEventListener('click', function () {
        askAddr('完整測試寄送', '會把正式的 ' + (tt.mails || 0) + ' 封全部改寄到這些信箱（主旨加 [測試]、開頭註明正式收件人與 CC）。不會佔用本週，週一正式寄送照常。', async function (list) {
          var j = await amSend('POST', '/api/auto-mail/test-run', { to: list });
          showResult(j, '完整測試寄送'); mailToast(j, '測試寄出 ' + (j.sent || 0) + ' 封'); warnRecordPending(j, out);
        });
      });
      bNow.addEventListener('click', async function () {
        if (nowReq.lock) return;
        var msg = (pv.test_mode ? '【測試模式】' + (tt.mails || 0) + ' 封全部改寄到 ' + (pv.test_addresses || []).join('、') :
          '確認現在正式寄出 ' + (tt.mails || 0) + ' 封？（盤點週報 ' + (tt.inventory || 0) + '、到期催辦 ' + (tt.dunning || 0) + '）') +
          '\n寄出後本週排程就不會再寄。';
        if (!confirm(msg)) return;
        var first = !nowReq.tried; nowReq.tried = true;
        bNow.disabled = true; bNow.textContent = '寄送中…'; out.innerHTML = '';
        function body(force) {
          var b = { confirm: true, request_id: nowReq.id, expected_last_run_id: nowReq.expected };
          if (force) b.force = true;
          return b;
        }
        try {
          var j;
          try { j = await amSend('POST', '/api/auto-mail/run-now', body()); }
          catch (e) {
            if (!(e.status === 409 && e.can_force && confirm(e.message + '\n\n確定要「強制」再寄一次？'))) throw e;
            j = await amSend('POST', '/api/auto-mail/run-now', body(true));
          }
          showResult(j, '立即寄出'); mailToast(j, '寄出 ' + (j.sent || 0) + ' 封'); warnRecordPending(j, out);
          mailAfter(nowReq, j);
          try { data = await jget('/api/auto-mail'); refreshBanner(); } catch (x) { }   // 本週狀態／下次寄送跟著更新
        } catch (e) {
          if (e.code === 'stale_view') {   // 別人剛寄過：整個畫面重新載入
            try { var fresh = await jget('/api/auto-mail'); nowReq.expected = fresh.last_run_id; nowNotice = MAIL_STALE; redraw(fresh); return; }
            catch (x) { }
          }
          await mailSendFailed(nowReq, e, first, out);
        }
        finally { bNow.disabled = !!nowReq.lock; bNow.textContent = nowReq.lock || '立即寄出一次'; }
      });

      if (!jobs.length) { host.appendChild(U.el('p', { class: 'empty-hint', text: '目前沒有要寄的信（請到「設定」勾選部門）。' })); return; }
      function drill(j) {
        var b = U.el('div');
        b.appendChild(U.el('p', { class: 'empty-hint', text: '收件人：' + ((j.to || []).join('、') || '（無，' + (j.reason || '略過') + '）') + '　·　CC：' + ((j.cc || []).join('、') || '（無）') }));
        if (j.kind === 'inventory') {
          b.appendChild(amTable([['項次', function (m, i) { return i + 1; }], ['項目', function (m) { return m[0]; }], ['數量', function (m) { return m[1]; }]], j.metrics || []));
        } else {
          b.appendChild(U.el('p', { class: 'empty-hint', text: '升級副本對象：' + (j.ad_manager ? 'AD 主管 ' + (j.ad_manager.name || '') + '（' + j.ad_manager.email + '）' : '無 AD 主管 → 用部門設定的升級副本') }));
          if (j.escalate_count) b.appendChild(U.el('p', { class: 'empty-hint', style: 'color:#c0392b;font-weight:700', text: '含 ' + j.escalate_count + ' 筆升級項目（★）' + ((j.escalate_cc || []).length ? '，副本主管：' + j.escalate_cc.join('、') : '') + (j.escalate_missing ? '　⚠ ' + j.escalate_missing : '') +
            (j.escalate_note ? '　' + j.escalate_note + ((j.escalate_would_cc || []).length ? '：開啟後會副本 ' + j.escalate_would_cc.join('、') : '') : '') }));
          b.appendChild(amTable([['項次', function (it, i) { return i + 1; }], ['段落', function (it) { return it.section === 'nodue' ? '期限待確認' : '到期未修補'; }],
            ['升級', function (it) { return it.escalate ? '★' : ''; }], ['主機', function (it) { return it.host; }], ['弱點', function (it) { return it.name; }],
            ['嚴重度', function (it) { return it.severity; }], ['到期日', function (it) { return it.effective_due; }],
            ['逾期／剩餘', function (it) { return it.due_text; }], ['預計完成', function (it) { return it.target_date || ''; }],
            ['處理進度', function (it) { return it.progress_text; }]], j.items || []));
        }
        b.appendChild(U.el('div', { style: 'font-weight:700;margin:12px 0 4px' }, [U.el('span', { text: '信件內容：' + j.subject })]));
        b.appendChild(U.el('pre', { style: 'white-space:pre-wrap;background:#f6f8f7;padding:10px;border-radius:6px;font-family:inherit;font-size:13px', text: j.body || '' }));
        UI.openModal(j.no + '. ' + j.kind_label + '｜' + j.label, b, { stack: true, sticky: true, wide: true });
      }
      host.appendChild(amTable([
        ['項次', function (j) { return j.no; }], ['部門', function (j) { return j.department; }],
        ['種類', function (j) { return j.kind_label; }], ['對象', function (j) { return j.label; }],
        ['收件人', function (j) { return j.actual_to ? ((j.actual_to.join(', ') || '（略過）') + '（測試；正式：' + ((j.to || []).join(', ') || '無') + '）') : (j.to || []).join(', '); }],
        ['CC', function (j) { return j.actual_to ? '（測試不寄 CC；正式：' + ((j.cc || []).join(', ') || '無') + '）' : (j.cc || []).join(', '); }],
        ['筆數（週報＝未結數／催辦＝信內筆數）', function (j) { return amLink(j.count, function () { drill(j); }); }],
        ['升級', function (j) { return j.escalate_count ? amLink('★' + j.escalate_count + (j.escalate_missing ? '（' + j.escalate_missing + '）' : (j.escalate_note ? '（' + j.escalate_note + '）' : '')), function () { drill(j); }) : ''; }],
        ['AD 主管', function (j) { return j.kind !== 'dunning' ? '' : (j.ad_manager ? (j.ad_manager.name || '') + '（' + j.ad_manager.email + '）' : '無 AD 主管 → 用部門設定'); }],
        ['最後 To／最後 CC＋原因', function (j) { return !j.final_to ? '' : 'To：' + ((j.final_to || []).join(', ') || '（無）') + '［' + (j.final_to_reason || '') + '］　CC：' + ((j.final_cc || []).join(', ') || '（無）') + '［' + (j.final_cc_reason || '') + '］'; }],
        ['收件依據', function (j) {
          var rule = j.to_rule || (j.kind === 'inventory' ? (j.final_to_reason || '').split('（')[0] : '');
          return j.mode === 'skip' ? '略過（' + (j.reason || '查無信箱') + '）' : (j.mode === 'fallback' ? '轉寄［' + (rule || '—') + '］（' + (j.reason || '') + '）' : (rule || '本人'));
        }],
      ], jobs, function (tr, j) { if (j.mode === 'skip') tr.classList.add('row-overdue'); }));
    }

    // ── 紀錄 ──
    function renderLog(host) {
      var st = data.state || {};
      var lr = st.last_run;
      var lrText = lr && '寄出 ' + lr.sent + '　' + mailFails(lr) + '　略過 ' + lr.skipped + (lr.error ? '　' + lr.error : '');
      var lrWho = lr && '最近一次正式寄送：' + fmtMin(lr.at) + '（' + (AM_TRIGGER[lr.trigger] || '其他方式') + (lr.test_mode ? '，測試模式' : '') + '）';
      host.appendChild(lr ? mailLine(lr, lrWho, lrText)
        : U.el('div', { class: 'scope-info', style: 'text-align:left;font-weight:600' }, [U.el('span', { text: '尚未正式寄送過。' })]));
      // 升版前的舊紀錄沒有 run_status：新欄位留空
      function runStatus(r) {
        if (!r.run_status) return '';
        var s = mailState(r);
        var t = s === 'sending' ? '寄送中' : s === 'incomplete' ? '寄送未完成' : mailBad(r) > 0 ? '有失敗' : '完成';
        return U.el('span', { style: 'color:' + mailHead(r, '').color, text: t });
      }
      var hist = st.history || [];
      function showRun(r) {
        var b = U.el('div');
        if (r.run_status) b.appendChild(mailLine(r, '', mailNormal(r)));
        b.appendChild(amTable([
          ['項次', function (x, i) { return i + 1; }], ['部門', function (x) { return x.department; }], ['種類', function (x) { return x.kind_label; }],
          ['寄出', function (x) { return x.sent; }], ['失敗', function (x) { return x.failed; }], ['部分被拒', function (x) { return x.partial || 0; }], ['略過', function (x) { return x.skipped; }]], r.summary || []));
        UI.openModal(fmtMin(r.at) + ' ' + (AM_TRIGGER[r.trigger] || '其他方式'), b, { stack: true, sticky: true, wide: true });
        if (!r.run_status) return;
        jget('/api/mail-runs/' + r.run_id).then(function (run) {   // 逐封狀態（含未寄、不確定）
          var active = mailState(run) === 'sending';
          function part(x, i) { return String(x.item_key || '').split('｜')[i] || ''; }
          b.appendChild(amTable([
            ['項次', function (x, i) { return i + 1; }], ['部門', function (x) { return part(x, 0); }],
            ['種類', function (x) { return part(x, 1) === 'inventory' ? '盤點週報' : '到期催辦'; }], ['對象', function (x) { return part(x, 2) || x.owner; }],
            ['寄到', function (x) { return x.status === 'pending' ? '' : x.to; }], ['結果', function (x) { return mailStatusText(x.status, active); }],
            ['說明', mailNote]], run.details || []));
        }).catch(function () { b.appendChild(U.el('p', { class: 'empty-hint', text: '逐封明細讀取失敗' })); });
      }
      host.appendChild(U.el('div', { style: 'margin:12px 0 4px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '寄送歷史（最近 30 次，含測試）' })]));
      if (hist.length) host.appendChild(amTable([
        ['項次', function (r, i) { return 'H' + (i + 1); }], ['時間', function (r) { return fmtMin(r.at); }],
        ['週', function (r) { return r.week; }], ['方式', function (r) { return (AM_TRIGGER[r.trigger] || '其他方式') + (r.test_mode && r.trigger !== 'test_run' ? '（測試模式）' : ''); }],
        ['執行者', function (r) { return r.by || ''; }], ['狀態', runStatus],
        ['寄出', function (r) { return amLink(r.sent, function () { showRun(r); }); }], ['失敗', function (r) { return r.failed; }],
        ['部分被拒', function (r) { return r.partial || 0; }], ['略過', function (r) { return r.skipped; }], ['未寄', function (r) { return r.run_status ? r.pending : ''; }],
        ['不確定', function (r) { return r.run_status ? r.uncertain : ''; }],
        ['寄送中', function (r) { return r.run_status ? r.in_flight || 0 : ''; }], ['錯誤', function (r) { return r.error || ''; }]], hist));
      else host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無紀錄。' }));
      var missed = st.missed || [];
      host.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#c0392b' }, [U.el('span', { text: '漏寄（' + missed.length + '）' })]));
      if (missed.length) host.appendChild(amTable([
        ['項次', function (m, i) { return 'M' + (i + 1); }], ['週', function (m) { return m.week; }],
        ['原定時間', function (m) { return fmtMin(m.scheduled); }], ['發現時間', function (m) { return fmtMin(m.detected_at); }],
        ['原因', function (m) { return m.reason; }]], missed));
      else host.appendChild(U.el('p', { class: 'empty-hint', text: '沒有漏寄。' }));
      var alerts = st.alerts || [];
      var AL_ST = { ok: '已寄出', failed: '寄不出（會自動重試）', no_recipient: '未設定告警收件人（設定後自動補寄）', partial: '部分收件人被拒', sending: '寄送中', pending: '待寄' };
      host.appendChild(U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#c0392b' }, [U.el('span', { text: '失敗告警（' + alerts.length + '）' })]));
      if (alerts.length) host.appendChild(amTable([
        ['項次', function (a, i) { return 'A' + (i + 1); }], ['週', function (a) { return a.week; }],
        ['時間', function (a) { return fmtMin(a.at); }], ['主旨', function (a) { return a.subject; }],
        ['寄到', function (a) { return a.to || ''; }], ['結果', function (a) { return (AL_ST[a.status] || a.status) + (a.test_mode ? '（測試模式）' : ''); }],
        ['說明', function (a) { return a.error || ''; }]], alerts));
      else host.appendChild(U.el('p', { class: 'empty-hint', text: '沒有告警。' }));
      var ml = U.el('button', { class: 'btn btn-secondary', style: 'margin-top:12px', text: '看逐封發信紀錄' });
      ml.addEventListener('click', openMailLog);
      host.appendChild(ml);
    }

    function build() {
      refreshBanner(); box.appendChild(bannerHost);
      renderTabs(box, [{ label: '設定', render: renderSettings }, { label: '預覽', render: renderPreview }, { label: '紀錄', render: renderLog }], 'automail');
    }
    build();
  }

  // ---- 系統設定（Super Admin）：session 時數、每週排程試跑 ----
  async function openGeneralSettings() {
    var cfg;
    try { cfg = await jget('/api/general-settings'); }
    catch (e) {   // V3.001（U22）：依原因提示
      var m = (e && e.message) || '';
      UI.toast(/40[13]/.test(m) ? '打不開：系統設定要用最高管理員帳號「實際登入」（免登入模式不開放）' : ('讀取失敗：' + (m || '連線問題，請稍後再試')), 'error'); return;
    }
    var box = U.el('div');
    var FS = 'padding:6px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:14px;width:120px';
    box.appendChild(U.el('div', { style: 'margin:8px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '登入有效時數' })]));
    var ttl = U.el('input', { type: 'number', min: '1', max: '720', value: String(cfg.session_ttl_hours || 12) }); ttl.style.cssText = FS;
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [ttl, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '小時（改完只影響「新登入」；1～720）' })]));
    // 送審逾時門檻（2026-10-19）：送審中（等核准）超過幾天資安還沒核准，就標「送審逾時」並列入待追查
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '送審逾時天數' })]));
    var stale = U.el('input', { type: 'number', min: '1', max: '180', value: String(cfg.submit_stale_days || 14) }); stale.style.cssText = FS;
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [stale, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '天（送審中超過這麼多天資安仍未核准 → 標「送審逾時」、列入待追查；1～180，預設 14）' })]));
    // 資安已確認結案逾期天數（2026-10-28）：確認日期超過幾天 Excel 仍未結案 → 確認逾期未更新、列入待追查
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '資安已確認逾期天數' })]));
    var cstale = U.el('input', { type: 'number', min: '1', max: '180', value: String(cfg.confirm_stale_days || 14) }); cstale.style.cssText = FS;
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [cstale, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '天（資安已確認結案超過這麼多天 Excel 仍未結案 → 標「確認逾期未更新」、列入待追查；1～180，預設 14）' })]));
    // 員工名錄過舊提醒（V2.114）：超過幾天沒匯入 AD 名單，負責人挑選器與員工名錄頁提醒
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '員工名錄過舊提醒天數' })]));
    var dstale = U.el('input', { type: 'number', min: '1', max: '365', value: String(cfg.directory_stale_days || 30) }); dstale.style.cssText = FS;
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [dstale, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '天（超過這麼多天沒匯入 AD 名單 → 挑負責人時提醒「新進同仁可請其 AD 登入一次或由管理員手動新增」；1～365，預設 30）' })]));
    // 允許的信箱網域（V2.114）：手動新增名錄、群組信箱、部門窗口只能用這些網域
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '允許的信箱網域' })]));
    var doms = U.el('input', { type: 'text', value: (cfg.allowed_email_domains == null ? (cfg.allowed_email_domains_effective || []) : cfg.allowed_email_domains).join(', '), placeholder: '例：corp.test（多個用逗號）' });
    doms.style.cssText = FS + ';width:320px';
    var domWarn = U.el('span', { class: 'empty-hint', style: 'margin:0' });
    function updDomWarn() { domWarn.textContent = doms.value.trim() ? '（手動新增名錄、群組信箱、部門窗口只能用這些網域）' : '⚠ 空白＝不限制網域，手動新增可能打錯成外部信箱'; domWarn.style.color = doms.value.trim() ? '' : '#c0392b'; }
    doms.addEventListener('input', updDomWarn); updDomWarn();
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap' }, [doms, domWarn]));
    // 資料庫備份卡住（P15-A）：刪批、還原、開機轉換前的備份連續沒有進度就中斷並通知
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '備份卡住多久就中斷' })]));
    var bstall = U.el('input', { type: 'number', min: '0', max: '86400', value: String(cfg.backup_stall_seconds == null ? 120 : cfg.backup_stall_seconds) }); bstall.style.cssText = FS;
    var bover = !!cfg.backup_stall_env_override;   // 環境變數蓋掉時：唯讀、顯示實際值、儲存不送這欄
    if (bover) { bstall.value = String(cfg.backup_stall_seconds_effective); bstall.readOnly = true; bstall.style.background = '#eef1f4'; }
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [bstall, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '秒（備份連續這麼久沒有進度就中斷、這次不動資料；不看總時間。0＝一直等；預設 120。開機資料轉換最多只等 120 秒。伺服器有設 WEBVULN_BACKUP_STALL_SECONDS 時以它為準）' })]));
    if (bover) box.appendChild(U.el('div', { style: 'margin-top:4px;color:#b9770e;font-weight:700', text: '伺服器設定覆蓋中：實際值 ' + cfg.backup_stall_seconds_effective + ' 秒' }));
    box.appendChild(U.el('div', { style: 'margin:14px 0 6px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: '備份卡住告警信間隔' })]));
    var brep = U.el('input', { type: 'number', min: '1', max: '720', value: String(cfg.backup_alert_repeat_hours || 24) }); brep.style.cssText = FS;
    box.appendChild(U.el('div', { style: 'display:flex;gap:10px;align-items:center' }, [brep, U.el('span', { class: 'empty-hint', style: 'margin:0', text: '小時內只寄一次（畫面上方的告警也顯示這麼久；寄給「自動寄信排程」的告警收件人，沒設就寄最高管理員帳號信箱；1～720，預設 24）' })]));
    var save = U.el('button', { class: 'btn btn-primary btn-sm', text: '儲存', style: 'margin-top:8px' });
    save.addEventListener('click', async function () {
      var r = await fetch('/api/general-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_ttl_hours: parseInt(ttl.value, 10) || 12, submit_stale_days: parseInt(stale.value, 10) || 14,
          confirm_stale_days: parseInt(cstale.value, 10) || 14, directory_stale_days: parseInt(dstale.value, 10) || 35,
          backup_stall_seconds: bover ? undefined : (String(bstall.value).trim() === '' ? 120 : Number(bstall.value)),
          backup_alert_repeat_hours: parseInt(brep.value, 10) || 24,
          allowed_email_domains: doms.value }) });
      var j = await r.json().catch(function () { return null; });
      if (r.ok && j) { ttl.value = String(j.session_ttl_hours); stale.value = String(j.submit_stale_days); cstale.value = String(j.confirm_stale_days); dstale.value = String(j.directory_stale_days); doms.value = (j.allowed_email_domains || []).join(', '); bstall.value = String(bover ? j.backup_stall_seconds_effective : j.backup_stall_seconds); brep.value = String(j.backup_alert_repeat_hours); updDomWarn(); }
      if (r.ok) ensureDir(true);   // 名錄過舊提醒跟著新門檻更新
      UI.toast(r.ok ? '已儲存' : ('儲存失敗：' + ((j && j.detail) || r.status)), r.ok ? 'success' : 'error');
    });
    box.appendChild(save);

    box.appendChild(U.el('div', { style: 'margin:18px 0 6px;font-weight:700;color:#1a7f4b;border-top:1px solid #eef2f5;padding-top:12px' }, [U.el('span', { text: '每週部門週報（排程）' })]));
    box.appendChild(U.el('p', { class: 'empty-hint', text: '舊版週報：手動寄給「有開啟每週週報」的部門窗口。每週自動寄信請改用「其他功能 → 自動寄信排程」。' }));
    var runOut = U.el('span', { style: 'margin-left:10px;font-size:13px' });
    var runBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '立即試跑一次' });
    var wkLast = null;
    try { wkLast = await jget('/api/send-weekly/status'); } catch (e) { }
    var wkReq = newMailReq(wkLast && wkLast.last_run_id);
    if (wkLast && wkLast.run && mailState(wkLast.run) !== 'done') runOut.appendChild(mailLine(wkLast.run, '上次週報', ''));
    function wkShow(j) {
      var ok = mailState(j) === 'done' && !(mailBad(j) > 0);
      var h = mailHead(j, '寄出 ' + j.sent + '　略過 ' + j.skipped + '　' + mailFails(j));
      runOut.textContent = (ok ? '✅ ' : '⚠️ ') + h.text + (j.replayed ? '（沒有重寄，這是同一次寄送的結果）' : '');
      runOut.style.color = h.color;
    }
    runBtn.addEventListener('click', async function () {
      if (wkReq.lock) return;
      if (!window.confirm('立即寄一次每週週報給所有「有開啟」的部門窗口？')) return;
      var first = !wkReq.tried; wkReq.tried = true;
      runBtn.disabled = true; runOut.textContent = '寄送中…'; runOut.style.color = '#666';
      try {
        var r = await fetch('/api/send-weekly', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ request_id: wkReq.id, expected_last_run_id: wkReq.expected }) });
        var j = await r.json().catch(function (e) { if (r.ok) throw e; return {}; });
        if (!r.ok) throw mailError(r, j, '寄送失敗');
        wkShow(j);
        warnRecordPending(j, runOut);
        mailAfter(wkReq, j);
      } catch (e) {
        runOut.textContent = '';
        if (e.code === 'stale_view') {
          try { wkReq.expected = (await jget('/api/send-weekly/status')).last_run_id; } catch (x) { }
          showSendError(runOut, MAIL_STALE);
        } else await mailSendFailed(wkReq, e, first, runOut);
      }
      runBtn.disabled = !!wkReq.lock; runBtn.textContent = wkReq.lock || '立即試跑一次';
    });
    box.appendChild(U.el('div', { style: 'display:flex;align-items:center' }, [runBtn, runOut]));
    UI.openModal('系統設定（Super Admin）', box, { sticky: true });
  }

  // ---- 其他功能（移到左側成一項）：卡片式分類、全部靠左對齊 ----
  function renderMoreInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    var ft = document.getElementById('file-name-tag');
    var fn = _dataFile || (ft && ft.textContent.trim()) || '（未知）';
    host.appendChild(U.el('div', { class: 'scope-info', style: 'margin:0 0 14px;text-align:left' }, [U.el('span', { text: '目前資料檔：' + fn })]));

    function trigger(id) { return function () { var el = document.getElementById(id); if (el) el.click(); else UI.toast('找不到此功能', 'error'); }; }
    // 分類卡片容器
    var wrap = U.el('div', { style: 'display:flex;flex-wrap:wrap;gap:16px;align-items:flex-start' });
    host.appendChild(wrap);
    function card(title) {
      var c = U.el('div', { style: 'flex:1 1 320px;min-width:300px;max-width:460px;border:1px solid #e1e7ec;border-radius:10px;padding:12px 14px;background:#fff' });
      c.appendChild(U.el('div', { style: 'font-weight:700;font-size:15px;color:#1a7f4b;text-align:left;margin:0 0 10px;padding-left:8px;border-left:3px solid #1a7f4b' }, [U.el('span', { text: title })]));
      wrap.appendChild(c); return c;
    }
    // 靠左的功能列：粗體標題＋灰色說明，整顆按鈕 justify 靠左
    function item(c, label, desc, onClick) {
      var inner = U.el('span', { style: 'display:flex;flex-direction:column;align-items:flex-start;gap:1px;text-align:left;line-height:1.3' }, [
        U.el('span', { text: label, style: 'font-weight:600' }),
      ]);
      if (desc) inner.appendChild(U.el('span', { text: desc, style: 'font-size:12px;color:#8a97a3' }));
      var b = U.el('button', { class: 'btn btn-secondary', style: 'display:flex;justify-content:flex-start;text-align:left;width:100%;margin:0 0 8px;padding:9px 12px' }, [inner]);
      b.addEventListener('click', onClick); c.appendChild(b); return b;
    }

    // ① 說明文件（所有人）
    var cDoc = card('說明文件');
    item(cDoc, '使用說明', '系統怎麼用', trigger('help-btn'));
    item(cDoc, '資安說明', '弱點與處置邏輯', trigger('security-btn'));

    // ② 我的（登入者；免登入時也顯示我的紀錄）
    var cMine = card('我的');
    item(cMine, '我的操作紀錄', '查我何時申請／上傳／變更了什麼', openMyActivity);
    if (canWrite()) item(cMine, '批次修改紀錄', '查批次改過什麼、改錯整批復原', function () { openBatchEdits(null); });
    if (canWrite()) item(cMine, '轉單紀錄', '誰把弱點轉給誰、整批收回、跟 Excel 不一致的確認', function () { openTransfers(null); });
    if (me.authenticated && me.role === 'dept_admin') {
      var wcb = U.el('input', { type: 'checkbox' }); wcb.checked = !!me.weekly_report;
      wcb.addEventListener('change', async function () {
        try {
          var r = await fetch('/api/my-weekly', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: wcb.checked }) });
          if (r.ok) { me.weekly_report = wcb.checked; UI.toast(wcb.checked ? '已開啟：每週一自動寄你部門週報' : '已關閉每週週報', 'success'); }
          else { wcb.checked = !wcb.checked; UI.toast('設定失敗', 'error'); }
        } catch (e) { wcb.checked = !wcb.checked; UI.toast('設定失敗', 'error'); }
      });
      cMine.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:flex-start;text-align:left;cursor:pointer;padding:9px 12px;border:1px dashed #cfe3d8;border-radius:8px' }, [
        wcb, U.el('span', { style: 'display:flex;flex-direction:column;gap:1px' }, [
          U.el('span', { text: '每週一自動收我部門的週報', style: 'font-weight:600' }),
          U.el('span', { text: '方便向上報告；可隨時關', style: 'font-size:12px;color:#8a97a3' })]) ]));
    }

    if (!isSuper()) return;
    // ③ 資料管理（Super Admin）
    var cData = card('資料管理（Super Admin）');
    item(cData, '上傳新的彙總表', '重新選擇弱點彙總 Excel', trigger('reload-btn'));
    item(cData, '匯入檢核報告', '最近一次匯入：日期讀不到／缺期限／工作表或欄位不見／消失的項目', function () { openLatestImportReport(null); });
    item(cData, '清除暫存資料', '清掉本機暫存', trigger('clear-btn'));
    item(cData, '功能開關', '前端功能的開關', trigger('features-btn'));
    item(cData, '承辦狀態備份／還原', '處理進度／預計完成日／備註 匯出成檔，或從檔案匯回', openCaseBackup);

    // ④ 通知（Super Admin）
    var cMail = card('通知 Email（Super Admin）');
    item(cMail, 'Email／SMTP 設定', 'relay 主機／寄件人／備份信箱（排程在「自動寄信排程」）', openEmailSettings);
    item(cMail, '自動寄信排程', '每週自動寄盤點週報＋到期催辦（設定／預覽／測試／紀錄）', openAutoMail);
    item(cMail, '發信紀錄', '逐封寄送結果（成功／失敗／轉窗口）', openMailLog);

    // ⑤ 權限與系統（Super Admin）
    var cSys = card('權限與系統（Super Admin）');
    item(cSys, '員工名錄', '名錄、群組信箱、匯入 AD 名單與上次結果', function () { openDirectoryAdmin(false); });
    item(cSys, '帳號與權限', '登入帳號的角色、部門、信箱', openUserAdmin);
    item(cSys, '角色設定', '管理員、全公司唯讀、主管、部門窗口；暫停待確認與清單匯出', openRoleAdmin);
    item(cSys, 'AD 登入設定', 'LDAP／員編／測試連線', openAdSettings);
    item(cSys, '系統設定', '登入時數等一般設定（需登入）', openGeneralSettings);
  }

  // 週報範圍：部門＋工作表兩個下拉（選了就整份週報、各頁籤、下鑽都只算這個範圍）
  function reportFilterBar(onChange) {
    var bar = U.el('div', { style: 'display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin:4px 0 12px;padding:8px 12px;background:#f0f6f3;border:1px solid #cfe3d8;border-radius:8px' });
    var dSel = U.el('select', { style: 'padding:5px 8px;font-size:14.5px;border:1px solid #cfd8d3;border-radius:6px;min-width:160px' });
    var sSel = U.el('select', { style: 'padding:5px 8px;font-size:14.5px;border:1px solid #cfd8d3;border-radius:6px;min-width:220px' });
    dSel.appendChild(U.el('option', { value: '__all__', text: '全部門' }));
    sSel.appendChild(U.el('option', { value: '', text: '全部工作表（一起算）' }));
    bar.appendChild(U.el('b', { text: '範圍：' }));
    bar.appendChild(U.el('label', { style: 'display:inline-flex;gap:6px;align-items:center' }, [U.el('span', { text: '部門' }), dSel]));
    bar.appendChild(U.el('label', { style: 'display:inline-flex;gap:6px;align-items:center' }, [U.el('span', { text: '工作表' }), sSel]));
    bar.appendChild(U.el('span', { style: 'color:#6b7a73;font-size:13px', text: '（記在這台瀏覽器；下次開啟沿用）' }));
    Promise.all([jget('/api/departments').catch(function () { return []; }), jget('/api/sheets').catch(function () { return []; })]).then(function (r) {
      (r[0] || []).forEach(function (d) { dSel.appendChild(U.el('option', { value: d, text: d })); });
      (r[1] || []).forEach(function (x) { sSel.appendChild(U.el('option', { value: x.sheet_key, text: x.sheet_key + '（未結 ' + x.open + '）' })); });
      dSel.value = curDept() || '__all__';
      sSel.value = curSheet() || '';
      if (sSel.value !== (curSheet() || '')) { _sheetPick = null; _lsSet('wx_sheet', null); }   // 選過的表已不在這份報告
    });
    dSel.addEventListener('change', function () { _deptPick = dSel.value; _lsSet('wx_dept', dSel.value); onChange(); });
    sSel.addEventListener('change', function () { _sheetPick = sSel.value || null; _lsSet('wx_sheet', sSel.value || null); onChange(); });
    return bar;
  }

  // ---- 主管週報（應申請未申請／已申請／預計完成彙總／落後；可列印存 PDF） ----
  var _lastReport = null;
  async function renderReportInto(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    var s;
    try { s = await jget('/api/report?' + qd()); }
    catch (e) { host.appendChild(U.el('p', { class: 'empty-hint', text: '尚無資料，請先匯入。' })); return; }
    _lastReport = s;
    var scope = ((s.department && s.department !== '全部') ? s.department : '全部門') + (curSheet() ? '・' + curSheet() : '');

    // 標題列＋列印鈕
    var headRow = U.el('div', { class: 'panel-head', style: 'display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap' }, [
      U.el('h3', { text: '主管週報 — ' + scope + '（' + s.today + '）' }),
    ]);
    var btnWrap = U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap' });
    var printBtn = U.el('button', { class: 'btn btn-primary btn-sm', text: '列印 / 存 PDF' });
    printBtn.addEventListener('click', function () { printReport(s); });
    btnWrap.appendChild(printBtn);
    var qBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '季度總覽（列印 / PDF）' });
    qBtn.addEventListener('click', function () { printQuarter(s); });
    btnWrap.appendChild(qBtn);
    // 一鍵發送：Super Admin 或 部門窗口(dept_admin) 可發；SMTP 設定本身仍只給 super
    if (isAdminRole()) {
      var sendBtn = U.el('button', { class: 'btn btn-secondary btn-sm', text: '一鍵發送' });
      sendBtn.addEventListener('click', openSendReminders);
      btnWrap.appendChild(sendBtn);
    }
    headRow.appendChild(btnWrap);
    host.appendChild(headRow);
    host.appendChild(reportFilterBar(function () { renderReportInto(host); }));


    // 選了特定部門 → 清單裡每列部門都一樣,「部門」欄多餘,隱藏(全部門時才顯示,用來分辨)
    var showDept = !(s.department && s.department !== '全部');

    function matchRow(r, terms) {
      var hay = [r.owner, r.host, r.name, r.plugin_id, r.severity, r.effective_due,
        r.target_date, cellVal(r, 'overdue_days'), r.track_note,
        r.department].join(' ').toLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) >= 0; });
    }
    // 一個清單頁籤：自帶搜尋框(找人/IP/弱點/逾期天數,空白分隔 AND)，即時過濾該清單
    function listTab(container, title, rows) {
      var search = U.el('input', { type: 'search', placeholder: '搜尋：負責人／主機 IP／弱點／逾期天數…（可空格分隔多字）' });
      search.style.cssText = 'width:100%;max-width:520px;margin:2px 0 8px;padding:8px 10px;border:1px solid #cdd5dd;border-radius:8px;font-size:14px';
      container.appendChild(search);
      var box = U.el('div'); container.appendChild(box);
      function draw() {
        box.innerHTML = '';
        var terms = (search.value || '').toLowerCase().split(/\s+/).filter(function (t) { return t; });
        var list = terms.length ? rows.filter(function (r) { return matchRow(r, terms); }) : rows;
        var hit = reportTable(box, title, list, renderReportInto, showDept);
        if (!hit) box.appendChild(U.el('p', { class: 'empty-hint',
          text: terms.length ? '找不到符合「' + search.value.trim() + '」的項目。' : '目前無項目。' }));
      }
      search.addEventListener('input', draw);
      draw();
    }

    // 送審中分頁上方的申請統計列（V2.115，使用者 2026-11-26：「沒地方統計我們申請多少筆了」）
    // 一行數字、每個都能點、點了篩下面的清單。以「弱點」計（同一弱點多列算一次）；
    // 還在等＝送審中＋已有核准又送續申請；已核准／其他＝操作紀錄回推的歷史（含已不在最新一批的）
    function applyStatsTab(c, s) {
      var st = s.apply_stats || {};
      var wait = s.apply_wait_list || [];
      var done = (s.approved_list || []).concat(s.apply_other_list || []);
      var sd = s.submit_stale_days || 14;
      var SETS = {
        all: { t: '累計申請（還在等＋已核准＋其他）', rows: wait.concat(done) },
        wait: { t: '還在等', rows: wait },
        w7: { t: '還在等・7 天內', rows: wait.filter(function (r) { return r.wait_bucket === 'w7'; }) },
        w14: { t: '還在等・' + (sd > 7 ? '8～' + sd : sd) + ' 天', rows: wait.filter(function (r) { return r.wait_bucket === 'w14'; }) },
        wov: { t: '還在等・超過 ' + sd + ' 天（送審逾時）', rows: wait.filter(function (r) { return r.wait_bucket === 'wov'; }) },
        ok: { t: '經送審後資安核准（歷次）', rows: s.approved_list || [] },
        other: { t: '其他結果（弱點已結案／改標資安已確認／送審中被拿掉／來源已移除）', rows: s.apply_other_list || [] }
      };
      var cur = 'wait';
      var bar = U.el('div', { style: 'background:#fff6dc;border-radius:6px;padding:8px 12px;margin:6px 0 10px;display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center' });
      var info = U.el('p', { class: 'empty-hint', style: 'margin:0 0 6px' });
      var box = U.el('div');
      c.appendChild(bar); c.appendChild(info); c.appendChild(box);
      function btn(k, label, color) {
        var b = U.el('button', { type: 'button', style: 'font:inherit;background:none;border:none;cursor:pointer;padding:2px 6px;border-radius:4px' + (cur === k ? ';background:#fff;box-shadow:0 0 0 2px #0c6b37' : '') });
        b.appendChild(document.createTextNode(label + ' '));
        b.appendChild(U.el('b', { text: String(SETS[k].rows.length), style: 'font-size:16px;text-decoration:underline;color:' + color }));
        b.addEventListener('click', function () { cur = k; draw(); });
        return b;
      }
      function sep() { return U.el('span', { text: '｜', style: 'color:#bbb' }); }
      function draw() {
        bar.innerHTML = '';
        bar.appendChild(btn('all', '累計申請', '#1d2a24')); bar.appendChild(sep());
        bar.appendChild(btn('ok', '資安已核准', '#0c6b37'));
        bar.appendChild(btn('other', '其他', '#555')); bar.appendChild(sep());
        bar.appendChild(btn('wait', '還在等', '#1d2a24'));
        bar.appendChild(document.createTextNode('：'));
        bar.appendChild(btn('w7', '7天內', '#2f6fb5'));
        if (sd > 7) bar.appendChild(btn('w14', '8～' + sd + '天', '#a86400'));
        bar.appendChild(btn('wov', '超過' + sd + '天', '#b3261e'));
        info.textContent = '以申請次數計（同一弱點 Excel 有多列只算一次；撤回再送、核准後再申請各算一次）。累計＝還在等＋已核准＋其他。'
          + '天數從標「送審中」那天算（是你得到消息、改狀態的日子，不一定是承辦真正送出日）。'
          + (st.renewal ? '還在等含 ' + st.renewal + ' 筆「已有核准又送續申請」。' : '')
          + (st.avg_days != null ? '資安平均 ' + st.avg_days + ' 天核准、最久 ' + st.max_days + ' 天（' + (st.days_n || 0) + '／' + (st.approved || 0) + ' 筆有起算日）。' : '')
          + '已核准與其他是從操作紀錄回推；跟總覽「已核准展延／例外」（Excel 現況）口徑不同。';
        box.innerHTML = '';
        submitTable(box, SETS[cur].t, SETS[cur].rows);
      }
      draw();
    }

    function submitTable(host, title, rows) {
      var search = U.el('input', { type: 'search', placeholder: '搜尋：負責人／主機 IP／弱點…（可空格分隔多字）' });
      search.style.cssText = 'width:100%;max-width:520px;margin:2px 0 8px;padding:8px 10px;border:1px solid #cdd5dd;border-radius:8px;font-size:14px';
      var box = U.el('div');
      host.appendChild(search); host.appendChild(box);
      var RES = { ok: '資安已核准', closed: '弱點已結案', cancel: '送審中被拿掉', confirmed: '改標資安已確認', gone: '來源已移除或非未結' };
      function draw() {
        box.innerHTML = '';
        var terms = (search.value || '').toLowerCase().split(/\s+/).filter(function (t) { return t; });
        var list = terms.length ? rows.filter(function (r) { return matchRow(r, terms); }) : rows;
        if (!list.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: terms.length ? '找不到符合「' + search.value.trim() + '」的項目。' : '目前無項目。' })); return; }
        var hd = headWithListExport(title + '（' + list.length + '）', function () { return list; });
        // 申請清單專用匯出：含送審日、天數、結果、結束日（裁判判定：匯出要跟畫面對得起來；已不在最新一批的也匯出）
        var ab = U.el('button', { class: 'btn btn-secondary btn-sm', text: '匯出申請清單 (CSV)' });
        ab.addEventListener('click', function () {
          exportRowsCSV([['no', '#'], ['owner', '負責人'], ['name', '弱點'], ['plugin_id', 'Plugin'], ['host', '主機'], ['severity', '嚴重度'],
            ['effective_due', '到期日'], ['apply_kind', '申請'], ['submit_at', '送審日'], ['days', '等了／花了幾天'],
            ['result', '結果'], ['done_at', '結束日'], ['department', '部門']],
            list.map(function (r, i) {
              var dn = r.apply_result != null;
              return Object.assign({}, r, { no: i + 1, apply_kind: dn ? (r.apply_type || '') + '申請' : cellVal(r, 'progress'),
                days: dn ? r.apply_days : r.submit_days, result: dn ? (RES[r.apply_result] || '') : '還在等' });
            }), title);
        });
        hd.appendChild(ab); box.appendChild(hd);
        var heads = ['#', '負責人', '弱點', '嚴重度', '主機', '到期日', '逾期天數', '處理進度', '送審日', '等了／花了幾天', '結果', '結束日', '預計完成日', '追蹤備註', '部門', '操作'];
        var table = U.el('table', { class: 'tracking-table' });
        table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
        var tb = U.el('tbody');
        list.forEach(function (r, i) {
          var isDone = r.apply_result != null;
          var days = isDone ? r.apply_days : r.submit_days;
          var late = !isDone && r.wait_bucket === 'wov';
          var dTd = U.el('td', { text: days == null ? '—' : String(days) + (late ? '（逾時）' : '') });
          if (late) { dTd.style.color = '#b3261e'; dTd.style.fontWeight = '700'; }
          var prog = isDone ? U.el('td', { text: (r.apply_type || '') + '申請' })
            : paintSubmit(U.el('td', { text: cellVal(r, 'progress') + (r.renewal ? '（續申請）' : '') }), r);
          var td = r.target_date || '—';
          if (r.target_overdue) td += '（已過）';
          tb.appendChild(U.el('tr', {}, [U.el('td', { text: String(i + 1) }), U.el('td', { text: r.owner || '未指派' }),
            clipTd(r.name || r.plugin_id || '', 280), U.el('td', { text: r.severity || '' }), clipTd(r.host || '', 220),
            dueTd(r),
            U.el('td', { text: (r.overdue_days != null && r.overdue_days > 0) ? String(r.overdue_days) : '—' }),
            prog, U.el('td', { text: r.submit_at || '—' }), dTd,
            U.el('td', { text: isDone ? (RES[r.apply_result] || '') : '還在等' }), U.el('td', { text: r.done_at || '' }),
            U.el('td', { text: td }), clipTd(r.track_note || '', 200), U.el('td', { text: r.department || '' }),
            opsCell(r, function () { renderReportInto(document.getElementById('webext-view-body')); })]));
        });
        table.appendChild(tb); box.appendChild(table); makeSortable(table);
      }
      search.addEventListener('input', draw);
      draw();
    }

    // 列印週報要帶比較數字：每次畫週報都重抓（不管停在哪一頁；換部門不會留到上一個部門的數字）
    _lastCompare = null;
    jget('/api/compare?' + qd(_cmpPrev ? { prev: _cmpPrev } : {})).then(function (cp) { _lastCompare = cp; }).catch(function () { });
    // Excel 式頁籤：總覽(KPI 三表) / 處置落點 / 應申請未申請 / 落後，一次一張、不用長捲
    renderTabs(host, [
      { label: '總覽', render: function (c) {
          var notApply = Math.max(s.unresolved - s.apply_universe, 0);   // 暫無需申請：未結、尚未達申請時機
          var pg = s.progress || {};
          // ① 分解表放最前面（使用者 2026-10-07）：未結 → 需申請／暫無需申請 → 應申請未申請／已核准 → 承辦進度
          applyTree(c, s, notApply);
          // ①-2 到期倒數緊接在分解樹下（V2.109，使用者 2026-11-23：「看不出誰逾期、誰快到期」；核心＝不掉球、提前通知）
          //   分解樹看「申請流程走到哪」，這張看「時間上誰危險」；同一張圖、同一組數字（s.due_fine），只是搬到最上面
          var bar = U.el('div', { style: 'margin:4px 0 14px;max-width:760px' });
          bar.appendChild(U.el('div', { class: 'panel-head' }, [U.el('h3', { text: '到期倒數（未結案·真正到期日，以今天為準）' })]));
          // 分段跟下鑽的到期篩選同一套（使用者 2026-10-07）：已逾期／14／30／60／90／120／180／360／360 以上／無到期日
          var FINE = [['overdue', '已逾期', { band: '已逾期' }, '#c0392b'], ['d14', '14 天內', { due_min: '0', due_max: '14' }, '#e53935'],
            ['d30', '15–30 天', { due_min: '15', due_max: '30' }, '#ef6c00'], ['d60', '31–60 天', { due_min: '31', due_max: '60' }, '#f9a825'],
            ['d90', '61–90 天', { due_min: '61', due_max: '90' }, '#c0ca33'], ['d120', '91–120 天', { due_min: '91', due_max: '120' }, '#7cb342'],
            ['d180', '121–180 天', { due_min: '121', due_max: '180' }, '#43a047'], ['d360', '181–360 天', { due_min: '181', due_max: '360' }, '#26a69a'],
            ['d360plus', '360 天以上', { due_min: '361' }, '#90a4ae'], ['no_due', '無到期日', { no_due: 'true' }, '#cfd8dc']];
          var df = s.due_fine || {};
          hbarChart(bar, FINE.filter(function (x) { return x[0] !== 'no_due' || df.no_due; }).map(function (x) {
            return { label: x[1], value: df[x[0]] || 0, color: x[3], key: x[0], onClick: function () { openFindings(x[1] + '（到期倒數）', x[2]); } };
          }));
          c.appendChild(bar);
          // V3.001（U3/U4）：總覽只留「分解圖＋到期倒數」，不再一路往下長；分解圖已有的數字不再用卡片重複一次。
          // 其他統計（高風險、未回報預計完成日、待追查、嚴重度、趨勢）在「統計」分頁。
          // 設計檢核 #7：搬走的卡片裡有「會掉球」的，> 0 時在總覽留一排可點的提醒
          var pg0 = s.progress || {};
          var alerts = [['高風險且逾期', s.high_risk_overdue, function () { openFindings('高風險且逾期', { risk: 'high', band: '已逾期' }); }],
            ['備註有寫、進度沒設', pg0.note_no_progress, function () { openFindings('⚠ 待補處理進度（追蹤備註有寫、處理進度沒設）', { note_no_progress: 'true' }); }],
            ['未回報預計完成日', (s.target || {}).no_target, function () { openFindings('未回報預計完成日', { no_target: 'true' }); }]]
            .filter(function (a) { return a[1]; });
          var al = U.el('div', { style: 'display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:6px 0' }, [U.el('span', { text: '其他提醒：', style: 'font-weight:700;color:#5a2a26' })]);
          alerts.forEach(function (a) {
            var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: a[0] + ' ' + a[1], style: 'border-color:#e0b4ae;color:#a8281d' });
            b.addEventListener('click', a[2]); al.appendChild(b);
          });
          al.appendChild(U.el('span', { class: 'empty-hint', style: 'margin:0', text: alerts.length ? '（更多在「統計」分頁）' : '沒有其他提醒（嚴重度、趨勢在「統計」分頁）' }));
          c.appendChild(al);
      } },
      { label: '逾期（' + s.overdue_list.length + '）', zero: !(s.overdue_list.length), hot: !!(s.overdue_list.length), render: function (c) {
          listTab(c, '逾期清單（已逾到期日）', s.overdue_list);
      } },
      { label: '待追查（' + (s.flagged_list || []).length + '）', zero: !((s.flagged_list || []).length), hot: !!((s.flagged_list || []).length), render: function (c) {
          listTab(c, '待追查清單（聲稱申請或完成，來源未反映）', s.flagged_list || []);
      } },
      { label: '應申請未申請（' + s.need_apply_list.length + '）', zero: !(s.need_apply_list.length),
        hot: s.need_apply_list.some(function (r) { return r.overdue_days != null && r.overdue_days > 0; }), render: function (c) {
          listTab(c, '應申請未申請清單', s.need_apply_list);
      } },
      { label: '要申請（' + (s.apply_intent_list || []).length + '）', zero: !((s.apply_intent_list || []).length), render: function (c) {
          listTab(c, '要申請展延／例外（已標註要申請，來源尚未反映）', s.apply_intent_list || []);
      } },
      // 送審中（等核准）（2026-10-19）：承辦已送資安、Excel 還沒更新；送審逾時的排前面
      { label: '送審中（等核准）（' + (s.submitted_count || 0) + '）', zero: !((s.submitted_count || 0) || ((s.apply_stats || {}).total || 0)), render: function (c) {
          c.appendChild(U.el('p', { class: 'empty-hint', text: '承辦已送出展延／例外申請，資安還沒核准（Excel 未更新）。到期日不變、仍算未結／逾期；資安 Excel 更新後匯入時自動解除。送審超過 '
            + (s.submit_stale_days || 14) + ' 天標「送審逾時」，並列入待追查。' }));
          applyStatsTab(c, s);
      } },
      // 資安已確認（待更新）（2026-10-28）：系統當已結、Excel 還沒更新；附證據欄
      { label: '資安已確認（待更新）（' + (s.sec_confirmed_list || []).length + '）', zero: !((s.sec_confirmed_list || []).length), render: function (c) {
          c.appendChild(U.el('p', { class: 'empty-hint', text: '資安已確認修好／結案、來源 Excel 還沒更新。系統已把這些當已結案（不算未結、逾期、需申請）；Excel 原資料沒改。'
            + 'Excel 改為結案後匯入時自動解除。Excel 未結 ' + (s.excel_unresolved != null ? s.excel_unresolved : '—') + ' ＝ 系統未結 ' + s.unresolved + ' ＋ 資安已確認 ' + (s.sec_confirmed_count || 0)
            + '。確認超過 ' + (s.confirm_stale_days || 14) + ' 天 Excel 仍未結標「確認逾期未更新」（目前 ' + (s.sec_confirmed_stale_count || 0) + ' 筆），並列入待追查。' }));
          confirmedTable(c, s.sec_confirmed_list || [], function () { renderReportInto(host); });
      } },
      { label: '統計', render: function (c) {
          var pg = s.progress || {};
          // 設計檢核 #14：三個數字相加＝高風險未結，跟下面嚴重度圓餅對得起來
          var hrSoon = Math.max((s.high_risk || 0) - (s.high_risk_only || 0) - (s.high_risk_overdue || 0), 0);
          kpiCards(c, '風險（Critical＋High）', [
            { label: '高風險未結（全部）', value: s.high_risk, drill: function () { openFindings('高風險未結', { risk: 'high' }); } },
            { label: '其中已逾期', value: s.high_risk_overdue, danger: true, drill: function () { openFindings('高風險且逾期', { risk: 'high', band: '已逾期' }); } },
            { label: '其中 30 天內到期', value: hrSoon, danger: true, drill: function () { openFindings('高風險、30 天內到期', { risk: 'high', due_min: '0', due_max: '30' }); } },
            { label: '其餘（30 天後）', value: s.high_risk_only, drill: function () { openFindings('高風險未結（不含已逾期、近期到期）', { risk: 'high_only' }); } },
          ]);
          kpiCards(c, '承辦回報', [
            { label: '未回報預計完成日', value: s.target.no_target, danger: true, drill: function () { openFindings('未回報預計完成日', { no_target: 'true' }); } },
            { label: '待追查', value: pg.flagged || 0, danger: true, drill: function () { openFindings('待追查（聲稱申請或完成，來源未反映）', { flagged: 'true' }); } },
            { label: '備註有寫、進度沒設', value: pg.note_no_progress || 0, danger: true, drill: function () { openFindings('⚠ 待補處理進度（追蹤備註有寫、處理進度沒設）', { note_no_progress: 'true' }); } },
            { label: '已回報', value: pg.reported || 0, drill: function () { openFindings('已回報的弱點（處理進度／預計完成日／追蹤備註）', { reported: 'true' }); } },
          ]);
          // ③ 視覺：嚴重度圓餅（可點下鑽）；到期倒數已搬到分解樹正下方（V2.109）
          var vis = U.el('div', { style: 'display:flex;gap:28px;flex-wrap:wrap;align-items:flex-start;margin:10px 0' });
          var pie = U.el('div', { style: 'flex:1 1 300px;min-width:280px;max-width:520px' });
          pie.appendChild(U.el('div', { class: 'panel-head' }, [U.el('h3', { text: '嚴重度分佈（未結案）' })]));
          var sevItems = severityItems(s.severity, function (k) { openFindings(k + '（嚴重度）', { severity: k }); });
          if (sevItems.length) donutChart(pie, sevItems, '未結'); else pie.appendChild(U.el('p', { class: 'empty-hint', text: '無未結案。' }));
          vis.appendChild(pie);
          c.appendChild(vis);

          // ⑤ 未結趨勢折線 + 本週變化一句話
          var trendBox = U.el('div'); c.appendChild(trendBox);
          var tp = {}; if (s.department && s.department !== '全部') tp.department = s.department;
          jget('/api/trend?' + qd(tp)).then(function (tr) {
            if (!tr || tr.length < 2) return;
            var labels = tr.map(function (x) { return (x.date || '').slice(5); });
            svgLineChart(trendBox, labels, [
              { name: '未結', color: '#1a7f4b', values: tr.map(function (x) { return x.open; }) },
              { name: '其中逾期', color: '#c0392b', values: tr.map(function (x) { return x.overdue; }) },
            ], '未結趨勢（每次匯入）');
          }).catch(function () { });
          if (s.change && s.change.has_prev) {
            c.appendChild(U.el('p', { class: 'empty-hint', text: '本期變化（本批 vs 上批）：新增 ' + s.change.new + '、解決 ' + s.change.resolved + (s.change.moved_in || s.change.moved_out ? '、換人移入 ' + s.change.moved_in + '、換人移出 ' + s.change.moved_out : '') + '，淨變化 ' + (s.change.delta > 0 ? '+' : '') + s.change.delta + '。' }));
          }

      } },
      { label: '負責人', render: function (c) { renderOwnerInto(c); } },       // 併入：誰還有幾支＋狀態(每格下鑽)
      { label: '到期倒數', render: function (c) { renderDueSoonInto(c); } },    // 併入：14/30/60/90 分桶(含 14 天申請行動線)
      { label: '處置落點', render: function (c) { renderStageLanding(c, s); } },
      { label: '與上次比較', render: function (c) { compareSection(c); } },   // 2026-10-07：獨立一頁
    ], 'report');
  }

  // KPI 指標表：統一成與「處置落點」同款綠底表格(項目｜數值)；數值可標紅、可下鑽；整表可匯出。
  function kpiTable(host, title, rows) {
    host.appendChild(headWithExport(title, [['label', '項目'], ['value', '數值']], function () { return rows; }));
    var table = U.el('table', { class: 'tracking-table' });   // 滿版(與其他表一致)
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, [U.el('th', { text: '項目' }), U.el('th', { text: '數值' })])]));
    var tb = U.el('tbody');
    rows.forEach(function (r) {
      var v = U.el('td', { text: (r.value == null ? '—' : String(r.value)) });
      if (r.danger && r.value) v.style.color = '#c0392b';
      if (r.drill && r.value) {
        v.style.cursor = 'pointer'; v.style.fontWeight = '600'; v.title = '點我看明細';
        if (!r.danger) v.style.color = '#1a7f4b';
        v.addEventListener('click', r.drill);
      }
      tb.appendChild(U.el('tr', {}, [U.el('td', { text: r.label }), v]));
    });
    table.appendChild(tb); host.appendChild(table);
  }

  // 緊湊 KPI 卡片格：一組小標 + 一排數字磚(數字大、標籤小)，取代一疊 2 欄表，省約 4/5 空間。
  // items=[{label,value,danger,drill}]；danger→紅、drill→可點(綠、hover)。
  // ── 與上次匯入比較（2026-10-07）：主管看數字；每個數字可點，開的是同一個下鑽視窗（多一欄「變了什麼」）──
  // 差額顏色：變好綠、變差紅。哪個方向算好看指標性質（未結/逾期變少＝好；核准/送審變多＝好）。
  var CMP_GOOD_DOWN = { unresolved: 1, overdue: 1, soon: 1, high_only: 1, apply_universe: 1, need_apply: 1, nodue: 1, todo: 1 };
  var CMP_GOOD_UP = { applied: 1, wip: 1, subext: 1, subexc: 1, rescan: 1 };
  var _cmpPrev = null;   // 使用者選的「跟哪一次比」（null＝前一批）
  var _lastCompare = null;
  // 列印版：只放數字（主管看），不放清單
  function cmpPrintBlock(esc) {
    var cp = _lastCompare;
    if (!cp || !cp.has_prev) return '';
    var rows = cp.metrics.map(function (m) {
      return '<tr><td style="text-align:left">' + esc(m.label) + '</td><td>' + (m.prev == null ? '未記錄' : m.prev) + '</td><td>' + m.cur
        + '</td><td>' + (m.delta == null ? '—' : (m.delta > 0 ? '+' : '') + m.delta) + '</td></tr>';
    }).join('');
    var ev = cp.events.filter(function (e) { return e.n; }).map(function (e) { return esc(e.label) + ' ' + e.n; }).join('　·　');
    return '<div class="block"><b>與上次匯入比較（上次＝' + esc(fmtMin(cp.prev.asof)) + '）</b><br>' + esc(cp.summary)
      + '<table><thead><tr><th>項目</th><th>上次</th><th>本次</th><th>差額</th></tr></thead><tbody>' + rows + '</tbody></table>'
      + (ev ? '<div>本期變動：' + ev + '</div>' : '') + '</div>';
  }
  function compareSection(host) {
    var wrap = U.el('div', { style: 'margin:12px 0 16px;border:1px solid #cfe0d6;border-radius:10px;padding:10px 12px;background:#fbfdfc' });
    host.appendChild(wrap);
    function render() {
      wrap.innerHTML = '';
      var head = U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:6px' },
        [U.el('span', { text: '與上次匯入比較', style: 'font-weight:700;font-size:16px;color:#0f5f35' })]);
      wrap.appendChild(head);
      var body = U.el('div', { text: '讀取中…', style: 'color:#6b7a73' }); wrap.appendChild(body);
      var q = {}; if (_cmpPrev) q.prev = _cmpPrev;
      jget('/api/compare?' + qd(q)).then(function (cp) {
        _lastCompare = cp;   // 列印週報時帶這份
        body.innerHTML = '';
        if (!cp.has_prev) { body.appendChild(U.el('p', { class: 'empty-hint', text: cp.reason || '無法比較' })); return; }
        // 兩批判斷規則版本不同（就地重算後）：差額可能含規則變更的影響（GPT 檢核 #8）
        if (cp.rules_note) body.appendChild(U.el('div', { text: '⚠ ' + cp.rules_note,
          style: 'margin:0 0 8px;padding:6px 10px;background:#fff6e5;border:1px solid #f0c36d;border-radius:6px;color:#7a4a00;font-size:13.5px' }));
        // 選「跟哪一次比」
        var sel = U.el('select', { style: 'padding:3px 8px;border:1px solid #cdd5dd;border-radius:6px;font-size:13.5px' });
        (cp.batches || []).filter(function (b) { return !b.is_latest; }).forEach(function (b) {
          var o = U.el('option', { value: String(b.id), text: fmtMin(b.imported_at) + '　' + (b.source_file || '') + '（' + b.row_count + ' 列）' });
          if (cp.prev && b.id === cp.prev.id) o.selected = true;
          sel.appendChild(o);
        });
        sel.addEventListener('change', function () { _cmpPrev = sel.value; render(); });
        head.appendChild(U.el('span', { text: '跟', style: 'color:#6b7a73;font-size:13.5px' })); head.appendChild(sel);
        head.appendChild(U.el('span', { text: '比；上次＝那批被換掉當下（' + (fmtMin(cp.prev.asof)) + '）的狀態，本次＝現在', style: 'color:#6b7a73;font-size:13px' }));
        if (isSuper()) {
          var mg = U.el('button', { class: 'btn btn-sm', text: '匯入批次管理', style: 'margin-left:auto' });
          mg.addEventListener('click', function () { openBatchManager(render); });
          head.appendChild(mg);
        }
        body.appendChild(U.el('div', { text: cp.summary, style: 'font-weight:700;font-size:15px;margin:2px 0 8px;color:#2a3430' }));
        var lay = U.el('div', { style: 'display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start' });
        body.appendChild(lay);
        // 數字表
        var t = U.el('table', { class: 'tracking-table', style: 'width:auto;min-width:420px;margin:0' });
        t.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項目', '上次', '本次', '差額'].map(function (h) { return U.el('th', { text: h }); }))]));
        var tb = U.el('tbody');
        function numCell(txt, onClick, style) {
          var td = U.el('td', { text: txt, style: 'font-weight:700;font-size:15px;' + (style || '') });
          if (onClick) { td.style.cursor = 'pointer'; td.style.textDecoration = 'underline dotted'; td.title = '點我看清單'; td.addEventListener('click', onClick); }
          return td;
        }
        function open(label, extra) {
          var pm = Object.assign({ _src: '/api/compare/rows' }, extra); if (_cmpPrev) pm.prev = _cmpPrev;
          openFindings(label, pm);
        }
        cp.metrics.forEach(function (m) {
          var sub = /^　/.test(m.label);
          var unk = m.prev == null;
          var dcol = '#6b7a73';
          if (!unk && m.delta) {
            var good = CMP_GOOD_DOWN[m.key] ? m.delta < 0 : (CMP_GOOD_UP[m.key] ? m.delta > 0 : null);
            dcol = good == null ? '#6b7a73' : (good ? '#1a7f4b' : '#c0392b');
          }
          tb.appendChild(U.el('tr', {}, [
            U.el('td', { text: m.label, style: 'text-align:left;' + (sub ? 'color:#55625c' : 'font-weight:600') }),
            unk ? U.el('td', { text: '未記錄', title: '這批是補算的舊資料，當時的承辦進度沒有拍下來', style: 'color:#9aa5a0' })
              : numCell(String(m.prev), m.prev ? function () { open(m.label.trim() + '（上次）', { metric: m.key, side: 'prev' }); } : null),
            numCell(String(m.cur), m.cur ? function () { open(m.label.trim() + '（本次）', { metric: m.key, side: 'cur' }); } : null),
            unk ? U.el('td', { text: '—', style: 'color:#9aa5a0' })
              : numCell((m.delta > 0 ? '+' : '') + m.delta, function () { open(m.label.trim() + '（進出明細）', { metric: m.key, side: 'both' }); }, 'color:' + dcol),
          ]));
        });
        t.appendChild(tb); lay.appendChild(t);
        // 本期變動
        var evBox = U.el('div', { style: 'flex:1 1 280px;min-width:260px' });
        evBox.appendChild(U.el('div', { text: '本期變動（點數字看是哪幾筆）', style: 'font-weight:700;color:#0f5f35;margin-bottom:6px' }));
        var TONE = { good: '#1a7f4b', bad: '#c0392b', info: '#55625c' };
        cp.events.forEach(function (e) {
          evBox.appendChild(U.el('div', { style: 'display:flex;justify-content:space-between;gap:10px;padding:4px 8px;border-bottom:1px solid #edf2ef' }, [
            U.el('span', { text: e.label }),
            numCell(String(e.n), e.n ? function () { open(e.label, { event: e.key }); } : null, 'color:' + (e.n ? TONE[e.tone] : '#9aa5a0'))]));
        });
        lay.appendChild(evBox);
        // 對帳等式
        var eq = cp.equation;
        body.appendChild(U.el('div', { text: '對帳：' + eq.text + (eq.ok ? '　✓ 等於本次未結 ' + eq.cur_open : '　✗ 對不上（本次未結 ' + eq.cur_open + '），請回報'),
          style: 'margin-top:8px;font-size:13px;color:' + (eq.ok ? '#1a7f4b' : '#c0392b') }));
        if (!cp.progress_recorded) body.appendChild(U.el('div', { class: 'empty-hint', text: '「上次」的承辦進度未記錄：這批是補算的舊資料。從下一次匯入起會自動記錄。' }));
      }).catch(function () { body.textContent = '讀取失敗'; });
    }
    render();
  }

  // 匯入批次管理（Super Admin）：列出每次匯入，可刪匯錯的那批（刪前伺服器會先備份 DB）
  function openBatchManager(onDone) {
    var box = U.el('div', { text: '讀取中…' });
    UI.openModal('匯入批次管理', box, { stack: true });
    jget('/api/batches').then(function (bs) {
      box.innerHTML = '';
      box.appendChild(U.el('p', { class: 'empty-hint', text: '匯錯檔可以刪掉那一批：連同它造成的變化紀錄一起刪；刪的是最新批，就回到前一批。刪之前伺服器會自動備份資料庫。承辦填的進度、備註不受影響。' }));
      var t = U.el('table', { class: 'tracking-table' });
      t.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項次', '匯入時間', '檔名', '列數', '', '檢核', ''].map(function (h) { return U.el('th', { text: h }); }))]));
      var tb = U.el('tbody');
      bs.forEach(function (b, bi) {
        // V2.110 匯入檢核報告：有報告的批次可點開
        // 報告產生失敗／沒有報告都不能顯示成「無問題」（GPT 檢核 #5）
        var rlab = !b.has_report ? '—' : b.report_error ? '檢核報告（產生失敗）'
          : (b.report_issues === 0 ? '檢核報告（無問題）' : b.report_issues ? '檢核報告（' + b.report_issues + '）' : '檢核報告');
        var rpt = U.el('button', { class: 'btn btn-sm', text: rlab, style: b.report_error ? 'color:#c0392b' : '' });
        if (!b.has_report) rpt.disabled = true;
        rpt.addEventListener('click', function () { openLatestImportReport(b.id); });
        var del = U.el('button', { class: 'btn btn-sm', text: '刪除這批', style: 'color:#c0392b' });
        if (bs.length < 2) del.disabled = true;
        del.addEventListener('click', async function () {
          var ok = window.prompt('確定刪除 ' + fmtMin(b.imported_at) + ' 匯入的「' + (b.source_file || '') + '」？要刪請輸入：刪除');
          if (ok !== '刪除') return;
          var r = await fetch('/api/batches/' + b.id, { method: 'DELETE' });
          var j = await r.json().catch(function () { return {}; });
          if (!r.ok) { UI.toast('刪除失敗：' + (j.detail || r.status), 'error'); refreshAutoMailAlert(); return; }
          UI.toast('已刪除；資料庫備份在 ' + (j.db_backup || '（無）'), 'success');
          UI.closeModal(); if (onDone) onDone();
        });
        tb.appendChild(U.el('tr', {}, [U.el('td', { text: 'B' + (bi + 1) }), U.el('td', { text: fmtMin(b.imported_at) }), U.el('td', { text: b.source_file || '' }),
          U.el('td', { text: String(b.row_count) }), U.el('td', { text: b.is_latest ? '目前使用中' : '', style: 'color:#1a7f4b;font-weight:700' }),
          U.el('td', {}, [rpt]), U.el('td', {}, [del])]));
      });
      t.appendChild(tb); box.appendChild(t); makeSortable(t);
    }).catch(function () { box.textContent = '讀取失敗'; });
  }

  // 申請面分解樹：每一層相加＝上一層，每個數字可點下鑽；最底層「應申請未申請」依承辦進度拆
  // （52 筆展延送審＝已送出、只是 Excel 還沒更新；真正沒動的是「尚未修補」那格，只有它用紅字）
  function applyTree(host, s, notApply) {
    ensureTreeStyle();
    // 拉霸＝時間推進（2026-10-07 使用者更正）：推到「今天＋N 天」那一天看狀態；0＝今天
    var H = parseInt(_lsGet('wx_proj') || '0', 10); if (!(H >= 0 && H <= 365)) H = 0;
    var g = U.el('div', { class: 'wx-tree' });
    var cap = U.el('div', { class: 'wx-tree-cap', text: '未結弱點分解（點任一數字看清單）' });
    var wrap = U.el('div', { class: 'wx-tree-wrap' }, [cap, g]);
    host.appendChild(wrap);
    var NODES = {};
    function node(id, label, cls, area, hint) {
      var n = U.el('div', { class: 'wx-node ' + cls, style: 'grid-area:' + area, title: hint || '' }, [
        U.el('div', { class: 'wx-node-lb', text: label }), U.el('div', { class: 'wx-node-n', text: '…' })]);
      n.addEventListener('click', function () { if (n._drill && n._v) n._drill(); });
      g.appendChild(n); NODES[id] = n; return n;
    }
    node('root', '未結', 'n-root', 'root');
    node('need', '需申請', 'n-need', 'need');
    node('not', '暫無需申請（期限內）', 'n-not', 'not');
    node('sa', '應申請未申請', 'n-sa', 'sa');
    node('app', '已核准展延／例外', 'n-app', 'app', '資安已核准、到那天期限還沒到；仍待修補');
    // 送審中（等核准）（2026-10-19）：承辦已送資安、Excel 還沒更新；不是已核准，到期日不變
    node('sub', '送審中（等核准）', 'n-sub', 'sub', '承辦已送出展延／例外申請，資安還沒核准（Excel 未更新）；到期日不變、仍算未結');
    var subNote = U.el('div', { class: 'wx-node-note' }); NODES.sub.appendChild(subNote);
    // 缺期限・待確認（V2.108）：未結但沒有任何可用到期日（Excel 日期欄空白或寫成看不懂的文字），
    // 不能當「期限內」不管，算在需申請裡、要人去確認期限（同後端 query.apply_bucket 的 nodue）
    node('nodue', '缺期限・待確認', 'n-nodue', 'nodue', '未結但沒有可用的到期日（Excel 日期欄空白或看不懂），請確認期限');
    // 應申請未申請底下註明「其中例外／展延已到期」：時間推過例外期限，就失去例外管理
    // 資安已確認待 Excel 更新：系統當已結、不在「未結」裡，放在「未結」右邊一小格（使用者 2026-12-01：「要放小格」）
    node('sec', '資安已確認', 'n-sec', 'sec', '資安已確認修好、Excel 還沒改成結案；系統已當結案，不算在左邊的未結裡');
    var secN = (s && s.sec_confirmed_count) || 0, secStale = (s && s.sec_confirmed_stale_count) || 0;
    NODES.sec._fixed = true;
    NODES.sec.appendChild(U.el('div', { class: 'wx-node-note', style: 'color:#0b6e5f;font-weight:600', text: '不在未結內' }));
    set('sec', secN, function () { openFindings('資安已確認結案（待 Excel 更新）', { status: '資安已確認' }); });   // 不等清單載入
    if (secStale) {
      var secSt = U.el('div', { class: 'wx-node-note wx-note-red', text: '逾 ' + (s.confirm_stale_days || 14) + ' 天 ' + secStale, title: '資安確認超過門檻天數，Excel 仍未改成結案' });
      secSt.addEventListener('click', function (e) { e.stopPropagation(); openFindings('確認逾期未更新（資安確認超過 ' + (s.confirm_stale_days || 14) + ' 天，Excel 仍未結案）', { status: '資安已確認', _stat: 'confstale' }); });
      NODES.sec.appendChild(secSt);
    }
    var saOver = U.el('div', { class: 'wx-node-note wx-badge-red', title: '以今天為準，不跟拉霸' }); NODES.sa.appendChild(saOver);
    saOver.addEventListener('click', function (e) {   // 點「其中已逾期」只列這幾筆（別觸發整格下鑽）
      e.stopPropagation();
      if (saOver._v) openFindings('應申請未申請・其中已逾期', { should_apply: 'true', horizon: '0', due_max: -1 });
    });
    var saNote = U.el('div', { class: 'wx-node-note' }); NODES.sa.appendChild(saNote);
    // 應申請未申請的承辦進度細分（送審中的列已不在應申請未申請，所以沒有 pend 這格）
    var KS = PROG_COL_KEYS.filter(function (k) { return k !== 'pend' && k !== 'secok'; });   // 資安已確認的列不在未結裡
    KS.forEach(function (k, i) { node(k, STAT_DEFS[k].label, 'n-leaf' + (k === 'todo' ? ' n-todo' : ''), 'p' + i); });
    // 每個葉子加紅字「逾期 N」「14天內 N」（以今天為準；使用者 2026-12-01：「14 天不送就會到期，這邊要寫出來」）
    var LEAF_NOTES = {};
    function dueNote(host, title, params, badge) {
      var el = U.el('div', { class: 'wx-node-note ' + (badge ? 'wx-badge-red' : 'wx-note-red'), title: '以今天為準，不跟拉霸' });
      el.addEventListener('click', function (e) { e.stopPropagation(); if (el._v) openFindings(title(), params()); });
      host.appendChild(el); return el;
    }
    KS.forEach(function (k) {
      LEAF_NOTES[k] = {
        over: dueNote(NODES[k], function () { return '應申請未申請・' + STAT_DEFS[k].label + '・已逾期'; },
          function () { return { should_apply: 'true', horizon: '0', _stat: k, due_max: -1 }; }, true),
        soon: dueNote(NODES[k], function () { return '應申請未申請・' + STAT_DEFS[k].label + '・14 天內到期'; },
          function () { return { should_apply: 'true', horizon: '0', _stat: k, due_min: '0', due_max: '14' }; })
      };
    });
    var sentNote = U.el('div', { class: 'wx-node-note', style: 'cursor:pointer;text-decoration:underline', title: '點我只看已送複掃' }); if (NODES.rescan) NODES.rescan.appendChild(sentNote);   // 已送 N（W15）
    sentNote.addEventListener('click', function (e) {   // 只列已送的幾筆（別觸發整格下鑽）
      e.stopPropagation();
      if (sentNote._v) openFindings('應申請未申請・結案申請中・已送複掃', { should_apply: 'true', horizon: String(H), _stat: 'rescansent' });
    });
    var saSoon = dueNote(NODES.sa, function () { return '應申請未申請・14 天內到期（再不送就逾期）'; },
      function () { return { should_apply: 'true', horizon: '0', due_min: '0', due_max: '14' }; });
    // 已核准的例外／展延 14 天內到期＝要送續申請（不然就失效掉進應申請未申請）
    NODES.sa.insertBefore(saSoon, saNote);   // 兩行「（今天）」紅字排在一起
    var appSoon = dueNote(NODES.app, function () { return '已核准・14 天內到期（要送續申請）'; },
      function () { return { applied: 'true', horizon: '0', due_min: '0', due_max: '14' }; });
    // 拉霸：0–365 天（使用者 2026-10-07 概念圖），拖拉即時重算上面的分解數字
    var rng = U.el('input', { type: 'range', min: '0', max: '365', step: '1', value: String(H), class: 'wx-hz-range' });
    var hzVal = U.el('b', { class: 'wx-hz-val' });
    var dateLb = U.el('b', { class: 'wx-hz-date' });
    // 刻度只標 0／90／180／365（線性軸，14、30 太擠會疊字）；常用天數另外一排快捷鈕
    var ticks = U.el('div', { class: 'wx-hz-ticks' });
    [0, 90, 180, 365].forEach(function (d) {
      ticks.appendChild(U.el('span', { class: 'wx-hz-tick', text: String(d), style: 'left:' + (d / 365 * 100) + '%' }));
    });
    var chips = U.el('div', { class: 'wx-hz-chips' }), chipEls = [];
    [[0, '今天'], [14, '14 天後'], [30, '30 天後'], [60, '60 天後'], [90, '90 天後'], [180, '180 天後'], [365, '365 天後']].forEach(function (x) {
      var b = U.el('button', { class: 'wx-hz-chip', text: x[1] }); b._d = x[0];
      b.addEventListener('click', function () { rng.value = String(x[0]); upd(); });
      chips.appendChild(b); chipEls.push(b);
    });
    // V3.001（U9）：平常看「今天」，拉霸收成一行；點開才出現（推過天數時自動展開，免得忘了自己在看未來）
    var hzBody = U.el('div', {}, [rng, ticks, chips]);
    var hzOpen = H !== 0; try { hzOpen = hzOpen || localStorage.getItem('wx_hz_open') === '1'; } catch (e) {}
    var hzTgl = U.el('button', { class: 'btn btn-secondary btn-sm', style: 'margin-left:8px' });
    function hzPaint() { hzBody.style.display = hzOpen ? '' : 'none'; hzTgl.textContent = hzOpen ? (H ? '回到今天並收起 ▴' : '收起 ▴') : '看未來 ▾'; }
    hzTgl.addEventListener('click', function () {
      hzOpen = !hzOpen; try { localStorage.setItem('wx_hz_open', hzOpen ? '1' : '0'); } catch (e) {}
      if (!hzOpen && H !== 0) { rng.value = '0'; upd(); }   // 收起＝回到今天
      hzPaint();
    });
    wrap.appendChild(U.el('div', { class: 'wx-hz' }, [
      U.el('div', { class: 'wx-hz-head' }, [U.el('span', { text: '時間推進：' }), hzVal, dateLb,
        U.el('span', { text: ' 天後的狀態。例外／展延過了期限會移到「應申請未申請」' }), hzTgl]),
      hzBody]));
    hzPaint();
    var rows = null;
    function set(id, v, drill) {
      var n = NODES[id]; n._v = v; n._drill = drill;
      n.querySelector('.wx-node-n').textContent = String(v);
      n.classList.toggle('clk', !!v);
      if (/n-leaf/.test(n.className)) n.classList.toggle('zero', !v);
    }
    function calc() {
      if (!rows) return;
      var today = new Date(); today.setHours(0, 0, 0, 0);
      var LEAD = 30;   // 申請提前期：到期前 30 天就該申請（同後端 lead_days 預設）
      var c = { root: 0, need: 0, not: 0, sa: 0, app: 0, exp: 0, sub: 0, stale: 0, nodue: 0, saOver: 0, subOver: 0 };
      var saRows = [];
      rows.forEach(function (r) {
        c.root++;
        var ap = r.stage === '例外管理中' || r.stage === '首次展延中';
        var dd = r.effective_due ? Math.round((new Date(r.effective_due + 'T00:00:00') - today) / 86400000) : null;
        var sa = false, apv = false;
        if (ap) {
          if (dd != null && dd < H) sa = true;   // 到那天例外／展延已到期
          else { apv = true; c.app++; }
        } else if (r.stage === '原始修補期限' && dd != null && dd - LEAD <= H) sa = true;   // 到那天已過申請時機
        // 送審中（等核准）：標了送審中、且到那天不是有效的已核准 → 自己一類，不算應申請未申請
        // （含核准已過期、承辦已送續申請的列；同後端 query.apply_bucket，2026-10-19）。
        // 所以應申請未申請(saRows)裡不會有送審中的列，底下五個葉子相加＝應申請未申請。
        var sub = !apv && isSubmitProg(r);
        // 缺期限・待確認：沒有可用到期日、又不是已核准／送審中（例外／展延一定有日期，所以只會是原始階段）
        var nd = !apv && !sub && !sa && dd == null;
        if (sub) { c.sub++; if (r.progress_state === '送審逾時') c.stale++; if (dd != null && dd < 0) c.subOver++; }
        else if (sa) { c.sa++; saRows.push(r); if (ap) c.exp++; if (dd != null && dd < 0) c.saOver++; }
        else if (nd) c.nodue++;
        if (apv || sa || sub || nd) c.need++; else c.not++;
      });
      var st = dispoStats(saRows);
      sentNote._v = st.rescansent; sentNote.textContent = st.rescansent ? '已送 ' + st.rescansent : '';   // 結案申請中的葉子（W15）
      var day = new Date(today.getTime() + H * 86400000);
      var ds = day.getFullYear() + '-' + ('0' + (day.getMonth() + 1)).slice(-2) + '-' + ('0' + day.getDate()).slice(-2);
      dateLb.textContent = H ? '（' + ds + '）' : '（今天）';
      var hp = { horizon: String(H) }, lb = H ? '（推算到 ' + ds + '）' : '';
      set('root', c.root, function () { openFindings('未結案', {}); });
      set('sec', secN, function () { openFindings('資安已確認結案（待 Excel 更新）', { status: '資安已確認' }); });
      set('need', c.need, function () { openFindings('需申請' + lb, Object.assign({ apply_universe: 'true' }, hp)); });
      set('not', c.not, function () { openFindings('暫無需申請' + lb, Object.assign({ not_apply: 'true' }, hp)); });
      set('sa', c.sa, function () { openFindings('應申請未申請' + lb, Object.assign({ should_apply: 'true' }, hp)); });
      set('app', c.app, function () { openFindings('已核准展延／例外' + lb, Object.assign({ applied: 'true' }, hp)); });
      set('sub', c.sub, function () { openFindings('送審中（等核准）' + lb, Object.assign({ submitted: 'true' }, hp)); });
      set('nodue', c.nodue, function () { openFindings('缺期限・待確認' + lb, Object.assign({ no_due_bucket: 'true' }, hp)); });
      subNote.textContent = [c.stale ? '其中送審逾時 ' + c.stale : '', c.subOver ? '其中已逾期 ' + c.subOver + '（今天）' : '']
        .filter(Boolean).join('／');
      saNote.textContent = c.exp ? '其中例外／展延到期 ' + c.exp + (H ? '（到 ' + ds + '）' : '') : '';
      function dday(r) { return r.effective_due ? Math.round((new Date(String(r.effective_due).slice(0, 10) + 'T00:00:00') - today) / 86400000) : null; }
      // 「今天」的應申請未申請（同上面 H=0 的判斷）：例外／展延已過期、或原始期限已過申請時機；送審中不算
      var sa0 = [], app0 = 0;
      rows.forEach(function (r) {
        var d = dday(r), ap0 = r.stage === '例外管理中' || r.stage === '首次展延中';
        if (isSubmitProg(r)) return;
        if (ap0 ? (d != null && d < 0) : (r.stage === '原始修補期限' && d != null && d - LEAD <= 0)) sa0.push(r);
        else if (ap0 && d != null && d >= 0 && d <= 14) app0++;
      });
      var over0 = sa0.filter(function (r) { var d = dday(r); return d != null && d < 0; }).length;
      saOver._v = over0; saOver.textContent = over0 ? '其中已逾期 ' + over0 + '（今天）' : '';
      var soonAll = sa0.filter(function (r) { var d = dday(r); return d != null && d >= 0 && d <= 14; }).length;
      saSoon._v = soonAll; saSoon.textContent = soonAll ? '14 天內到期 ' + soonAll + '（今天）' : '';
      appSoon._v = app0; appSoon.textContent = app0 ? '14 天內到期 ' + app0 + '（要續申請）' : '';
      KS.forEach(function (k) {
        var mine = sa0.filter(STAT_DEFS[k].test), o = 0, n = 0;
        mine.forEach(function (r) { var d = dday(r); if (d == null) return; if (d < 0) o++; else if (d <= 14) n++; });
        var ln = LEAF_NOTES[k];
        ln.over._v = o; ln.over.textContent = o ? '逾期 ' + o : '';
        ln.soon._v = n; ln.soon.textContent = n ? '14天內 ' + n : '';
      });
      KS.forEach(function (k) {
        set(k, st[k], function () { openFindings('應申請未申請・' + STAT_DEFS[k].label + lb, Object.assign({ should_apply: 'true', _stat: k }, hp)); });
      });
      NODES.not.title = '到 ' + ds + ' 還沒進入申請時機（到期前 30 天）';
      NODES.need.title = '到 ' + ds + ' 需要處理：已過申請時機、送審中（等核准）、例外／展延（含已到期的）、或缺期限待確認';
    }
    function upd() {
      H = parseInt(rng.value, 10); hzVal.textContent = String(H);
      rng.style.setProperty('--p', (H / 365 * 100) + '%');
      chipEls.forEach(function (b) { b.classList.toggle('on', b._d === H); });
      _lsSet('wx_proj', String(H)); calc();
    }
    upd();
    rng.addEventListener('input', upd);
    jget('/api/findings?' + qd({ status: '未結案' })).then(function (rs) { rows = rs; calc(); })
      .catch(function () { Object.keys(NODES).forEach(function (k) { if (!NODES[k]._fixed) NODES[k].querySelector('.wx-node-n').textContent = '—'; }); });
  }
  function ensureTreeStyle() {
    if (document.getElementById('wx-tree-style')) return;
    var st = document.createElement('style'); st.id = 'wx-tree-style';
    st.textContent =
      '.wx-tree-wrap{margin:6px 0 16px}' +
      '.wx-tree-cap{font-weight:700;color:#0f5f35;font-size:15px;margin:0 0 8px;padding-left:8px;border-left:4px solid #1a7f4b}' +
      '.wx-tree{display:grid;gap:8px;grid-template-columns:repeat(5,minmax(84px,1fr)) minmax(120px,1.1fr) minmax(120px,1.1fr) minmax(120px,1.1fr) minmax(130px,1.2fr);' +
      'grid-template-areas:"root root root root root root root root sec" "need need need need need need need need not" "sa sa sa sa sa sub app nodue not" "p0 p1 p2 p3 p4 sub app nodue not"}' +
      '.wx-node{border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;' +
      'border:1px solid transparent;transition:transform .12s,box-shadow .12s}' +
      '.wx-node.clk{cursor:pointer}.wx-node.clk:hover{transform:translateY(-2px);box-shadow:0 6px 14px -6px rgba(0,0,0,.35)}' +
      '.n-leaf .wx-node-lb{white-space:nowrap;font-size:12.5px;letter-spacing:-.01em}' +   // V3.001（U1）：小格標題不折行
      '.wx-node-lb{font-size:13px;font-weight:600;opacity:.9}.wx-node-n{font-size:26px;font-weight:800;line-height:1.2;margin-top:2px}' +
      '.n-root{background:linear-gradient(135deg,#0f5f35,#1a7f4b);color:#fff}.n-root .wx-node-n{font-size:32px}' +
      '.n-need{background:#e3f1e8;border-color:#b7d9c4;color:#0f5f35}' +
      '.n-not{background:#eef1f3;border-color:#d3dade;color:#55625c}' +
      '.n-sa{background:#fff7f5;border-color:#f3c3bd;color:#5a2a26}' +   // V3.001（U5）：大框不再整片紅，紅色留給逾期／14 天內
      '.wx-node-note.wx-badge-red{background:#a8281d;color:#fff;border-radius:9px;padding:0 8px;text-decoration:none;display:inline-block;margin-top:3px;cursor:pointer}' +
      '.n-app{background:#e6f2fb;border-color:#bcd9ef;color:#1d5f8f}' +
      '.n-sub{background:#fff4e0;border-color:#f0c27b;color:#9a5b00}' +   // 送審中（等核准）：琥珀色，跟已核准(藍)分開
      '.n-nodue{background:#f3eefa;border-color:#cdbde3;color:#5b3f86}' +   // 缺期限・待確認（V2.108）：紫，跟其他類分開
      '.n-leaf{background:#fff;border-color:#e3d9ec;color:#4a3d57}.n-leaf .wx-node-n{font-size:22px}' +
      '.n-leaf.n-todo{background:#fff;border-color:#f3c3bd;color:#5a2a26}' +
      '.n-leaf.zero{opacity:.55}' +
      '.wx-node-note{font-size:12.5px;font-weight:700;color:#b9620e;margin-top:2px}.wx-node-note:empty{display:none}' +
      '.wx-node-note.wx-note-red{color:#c0392b;cursor:pointer;text-decoration:underline dotted}' +
      '.wx-hz-date{color:#0f5f35;margin-right:4px}' +
      '.wx-hz{margin:12px 2px 4px;padding:10px 14px 12px;background:#f4f8f6;border:1px solid #dbe7e0;border-radius:10px}' +
      '.wx-hz-head{font-size:14px;color:#2a3430;margin-bottom:8px}.wx-hz-val{font-size:20px;color:#c0392b;margin:0 2px}' +
      '.wx-hz-range{-webkit-appearance:none;appearance:none;width:100%;height:12px;border-radius:6px;outline:none;cursor:pointer;' +
      'background:linear-gradient(90deg,#c0392b 0,#e67e22 var(--p,8%),#17516b var(--p,8%),#17516b 100%)}' +
      '.wx-hz-range::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:16px;height:30px;border-radius:5px;background:#c45a1c;border:2px solid #fff;box-shadow:0 2px 6px rgba(0,0,0,.35)}' +
      '.wx-hz-range::-moz-range-thumb{width:16px;height:30px;border-radius:5px;background:#c45a1c;border:2px solid #fff;box-shadow:0 2px 6px rgba(0,0,0,.35)}' +
      '.wx-hz-ticks{position:relative;height:18px;margin-top:4px}' +
      '.wx-hz-tick{position:absolute;transform:translateX(-50%);color:#7a8781;font-size:12px;white-space:nowrap}' +
      '.wx-hz-tick:first-child{transform:none}.wx-hz-tick:last-child{transform:translateX(-100%)}' +
      '.wx-hz-chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}' +
      '.wx-hz-chip{border:1px solid #cfdcd5;background:#fff;color:#2a3430;border-radius:999px;padding:3px 12px;font-size:13px;cursor:pointer}' +
      '.wx-hz-chip:hover{border-color:#1a7f4b;color:#0f5f35}.wx-hz-chip.on{background:#c45a1c;border-color:#c45a1c;color:#fff;font-weight:700}' +
      '@media (max-width:1400px){.wx-tree{grid-template-columns:repeat(5,1fr);grid-template-areas:"root root root root sec" "need need need need need" "sa sa sa sa sa" "p0 p1 p2 p3 p4" "sub sub app app app" "nodue nodue nodue nodue nodue" "not not not not not"}}' +
      '.n-sec{background:#e3f6f1;border:1px dashed #0b6e5f;color:#0b6e5f}';   // 裁判：虛線框＝不在未結這棵樹裡
    document.head.appendChild(st);
  }

  function kpiCards(host, title, items) {
    ensureChartStyle();
    host.appendChild(U.el('div', { class: 'wx-kpi-grp', text: title }));
    var row = U.el('div', { class: 'wx-kpi-row' });
    items.forEach(function (it) {
      var clk = it.drill && it.value;
      var tile = U.el('div', { class: 'wx-kpi' + (clk ? ' clk' : '') + (it.danger && it.value ? ' danger' : '') });
      if (clk) { tile.style.cursor = 'pointer'; tile.title = '點我看明細'; tile.addEventListener('click', it.drill); }
      tile.appendChild(U.el('div', { class: 'v' + (it.danger && it.value ? ' danger' : ''), text: (it.value == null ? '—' : String(it.value)) }));
      tile.appendChild(U.el('div', { class: 'l', text: it.label }));
      row.appendChild(tile);
    });
    host.appendChild(row);
  }

  // 匯出此清單(CSV)：把「眼前這份子集」依目前欄位匯出(非全量)。cols=[[key,表頭],…]。
  function exportRowsCSV(cols, rows, title) {
    var headers = cols.map(function (c) { return c[1]; });
    var lines = [headers].concat(rows.map(function (r) {
      return cols.map(function (c) { return cellVal(r, c[0]); });
    }));
    var csv = lines.map(function (arr) {
      return arr.map(function (v) {
        var sVal = String(v);
        if (/[",\n]/.test(sVal)) sVal = '"' + sVal.replace(/"/g, '""') + '"';
        return sVal;
      }).join(',');
    }).join('\r\n');
    var blob = new Blob(['﻿' + csv], { type: 'text/csv;charset=utf-8;' });  // BOM 讓 Excel 認 UTF-8
    var url = URL.createObjectURL(blob);
    var a = U.el('a', { href: url, download: (title || '弱點清單').replace(/[\\\/:*?"<>|]/g, '_') + '.csv' });
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    URL.revokeObjectURL(url);
    if (UI && UI.logExport) UI.logExport('csv', title || '弱點清單', rows.length);
    if (UI && UI.toast) UI.toast('已匯出此清單 CSV', 'success');
  }

  // 匯出「原始整列」：每筆帶回原始 Excel 的全部欄位(原欄名、原欄序)，只是列是眼前子集。
  // 欄序＝各筆 raw 鍵的有序聯集(raw 保留匯入時的原欄序)。不幫使用者篩欄。
  function exportRawCSV(rows, title) {
    rows = rows || [];
    var cols = [], seen = {};
    rows.forEach(function (r) {
      var raw = r && r.raw ? r.raw : null;
      if (raw) Object.keys(raw).forEach(function (k) { if (!seen[k]) { seen[k] = 1; cols.push([k, k]); } });
    });
    if (!cols.length) {   // 沒有 raw(理論上不會)→退回顯示欄,至少匯得出東西
      if (UI && UI.toast) UI.toast('這份清單沒有原始欄位可匯出', 'error');
      return;
    }
    // 原始欄之後接上承辦填的欄位（使用者 2026-10-06：匯出要看得到處理進度）；欄名加「承辦_」避免跟原始欄撞名
    var caseCols = CASE_EXPORT_COLS.slice(1);   // 處置階段原始 Excel 已有，不重複
    var extra = caseCols.map(function (c) { return ['\u0000' + c[0], '承辦_' + c[1]]; });
    exportRowsCSV(cols.concat(extra), rows.map(function (r) {
      var o = {}, raw = (r && r.raw) ? r.raw : {};
      Object.keys(raw).forEach(function (k) { o[k] = raw[k]; });
      caseCols.forEach(function (c) { o['\u0000' + c[0]] = r ? r[c[0]] : ''; });
      return o;
    }), title);
  }

  // 承辦疊加層的欄位（系統上填的，原始 Excel 沒有）：簡易／完整匯出都帶
  var CASE_EXPORT_COLS = [['stage', '處置階段'], ['progress', '處理進度'], ['progress_state', '對帳狀態'],
    ['target_date', '預計完成日'], ['track_note', '追蹤備註']];

  // 弱點明細清單的「簡易匯出」欄位：常用 8 欄＋承辦欄位
  var SIMPLE_FINDING_COLS = [['host', '主機'], ['owner', '負責人'], ['severity', '嚴重度'],
    ['name', '弱點'], ['plugin_id', 'Plugin'], ['effective_due', '到期日'],
    ['overdue_days', '逾期天數'], ['department', '部門']].concat(CASE_EXPORT_COLS);

  // 弱點明細清單的雙匯出鈕：完整(原始整欄,~28) + 簡易(精簡 8 欄)。回傳 [完整鈕, 簡易鈕]。
  function listExportButtons(getRows, title) {
    function guard(fn) {
      return function () {
        var rows = getRows() || [];
        if (!rows.length) { if (UI && UI.toast) UI.toast('沒有可匯出的資料', 'error'); return; }
        fn(rows);
      };
    }
    // 完整匯出改出 xlsx（2026-10-12：CSV 貼回原檔會走樣）：原檔欄序、日期／數字型別還原、不換行，承辦欄接最後
    var full = U.el('button', { class: 'btn btn-secondary btn-sm', text: '完整匯出 (Excel)', title: '原始 Excel 全部欄位，可整段貼回原檔' });
    full.addEventListener('click', guard(async function (rows) {
      var ids = rows.map(function (r) { return r.id; }).filter(function (x) { return x != null; });
      try {
        var r = await fetch('/api/export/rows', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ids: ids, title: (title || '弱點清單') + '_完整' }) });
        if (!r.ok) throw new Error(r.status);
        var blob = await r.blob(); var url = URL.createObjectURL(blob);
        var a = U.el('a', { href: url, download: (title || '弱點清單').replace(/[\\/:*?"<>|]/g, '_') + '_完整.xlsx' });
        document.body.appendChild(a); a.click(); document.body.removeChild(a); URL.revokeObjectURL(url);
        if (UI && UI.toast) UI.toast('已匯出 ' + ids.length + ' 筆（Excel）', 'success');
      } catch (e) { exportRawCSV(rows, title + '_完整'); }   // 伺服器匯出失敗就退回 CSV
    }));
    var simple = U.el('button', { class: 'btn btn-secondary btn-sm', text: '簡易匯出 (CSV)', title: '只匯常用幾欄' });
    simple.addEventListener('click', guard(function (rows) { exportRowsCSV(SIMPLE_FINDING_COLS, rows, title + '_簡易'); }));
    // 標記成「清單匯出」：全站統一匯出(wireUnifiedExport)看到這個標記就放行，不改成下載整份原封 Excel
    full.setAttribute('data-wx-list-export', '1'); simple.setAttribute('data-wx-list-export', '1');
    return [full, simple];
  }

  // 標題 + 弱點清單雙匯出鈕(完整/簡易)
  function headWithListExport(title, getRows) {
    var head = U.el('div', { class: 'panel-head', style: 'display:flex;align-items:center;gap:8px;flex-wrap:wrap' },
      [U.el('h3', { text: title })]);
    listExportButtons(getRows, title).forEach(function (b) { head.appendChild(b); });
    return head;
  }

  // 通用「標題 + 匯出此清單」：任何統計/清單都掛得上。getRows 回傳當下要匯出的資料(子集)。
  function headWithExport(title, cols, getRows) {
    var head = U.el('div', { class: 'panel-head', style: 'display:flex;align-items:center;gap:10px;flex-wrap:wrap' },
      [U.el('h3', { text: title })]);
    var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: '匯出此清單 (CSV)' });
    b.addEventListener('click', function () {
      var rows = getRows() || [];
      if (!rows.length) { if (UI && UI.toast) UI.toast('沒有可匯出的資料', 'error'); return; }
      exportRowsCSV(cols, rows, title);
    });
    head.appendChild(b);
    return head;
  }

  // 處置落點：目前未結案各筆的「真正到期日」落在哪一關,幾筆、到期日區間、其中逾期(可點下鑽看每筆)
  function renderStageLanding(host, s) {
    var st = s.stages || {};
    var rows = [
      { key: '原始修補期限', label: '原始修補期限', b: st.original },
      { key: '首次展延中', label: '首次展延', b: st.extension },
      { key: '例外管理中', label: '例外管理（列管）', b: st.exception },
    ];
    if (st.other && st.other.count) rows.push({ key: null, label: '未定／其他', b: st.other });
    var expRows = rows.map(function (r) {
      var b = r.b || {}; return { 處置階段: r.label, 筆數: b.count || 0, 其中逾期: (b.overdue == null ? '' : b.overdue),
        最早落點: b.earliest_due || '', 最晚落點: b.latest_due || '' };
    });
    // 圓餅：三關占比一眼看結構（原始＝還沒去申請、展延/例外＝已列管），點圖例下鑽。
    var STG_COLOR = { '原始修補期限': '#e64a19', '首次展延中': '#f9a825', '例外管理中': '#1a7f4b', '其他': '#90a4ae' };
    var pieItems = rows.map(function (r) {
      var b = r.b || {};
      return { label: r.label, value: b.count || 0, color: STG_COLOR[r.key] || '#90a4ae',
        onClick: r.key ? function () { openFindings(r.label + '（處置落點）', { stage: r.key }); } : null };
    }).filter(function (it) { return it.value > 0; });
    if (pieItems.length) donutChart(host, pieItems, '未結');
    host.appendChild(headWithExport('處置落點（未結案；點筆數看每筆到期日）',
      [['處置階段', '處置階段'], ['筆數', '筆數'], ['其中逾期', '其中逾期'], ['最早落點', '最早落點（到期日）'], ['最晚落點', '最晚落點（到期日）']],
      function () { return expRows; }));
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {},
      ['處置階段', '筆數', '其中逾期', '最早落點（到期日）', '最晚落點（到期日）'].map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (r) {
      var b = r.b || { count: 0 };
      var cntCell = U.el('td', { text: String(b.count || 0) });
      if (r.key && b.count) {
        cntCell.style.cssText = 'color:#1a7f4b;cursor:pointer;font-weight:600';
        cntCell.title = '點我看這關的每筆到期日';
        cntCell.addEventListener('click', function () { openFindings(r.label + '（處置落點）', { stage: r.key }); });
      }
      tb.appendChild(U.el('tr', {}, [
        U.el('td', { text: r.label }),
        cntCell,
        U.el('td', { text: (b.overdue == null ? '—' : String(b.overdue)) }),
        U.el('td', { text: b.earliest_due || '—' }),
        U.el('td', { text: b.latest_due || '—' }),
      ]));
    });
    table.appendChild(tb); host.appendChild(table); makeSortable(table);
  }

  // 週報用的清單表（含預計完成日／追蹤備註，可改）。showDept=false 時隱藏部門欄。回傳是否有畫出表格。
  function reportTable(host, title, rows, refresh, showDept) {
    if (!rows || !rows.length) return false;
    host.appendChild(headWithListExport(title + '（' + rows.length + '）', function () { return rows; }));
    var heads = ['#', '負責人', '弱點', '嚴重度', '主機', '到期日', '逾期天數', '處理進度', '對帳狀態', '預計完成日', '追蹤備註'];   // V3.001：每列有項次
    if (showDept) heads.push('部門');
    heads.push('操作');   // 固定有(🔍看原始；可寫入再加 ✏️)
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (r, ri) {
      var td = r.target_date || '—';
      if (r.target_overdue) td += '（已過）';
      var tds = [
        U.el('td', { text: String(ri + 1) }), U.el('td', { text: r.owner || '未指派' }), clipTd(r.name || r.plugin_id || '', 280),
        U.el('td', { text: r.severity || '' }), clipTd(r.host || '', 220),
        dueTd(r),
        U.el('td', { text: (r.overdue_days != null && r.overdue_days > 0) ? String(r.overdue_days) : '—' }),
        paintSubmit(U.el('td', { text: cellVal(r, 'progress') }), r), U.el('td', { text: r.progress_state || '' }),
        U.el('td', { text: td }), clipTd(r.track_note || '', 200),
      ];
      if (showDept) tds.push(U.el('td', { text: r.department || '' }));
      tds.push(opsCell(r, function () { if (refresh) refresh(document.getElementById('webext-view-body')); }));
      tb.appendChild(U.el('tr', {}, tds));
    });
    table.appendChild(tb); host.appendChild(table); makeSortable(table);
    return true;
  }

  // 週報「資安已確認（待更新）」分頁的表：項次＋證據欄，可排序，每列可 🔍／✏️（2026-10-28）
  function confirmedTable(host, rows, refresh) {
    if (!rows.length) { host.appendChild(U.el('p', { class: 'empty-hint', text: '目前沒有資安已確認、待 Excel 更新的弱點。' })); return; }
    host.appendChild(headWithListExport('資安已確認結案（待 Excel 更新）（' + rows.length + '）', function () { return rows; }));
    var heads = ['#', '負責人', '弱點', '嚴重度', '主機', '原到期日', '確認人', '確認日期', '依據', '已過天數', '狀態', '部門', '操作'];
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, heads.map(function (h) { return U.el('th', { text: h }); }))]));
    var tb = U.el('tbody');
    rows.forEach(function (r, i) {
      var stTd = U.el('td', { text: r.progress_state || '' });
      if (r.progress_state === '確認逾期未更新') { stTd.style.color = '#a04a00'; stTd.style.fontWeight = '700'; }
      var basis = clipTd(r.confirm_basis || '', 260);
      tb.appendChild(U.el('tr', {}, [
        U.el('td', { text: String(i + 1) }), U.el('td', { text: r.owner || '未指派' }), clipTd(r.name || r.plugin_id || '', 280),
        U.el('td', { text: r.severity || '' }), clipTd(r.host || '', 220), dueTd(r),
        U.el('td', { text: r.confirm_by || '' }), U.el('td', { text: r.confirm_date || '' }), basis,
        U.el('td', { text: r.confirm_days == null ? '' : String(r.confirm_days) }), stTd, U.el('td', { text: r.department || '' }),
        opsCell(r, function () { if (refresh) refresh(); })]));
    });
    table.appendChild(tb); host.appendChild(table); makeSortable(table);
  }

  // 列印版：資安已確認（待 Excel 更新）清單＋證據欄（2026-10-28）
  function confTblHtml(rows, esc) {
    var t = '資安已確認結案（待 Excel 更新）';
    if (!rows.length) return '<h3>' + t + '（0）</h3><p class="muted">無。</p>';
    return '<h3>' + t + '（' + rows.length + '）</h3><table><thead><tr>'
      + ['#', '負責人', '弱點', '主機', '確認人', '確認日期', '依據', '已過天數', '狀態'].map(function (x) { return '<th>' + x + '</th>'; }).join('')
      + '</tr></thead><tbody>' + rows.map(function (r, i) {
        return '<tr>' + [i + 1, r.owner || '', r.name || r.plugin_id || '', r.host || '', r.confirm_by || '', r.confirm_date || '',
          r.confirm_basis || '', r.confirm_days == null ? '' : r.confirm_days, r.progress_state || ''].map(function (x) { return '<td>' + esc(x) + '</td>'; }).join('') + '</tr>';
      }).join('') + '</tbody></table>';
  }

  // 列印／存 PDF：開乾淨視窗、純文字表格、觸發瀏覽器列印（可選「另存為 PDF」）
  function printReport(s) {
    var scope = (s.department && s.department !== '全部') ? s.department : '全部門';
    function esc(x) { return String(x == null ? '' : x).replace(/[&<>]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]; }); }
    function tbl(title, rows) {
      if (!rows || !rows.length) return '<h3>' + esc(title) + '（0）</h3><p class="muted">無。</p>';
      var h = '<h3>' + esc(title) + '（' + rows.length + '）</h3><table><thead><tr>'
        + ['負責人', '弱點', '嚴重度', '主機', '到期日', '逾期天數', '處理進度', '對帳狀態', '預計完成日', '追蹤備註', '部門']
          .map(function (x) { return '<th>' + x + '</th>'; }).join('') + '</tr></thead><tbody>';
      rows.forEach(function (r) {
        var td = r.target_date || '—'; if (r.target_overdue) td += '（已過）';
        h += '<tr>' + [r.owner || '未指派', r.name || r.plugin_id || '', r.severity || '', r.host || '',
          r.effective_due || '—', (r.overdue_days != null && r.overdue_days > 0) ? r.overdue_days : '—',
          cellVal(r, 'progress'), r.progress_state || '', td, r.track_note || '', r.department || '']
          .map(function (x) { return '<td>' + esc(x) + '</td>'; }).join('') + '</tr>';
      });
      return h + '</tbody></table>';
    }
    var kv = function (k, v) { return '<span class="kv"><b>' + esc(v) + '</b> ' + esc(k) + '</span>'; };
    var html = '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
      + '<title>主管週報_' + esc(scope) + '_' + esc(s.today) + '</title><style>'
      + 'body{font-family:"Microsoft JhengHei","PingFang TC",sans-serif;color:#1a1a1a;margin:28px;font-size:13px}'
      + 'h1{font-size:20px;margin:0 0 4px}h3{margin:18px 0 6px;border-left:4px solid #1a7f4b;padding-left:8px}'
      + '.muted{color:#777}.sub{color:#555;margin:0 0 12px}'
      + '.kv{display:inline-block;margin:0 16px 6px 0}.kv b{font-size:16px;color:#1a7f4b}'
      + '.block{background:#f6f8f7;border:1px solid #e3e6ea;border-radius:8px;padding:10px 12px;margin:8px 0}'
      + 'table{border-collapse:collapse;width:100%;margin:4px 0 10px}'
      + 'th,td{border:1px solid #d6dbdf;padding:4px 7px;text-align:left;vertical-align:top}'
      + 'th{background:#eef3f0}@media print{button{display:none}}'
      + '</style></head><body>'
      + '<h1>弱點修補 主管週報</h1>'
      + '<p class="sub">範圍：' + esc(scope) + '　|　基準日：' + esc(s.today)
      + '　|　產生：' + esc(fmtMin(s.generated_at))
      + (s.freshness.days_ago == null ? '' : '　|　資料距今 ' + s.freshness.days_ago + ' 天') + '</p>'
      + ((s.change && s.change.has_prev) ? ('<div class="block"><b>本週變化（本批 vs 上批）</b><br>'
          + kv('上批未結', s.change.prev) + kv('本批未結', s.change.now)
          + kv('淨變化', (s.change.delta > 0 ? '+' : '') + s.change.delta)
          + kv('本週新增', s.change.new) + kv('本週解決', s.change.resolved)
          + (s.change.moved_in || s.change.moved_out ? kv('換人移入', s.change.moved_in) + kv('換人移出', s.change.moved_out) : '') + '</div>') : '')
      + cmpPrintBlock(esc)
      + '<div class="block"><b>本期概況（未結案）</b><br>'
      + kv('未結案', s.unresolved) + kv('逾期', s.overdue) + kv('如期', s.on_track)
      + kv('近期到期', s.soon) + kv('高風險未結(不含逾期、近期)', s.high_risk_only) + kv('其中高風險且逾期', s.high_risk_overdue) + '</div>'
      + '<div class="block"><b>申請進度</b><br>'
      + kv('需申請母體', s.apply_universe) + kv('應申請未申請', s.need_apply_count)
      + kv('累計送出申請（以申請次數計）', (s.apply_stats || {}).total || 0) + kv('＝還在等', (s.apply_stats || {}).waiting || 0) + kv('＋經送審後資安核准（歷次；與下方「已核准展延／例外」現況口徑不同）', (s.apply_stats || {}).approved || 0) + kv('＋其他（結案／撤回／來源已移除）', ((s.apply_stats || {}).total || 0) - ((s.apply_stats || {}).waiting || 0) - ((s.apply_stats || {}).approved || 0))
      + kv('送審中（等核准）', s.submitted_count || 0) + kv('其中送審逾時', s.submitted_stale_count || 0)
      + kv('資安已確認待 Excel 更新（不在上列）', s.sec_confirmed_count || 0) + kv('其中確認逾期未更新', s.sec_confirmed_stale_count || 0)
      + kv('已核准展延／例外', s.applied_count) + kv('缺期限・待確認', s.no_due_count || 0) + '</div>'
      + '<div class="block"><b>預計完成彙總</b><br>'
      + kv('已回報預計日', s.target.with_target) + kv('未回報', s.target.no_target)
      + kv('已過預計日', s.target.target_overdue) + kv('預計30天內完成', s.target.target_soon) + '</div>'
      + '<div class="block"><b>處理進度分佈（管理人標註）</b><br>'
      + kv('要申請展延', (s.progress || {}).apply_ext || 0) + kv('要申請例外', (s.progress || {}).apply_exc || 0)
      + kv('展延送審中（等核准）', (s.progress || {}).submit_ext || 0) + kv('例外送審中（等核准）', (s.progress || {}).submit_exc || 0)
      + kv('處理中', (s.progress || {}).wip || 0) + kv('結案申請中', (s.progress || {}).rescan || 0) + kv('其中已送複掃', (s.progress || {}).rescan_sent || 0)
      + kv('待追查', (s.progress || {}).flagged || 0) + '</div>'
      + tbl('應申請未申請清單', s.need_apply_list)
      + tbl('要申請展延／例外（來源尚未反映）', s.apply_intent_list || [])
      + tbl('送審中（等核准）（已送資安，Excel 尚未更新）', s.submitted_list || [])
      + confTblHtml(s.sec_confirmed_list || [], esc)
      + tbl('待追查（聲稱申請或完成，來源未反映）', s.flagged_list || [])
      + tbl('逾期清單', s.overdue_list)
      + '<p class="muted" style="margin-top:16px">結論以資安 Excel 為準；「處理進度」為管理人追蹤標註。</p>'
      + UI.watermarkHtml()
      + '</body></html>';
    UI.logExport('print', '主管週報 範圍=' + scope, (s.overdue_list || []).length + (s.need_apply_list || []).length);
    var w = window.open('', '_blank');
    if (!w) { UI.toast('瀏覽器擋了新視窗，請允許彈出視窗後再試', 'error'); return; }
    w.document.open(); w.document.write(html); w.document.close();
    setTimeout(function () { try { w.focus(); w.print(); } catch (e) {} }, 300);
  }

  // 季度總覽（可列印／存 PDF）：本期概況 ＋ 近一季趨勢（每批未結/逾期）＋ 本期新結案。供季度報告直接用。
  async function printQuarter(s) {
    var scope = (s.department && s.department !== '全部') ? s.department : '全部門';
    function esc(x) { return String(x == null ? '' : x).replace(/[&<>]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]; }); }
    var trend = [], close = null;
    try { trend = await jget('/api/trend?' + qd({ limit: 13 })); } catch (e) {}
    try { close = await jget('/api/close-stats?' + qd()); } catch (e) {}
    var kv = function (k, v) { return '<span class="kv"><b>' + esc(v) + '</b> ' + esc(k) + '</span>'; };
    var trendRows = (trend || []).map(function (t) {
      return '<tr><td>' + esc(t.date || '') + '</td><td>' + esc(t.open) + '</td><td>' + esc(t.overdue) + '</td></tr>';
    }).join('');
    var closerRows = (close && close.by_closer || []).map(function (c) {
      return '<tr><td>' + esc(c.name) + '</td><td>' + esc(c.closed) + '</td></tr>';
    }).join('');
    var html = '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
      + '<title>季度總覽_' + esc(scope) + '_' + esc(s.today) + '</title><style>'
      + 'body{font-family:"Microsoft JhengHei","PingFang TC",sans-serif;color:#1a1a1a;margin:28px;font-size:13px}'
      + 'h1{font-size:20px;margin:0 0 4px}h3{margin:18px 0 6px;border-left:4px solid #1a7f4b;padding-left:8px}'
      + '.muted{color:#777}.sub{color:#555;margin:0 0 12px}'
      + '.kv{display:inline-block;margin:0 16px 6px 0}.kv b{font-size:16px;color:#1a7f4b}'
      + '.block{background:#f6f8f7;border:1px solid #e3e6ea;border-radius:8px;padding:10px 12px;margin:8px 0}'
      + 'table{border-collapse:collapse;width:100%;margin:4px 0 10px}'
      + 'th,td{border:1px solid #d6dbdf;padding:4px 7px;text-align:left}th{background:#eef3f0}@media print{button{display:none}}'
      + '</style></head><body>'
      + '<h1>弱點修補 季度總覽</h1>'
      + '<p class="sub">範圍：' + esc(scope) + '　|　基準日：' + esc(s.today) + '</p>'
      + '<div class="block"><b>本期概況（未結案）</b><br>'
      + kv('未結案', s.unresolved) + kv('逾期', s.overdue) + kv('如期', s.on_track)
      + kv('近期到期', s.soon) + kv('高風險未結(不含逾期、近期)', s.high_risk_only) + kv('其中高風險且逾期', s.high_risk_overdue) + '</div>'
      + '<div class="block"><b>申請進度</b><br>'
      + kv('需申請母體', s.apply_universe) + kv('應申請未申請', s.need_apply_count)
      + kv('累計送出申請（以申請次數計）', (s.apply_stats || {}).total || 0) + kv('＝還在等', (s.apply_stats || {}).waiting || 0) + kv('＋經送審後資安核准（歷次；與下方「已核准展延／例外」現況口徑不同）', (s.apply_stats || {}).approved || 0) + kv('＋其他（結案／撤回／來源已移除）', ((s.apply_stats || {}).total || 0) - ((s.apply_stats || {}).waiting || 0) - ((s.apply_stats || {}).approved || 0))
      + kv('送審中（等核准）', s.submitted_count || 0) + kv('其中送審逾時', s.submitted_stale_count || 0)
      + kv('資安已確認待 Excel 更新（不在上列）', s.sec_confirmed_count || 0) + kv('其中確認逾期未更新', s.sec_confirmed_stale_count || 0)
      + kv('已核准展延／例外', s.applied_count) + kv('缺期限・待確認', s.no_due_count || 0) + '</div>'
      + '<h3>近一季未結趨勢（每次匯入）</h3>'
      + (trendRows ? ('<table><thead><tr><th>日期</th><th>未結</th><th>其中逾期</th></tr></thead><tbody>' + trendRows + '</tbody></table>') : '<p class="muted">尚無足夠歷史。</p>')
      + '<h3>本期新結案' + (close ? '（' + esc(close.new_closed) + '）' : '') + '</h3>'
      + (closerRows ? ('<table><thead><tr><th>結案人</th><th>結案數</th></tr></thead><tbody>' + closerRows + '</tbody></table>') : '<p class="muted">本期無新結案或尚無上一批可比。</p>')
      + '<p class="muted" style="margin-top:16px">結論以資安 Excel 為準。</p>'
      + UI.watermarkHtml()
      + '</body></html>';
    UI.logExport('print', '季度總覽 範圍=' + scope, s.unresolved || 0);
    var w = window.open('', '_blank');
    if (!w) { UI.toast('瀏覽器擋了新視窗，請允許彈出視窗後再試', 'error'); return; }
    w.document.open(); w.document.write(html); w.document.close();
    setTimeout(function () { try { w.focus(); w.print(); } catch (e) {} }, 400);
  }

  // ===== 左側第二大項「承辦管線」（與「總覽」並列，綠色），底下放全部新功能 =====
  // 架構＝四個角度：看（負責人追蹤）／做（到期倒數）／報（主管週報，含一鍵發送）／查（查核：結案稽核＋對帳健檢＋資料缺口）
  // ---- 查同部門落點（W23）：先給條件才查；只有落點欄位、不能匯出 ----
  function renderDeptQueryInto(host) {
    host.innerHTML = '';
    host.appendChild(U.el('p', { class: 'empty-hint', text: '查 ' + (me.department || '') + ' 的弱點落點（含同事名下）。先輸入條件（IP、弱點名稱、負責人，至少 2 個字，空格分隔多字）。每次查詢會留紀錄；不提供匯出。' }));
    var inp = U.el('input', { type: 'search', placeholder: '例：10.30.5  或  段譽 openssl', style: 'width:360px;max-width:100%;padding:8px 10px;border:1px solid #cdd5dd;border-radius:8px;font-size:15px;margin-right:8px' });
    var go = U.el('button', { class: 'btn btn-primary btn-sm', text: '查詢' });
    var box = U.el('div', { style: 'margin-top:12px;overflow:auto' });
    host.appendChild(U.el('div', {}, [inp, go])); host.appendChild(box);
    var cols = [['host', 'IP'], ['port', '埠號'], ['name', '弱點名稱'], ['severity', '嚴重度'], ['owner', '負責人'], ['effective_due', '到期日'], ['progress', '進度'], ['close_status', '結案狀態']];
    var rows = [], sortKey = 'effective_due', asc = true;
    function draw() {
      box.innerHTML = '';
      if (!rows.length) { box.appendChild(U.el('p', { class: 'empty-hint', text: '查無符合的弱點。' })); return; }
      rows.sort(function (a, b) { var x = String(a[sortKey] || ''), y = String(b[sortKey] || ''); return (x < y ? -1 : x > y ? 1 : 0) * (asc ? 1 : -1); });
      var t = U.el('table', { class: 'tracking-table' });
      t.appendChild(U.el('thead', {}, [U.el('tr', {}, [U.el('th', { text: '項次' })].concat(cols.map(function (c) {
        var th = U.el('th', { text: c[1] + (sortKey === c[0] ? (asc ? ' ▲' : ' ▼') : ''), style: 'cursor:pointer' });
        th.addEventListener('click', function () { asc = sortKey === c[0] ? !asc : true; sortKey = c[0]; draw(); });
        return th; })))]));
      t.appendChild(U.el('tbody', {}, rows.map(function (r, i) {
        return U.el('tr', {}, [U.el('td', { text: String(i + 1) })].concat(cols.map(function (c) { return U.el('td', { text: String(r[c[0]] || '') }); })));
      })));
      box.appendChild(U.el('p', { class: 'empty-hint', text: '共 ' + rows.length + ' 筆' })); box.appendChild(t);
    }
    async function run() {
      box.innerHTML = '';
      var r = await fetch('/api/dept-query?q=' + encodeURIComponent(inp.value.trim()), { cache: 'no-store' });
      var j = await r.json().catch(function () { return {}; });
      if (!r.ok) { box.appendChild(U.el('p', { class: 'empty-hint', style: 'color:#c0392b', text: j.detail || ('查詢失敗 ' + r.status) })); return; }
      rows = j.items; draw();
    }
    go.addEventListener('click', run);
    inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') run(); });
  }

  // 純一般使用者（W80）：畫面只有自己名下的未結弱點。逾期的排最前面；欄位少到 1366 寬不用左右捲
  // <wxMine>
  function mineSort(rows) {
    function late(r) { return r.overdue_days > 0 ? r.overdue_days : 0; }
    return rows.slice().sort(function (a, b) {
      if (late(a) !== late(b)) return late(b) - late(a);
      var x = a.effective_due || '9999', y = b.effective_due || '9999';
      return x < y ? -1 : x > y ? 1 : 0;
    });
  }
  function mineAction(r) {
    var p = r.progress || '';
    if (p === '等複掃') return '已回報結案申請中：等資安複掃確認';
    if (p === '展延送審中' || p === '例外送審中') return '申請已送出：等資安核准（核准前仍算未結）';
    if (p === '要申請展延' || p === '要申請例外') return '送出' + p.slice(3) + '申請，送出後把進度改成「' + p.slice(3) + '送審中」';
    var next = r.stage === '首次展延中' ? '例外' : '展延';
    if (r.overdue_days > 0) return '已逾期：立即修補' + (r.stage === '例外管理中' ? '' : '；修不完就提' + next + '申請');
    if (r.apply_bucket === 'app') return '展延／例外已核准：到期日前修好';
    if (r.should_apply) return '快到期：修好它；來不及就先提' + next + '申請';
    if (p === '處理中') return '修補中：修好後把進度改成「結案申請中」';
    return '安排修補：修好後把進度改成「結案申請中」';
  }
  // </wxMine>
  async function renderMineInto(host) {
    if (!host) return;
    var rows;
    try { rows = await jget('/api/findings?status=' + encodeURIComponent('未結案')); }
    catch (e) { host.innerHTML = ''; host.appendChild(U.el('p', { class: 'empty-hint', text: '讀不到資料，請重新整理。' })); return; }
    host.innerHTML = '';
    if (!rows.length) { host.appendChild(U.el('p', { class: 'wx-mine-count', text: '目前沒有要處理的' })); return; }
    rows = mineSort(rows);
    var head = headWithListExport('你有 ' + rows.length + ' 筆要處理', function () { return rows; });
    head.firstChild.className = 'wx-mine-count';
    host.appendChild(head);
    var table = U.el('table', { class: 'tracking-table wx-mine' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['#', '主機與埠', '弱點名稱', '風險', '到期日', '逾期天數', '現在要做什麼', '操作'].map(function (h) {
      return U.el('th', { text: h }); }))]));
    table.appendChild(U.el('tbody', {}, rows.map(function (r, i) {
      var late = r.overdue_days > 0;
      return U.el('tr', late ? { class: 'wx-late' } : {}, [
        U.el('td', { text: String(i + 1) }), U.el('td', { text: r.host || '' }), U.el('td', { text: r.name || r.plugin_id || '' }),
        U.el('td', { text: r.severity || '' }), U.el('td', { text: r.effective_due || '—' }),
        U.el('td', { text: late ? String(r.overdue_days) : '—' }), U.el('td', { text: mineAction(r) }),
        opsCell(r, function () { renderMineInto(host); }),
      ]);
    })));
    host.appendChild(table); makeSortable(table);
  }

  // 部門窗口的首頁（承辦作業）：本部門未結弱點，直接改負責人／進度、寄本部門的信
  async function renderWorkInto(host) {
    if (!host) return;
    host.innerHTML = '';
    var rows;
    try { rows = await jget('/api/findings?status=' + encodeURIComponent('未結案')); }
    catch (e) { host.appendChild(U.el('p', { class: 'empty-hint', text: '讀不到資料，請重新整理。' })); return; }
    if (me.can_send) {
      var mail = U.el('button', { class: 'btn btn-primary btn-sm', text: '寄本部門催辦信' });
      mail.addEventListener('click', function () { openSendReminders(); });
      host.appendChild(mail);
    }
    var box = U.el('div'); host.appendChild(box);
    if (!reportTable(box, (me.department || '') + ' 承辦作業（未結案）', rows, renderWorkInto, false)) {
      box.appendChild(U.el('p', { class: 'empty-hint', text: '本部門目前沒有未結弱點。' }));
    }
  }

  // 弱點管理員首屏固定入口「要你處理」（沒事也要寫沒有）
  function renderTodo() {
    var old = document.getElementById('todo-bar'); if (old) old.parentNode.removeChild(old);
    var main = document.querySelector('.ws-main');
    if (!main || !me.authenticated || !me.todo) return;
    var total = me.todo.unresolved + me.todo.roles;
    var bar = U.el('div', { id: 'todo-bar', style: 'display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:0 0 10px;padding:10px 14px;border-radius:8px;border:1px solid ' + (total ? '#e0b070;background:#fff6e8' : '#cdd5dd;background:#f6f8fa') });
    bar.appendChild(U.el('strong', { text: total ? '要你處理（' + total + ' 件）' : '沒有要你處理的事' }));
    [[me.todo.unresolved, '指定負責人（' + me.todo.unresolved + ' 筆認不出）'], [me.todo.roles, '確認角色（' + me.todo.roles + ' 筆）']].forEach(function (x) {
      if (!x[0]) return;
      var b = U.el('button', { class: 'btn btn-primary btn-sm', text: x[1] });
      b.addEventListener('click', function () { openRoleAdmin(); });
      bar.appendChild(b);
    });
    main.insertBefore(bar, main.firstChild);
  }

  function unresolvedSection(items, reopen) {
    var wrap = U.el('div', { style: 'margin:0 0 14px' });
    wrap.appendChild(U.el('p', { style: 'font-weight:600;margin:4px 0;color:' + (items.length ? '#b0601a' : '#1a7f4b'),
      text: '認不出負責人的列（' + items.length + ' 筆）' }));
    if (!items.length) return wrap;
    wrap.appendChild(U.el('p', { class: 'empty-hint', style: 'margin:0 0 6px', text: '同名的人超過一位、又對不到員編，這幾位本人現在都看不到這些列；原指定者已停用的列也列在這裡。指定後本人就看得到；重匯不會洗掉。' }));
    var table = U.el('table', { class: 'tracking-table' });
    table.appendChild(U.el('thead', {}, [U.el('tr', {}, ['項次', '工作表', '主機', '弱點', '負責人', '負責單位', '結案狀態', '指定是哪一位'].map(function (h) { return U.el('th', { text: h }); }))]));
    table.appendChild(U.el('tbody', {}, items.map(function (r, i) {
      var sel = U.el('select', {}, [U.el('option', { value: '', text: '請選擇' })].concat(r.candidates.map(function (c) {
        return U.el('option', { value: c.employee_id, text: c.name + '（' + c.employee_id + '／' + (c.department || '沒有部門') + '）' }); })));
      var ok = U.el('button', { class: 'btn btn-sm btn-primary', text: '指定', style: 'margin-left:6px' });
      ok.addEventListener('click', async function () {
        if (!sel.value) { UI.toast('請先選是哪一位', 'error'); return; }
        if (await roleCall('/api/roles/unresolved/assign', { finding_id: r.finding_id, employee_id: sel.value })) {
          UI.toast('已指定', 'success'); reopen();
        }
      });
      var owner = r.owner_disabled ? r.owner + '（原指定者名錄已停用）' : r.owner;
      return U.el('tr', {}, [i + 1, r.sheet_key, r.host, r.name, owner, r.department, r.close_status].map(function (v) {
        return U.el('td', { text: String(v || '') }); }).concat([U.el('td', {}, [sel, ok])]));
    })));
    makeSortable(table);   // 項次跟著列走，排序後仍指同一筆
    wrap.appendChild(U.el('div', { class: 'table-scroll', style: 'max-height:260px' }, [table]));
    return wrap;
  }

  // 依角色決定首頁：summary＝總覽（預設）、report＝主管週報、mine＝我的弱點、work＝本部門承辦
  function goHome() {
    if (UI.setWatermarkUser) UI.setWatermarkUser(me.authenticated ? (me.display_name || me.username) + '（' + me.username + '）' : '');
    if (!me.authenticated || !me.home || me.home === 'summary') return;
    var item = GOV_ITEMS.filter(function (x) { return x.key === me.home; })[0];
    if (!item) return;
    injectNavGroup();
    var btn = [].filter.call(document.querySelectorAll('#sheet-nav .webext-navitem'), function (b) { return b.title === item.label; })[0];
    if (btn) showWebextView(item, btn);
  }

  var GOV_ITEMS = [
    { key: 'mine', label: '我的弱點', render: renderMineInto, show: function () { return !!(me.authenticated && (me.roles || []).indexOf('R5') >= 0); } },
    { key: 'work', label: '本部門承辦', render: renderWorkInto, show: function () { return !!(me.authenticated && (me.roles || []).indexOf('R4') >= 0); } },
    { key: 'deptq', label: '查同部門落點', render: renderDeptQueryInto, show: function () { return !!(me.authenticated && me.department); } },
    // 收斂：主管週報一站看完(負責人/到期倒數都併成其分頁，下鑽亦以負責人為主)；查核(查帳)獨立留。
    // 開發期暫加 A/B 代號方便對話指稱；開發完畢再拿掉(搜 'DEV-LETTER' 一次清)
    { key: 'report', label: 'A. 主管週報', render: renderReportInto },    // 看＋報：總覽/負責人/到期倒數/處置落點/各清單(含一鍵發送鈕)
    { key: 'audit', label: 'B. 查核', render: renderAuditInto },          // 查：結案稽核＋對帳健檢＋資料缺口(查帳,非報告)
    // 一鍵發送＝動作；super 或 部門窗口可用；伺服器端寄催辦信（預覽→確認→寄）。
    { key: 'email', label: 'C. 一鍵發送', adminOnly: true, action: function () {
        openSendReminders();
      } },
    // 其他功能：原右上角選單移來這(資料管理/系統設定)；右上角改顯示資料版本
    { key: 'more', label: 'D. 其他功能', render: renderMoreInto },
    // AI 表格匯入（W25）：畫面在 js/tableimport.js
    { key: 'paste', label: 'E. 貼上申請表', show: function () { return !me.authenticated || canWrite(); }, action: function () {   // 唯讀角色不顯示（W23）
        if (!canWrite()) { UI.toast('請先登入', 'error'); return; }
        TableImport.open({ plainTable: plainTable, changeText: changeText, attach: openBatchAttach });
      } },
  ];

  // 全站匯出統一成「原封 Excel」：攔截所有匯出鈕(原本各表的匯出CSV等)→改下載原封 xlsx。
  // 用捕獲階段委派，涵蓋動態產生的按鈕，且不改原檔。
  function wireUnifiedExport() {
    document.addEventListener('click', function (e) {
      var b = e.target && e.target.closest ? e.target.closest('button, a') : null;
      if (!b) return;
      // 一般使用者沒有整份原封匯出（W23）：讓原本的匯出照跑，內容只有畫面上自己名下的資料
      if (me.authenticated && me.can_export_all === false) return;
      var t = (b.textContent || '').replace(/\s/g, '');
      // 「匯出此清單」是下鑽視窗的『只匯出眼前這份子集』(原生 exportCSV，client 端)——
      // 不可攔；攔了會變成匯出原封全量(幾千筆)。只統一其餘『整表/總覽匯出』→ 原封 xlsx。
      if (/此清單/.test(t)) return;
      // 下鑽／清單自己的匯出鈕（匯眼前或已勾選的子集）一律放行。2026-10-06 修：按鈕改名成「完整匯出 (CSV)」後
      // 被這裡誤攔，使用者勾 16 筆匯出卻拿到整份 400 多筆
      if (b.getAttribute && b.getAttribute('data-wx-list-export')) return;
      if (/匯出/.test(t) && /(CSV|清單|Excel|匯出$)/.test(t) && b.id.indexOf('webext') !== 0) {
        e.preventDefault(); e.stopImmediatePropagation();
        downloadIfAlive('/api/export?' + qd());   // 原封 1:1 xlsx（帶目前部門）
      }
    }, true);
  }

  var currentGov = null;
  function hideWebextView() {
    var v = document.getElementById('webext-view'); if (v) v.classList.add('hidden');
    currentGov = null;
    document.querySelectorAll('#sheet-nav .webext-navitem').forEach(function (b) { b.classList.remove('active'); });
  }
  function refreshGov() {  // 重繪目前開著的承辦小項（登入狀態改變時用）
    var v = document.getElementById('webext-view');
    if (currentGov && v && !v.classList.contains('hidden')) currentGov.render(document.getElementById('webext-view-body'));
  }
  function showWebextView(item, btn) {
    // 蓋掉原本兩個檢視（原檔用 .hidden 切換，這裡比照）
    var sum = document.getElementById('summary-view'); if (sum) sum.classList.add('hidden');
    var sv = document.getElementById('sheet-view'); if (sv) sv.classList.add('hidden');
    var v = document.getElementById('webext-view'); if (v) v.classList.remove('hidden');
    document.getElementById('webext-view-title').textContent = item.label;
    currentGov = item;
    // 原本 nav 的 active 拿掉，改點亮我的小項
    document.querySelectorAll('#sheet-nav .sheet-item').forEach(function (b) { b.classList.remove('active'); });
    if (btn) btn.classList.add('active');
    item.render(document.getElementById('webext-view-body'));
  }

  function injectNavGroup() {
    var nav = document.getElementById('sheet-nav');
    if (!nav || nav.querySelector('.webext-navgroup')) return;      // 已注入就不重複
    if (!nav.querySelector('.nav-summary')) return;                  // 原本 nav 還沒建好，等下次
    // 原本每個項目（總覽＋各表）被點時，隱藏我的檢視、還原原本流程
    nav.querySelectorAll('.sheet-item:not(.webext-navitem):not(.nav-zero-toggle)').forEach(function (b) {
      if (!b._webextHooked) { b._webextHooked = true; b.addEventListener('click', hideWebextView); }
    });
    // 大項標頭（綠色，比照 nav-summary 風格）；點標頭＝收合/展開底下小項
    var head = U.el('button', { class: 'sheet-item nav-summary webext-navgroup', title: '承辦作業（點我收合／展開）' },
      [U.el('span', { class: 'sheet-name', text: '承辦作業' }), U.el('span', { class: 'webext-chev' })]);
    nav.appendChild(head);
    // 小項
    GOV_ITEMS.forEach(function (item) {
      if (item.superOnly && !isSuper()) return;   // 僅 Super Admin
      if (item.adminOnly && !isAdminRole()) return;   // super 或 部門窗口(如一鍵發送)
      if (item.show && !item.show()) return;
      var b = U.el('button', { class: 'sheet-item webext-navitem', title: item.label },
        [U.el('span', { class: 'sheet-name', text: '　• ' + item.label })]);
      b.addEventListener('click', function () {
        if (item.action) { item.action(); return; }
        showWebextView(item, b);
      });
      nav.appendChild(b);
    });
    head.addEventListener('click', function () {
      setNavState('navGov', !navState('navGov', true)); applyCollapse();
    });
    decorateNav();
  }

  // ===== 大項收合／展開（總覽的 10 張表、承辦管線的小項），狀態記 localStorage =====
  function navState(key, def) {
    try { var v = localStorage.getItem('webext.' + key); return v === null ? def : v === '1'; }
    catch (e) { return def; }
  }
  function setNavState(key, val) { try { localStorage.setItem('webext.' + key, val ? '1' : '0'); } catch (e) {} }

  function applyCollapse() {
    var sheetsOpen = navState('navSheets', true);
    var govOpen = navState('navGov', true);
    document.querySelectorAll('#sheet-nav .sheet-item').forEach(function (b) {
      if (b.classList.contains('nav-summary') || b.classList.contains('webext-navgroup')) return;
      if (b.classList.contains('nav-zero-toggle')) { b.style.display = sheetsOpen ? '' : 'none'; return; }
      if (b.classList.contains('webext-navitem')) b.style.display = govOpen ? '' : 'none';
      else if (b.classList.contains('nav-zero')) {   // V3.001（U7）：0 筆的表另外受「其他 N 張」開關管
        var zOpen = (document.getElementById('sheet-nav') || {}).dataset && document.getElementById('sheet-nav').dataset.showZero === '1';
        try { zOpen = zOpen || localStorage.getItem('nav_show_zero') === '1'; } catch (e) {}
        b.style.display = (sheetsOpen && zOpen) ? '' : 'none';
      }
      else b.style.display = sheetsOpen ? '' : 'none';   // 原本 10 張表
    });
    var s = document.querySelector('#sheet-nav .nav-summary:not(.webext-navgroup) .webext-chev');
    if (s) s.textContent = sheetsOpen ? ' ▾' : ' ▸';
    var g = document.querySelector('#sheet-nav .webext-navgroup .webext-chev');
    if (g) g.textContent = govOpen ? ' ▾' : ' ▸';
  }

  function decorateNav() {
    // 給「總覽」大項加收合箭頭（點箭頭收 10 張表，點總覽本身仍開總覽頁）
    var sum = document.querySelector('#sheet-nav .nav-summary:not(.webext-navgroup)');
    if (sum && !sum.querySelector('.webext-chev')) {
      var c = U.el('span', { class: 'webext-chev' });
      c.addEventListener('click', function (e) {
        e.stopPropagation();
        setNavState('navSheets', !navState('navSheets', true)); applyCollapse();
      });
      sum.appendChild(c);
    }
    applyCollapse();
  }

  function wireNewFeatures() {
    var lb = document.getElementById('webext-login-btn');
    if (lb) lb.addEventListener('click', function () { me.authenticated ? doLogout() : openLogin(); });
    // 「其他功能」整個移到左側(成為一個項目)；右上角原位置改顯示資料版本(showDataFile)
    var mb = document.getElementById('more-btn'); if (mb) mb.style.display = 'none';
    showDataFile('');   // 先建右上角版本槽(hide more-btn 後補位)；檔名於載入/上傳時填
    wireUnifiedExport();
    injectNavGroup();
    // main.js 會在載入資料/切部門時重建 #sheet-nav → 用 observer 重新注入我的大項
    var nav = document.getElementById('sheet-nav');
    if (nav && window.MutationObserver) {
      new MutationObserver(function () {
        // 原本重建 nav(換部門/結案狀態)會清掉我的大項→此時收起我的檢視、還原原本流程，再重新注入
        if (!nav.dataset.personal && !nav.querySelector('.webext-navgroup')) { hideWebextView(); injectNavGroup(); }
      }).observe(nav, { childList: true });
    }
  }

  async function startPersonal() {
    // 這台瀏覽器若留著單機版的本機資料（main.js 會先畫出來），清掉重載
    if (_lsGet('vulnDashboard.v2') !== null) { await clearLocalData(); location.reload(); return; }
    await clearLocalData();
    document.body.classList.add('wx-personal');
    var nav = document.getElementById('sheet-nav');
    nav.dataset.personal = '1';
    nav.innerHTML = '';
    var item = { label: '我的弱點', render: renderMineInto };
    var b = U.el('button', { class: 'sheet-item nav-summary webext-navitem wx-mine-nav', title: item.label },
      [U.el('span', { class: 'sheet-name', text: item.label })]);
    b.addEventListener('click', function () { showWebextView(item, b); });
    nav.appendChild(b);
    fbInjectNav();
    ['upload-section', 'header-search', 'more-btn'].forEach(function (id) { var el = document.getElementById(id); if (el) el.classList.add('hidden'); });
    document.getElementById('main-content').classList.remove('hidden');
    if (UI.setWatermarkUser) UI.setWatermarkUser((me.display_name || me.username) + '（' + me.username + '）');
    showWebextView(item, b);
    try { var m = await jget('/api/snapshot-meta'); _meta = m; _loadedDay = _todayKey(); showDataFile(m.source_file); } catch (e) {}
  }

  function start() {
    wirePersist();
    wireNewFeatures();
    // 防「上傳畫面一閃」：靜態遮罩(index.html 第一幀就蓋)在載完伺服器快照後才移除
    var up = document.getElementById('upload-section');
    if (up) up.classList.add('hidden');   // 先藏上傳區(有資料時不會閃出來)
    function dropBoot() { var b = document.getElementById('webext-boot'); if (b && b.parentNode) b.parentNode.removeChild(b); }
    refreshMe().then(function () {
      if (!me.authenticated && !me.open_write) {   // W23：要登入才看得到資料
        // W29：伺服器明講不是免登入 → 這台瀏覽器留著的資料也不能給沒登入的人看；畫面已經畫出本機檔就整頁重載
        if (me.open_write === false) {
          var had = _lsGet('vulnDashboard.v2') !== null;
          return clearLocalData().then(function () { if (had) { location.reload(); return; } dropBoot(); openLogin(); });
        }
        dropBoot(); openLogin(); return;
      }
      if (me.personal_only) return startPersonal().then(dropBoot);
      return loadFromServer().then(function (ok) {   // 有伺服器資料就自動載入
        if (!ok && up) up.classList.remove('hidden');   // 沒資料→回到上傳畫面
        dropBoot();
        if (ok) { setTimeout(goHome, 0); setTimeout(postLoadChecks, 300); }   // V2.110：規則版本重算＋數字一致性自檢（不擋開頁）
      });
    }).catch(function () { if (up) up.classList.remove('hidden'); dropBoot(); });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }

  /* ===================== Bug 回報與許願池（W22）：獨立區塊，左側自己一個大項 =====================
   * 移植自 WEBITv3「意見回饋」。所有使用者輸入一律用 text / textContent 放進畫面（不用 innerHTML）。 */
  var fbScreen = '';          // 點進來之前停在哪個畫面（新增時預填）
  var FB_INPUT = 'display:block;width:100%;box-sizing:border-box;margin:4px 0 10px;padding:8px 10px;border:1px solid #cdd5dd;border-radius:6px;font-size:15px;font-family:inherit';

  async function fbCall(url, method, body, isFile) {
    var o = { method: method || 'GET', cache: 'no-store' };
    if (body !== undefined && body !== null) {
      o.headers = { 'Content-Type': isFile ? 'application/octet-stream' : 'application/json' };
      o.body = isFile ? body : JSON.stringify(body);
    }
    var r = await fetch(url, o);
    var j = await r.json().catch(function () { return null; });
    if (!r.ok) throw new Error((j && typeof j.detail === 'string') ? j.detail : ('連線失敗（' + r.status + '）'));
    return j;
  }
  function fbLine(label, value) {
    return U.el('div', { style: 'margin:2px 0' }, [U.el('b', { text: label + '：' }), U.el('span', { text: value || '—' })]);
  }
  function fbHead(text) { return U.el('div', { style: 'margin:14px 0 4px;font-weight:700;color:#1a7f4b' }, [U.el('span', { text: text })]); }
  function fbTable(cols, rows, empty) {
    if (!rows.length) return U.el('p', { class: 'empty-hint', text: empty });
    var t = U.el('table', { class: 'data-table', style: 'width:100%' });
    t.appendChild(U.el('thead', {}, [U.el('tr', {}, cols.map(function (c) { return U.el('th', { text: c[0] }); }))]));
    t.appendChild(U.el('tbody', {}, rows.map(function (r) {
      return U.el('tr', {}, cols.map(function (c) {
        var v = c[1](r);
        return U.el('td', { style: 'vertical-align:top;' + (c[2] ? 'white-space:pre-wrap;word-break:break-word;min-width:220px' : 'white-space:nowrap') }, [typeof v === 'object' && v ? v : String(v == null ? '' : v)]);
      }));
    })));
    makeSortable(t);
    return U.el('div', { style: 'overflow-x:auto' }, [t]);
  }

  // 說明文字收在「註」後面，點了才展開
  function fbNote(text) {
    var more = U.el('span', { class: 'empty-hint hidden', style: 'margin:0 0 0 6px', text: text });
    var b = U.el('button', { type: 'button', class: 'btn btn-secondary btn-sm', text: '註', title: '說明' });
    b.addEventListener('click', function (e) { e.preventDefault(); more.classList.toggle('hidden'); });
    return U.el('span', {}, [b, more]);
  }

  // <fbCsv>（測試會單獨拿這段用 node 跑）
  function fbCsv(rows) {
    var cols = [['編號', 'code'], ['類型', 'kind_text'], ['標題', 'title'], ['畫面', 'page'], ['提出人', 'reporter_name'],
      ['狀態', 'status_text'], ['同意數（+1）', 'votes'], ['留言', 'comments'], ['最後更新', 'updated_at']];
    function cell(v) {
      var s = (v === null || v === undefined) ? '' : String(v);
      if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;   // 使用者打的字不能被 Excel 當公式執行
      return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    }
    var lines = [cols.map(function (c) { return c[0]; })].concat(rows.map(function (r) {
      return cols.map(function (c) { return r[c[1]]; });
    }));
    return '\uFEFF' + lines.map(function (l) { return l.map(cell).join(','); }).join('\r\n');
  }
  // </fbCsv>

  // 匯出目前分頁、照畫面上目前的排序（資料就是清單 API 給的，看不到的本來就不在裡面）
  function fbExport(label, rows, table) {
    var byCode = {};
    rows.forEach(function (r) { byCode[r.code] = r; });
    var ordered = Array.prototype.map.call(table.querySelectorAll('tbody tr'), function (tr) { return byCode[tr.cells[0].textContent]; });
    var url = URL.createObjectURL(new Blob([fbCsv(ordered)], { type: 'text/csv;charset=utf-8;' }));
    var a = U.el('a', { href: url, download: '回報與許願_' + label + '.csv' });
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    URL.revokeObjectURL(url);
    UI.toast('已匯出 CSV（' + ordered.length + ' 筆）', 'success');
  }

  // +1 下鑽：目前是哪些人（筆數＝畫面上的數字）
  async function fbVoters(id, code, stack) {
    var v;
    try { v = await fbCall('/api/feedback/' + id + '/votes'); }
    catch (e) { UI.toast('打不開：' + e.message, 'error'); return; }
    UI.openModal(code + '　+1 共 ' + v.items.length + ' 人',
      fbTable([['項次', function (r) { return r.no; }], ['誰', function (r) { return r.name; }, true]], v.items, '還沒有人'),
      { stack: stack, narrow: !stack });
  }
  function fbCount(n, onClick) {
    var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: String(n), title: '點我看是誰' });
    b.addEventListener('click', onClick); return b;
  }

  async function fbRender(host) {
    if (!host) return;
    host.innerHTML = ''; host.classList.remove('webext-rpt');
    if (!me.authenticated) {
      host.appendChild(U.el('p', { class: 'empty-hint', text: '請先按右上角「登入」，才能看和提出回報（要記是誰提的）。' }));
      return;
    }
    var data;
    try { data = await fbCall('/api/feedback'); }
    catch (e) { host.innerHTML = ''; host.appendChild(U.el('p', { class: 'empty-hint', style: 'color:#c0392b', text: '讀取失敗：' + e.message })); return; }
    host.innerHTML = '';
    var reload = function () { if (host.isConnected && currentGov && currentGov.render === fbRender) fbRender(host); };
    var bar = U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 10px' });
    var add = U.el('button', { class: 'btn btn-primary btn-sm', text: '新增回報／許願' });
    add.addEventListener('click', function () { fbOpenNew(data, reload); });
    if (data.settings.enabled) bar.appendChild(add);
    else bar.appendChild(U.el('span', { style: 'color:#c0392b;font-weight:700', text: '管理員目前關閉了新增回報（仍可查看、留言、+1）' }));
    if (data.admin) {
      var set = U.el('button', { class: 'btn btn-secondary btn-sm', text: '回報設定' });
      set.addEventListener('click', function () { fbOpenSettings(data, reload); });
      bar.appendChild(set);
    }
    bar.appendChild(fbNote('點標題看內容、點 +1 的數字看是誰；同樣的問題請按 +1，不用重複提。'));
    host.appendChild(bar);

    var cols = [
      ['編號', function (r) { return r.code; }],
      ['類型', function (r) { return r.kind_text; }],
      ['標題', function (r) {
        var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: r.title, style: 'text-align:left;white-space:normal' });
        b.addEventListener('click', function () { fbOpenDetail(r.id, reload); });
        return r.confidential ? U.el('span', {}, [b, U.el('span', { text: '　機密', style: 'color:#c0392b' })]) : b;
      }, true],
      ['畫面', function (r) { return r.page; }],
      ['提出人', function (r) { return r.reporter_name; }],
      ['狀態', function (r) { return r.status_text; }],
      ['+1', function (r) { return fbCount(r.votes, function () { fbVoters(r.id, r.code, false); }); }],
      ['留言', function (r) { return r.comments; }],
      ['最後更新', function (r) { return r.updated_at.slice(0, 16); }],
    ];
    function tab(label, keep) {
      var rows = data.items.filter(keep);
      return { label: label + ' ' + rows.length, zero: !rows.length,
        render: function (body) {
          var list = fbTable(cols, rows, '這一頁沒有項目');
          if (rows.length) {
            var out = U.el('button', { class: 'btn btn-secondary btn-sm', text: '匯出 CSV', style: 'margin:0 0 8px' });
            out.setAttribute('data-wx-list-export', '1');   // 不要被全站匯出改成匯出整包弱點
            out.addEventListener('click', function () { fbExport(label, rows, list.querySelector('table')); });
            body.appendChild(out);
          }
          body.appendChild(list);
        } };
    }
    var box = U.el('div'); host.appendChild(box);
    renderTabs(box, [
      tab('全部', function () { return true; }),
      tab('Bug 回報', function (r) { return r.kind === 'bug'; }),
      tab('許願', function (r) { return r.kind === 'wish'; }),
      tab('新＋處理中', function (r) { return r.status === 'new' || r.status === 'doing'; }),
      tab('已修＋不做', function (r) { return r.status === 'fixed' || r.status === 'wontfix'; }),
      tab('我提的', function (r) { return r.mine; }),
    ], 'feedback');
  }

  // 一次一張上傳；回傳失敗訊息清單
  async function fbUpload(id, files) {
    var bad = [];
    for (var i = 0; i < files.length; i++) {
      try { await fbCall('/api/feedback/' + id + '/images?name=' + encodeURIComponent(files[i].name || '截圖.png'), 'POST', files[i], true); }
      catch (e) { bad.push((files[i].name || '截圖') + '：' + e.message); }
    }
    return bad;
  }

  function fbOpenNew(data, reload) {
    var files = [];
    var kind = U.el('select', {}, Object.keys(data.kinds).map(function (k) { return U.el('option', { value: k, text: data.kinds[k] }); }));
    var title = U.el('input', { type: 'text', maxlength: '200', placeholder: '一句話講是什麼' });
    var page = U.el('input', { type: 'text', maxlength: '100', value: fbScreen });
    var text = U.el('textarea', { rows: '5', maxlength: '5000', placeholder: '做了什麼、看到什麼、希望怎樣' });
    [kind, title, page, text].forEach(function (n) { n.style.cssText = FB_INPUT; });
    var list = U.el('div', { style: 'margin:4px 0' });
    var pick = U.el('input', { type: 'file', accept: 'image/png,image/jpeg', multiple: 'multiple' });
    var secret = U.el('input', { type: 'checkbox' });
    var err = U.el('p', { style: 'color:#c0392b;margin:6px 0 0' });
    var max = data.settings.max_images, mb = data.settings.max_image_mb;
    function draw() {
      list.innerHTML = '';
      files.forEach(function (f, i) {
        var x = U.el('button', { class: 'btn btn-secondary btn-sm', text: '移除' });
        x.addEventListener('click', function () { files.splice(i, 1); draw(); });
        list.appendChild(U.el('div', { style: 'display:flex;gap:8px;align-items:center;margin:2px 0' }, [U.el('span', { text: f.name || '貼上的截圖' }), x]));
      });
    }
    function take(picked) {
      err.textContent = '';
      Array.prototype.forEach.call(picked, function (f) {
        if (f.type !== 'image/png' && f.type !== 'image/jpeg') err.textContent = '截圖只收 PNG、JPG';
        else if (f.size > mb * 1024 * 1024) err.textContent = '每張截圖最大 ' + mb + ' MB';
        else if (files.length >= max) err.textContent = '每筆截圖最多 ' + max + ' 張';
        else files.push(f);
      });
      draw();
    }
    pick.addEventListener('change', function () { take(pick.files); pick.value = ''; });
    text.addEventListener('paste', function (e) {
      var got = Array.prototype.filter.call((e.clipboardData && e.clipboardData.items) || [], function (i) { return i.kind === 'file'; })
        .map(function (i) { return i.getAsFile(); }).filter(Boolean);
      if (got.length) { e.preventDefault(); take(got); }
    });
    var body = U.el('div', {}, [
      U.el('label', { text: '類型' }), kind, U.el('label', { text: '標題' }), title,
      U.el('label', { text: '發生在哪個畫面' }), page, U.el('label', { text: '說明' }), text,
      U.el('label', { text: '截圖 ' }), fbNote('PNG、JPG；每張 ' + mb + ' MB 以內，最多 ' + max + ' 張；說明框可直接 Ctrl+V 貼圖'), U.el('div', {}, [pick]), list,
      U.el('div', { style: 'margin-top:8px' }, [
        U.el('label', {}, [secret, U.el('span', { text: ' 含機密畫面 ' })]), fbNote('只有你與管理員看得到，設了不能改回公開')]),
      err]);
    var send = U.el('button', { class: 'btn btn-primary', text: '送出' });
    send.addEventListener('click', async function () {
      if (!title.value.trim()) { err.textContent = '請填標題'; return; }
      send.disabled = true; send.textContent = '送出中…';
      try {
        var ver = (document.getElementById('app-version') || {}).textContent || '';
        var made = await fbCall('/api/feedback', 'POST', { kind: kind.value, title: title.value, body: text.value, page: page.value,
          confidential: secret.checked, app_version: ver.trim().slice(0, 40), browser: navigator.userAgent.slice(0, 300) });
        var bad = await fbUpload(made.id, files);
        UI.closeModal(); reload();
        UI.toast(bad.length ? (made.code + ' 已建立，但截圖沒傳上去：' + bad.join('；')) : ('已送出 ' + made.code), bad.length ? 'error' : 'success');
        if (bad.length) fbOpenDetail(made.id, reload);
      } catch (e) { err.textContent = '送出失敗：' + e.message; send.disabled = false; send.textContent = '送出'; }
    });
    UI.openModal('新增回報／許願', body, { footer: send, sticky: true, noBackdropClose: true });
  }

  async function fbOpenDetail(id, reload) {
    var d;
    try { d = await fbCall('/api/feedback/' + id); }
    catch (e) { UI.toast('打不開：' + e.message, 'error'); return; }
    fbShow(d, reload);
  }
  function fbShow(d, reload) {
    var box = U.el('div');
    var base = '/api/feedback/' + d.id;
    async function act(fn, ok) {
      try { var n = await fn(); UI.toast(ok, 'success'); reload(); fbShow(n, reload); }
      catch (e) { UI.toast(e.message, 'error'); }
    }
    function button(label, onClick, cls) {
      var b = U.el('button', { class: 'btn btn-sm ' + (cls || 'btn-secondary'), text: label });
      b.addEventListener('click', onClick); return b;
    }
    box.appendChild(fbLine('類型', d.kind_text));
    box.appendChild(fbLine('提出人', d.reporter_name + '（' + d.created_at.slice(0, 16) + '）' + (d.confidential ? '　含機密畫面' : '')));
    box.appendChild(fbLine('狀態', d.status_text));
    if (d.resolution) box.appendChild(fbLine('管理員回覆', d.resolution));
    box.appendChild(fbLine('發生畫面', d.page));
    box.appendChild(fbLine('版本', d.app_version));
    box.appendChild(fbHead('說明'));
    box.appendChild(U.el('div', { style: 'white-space:pre-wrap;word-break:break-word', text: d.body || '（沒寫）' }));
    if (d.image_list.length) {
      box.appendChild(fbHead('截圖'));
      box.appendChild(U.el('div', { style: 'display:flex;flex-wrap:wrap;gap:8px' }, d.image_list.map(function (im) {
        var src = base + '/images/' + im.position;
        return U.el('a', { href: src, target: '_blank', rel: 'noopener', title: im.filename },
          [U.el('img', { src: src, alt: im.filename, style: 'max-width:280px;max-height:200px;border:1px solid #cdd5dd;border-radius:6px' })]);
      })));
    }
    var ops = U.el('div', { style: 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px' });
    ops.appendChild(button(d.voted ? '已 +1（點了收回）' : '+1 我也要', function () {
      if (d.voted && d.mine) { UI.toast('提出人自己的那一票不能收回', 'error'); return; }
      act(function () { return fbCall(base + '/vote', 'POST', { vote: !d.voted }); }, d.voted ? '已收回' : '已 +1');
    }, d.voted ? 'btn-secondary' : 'btn-primary'));
    ops.appendChild(U.el('span', {}, [U.el('span', { text: '+1 人數 ' }), fbCount(d.votes, function () { fbVoters(d.id, d.code, true); })]));
    if (d.can_attach) {
      var pick = U.el('input', { type: 'file', accept: 'image/png,image/jpeg', multiple: 'multiple' });
      pick.addEventListener('change', async function () {
        var bad = await fbUpload(d.id, pick.files);
        if (bad.length) UI.toast('截圖沒傳上去：' + bad.join('；'), 'error');
        reload(); fbOpenDetail(d.id, reload);
      });
      ops.appendChild(U.el('label', {}, [U.el('span', { text: '補附截圖 ' }), pick]));
    }
    if (d.can_mark_confidential) ops.appendChild(button('設為含機密畫面', function () {
      if (!window.confirm('設了之後只有提出人與管理員看得到，而且不能改回公開。確定？')) return;
      act(function () { return fbCall(base + '/confidential', 'POST'); }, '已設為含機密畫面');
    }));
    box.appendChild(ops);

    if (d.next.length) {   // 只有管理員拿得到下一步
      box.appendChild(fbHead('管理員處理'));
      var sel = U.el('select', {}, [U.el('option', { value: '', text: '狀態不變（只回覆）' })].concat(
        d.next.map(function (n) { return U.el('option', { value: n.status, text: '改成「' + n.text + '」' + (n.needs_reason ? '（要填理由）' : '') }); })));
      var reply = U.el('textarea', { rows: '2', maxlength: '2000', placeholder: '回覆／理由（提出人看得到）' });
      sel.style.cssText = FB_INPUT; reply.style.cssText = FB_INPUT;
      box.appendChild(sel); box.appendChild(reply);
      box.appendChild(button('儲存', function () {
        act(function () { return fbCall(base, 'PUT', { status: sel.value || null, reply: reply.value, expected: d.status }); }, '已儲存');
      }, 'btn-primary'));
    }

    box.appendChild(fbHead('留言'));
    box.appendChild(fbTable([['項次', function (r) { return r.no; }], ['留言者', function (r) { return r.author; }],
      ['時間', function (r) { return r.at.slice(0, 16); }], ['內容', function (r) { return r.body; }, true]], d.comment_list, '還沒有留言'));
    var say = U.el('textarea', { rows: '2', maxlength: '2000', placeholder: '留言' }); say.style.cssText = FB_INPUT;
    box.appendChild(say);
    box.appendChild(button('送出留言', function () {
      if (!say.value.trim()) return;
      act(function () { return fbCall(base + '/comments', 'POST', { body: say.value }); }, '已留言');
    }, 'btn-primary'));

    box.appendChild(fbHead('處理紀錄'));
    box.appendChild(fbTable([['項次', function (r) { return r.no; }], ['時間', function (r) { return r.at.slice(0, 16); }],
      ['誰', function (r) { return r.actor; }], ['做了什麼', function (r) { return r.action; }],
      ['理由／內容', function (r) { return r.reason; }, true]], d.history, '沒有紀錄'));
    UI.openModal(d.code + '　' + d.title, box, { sticky: true, wide: true, noBackdropClose: true });
  }

  function fbOpenSettings(data, reload) {
    var s = data.settings;
    var on = U.el('input', { type: 'checkbox' }); on.checked = s.enabled;
    function num(v, lo, hi) { var n = U.el('input', { type: 'number', min: String(lo), max: String(hi), value: String(v) }); n.style.cssText = FB_INPUT + ';max-width:160px'; return n; }
    var cnt = num(s.max_images, 0, 20), mb = num(s.max_image_mb, 1, data.max_mb_limit), total = num(s.total_mb, 10, 10000);
    var day = num(s.daily_limit, 1, 1000), px = num(s.max_pixels, 100, 20000);
    var body = U.el('div', {}, [
      U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin-bottom:10px' }, [on, U.el('span', { text: '開放新增回報／許願' })]),
      U.el('label', { text: '每筆最多幾張截圖（0～20，0＝不收截圖）' }), cnt,
      U.el('label', { text: '每張截圖上限 MB（1～' + data.max_mb_limit + '，不超過附件上限）' }), mb,
      U.el('label', { text: '全部截圖合計上限 MB（10～10000）' }), total,
      U.el('label', { text: '每人每天最多幾次（新增回報＋留言合計，1～1000）' }), day,
      U.el('label', { text: '截圖寬、高上限像素（100～20000）' }), px]);
    var save = U.el('button', { class: 'btn btn-primary', text: '儲存' });
    save.addEventListener('click', async function () {
      try {
        await fbCall('/api/feedback-settings', 'POST', { enabled: on.checked, max_images: Number(cnt.value), max_image_mb: Number(mb.value), total_mb: Number(total.value), daily_limit: Number(day.value), max_pixels: Number(px.value) });
        UI.closeModal(); UI.toast('已儲存', 'success'); reload();
      } catch (e) { UI.toast('儲存失敗：' + e.message, 'error'); }
    });
    UI.openModal('回報設定', body, { footer: save, sticky: true, narrow: true });
  }

  function fbInjectNav() {
    var nav = document.getElementById('sheet-nav');
    if (!nav || nav.querySelector('.wx-fb-nav') || !(nav.dataset.personal || nav.querySelector('.webext-navgroup'))) return;   // 等承辦作業大項先注入
    var b = U.el('button', { class: 'sheet-item nav-summary webext-navitem wx-fb-nav', title: 'Bug 回報與許願池' },
      [U.el('span', { class: 'sheet-name', text: 'Bug 回報與許願池' })]);
    b._webextHooked = true;   // 不要被掛上「點了就收起承辦檢視」
    b.addEventListener('click', function () {
      var cur = nav.querySelector('.sheet-item.active:not(.wx-fb-nav) .sheet-name');
      if (cur) fbScreen = cur.textContent.replace(/[•　]/g, '').trim();
      showWebextView({ label: 'Bug 回報與許願池', render: fbRender }, b);
    });
    nav.appendChild(b);
  }
  function fbStart() {
    var nav = document.getElementById('sheet-nav');
    if (!nav || !window.MutationObserver) return;
    new MutationObserver(fbInjectNav).observe(nav, { childList: true });
    fbInjectNav();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', fbStart);
  else fbStart();
})(window);
