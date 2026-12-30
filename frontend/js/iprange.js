// 下鑽清單的搜尋比對（W24）：IP 區間展開、弱點編號縮小範圍。純函式、不碰畫面，pytest 用 node 直接跑。
(function (global) {
  var IP = '\\d{1,3}(?:\\.\\d{1,3}){3}';
  var IP_ONLY = new RegExp('^' + IP + '$');
  var RANGE = new RegExp('^(' + IP + ')-(' + IP + '|\\d{1,3})$');
  var STARTS_RANGE = new RegExp('^' + IP + '[-~～〜－–—−]');
  // 「IP 起 - 迄」中間的各種橫線／波浪號（含全形、前後空白）統一成半形 -
  var JOIN = new RegExp('(' + IP + ')[ \\t\\u3000]*[-~～〜－–—−﹣‐‑][ \\t\\u3000]*(?=\\d)', 'g');
  var SPLIT = /[\s,;，；、]+/;
  var STARTS_IP = new RegExp('^' + IP);
  var IP_PORT = new RegExp('^' + IP + ':\\d+$');
  var SCRAP = /^[.\-~～〜－–—−\/:]*\d[\d.\-~～〜－–—−\/:]*$/;   // 只剩數字與標點的殘段

  function halfWidth(s) {
    return String(s || '').replace(/[０-９．]/g, function (c) { return String.fromCharCode(c.charCodeAt(0) - 0xFEE0); });
  }
  function octetsOk(ip) { return ip.split('.').every(function (x) { return +x <= 255; }); }
  function uniq(list) {
    var seen = {};
    return list.filter(function (x) { var k = '#' + x; if (seen[k]) return false; seen[k] = 1; return true; });
  }

  // 回 {ips:[展開後不重複的 IP], words:[小寫關鍵字], errors:[寫錯的說明], count:使用者打了幾個條件}
  function parse(text) {
    var toks = uniq(halfWidth(text).replace(JOIN, '$1-').split(SPLIT).filter(Boolean));
    var ips = [], words = [], errors = [];
    var hasIp = toks.some(function (t) { return STARTS_IP.test(t); });
    toks.forEach(function (t) {
      var m = RANGE.exec(t);
      if (m) {
        var from = m[1], to = m[2], prefix = from.slice(0, from.lastIndexOf('.') + 1);
        if (to.indexOf('.') < 0) to = prefix + to;
        if (!octetsOk(from) || !octetsOk(to)) errors.push(t + '（數字超過 255）');
        else if (to.slice(0, to.lastIndexOf('.') + 1) !== prefix) errors.push(t + '（起迄要在同一個網段，只有最後一碼可以不同）');
        else {
          var a = +from.slice(prefix.length), b = +to.slice(prefix.length);
          if (a > b) errors.push(t + '（起比迄大）');
          else for (var i = a; i <= b; i++) ips.push(prefix + i);
        }
      } else if (IP_ONLY.test(t)) {
        if (octetsOk(t)) ips.push(t); else errors.push(t + '（數字超過 255）');
      } else if (STARTS_RANGE.test(t) || (STARTS_IP.test(t) && !IP_PORT.test(t))) {
        errors.push(t + '（IP 或區間寫法看不懂）');
      } else if (hasIp && SCRAP.test(t) && !IP_PORT.test(t)) {
        errors.push(t + '（像 IP 的殘段，請寫完整 IP 或區間；弱點編號請填右邊欄位）');
      } else words.push(t.toLowerCase());
    });
    ips = uniq(ips);
    var want = {};   // 查表只建一次；逐列比對時不要重建
    ips.forEach(function (ip) { want['#' + ip] = 1; });
    return { ips: ips, want: want, words: uniq(words), errors: errors, count: toks.length };
  }

  function parsePlugins(text) { return uniq(halfWidth(text).split(SPLIT).filter(Boolean)); }

  function hostIps(h) { return String(h || '').match(/\d{1,3}(?:\.\d{1,3}){3}/g) || []; }

  // 弱點編號跟搜尋框是「而且」；搜尋框裡的條件之間是「或」。q＝parse() 結果、hay＝這一列的可搜尋文字（小寫）
  // 有打條件但全部寫錯 → 一筆都不符合（不能因此變成全部，否則「全選」會選到不相干的）
  function match(row, q, plugins, hay) {
    var out = { ok: false, ips: [], words: [] };
    if (plugins.length && plugins.indexOf(String(row.plugin_id == null ? '' : row.plugin_id).trim()) < 0) return out;
    if (!q.count) { out.ok = true; return out; }
    out.ips = hostIps(row.host).filter(function (ip) { return q.want['#' + ip]; });
    out.words = q.words.filter(function (w) { return String(hay || '').indexOf(w) >= 0; });
    out.ok = !!(out.ips.length || out.words.length);
    return out;
  }

  // 台數：不重複的 IP；沒有 IP 的列用整串主機名
  function hostCount(rows) {
    var seen = {}, n = 0;
    rows.forEach(function (r) {
      var list = hostIps(r.host);
      if (!list.length && String(r.host || '').trim()) list = [String(r.host).trim()];
      list.forEach(function (h) { if (!seen['#' + h]) { seen['#' + h] = 1; n++; } });
    });
    return n;
  }

  var api = { parse: parse, parsePlugins: parsePlugins, match: match, hostIps: hostIps, hostCount: hostCount };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else global.IpSearch = api;
})(this);
