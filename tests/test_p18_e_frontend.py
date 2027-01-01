"""P18 工作單 E：寄信相關前端接上寄信輪次（設計 2.6、2.9、2.10）。

測試名開頭 nXX＝設計第 6 節驗收編號。用 node 實跑 webext.js 裡的原始函式（假畫面節點、假 fetch），不寄任何信。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="沒有 node，前端函式測不了")

_FAKE = r"""
function node(tag, attrs, kids) {
  attrs = attrs || {};
  var n = { tag: tag, text: attrs.text || '', value: attrs.value || '', title: attrs.title || '',
    disabled: false, checked: false, kids: [], on: {}, style: { cssText: attrs.style || '' },
    classList: { add: function () {} },
    appendChild: function (c) { n.kids.push(c); return c; },
    addEventListener: function (e, f) { n.on[e] = f; } };
  if (attrs.onclick) n.on.click = attrs.onclick;
  Object.defineProperty(n, 'textContent', { get: function () { return n.text; }, set: function (v) { n.text = String(v); n.kids = []; } });
  Object.defineProperty(n, 'innerHTML', { set: function () { n.kids = []; n.text = ''; } });
  Object.defineProperty(n, 'nodeType', { get: function () { return 1; } });
  if (tag === 'select') n.value = 'D1';
  (kids || []).forEach(n.appendChild);
  return n;
}
function lines(n) { return [].concat.apply(n.text ? [n.text] : [], n.kids.map(lines)); }
function all(n) { return lines(n).join('\n'); }
function find(n, f) { if (f(n)) return n; for (var i = 0; i < n.kids.length; i++) { var r = find(n.kids[i], f); if (r) return r; } return null; }
function btn(n, text) { return find(n, function (x) { return x.tag === 'button' && x.text === text; }); }
var global = globalThis;
var U = { el: node }, toasts = [], modals = [], calls = [], confirms = [], CONFIRM = [];
var UI = { toast: function (m, t) { toasts.push([m, t]); },
  openModal: function (t, body, o) { modals.push({ title: t, body: body, go: (o || {}).footer }); }, closeModal: function () {} };
