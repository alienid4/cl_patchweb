/* 承辦作業 › 貼上申請表（W25）：貼上 → 檢查 → 預覽 → 確認 → 套用。
 * 貼上的內容一律當資料：畫面只用 textContent。系統不串接任何 AI（指令是複製到公司核准的 AI 用）。 */
(function (global) {
  'use strict';
  var PROMPT_URL = 'config/ai_table_prompt.txt';
  var SAMPLE = '組別\tIP\t弱點編號\t申請書台數\t處理進度\t預計完成日\t負責人\t部門\t原因\n';
  var WIDE = 'width:100%;box-sizing:border-box;padding:8px;border:1px solid #cdd5dd;border-radius:6px;font-size:13px;font-family:Consolas,monospace';

  // deps：webext 的共用零件 {plainTable, changeText, attach}
  function open(deps) {
    var U = global.Utils, UI = global.UI;
    var box = U.el('div');
    var choices = {}, preview = null, seq = 0, busy = false;

    box.appendChild(U.el('p', { style: 'background:#fff4e5;border:1px solid #f0a33a;color:#8a4b00;border-radius:6px;padding:8px 10px;margin:0 0 8px;text-align:left',
      text: '申請書含內部 IP，只能用公司核准的 AI；核准與否仍以資安 Excel 為準。' }));
    var help = U.el('p', { class: 'empty-hint', style: 'text-align:left;margin:0 0 6px;display:none',
      text: '1. 按「複製給 AI 的指令」→ 貼到公司核准的 AI，最後接上申請書。2. 把 AI 輸出的表格貼到下面。只有「IP」欄必填；沒放的欄位、留空的格子都不會改。AI 列的「要你確認」請先處理。' });
    var bHelp = U.el('button', { class: 'btn btn-secondary btn-sm', text: '說明' });
    bHelp.addEventListener('click', function () { help.style.display = help.style.display === 'none' ? 'block' : 'none'; });

    var promptArea = U.el('textarea', { rows: '8', readonly: 'readonly', style: WIDE + ';display:none' });
    var bPrompt = U.el('button', { class: 'btn btn-secondary btn-sm', text: '複製給 AI 的指令' });
    var bSample = U.el('button', { class: 'btn btn-secondary btn-sm', text: '放入空白範例' });
    box.appendChild(U.el('div', { style: 'display:flex;gap:8px;margin:0 0 6px' }, [bPrompt, bSample, bHelp]));
    box.appendChild(help);
    box.appendChild(promptArea);
    var input = U.el('textarea', { rows: '8', style: WIDE, placeholder: '把表格貼在這裡（網頁或 Excel 複製的表格，或 AI 給的 | 表格）' });
    box.appendChild(input);
    var result = U.el('div', { style: 'text-align:left' });
    box.appendChild(result);
    var bCheck = U.el('button', { class: 'btn btn-secondary', text: '檢查並預覽' });
    var bApply = U.el('button', { class: 'btn btn-primary', text: '確定套用', disabled: 'disabled' });
    var footer = U.el('div', { style: 'display:flex;gap:8px' }, [bCheck, bApply]);

    // 開視窗就先讀好：按鈕按下時才能在同一個點擊裡複製（http 連線只能用 execCommand）
    async function loadPrompt() {
      try {
        var r = await fetch(PROMPT_URL, { cache: 'no-store' });
        if (r.ok) promptArea.value = await r.text();
      } catch (e) { /* 按按鈕時再試一次 */ }
    }
    loadPrompt();
    bPrompt.addEventListener('click', async function () {
      if (!promptArea.value) await loadPrompt();
      if (!promptArea.value) { UI.toast('讀取指令失敗', 'error'); return; }
      promptArea.style.display = 'block';
      promptArea.select();
      var ok = false;
      try {
        if (navigator.clipboard && global.isSecureContext) { await navigator.clipboard.writeText(promptArea.value); ok = true; }
        else ok = document.execCommand('copy');   // http 連線沒有 clipboard API
      } catch (e) { ok = false; }
      if (!ok) { try { promptArea.select(); ok = document.execCommand('copy'); } catch (e) { ok = false; } }
      UI.toast(ok ? '已複製指令' : '請在下面的框按 Ctrl+C 複製', ok ? 'success' : 'error');
    });
    bSample.addEventListener('click', function () {
      if (input.value.trim() && !global.confirm('框裡已經有內容，要換成空白範例嗎？')) return;
      input.value = SAMPLE; reset();
    });

    function reset() {   // 原文改了：之前的選擇與預覽全部作廢
      seq++; choices = {}; preview = null;
      result.textContent = '';
      bApply.disabled = true; bApply.textContent = '確定套用';
    }
    input.addEventListener('input', reset);

    async function post(url, body) {
      var r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      var j = await r.json().catch(function () { return {}; });
      return { ok: r.ok, data: j };
    }

    async function check() {
      if (busy) return;
      if (!input.value.trim()) { UI.toast('請先貼上表格', 'error'); return; }
      var mine = ++seq, text = input.value;
      bApply.disabled = true; bCheck.disabled = true; bCheck.textContent = '檢查中…';
      try {
        var res = await post('/api/table-import/preview', { text: text, choices: choices });
        if (mine !== seq) return;
        if (!res.ok) { UI.toast(res.data.detail || '檢查失敗', 'error'); return; }
        preview = res.data; preview.text = text;
        var body = document.getElementById('modal-body'), top = body ? body.scrollTop : 0;
        draw();
        if (body) body.scrollTop = top;
      } catch (e) { UI.toast('檢查時發生錯誤', 'error'); }
      finally { bCheck.disabled = false; bCheck.textContent = '檢查並預覽'; }
    }
    bCheck.addEventListener('click', check);

    function line(host, text, color, bold) {
      host.appendChild(U.el('div', { style: 'white-space:pre-wrap;margin:2px 0' + (color ? ';color:' + color : '') + (bold ? ';font-weight:700' : ''), text: text }));
    }
    function ack(host, key, text) {
      var cb = U.el('input', { type: 'checkbox' });
      cb.checked = !!choices[key];
      cb.addEventListener('change', function () { choices[key] = cb.checked; check(); });
      host.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;margin:4px 0;font-weight:600' }, [cb, U.el('span', { text: text })]));
    }
    function select(options, value, onPick) {
      var s = U.el('select', { style: 'padding:4px 8px;margin:4px 0;border:1px solid #cdd5dd;border-radius:6px' });
      options.forEach(function (o) { s.appendChild(U.el('option', { value: o[0], text: o[1] })); });
      s.value = value;
      s.addEventListener('change', function () { onPick(s.value); check(); });
      return s;
    }
    function set(map, key, value) {
      choices[map] = choices[map] || {};
      choices[map][key] = value;
    }

    function stale() {   // 勾選改了：預覽的指紋不再對得上，要重新檢查才能套用
      if (preview) preview.dirty = true;
      bApply.disabled = true; bApply.textContent = '勾選改過了，請再按「檢查並預覽」';
    }

    function drawGroup(g) {
      var p = U.el('div', { style: 'border:1px solid #cfe3d8;border-radius:8px;padding:8px 10px;margin:8px 0' });
      line(p, '第 ' + g.row + ' 列（組別 ' + g.label + '）：展開 ' + g.ip_count + ' 台／申請書 ' + (g.declared == null ? '沒寫' : g.declared + ' 台') +
        '／命中 ' + g.hit + ' 筆／無權限 ' + g.no_permission + ' 筆' + (g.closed_skipped ? ('／Excel 已結案不列入 ' + g.closed_skipped + ' 筆') : ''), null, true);
      if (g.missing_hosts.length) line(p, '查無主機 ' + g.missing_hosts.length + ' 台：' + g.missing_hosts.join('、'), '#c0392b');
      if (g.no_plugin_hosts.length) line(p, '這些主機沒有指定的弱點編號：' + g.no_plugin_hosts.join('、'), '#c0392b');
      if (g.unknown_plugins.length) line(p, '查不到的弱點編號：' + g.unknown_plugins.join('、'), '#c0392b');
      if (!g.plugins.length && g.hit) line(p, '這一組沒寫弱點編號：不會自動勾選，請自己勾要改的。', '#8a4b00');
      if (g.count_note) line(p, g.count_note, '#8a4b00');
      if (g.blocked) line(p, '這一組暫停：' + g.blocked, '#c0392b', true);
      if (g.count_mismatch) {
        var cb = U.el('input', { type: 'checkbox' });
        cb.checked = g.acked;
        cb.addEventListener('change', function () {
          var list = (choices.ack_count || []).filter(function (n) { return g.count_rows.indexOf(n) < 0; });
          if (cb.checked) list.push(g.row);
          choices.ack_count = list; check();
        });
        p.appendChild(U.el('label', { style: 'display:flex;gap:8px;align-items:center;font-weight:600' }, [cb, U.el('span', { text: '已核對，以展開台數為準' })]));
      }
      if (g.need_progress_choice) {
        p.appendChild(U.el('span', { text: '這一組的進度是哪一種？ ' }));
        p.appendChild(select([['', '請選一個']].concat(preview.progress_options), g.progress || '',
          function (v) { set('progress', g.row, v); }));
      }
      if (g.owner_candidates.length) {
        p.appendChild(U.el('span', { text: ' 是哪一位？ ' }));
        p.appendChild(select([['', '請選一位']].concat(g.owner_candidates.map(function (c) {
          return [c.pick_id, (c.department || '（未設部門）') + (c.employee_id ? '／員編 ' + c.employee_id : '')];
        })), (choices.owner_pick || {})[g.row] || '', function (v) { set('owner_pick', g.row, v); }));
      }
      if (g.items.length) {
        var all = U.el('button', { class: 'btn btn-secondary btn-sm', text: '本組全選' });
        var none = U.el('button', { class: 'btn btn-secondary btn-sm', text: '本組全不選' });
        [[all, true], [none, false]].forEach(function (x) {
          x[0].addEventListener('click', function () {
            g.items.forEach(function (it) { if (!it.error && !it.locked) set('tick', it.id, x[1]); });
            check();
          });
        });
        p.appendChild(U.el('div', { style: 'display:flex;gap:8px;margin:4px 0' }, [all, none]));
        p.appendChild(deps.plainTable(['項次', '選', '主機', '弱點', '原值 → 新值', '上次修改', '提醒'], g.items.map(function (it) {
          var cb = U.el('input', { type: 'checkbox' });
          cb.checked = it.selected;
          cb.disabled = !!(it.error || it.locked);
          // 藏一個 1／0 給「選」欄排序用
          var key = U.el('span', { class: 'wx-sortkey', style: 'display:none', text: cb.checked ? '1' : '0' });
          cb.addEventListener('change', function () { key.textContent = cb.checked ? '1' : '0'; set('tick', it.id, cb.checked); stale(); });
          var notes = [];
          if (it.error) notes.push('不會改：' + it.error);
          if (it.transfer && !it.error) notes.push('轉單');
          if (it.conflict_rows.length) notes.push('同時出現在第 ' + it.conflict_rows.join('、') + ' 列');
          return [it.seq, U.el('span', {}, [cb, key]), it.host, it.name, it.error ? '' : deps.changeText(it.changes),
            it.last_at ? it.last_at + ' ' + it.last_by : '沒改過', notes.concat(it.hints).join('\n')];
        })));
      }
      return p;
    }

    function draw() {
      var p = preview, t = p.totals;
      result.textContent = '';
      if (p.errors.length) {
        line(result, '表格有錯，整份都不會寫入：', '#c0392b', true);
        p.errors.forEach(function (e) { line(result, (e.row ? '表格第 ' + e.row + ' 列 ' : '') + '「' + e.column + '」：' + e.message, '#c0392b'); });
        bApply.disabled = true; bApply.textContent = '確定套用';
        return;
      }
      line(result, '預覽（還沒有改任何資料）：勾選 ' + t.selected + ' 筆，會改 ' + t.will_change + ' 筆（' + t.hosts + ' 台）、其中轉單 ' + t.transfers +
        ' 筆、沒有差異 ' + t.unchanged + ' 筆、無權限 ' + t.no_permission + ' 筆。', '#1a7f4b', true);
      p.seen_before.forEach(function (s) { line(result, '第 ' + s.row + ' 列的內容已匯入過（' + s.at + ' ' + s.by + '）。'); });
      if (!t.will_change && t.selected) line(result, '沒有差異，不會寫入。', '#8a4b00', true);
      if (p.unknown_columns.length) {
        line(result, '這欄不會匯入：' + p.unknown_columns.join('、') + '（誰在什麼時候改的由系統自動記錄）', '#c0392b', true);
        ack(result, 'ack_unknown', '我知道這些欄位不會匯入');
      }
      if (p.todo.length) {
        line(result, 'AI 列的「要你確認」，請先處理（需要改表格就改完重貼）：', '#8a4b00', true);
        p.todo.forEach(function (x) { line(result, x, '#8a4b00'); });
        ack(result, 'ack_todo', '我處理完了');
      }
      if (p.old_warnings.length) {
        line(result, '可能貼到舊的那份：下面這些跟之前匯入過的內容相同，但之後又被更新過。', '#c0392b', true);
        p.old_warnings.forEach(function (w) { line(result, w.host + '　' + w.name + '（' + w.at + ' ' + w.by + ' 匯入過）', '#c0392b'); });
        ack(result, 'ack_old', '我確定要用這份蓋掉現在的值');
      }
      if (p.same_name.length) {
        p.same_name.forEach(function (x) { line(result, x, '#c0392b', true); });
        ack(result, 'ack_same_name', '我知道，仍要轉單');
      }
      p.no_mail.forEach(function (x) { line(result, x, '#8a4b00'); });
      if (p.conflicts.length) {
        line(result, '同一筆弱點出現在兩組以上，請選要用哪一組：', '#c0392b', true);
        p.conflicts.forEach(function (c) {
          var row = U.el('div', {}, [U.el('span', { text: c.host + '　' + c.name + '　' })]);
          row.appendChild(select([['', '請選一組']].concat(c.rows.map(function (n) { return [String(n), '用第 ' + n + ' 列']; }), [['0', '這次都不改']]),
            c.pick == null ? '' : String(c.pick), function (v) {
              if (v === '') { if (choices.assign) delete choices.assign[c.id]; }
              else set('assign', c.id, Number(v));
            }));
          result.appendChild(row);
        });
      }
      p.blockers.forEach(function (b) { line(result, '還不能套用：' + b, '#c0392b', true); });
      p.groups.forEach(function (g) { result.appendChild(drawGroup(g)); });
      bApply.disabled = !p.can_apply;
      bApply.textContent = '確定套用（改 ' + t.will_change + ' 筆）';
    }

    function done(res, hosts) {
      result.textContent = '';
      input.disabled = true; bCheck.disabled = true; bApply.disabled = true; bApply.textContent = '已套用';
      line(result, '已寫入 ' + res.changed + ' 筆（' + res.hosts + ' 台）。', '#1a7f4b', true);
      if (res.message) line(result, res.message, '#c0392b', true);
      res.blocked.forEach(function (b) {   // 暫停或擋下的列（全部都擋時 message 已經寫了）
        if ((res.message || '').indexOf(b.message) < 0) line(result, b.message, '#c0392b');
      });
      res.failed.forEach(function (f) { line(result, '第 ' + f.row + ' 列被擋（' + f.error + '），沒有寫入' + (f.host ? '：' + f.host : ''), '#c0392b'); });
      if (res.batch_no) line(result, '改錯可到「批次修改紀錄」整批復原。');
      if (res.transfer_nos.length) line(result, '要收回轉單到「轉單紀錄」。轉單那幾筆若也改了進度或日期，先收回轉單，再做批次復原。');
      if (res.batch_no || res.transfer_nos.length) {
        var more = U.el('details', {}, [U.el('summary', { text: '更多' })]);
        if (res.batch_no) line(more, '批次號 ' + res.batch_no);
        if (res.transfer_nos.length) line(more, '轉單號 ' + res.transfer_nos.join('、'));
        result.appendChild(more);
      }
      if (res.notice) line(result, res.notice, '#8a4b00');
      if (res.no_mail_notice) line(result, res.no_mail_notice, '#8a4b00');
      if (res.attach_denied) line(result, '已轉出的 ' + res.attach_denied + ' 筆請由新單位或管理員掛附件（你已沒有權限）。', '#8a4b00', true);
      if (res.attach_ids.length) {
        if (res.transfer_nos.length) line(result, '注意：轉單的筆掛上附件後，就不能自助收回（要請管理員處理）。', '#8a4b00');
        var b = U.el('button', { class: 'btn btn-secondary btn-sm', text: '接著上傳申請書與 WBS（' + res.attach_ids.length + ' 筆）' });
        b.addEventListener('click', function () { deps.attach(res.attach_ids, null, { hosts: res.attach_denied ? res.attach_hosts : hosts, hidden: 0 }); });
        result.appendChild(b);
      }
    }

    bApply.addEventListener('click', async function () {
      if (!preview || preview.dirty || preview.text !== input.value) { reset(); UI.toast('內容改過了，請重新預覽', 'error'); return; }
      if (!global.confirm('套用後會改 ' + preview.totals.will_change + ' 筆，確定？')) return;
      busy = true; bApply.disabled = true; bApply.textContent = '套用中…';
      try {
        var res = await post('/api/table-import/apply', { text: preview.text, choices: choices, expect: preview.expect });
        busy = false;
        if (!res.ok) { UI.toast(res.data.detail || '套用失敗', 'error'); check(); return; }
        done(res.data, preview.totals.hosts);
      } catch (e) { busy = false; UI.toast('套用時發生錯誤，請到「批次修改紀錄」確認寫了沒', 'error'); }
    });

    UI.openModal('貼上申請表', box, { footer: footer, stack: true, sticky: true, wide: true });
  }

  global.TableImport = { open: open };
})(window);