function modal() { return modals[modals.length - 1]; }
function confirm(m) { confirms.push(m); return CONFIRM.length ? CONFIRM.shift() : true; }
var window = { confirm: confirm };
function fmtMin(t) { return String(t || '').replace('T', ' ').slice(0, 16); }
function makeSortable() {}
function qd() { return ''; }
// 假 fetch：SCRIPT[路徑] 是回應清單（依序用掉、最後一個重複用）；{net:true}＝網路中斷
var SCRIPT = {}, HOLD = null;
function fetch(url, opts) {
  var path = String(url).split('?')[0];
  calls.push({ path: path, method: (opts || {}).method || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
  var list = SCRIPT[path] || [{ status: 404, json: { detail: '查無' } }];
  var r = list.length > 1 ? list.shift() : list[0];
  if (r.net) return Promise.reject(new TypeError('Failed to fetch'));
  var res = { ok: (r.status || 200) < 300, status: r.status || 200, json: function () { return Promise.resolve(JSON.parse(JSON.stringify(r.json))); } };
  if (r.hold) return new Promise(function (ok) { HOLD = function () { ok(res); }; });
  return Promise.resolve(res);
}
function tick() { return new Promise(function (ok) { setImmediate(ok); }); }
function posts(path) { return calls.filter(function (c) { return c.path === path && c.method === 'POST'; }); }
"""


def _src() -> str:
    return (APP / "frontend" / "js" / "webext.js").read_text(encoding="utf-8")


def _cut(start: str, end: str) -> str:
    src = _src()
    i = src.index(start)
    return src[i:src.index(end, i)]


def _common() -> str:
    """寄信共用函式（含 jget）、自動寄信的狀態字與 amSend、amTable／amLink。"""
    return (_cut("  function warnRecordPending(", "  // 讀「左側目前選的部門」")
            + _cut("  var AM_STATUS = ", "  function amEmails(")
            + _cut("  function amEmails(", "  // 自動寄信紅色橫幅")
            + "  function amAlertBox() { return node('div'); }\n")


def _run(screen: str, body: str) -> dict:
    """screen＝要切出來的原始碼與它的外部變數；body＝async 腳本，用 done(物件) 回傳。"""
    js = (_FAKE + _common() + screen +
          "\nfunction done(o) { process.stdout.write(JSON.stringify(o)); }\n(async function () {\n" + body +
          "\n})().catch(function (e) { console.error(e.stack || e); process.exit(1); });")
    p = subprocess.run(["node", "-"], input=js, capture_output=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr[-3000:]
    return json.loads(p.stdout)


def _resp(**kw):
    base = {"run_id": 5, "last_run_id": 5, "run_status": "done", "incomplete": False, "is_stale": False,
            "can_new_request": False, "sent": 3, "fallback": 0, "failed": 0, "partial": 0, "skipped": 0,
            "pending": 0, "uncertain": 0, "error": "", "details": [], "replayed": False, "record_pending": False}
    base.update(kw)
    return base


def _stopped(**kw):
    """驗收 18 的情境：已寄 2、不確定 1、未寄 17、失敗 0。"""
    st = ["ok", "ok", "uncertain"] + ["pending"] * 17
    details = [{"item_key": "甲部｜dunning｜人%d" % i, "owner": "人%d" % i, "department": "甲部", "kind": "dunning",
                "label": "人%d" % i, "to": "p%d@corp.test" % i, "mode": "send", "status": s, "count": 1,
                "error": ""} for i, s in enumerate(st)]
    return _resp(run_status="aborted", incomplete=True, sent=2, uncertain=1, pending=17, details=details, **kw)


INCOMPLETE = "寄送未完成：已寄 2、未寄 17、不確定 1"


def _no_success(text: str, toasts: list):
    assert INCOMPLETE in text, text
    assert "✅" not in text and "完成" not in text.replace("未完成", ""), text
    assert not [t for t in toasts if t[1] == "success"], toasts


# ── 一鍵催辦 ──
def _reminders(preview=None):
    screen = _cut("  async function openSendReminders(", "  // ---- 我的操作紀錄")
    plan = [{"owner": "人0", "mode": "send", "to": "p0@corp.test", "count": 1, "days": 60}]
    pv = {"plan": plan, "enabled": True, "configured": True, "from": "s@corp.test", "scope": "全部",
          "last_run_id": 4, "recent_runs": []}
    pv.update(preview or {})
    pre = "SCRIPT['/api/send-reminders/preview'] = [{json: %s}];\n" % json.dumps(pv, ensure_ascii=False)
    return screen, pre


def _script(path, *answers):
    return "SCRIPT[%s] = %s;\n" % (json.dumps(path), json.dumps(list(answers), ensure_ascii=False))


def test_n18_reminders_stopped_midway():
    screen, pre = _reminders()
    out = _run(screen, pre + _script("/api/send-reminders", {"json": _stopped()}) + r"""
      await openSendReminders(); var m = modal(); await m.go.on.click();
      done({ text: all(m.body), toasts: toasts, btn: m.go.textContent, disabled: m.go.disabled,
             body: posts('/api/send-reminders')[0].body });""")
    _no_success(out["text"], out["toasts"])
    assert out["btn"] == "寄送未完成" and out["disabled"] is True
    assert out["body"]["expected_last_run_id"] == 4 and len(out["body"]["request_id"]) >= 16
    assert "人0：已寄 → p0@corp.test" in out["text"]
    assert "人2：不確定" in out["text"] and "人3：未寄" in out["text"]
    assert "p3@corp.test" not in out["text"] and "p2@corp.test" not in out["text"]


def test_n16_reminders_button_disabled_while_sending():
    screen, pre = _reminders()
    out = _run(screen, pre + _script("/api/send-reminders", {"json": _resp(), "hold": True}) + r"""
      await openSendReminders(); var m = modal(); var p = m.go.on.click(); await tick();
      var during = [m.go.textContent, m.go.disabled]; m.go.on.click(); await tick();
      HOLD(); await p;
      done({ during: during, after: [m.go.textContent, m.go.disabled], n: posts('/api/send-reminders').length,
             toasts: toasts });""")
    assert out["during"] == ["寄送中…", True] and out["n"] == 1
    assert out["after"] == ["已寄出", True]
    assert out["toasts"] == [["已寄出 3 封", "success"]]


@pytest.mark.parametrize("first,renew", [
    ({"json": _resp(run_status="aborted", incomplete=True, sent=0, failed=1, can_new_request=True, last_run_id=9)}, True),
    ({"status": 503, "json": {"detail": "系統忙碌，沒有寄出任何信件，請再試", "code": "busy_before_send"}}, True),
    ({"status": 503, "json": {"detail": "系統忙碌：可能已寄出", "code": "busy_after_send"}}, False),
])
def test_n16_reminders_request_id_renewal(first, renew):
    screen, pre = _reminders()
    out = _run(screen, pre + _script("/api/send-reminders", first, {"json": _resp()}) + r"""
      await openSendReminders(); var m = modal(); await m.go.on.click();
      var disabled = m.go.disabled; await m.go.on.click();
      done({ disabled: disabled, bodies: posts('/api/send-reminders').map(function (c) { return c.body; }) });""")
    assert out["disabled"] is False
    a, b = out["bodies"]
    assert (a["request_id"] != b["request_id"]) is renew
    assert b["expected_last_run_id"] == (9 if first["json"].get("last_run_id") else 4)


def test_n16_reminders_unknown_result_never_renews():
    """網路中斷後查到的是未結束的結果 → 之後收到 busy_before_send 也不換發。"""
    screen, pre = _reminders()
    busy = {"status": 503, "json": {"detail": "系統忙碌，沒有寄出任何信件，請再試", "code": "busy_before_send"}}
    out = _run(screen, pre + _script("/api/send-reminders",
                                     {"status": 503, "json": {"detail": "系統忙碌，請稍候再試"}}, busy, busy) + r"""
      await openSendReminders(); var m = modal();
      await m.go.on.click(); await m.go.on.click(); await m.go.on.click();
      done({ ids: posts('/api/send-reminders').map(function (c) { return c.body.request_id; }) });""")
    assert len(out["ids"]) == 3 and len(set(out["ids"])) == 1


def test_n16_reminders_partial_keeps_request_id():
    screen, pre = _reminders()
    out = _run(screen, pre + _script("/api/send-reminders",
                                     {"json": _resp(sent=0, failed=1, partial=1, can_new_request=False)}) + r"""
      await openSendReminders(); var m = modal(); await m.go.on.click(); await m.go.on.click();
      done({ n: posts('/api/send-reminders').length, disabled: m.go.disabled });""")
    assert out == {"n": 1, "disabled": True}


@pytest.mark.parametrize("found", [False, True])
def test_n16_reminders_network_error_queries_by_request(found):
    screen, pre = _reminders()
    run = _stopped()
    del run["details"], run["last_run_id"]
    answer = {"json": run} if found else {"status": 404, "json": {"detail": "查無這次寄送"}}
    out = _run(screen, pre + _script("/api/send-reminders", {"net": True}) + r"""
      var real = fetch, ANSWER = %s;
      fetch = function (u, o) { if (String(u).indexOf('/api/mail-runs/by-request/') === 0) { calls.push({ path: String(u), method: 'GET' }); SCRIPT[String(u)] = [ANSWER]; } return real(u, o); };
      await openSendReminders(); var m = modal(); await m.go.on.click(); await m.go.on.click();
      var id = posts('/api/send-reminders')[0].body.request_id;
      done({ text: all(m.body), disabled: m.go.disabled, btn: m.go.textContent, n: posts('/api/send-reminders').length,
             asked: calls.some(function (c) { return c.path === '/api/mail-runs/by-request/' + id; }), toasts: toasts });"""
               % json.dumps(answer, ensure_ascii=False))
    assert out["asked"] and out["disabled"] is True and out["n"] == 1
    assert "網路中斷" in out["text"] and "Failed to fetch" not in out["text"]
    if found:
        _no_success(out["text"], out["toasts"])
    else:
        assert "不確定，請先看寄送紀錄" in out["text"]


def test_n16_reminders_stale_view_reloads():
    screen, pre = _reminders()
    out = _run(screen, pre + _script("/api/send-reminders",
                                     {"status": 409, "json": {"detail": "畫面資料已過期", "code": "stale_view"}}) + r"""
      await openSendReminders(); var m = modal(); await m.go.on.click(); await tick(); await tick();
      done({ n: modals.length, text: all(modal().body),
             previews: calls.filter(function (c) { return c.path === '/api/send-reminders/preview'; }).length });""")
    assert out["n"] == 2 and out["previews"] == 2
    assert "已重新載入" in out["text"]


def test_n22f_reminders_recent_run_stale_shows_incomplete():
    run = _resp(run_status="sending", is_stale=True, incomplete=True, sent=2, pending=17, uncertain=1,
                at="2026-12-30T08:00:00")
    screen, pre = _reminders({"recent_runs": [run]})
    out = _run(screen, pre + "await openSendReminders(); done({ text: all(modal().body), toasts: toasts });")
    _no_success(out["text"], out["toasts"])
    assert "最近寄送 2026-12-30 08:00" in out["text"]


# ── 立即寄出與兩種測試寄送 ──
def _now_screen():
    screen = ("var data = { departments: ['D1'], settings: {} }, tt = {}, pv = {}, jobs = [], nowReq = null;\n"
              "var bSample = node('b'), bFull = node('b'), bNow = node('button'), out = node('div');\n"
              "function myTestAddr() { return 'me@corp.test'; } function refreshBanner() {} function redraw() {}\n"
              + _cut("      function showResult(j, title) {", "      if (!jobs.length)"))
    return screen, "nowReq = newMailReq(4);\n"


_PRESS = {"run-now": "await bNow.on.click(); var box = out, button = bNow;",
          "test": "bSample.on.click(); await modal().go.on.click(); var box = out, button = modal().go;",
          "test-run": "bFull.on.click(); await modal().go.on.click(); var box = out, button = modal().go;"}


@pytest.mark.parametrize("what", ["run-now", "test", "test-run"])
def test_n18_auto_mail_result_stopped_midway(what):
    screen, pre = _now_screen()
    out = _run(screen, pre + _script("/api/auto-mail/" + what, {"json": _stopped()}) + _PRESS[what] + r"""
      done({ text: all(box), toasts: toasts, btn: button.textContent, disabled: button.disabled,
             body: posts('/api/auto-mail/%s')[0].body });""" % what)
    _no_success(out["text"], out["toasts"])
    assert "不確定" in out["text"] and "未寄" in out["text"]
    for i in (2, 3):                       # 未寄、不確定的列不當成寄到了
        assert "失敗\np%d@" % i not in out["text"]
    if what == "run-now":
        assert out["btn"] == "寄送未完成" and out["disabled"] is True
        assert out["body"]["expected_last_run_id"] == 4 and out["body"]["request_id"]


@pytest.mark.parametrize("can_force", [True, False])
def test_n16_run_now_already_claimed(can_force):
    screen, pre = _now_screen()
    refused = {"status": 409, "json": {"detail": "本週已處理過", "code": "already_claimed", "can_force": can_force}}
    out = _run(screen, pre + _script("/api/auto-mail/run-now", refused, {"json": _resp()}) + r"""
      await bNow.on.click();
      done({ text: all(out), confirms: confirms.length, disabled: bNow.disabled,
             bodies: posts('/api/auto-mail/run-now').map(function (c) { return c.body; }) });""")
    if can_force:
        assert out["confirms"] == 2 and out["bodies"][1]["force"] is True
        assert out["bodies"][1]["request_id"] == out["bodies"][0]["request_id"]
        assert "寄出 3" in out["text"] and out["disabled"] is True
    else:
        assert out["confirms"] == 1 and len(out["bodies"]) == 1
        assert "本週已處理過" in out["text"] and out["disabled"] is False


def test_n16_run_now_disabled_while_sending_and_network_error():
    screen, pre = _now_screen()
    out = _run(screen, pre + _script("/api/auto-mail/run-now", {"net": True}) + r"""
      var p = bNow.on.click(); var during = [bNow.textContent, bNow.disabled]; await p; await bNow.on.click();
      done({ during: during, text: all(out), disabled: bNow.disabled, n: posts('/api/auto-mail/run-now').length });""")
    assert out["during"] == ["寄送中…", True] and out["disabled"] is True and out["n"] == 1
    assert "不確定，請先看寄送紀錄" in out["text"] and "Failed to fetch" not in out["text"]


# ── 週報試跑 ──
def _weekly(status=None):
    screen = ("var runOut, runBtn, box = node('div');\nasync function openWeekly() {\n"
              + _cut("    var runOut = U.el('span'",
                     "    box.appendChild(U.el('div', { style: 'display:flex;align-items:center' }, [runBtn, runOut]));")
              + "box.appendChild(runBtn); box.appendChild(runOut); }\n")
    pre = _script("/api/send-weekly/status", {"json": status or {"last_run_id": 7, "run": None}})
    return screen, pre + "await openWeekly();\nrunBtn = box.kids[0]; runOut = box.kids[1];\n"


def test_n18_weekly_stopped_midway():
    screen, pre = _weekly()
    body = _stopped()
    del body["details"]
    out = _run(screen, _script("/api/send-weekly", {"json": body}) + pre + r"""
      await runBtn.on.click();
      done({ text: all(box), toasts: toasts, btn: runBtn.textContent, disabled: runBtn.disabled,
             body: posts('/api/send-weekly')[0].body });""")
    _no_success(out["text"], out["toasts"])
    assert out["btn"] == "寄送未完成" and out["disabled"] is True
    assert out["body"]["expected_last_run_id"] == 7 and out["body"]["request_id"]


def test_n16_weekly_disabled_while_sending_and_success():
    screen, pre = _weekly()
    out = _run(screen, _script("/api/send-weekly", {"json": _resp(), "hold": True}) + pre + r"""
      var p = runBtn.on.click(); await tick(); var during = runBtn.disabled; HOLD(); await p;
      done({ during: during, text: all(box), disabled: runBtn.disabled });""")
    assert out["during"] is True and out["disabled"] is True
    assert "✅ 寄出 3" in out["text"]


def test_n22f_weekly_status_stale_shows_incomplete():
    run = _resp(run_status="sending", is_stale=True, incomplete=True, sent=2, pending=17, uncertain=1)
    screen, pre = _weekly({"last_run_id": 7, "run": run})
    out = _run(screen, pre + "done({ text: all(box), toasts: toasts });")
    _no_success(out["text"], out["toasts"])


# ── 寄送紀錄頁籤 ──
def _log_screen(state):
    screen = ("var data = { state: %s };\nfunction openMailLog() {}\n" % json.dumps(state, ensure_ascii=False)
              + _cut("    function renderLog(host) {", "    function build() {"))
    return screen


def _record(**kw):
    rec = _stopped(at="2026-12-30T08:00:00", week="2026-W53", trigger="run_now", by="admin", test_mode=False, **kw)
    rec["summary"] = [{"department": "甲部", "kind": "dunning", "kind_label": "到期催辦", "sent": 2, "failed": 0, "skipped": 0}]
    del rec["details"]
    return rec


@pytest.mark.parametrize("over", [{}, {"run_status": "sending", "is_stale": True}])
def test_n18_n22f_log_tab(over):
    rec = dict(_record(), **over)
    detail = _stopped()
    out = _run(_log_screen({"last_run": rec, "history": [rec], "missed": [], "alerts": []}),
               _script("/api/mail-runs/5", {"json": detail}) + r"""
      var host = node('div'); renderLog(host);
      var link = find(host, function (x) { return x.title === '點我看明細'; }); link.on.click(); await tick(); await tick(); await tick();
      var rows = find(host, function (x) { return x.tag === 'table'; });
      done({ text: all(host), detail: all(modal().body), toasts: toasts,
             heads: rows.kids[0].kids[0].kids.map(function (x) { return x.text; }),
             cells: rows.kids[1].kids[0].kids.map(function (x) { return all(x); }) });""")
    _no_success(out["text"], out["toasts"])
    row = dict(zip(out["heads"], out["cells"]))
    assert (row["狀態"], row["寄出"], row["未寄"], row["不確定"]) == ("寄送未完成", "2", "17", "1")
    assert INCOMPLETE in out["detail"] and "不確定" in out["detail"] and "p0@corp.test" in out["detail"]


def test_n18_log_tab_old_records_keep_working():
    old = {"at": "2026-12-01T08:00:00", "week": "2026-W49", "trigger": "schedule", "sent": 4, "failed": 0,
           "skipped": 1, "summary": []}
    out = _run(_log_screen({"last_run": old, "history": [old], "missed": [], "alerts": []}),
               "var host = node('div'); renderLog(host); done({ text: all(host) });")
    assert "寄出 4　失敗 0　略過 1" in out["text"] and "未完成" not in out["text"] and "undefined" not in out["text"]


# ── 排程頁頂端狀態 ──
@pytest.mark.parametrize("status,stale,want", [
    ("error", False, "本週寄送出錯（寄出狀況請看寄送紀錄）"),
    ("running", True, "本週寄送停住了（寄出狀況請看寄送紀錄）"),
    ("running", False, "本週寄送中"),
    ("zzz", False, "本週寄送狀況請看寄送紀錄"),
])
def test_n22c_banner(status, stale, want):
    screen = ("var data = { settings: {}, this_week_status: %s, this_week_stale: %s, alerts: [], email_ready: "
              "{ configured: true, from_default: 'a', enabled: true } };\n"
              % (json.dumps(status), json.dumps(stale))
              + _cut("    function banner() {", "    // ── 設定 ──"))
    out = _run(screen, "done({ text: all(banner()) });")
    assert want in out["text"] and "未寄出" not in out["text"] and "zzz" not in out["text"]


# ── 發信紀錄、操作紀錄遇忙提醒 ──
def test_n16_mail_log_status_in_chinese():
    rows = [{"sent_at": "2026-12-30T08:00:00", "owner": "人%d" % i, "status": s, "mode": "send"}
            for i, s in enumerate(["ok", "partial", "failed", "skip", "pending", "sending", "uncertain", "confirmed", "zzz"])]
    out = _run(_cut("  async function openMailLog() {", "  // ---- 每週自動寄信排程"),
               _script("/api/mail-log", {"json": rows}) + r"""
      await openMailLog();
      var t = find(modal().body, function (x) { return x.tag === 'table'; });
      done({ cells: t.kids[1].kids.map(function (tr) { return tr.kids[5].text; }) });""")
    assert out["cells"] == ["已寄", "部分收件人被拒", "失敗", "略過", "未寄", "寄送中或不確定", "不確定",
                            "人工確認已寄達", "不確定"]


@pytest.mark.parametrize("counts,want", [
    ({"uncertain": 1}, "信可能已經寄出，但操作紀錄沒有寫入，請勿重寄"),
    ({"partial": 1}, "信已寄出，但操作紀錄沒有寫入，請勿重寄"),
    ({"pending": 3}, None),
])
def test_n16_record_pending_counts(counts, want):
    resp = dict({"record_pending": True, "sent": 0, "fallback": 0}, **counts)
    out = _run("", "var box = node('div'); warnRecordPending(%s, box); done({ text: all(box) });" % json.dumps(resp))
    assert out["text"] == (want or "")


@pytest.mark.parametrize("what", ["run-now", "send-reminders"])
def test_n18_uncertain_row_hides_raw_smtp_error(what):
    """結果畫面不放除錯資訊：不確定那一列只給中文狀態。"""
    body = _stopped()
    body["details"][2]["error"] = "Connection unexpectedly closed"
    if what == "run-now":
        screen, pre = _now_screen()
        out = _run(screen, pre + _script("/api/auto-mail/run-now", {"json": body}) +
                   "await bNow.on.click(); done({ text: all(out) });")
    else:
        screen, pre = _reminders()
        out = _run(screen, pre + _script("/api/send-reminders", {"json": body}) +
                   "await openSendReminders(); await modal().go.on.click(); done({ text: all(modal().body) });")
    assert "不確定" in out["text"] and "Connection" not in out["text"]


# ── F2 收到 409 in_progress：寄送鈕鎖住，再按不會重送（第二輪審查 N2）──
_BUSY_409 = {"status": 409, "json": {"detail": "寄送正在進行中", "code": "in_progress", "is_stale": False}}
_LOCKED = "寄送中，請稍後重開視窗查看"


@pytest.mark.parametrize("what", ["reminders", "weekly", "run-now"])
def test_f2_in_progress_locks_send_button(what):
    if what == "reminders":
        screen, pre = _reminders()
        path, start = "/api/send-reminders", "await openSendReminders(); var button = modal().go;\n"
    elif what == "weekly":
        screen, pre = _weekly()
        path, start = "/api/send-weekly", "var button = runBtn;\n"
    else:
        screen, pre = _now_screen()
        path, start = "/api/auto-mail/run-now", "var button = bNow;\n"
    out = _run(screen, pre + _script(path, _BUSY_409, {"json": _resp()}) + start + """
      await button.on.click(); var after = [button.textContent, button.disabled]; await button.on.click();
      done({ after: after, n: posts('%s').length, toasts: toasts });""" % path)
    assert out["after"] == [_LOCKED, True] and out["n"] == 1
    assert not [t for t in out["toasts"] if t[1] == "success"]


def test_f3_in_flight_shown_in_result_and_log():
    screen, pre = _now_screen()
    out = _run(screen, pre + _script("/api/auto-mail/run-now", {"json": _resp(
        run_status="sending", sent=1, pending=2, in_flight=1)}) + _PRESS["run-now"] + r"""
      done({ text: all(box) });""")
    assert "寄送中：已寄 1、未寄 2、不確定 0、寄送中 1" in out["text"], out["text"]
    rec = dict(_record(), run_status="sending", is_stale=False, incomplete=False, uncertain=0, in_flight=1)
    out = _run(_log_screen({"last_run": rec, "history": [rec], "missed": [], "alerts": []}), r"""
      var host = node('div'); renderLog(host);
      var rows = find(host, function (x) { return x.tag === 'table'; });
      done({ text: all(host), heads: rows.kids[0].kids[0].kids.map(function (x) { return x.text; }),
             cells: rows.kids[1].kids[0].kids.map(function (x) { return all(x); }) });""")
    row = dict(zip(out["heads"], out["cells"]))
    assert row["寄送中"] == "1" and row["不確定"] == "0", row
    assert "寄送中 1" in out["text"]
