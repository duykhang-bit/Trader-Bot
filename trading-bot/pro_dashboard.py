"""Single professional dashboard with complete legacy control coverage.

The redesigned shell provides overview, positions, strategy research, dark/light
mode, and the full legacy control surface embedded under one authenticated UI.
All write actions continue to use the existing backend APIs and confirmation
prompts; no trading behavior is changed by this presentation layer.
"""
import json
from pathlib import Path

from flask import Response, jsonify, redirect, request

ROOT_PATH = Path(__file__).resolve().parent
REPORT_PATH = ROOT_PATH / "reports" / "strategy_lab.json"
LEGACY_CONTROLS_PATH = ROOT_PATH / "legacy_dashboard.html"


def register(app):
    @app.route("/pro")
    def pro_dashboard():
        return redirect("/")

    @app.route("/controls-panel")
    def controls_panel():
        """Full legacy controls embedded inside the single redesigned UI."""
        if not LEGACY_CONTROLS_PATH.exists():
            return Response("Bảng điều khiển đầy đủ chưa được cài", status=503)
        theme = "dark" if request.args.get("theme") == "dark" else "light"
        html = LEGACY_CONTROLS_PATH.read_text(encoding="utf-8")
        light = theme == "light"
        colors = {
            "bg": "#f4f6fa" if light else "#0b0f17",
            "card": "#ffffff" if light else "#121826",
            "soft": "#f7f8fb" if light else "#182032",
            "line": "#e6e9ef" if light else "#1f2937",
            "text": "#1b2430" if light else "#e6edf3",
            "muted": "#6b7686" if light else "#8b95a7",
        }
        embedded = f"""<style id="single-ui-embed">
          html,body{{background:{colors['bg']}!important;color:{colors['text']}!important}}
          body{{min-height:0!important}} .container{{max-width:none!important;padding:0!important}}
          .header{{display:none!important}}
          .section,.card,.pnl-summary-card,.price-item,.macro-value,.macro-scenario,
          .ta-result,.ta-progress,.ta-analyst-chip,.pump-coin-card,.pnhe-card,
          [class$="-panel"],[class$="-wrap"]{{background:{colors['card']}!important;border-color:{colors['line']}!important;color:{colors['text']}!important}}
          input,select,textarea,.pnl-tab,.macro-more{{background:{colors['soft']}!important;border-color:{colors['line']}!important;color:{colors['text']}!important}}
          th,td,.section h2{{border-color:{colors['line']}!important}}
          th,.label,.lbl,.sub,.footer,[class$="-meta"]{{color:{colors['muted']}!important}}
          .value,.price,.val,[class$="-title"]{{color:{colors['text']}!important}}
          tr:hover{{background:{colors['soft']}!important}}
          .footer{{padding-bottom:4px!important}}
        </style>
        <script>
          addEventListener('load',()=>{{
            const send=()=>parent.postMessage({{type:'controls-height',height:document.documentElement.scrollHeight}},location.origin);
            new ResizeObserver(send).observe(document.body); send();
          }});
        </script>"""
        html = html.replace("</head>", embedded + "</head>", 1)
        return Response(html, mimetype="text/html")

    @app.route("/api/strategy-lab")
    def api_strategy_lab():
        if not REPORT_PATH.exists():
            return jsonify({"ok": False, "error": "Backtest: chưa có báo cáo (chạy python strategy_lab.py để tạo). Bảng trên là kết quả lệnh thật."})
        data = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        robust = REPORT_PATH.with_name("strategy_robustness.json")
        if robust.exists():
            data["robustness"] = json.loads(robust.read_text(encoding="utf-8"))
        data["ok"] = True
        return jsonify(data)
    @app.route("/api/strategy-performance")
    def api_strategy_performance():
        import strategy_performance
        period = request.args.get("period", "all")
        if period not in strategy_performance.PERIODS:
            period = "all"
        return jsonify(strategy_performance.build(period))


PRO_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Trader Bot · Trading cockpit</title>
<script>document.documentElement.dataset.theme=localStorage.getItem('tb-theme')||'light'</script>
<style>
:root{
  --bg:#f4f6fa;--card:#fff;--line:#e6e9ef;--text:#1b2430;--muted:#6b7686;--soft:#f7f8fb;
  --blue:#1a73e8;--green:#16a34a;--red:#e5484d;--orange:#f59e0b;--violet:#7c3aed;
  --shadow:0 1px 2px rgba(16,24,40,.04),0 1px 3px rgba(16,24,40,.06);
  --surface:#fff;--grid:#eef0f4;--axis:#8a94a6;--track:#fde2e2;
  --up-bg:#ecfdf3;--down-bg:#fef2f2;--up-bd:#bbf7d0;--down-bd:#fecaca;
  --warn-bg:#fffbeb;--warn-bd:#fde68a;--warn-fg:#92400e;--sym-bg:#f5f8ff;--sym-bd:#c7d7fe;
}
[data-theme=dark]{
  --bg:#0b0f17;--card:#121826;--surface:#121826;--line:#1f2937;--text:#e6edf3;--muted:#8b95a7;--soft:#182032;
  --blue:#4c8dff;--green:#22c55e;--red:#f87171;
  --shadow:0 1px 2px rgba(0,0,0,.4);--grid:#1f2937;--axis:#6b7686;--track:#3b1d24;
  --up-bg:#0f2a1b;--down-bg:#2d1418;--up-bd:#14532d;--down-bd:#7f1d1d;
  --warn-bg:#2a2210;--warn-bd:#5c4813;--warn-fg:#f5d48a;--sym-bg:#15213a;--sym-bd:#27406e;
}
body{transition:background .2s,color .2s}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI",Inter,system-ui,-apple-system,sans-serif}
a{color:inherit;text-decoration:none}
.top{position:sticky;top:0;z-index:5;background:var(--surface);border-bottom:1px solid var(--line);
  display:flex;align-items:center;gap:16px;padding:10px 28px}
.brand{display:flex;align-items:center;gap:10px;min-width:220px}
.logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#1a73e8,#7c3aed);
  display:grid;place-items:center;color:#fff;font-weight:700}
.brand b{display:block;font-size:15px}.brand small{color:var(--muted);font-size:12px}
.tabs{flex:1;display:flex;justify-content:center;gap:4px}
.tab.mob{display:none}
.tab{padding:7px 16px;border-radius:999px;color:var(--muted);font-weight:600;cursor:pointer;border:0;background:none;font:inherit}
.tab.on{background:var(--blue);color:#fff}
.tab:not(.on):hover{background:var(--soft);color:var(--text)}
.right{display:flex;align-items:center;gap:10px;min-width:220px;justify-content:flex-end}
.chip{padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid var(--line);background:var(--soft)}
.chip.live{color:var(--green);border-color:var(--up-bd);background:var(--up-bg)}
.chip.off{color:var(--red);border-color:var(--down-bd);background:var(--down-bg)}
.btn{border:1px solid var(--line);background:var(--surface);color:var(--text);border-radius:8px;padding:7px 14px;font:inherit;font-weight:600;cursor:pointer}
.btn.primary{background:var(--blue);border-color:var(--blue);color:#fff}
.btn:hover{filter:brightness(.97)}
.btn.sm{padding:4px 10px;font-size:12px}
.btn.danger{color:var(--red);border-color:var(--down-bd);background:var(--down-bg)}
.btn:disabled{opacity:.5;cursor:wait}
main{max-width:1320px;margin:0 auto;padding:22px 28px 40px}
.hero{background:var(--surface);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);
  padding:16px 20px;display:flex;align-items:center;justify-content:space-between;margin-bottom:16px}
.hero h1{margin:0;font-size:18px}.hero p{margin:2px 0 0;color:var(--muted);font-size:13px}
.hero .meta{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:13px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--green);display:inline-block;margin-right:6px}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);padding:16px 18px}
.kpi .lbl{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:700}
.kpi .val{font-size:30px;font-weight:700;margin:6px 0 8px;font-variant-numeric:tabular-nums}
.pill{display:inline-block;font-size:12px;font-weight:600;padding:2px 8px;border-radius:6px}
.pill.up{background:var(--up-bg);color:var(--green)}.pill.down{background:var(--down-bg);color:var(--red)}
.pill.flat{background:var(--soft);color:var(--muted)}
.row{display:grid;grid-template-columns:380px 1fr;gap:14px;margin-bottom:16px}
.row2{display:grid;grid-template-columns:1fr 360px;gap:14px;margin-bottom:16px}
.card h3{margin:0;font-size:15px}.card .sub{color:var(--muted);font-size:12px;margin:2px 0 12px}
.head{display:flex;justify-content:space-between;align-items:flex-start}
.badge{font-size:12px;font-weight:700;padding:3px 10px;border-radius:999px;border:1px solid}
.badge.good{color:var(--green);border-color:var(--up-bd);background:var(--up-bg)}
.badge.warn{color:var(--orange);border-color:var(--warn-bd);background:var(--warn-bg)}
.badge.bad{color:var(--red);border-color:var(--down-bd);background:var(--down-bg)}
.donut{display:flex;align-items:center;gap:22px}
.legend{flex:1}.legend div{display:flex;justify-content:space-between;margin:8px 0;font-size:13px}
.legend i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:8px}
.seg{display:flex;gap:4px}
.seg button{border:1px solid var(--line);background:var(--surface);color:var(--text);border-radius:7px;padding:3px 10px;font:inherit;font-size:12px;cursor:pointer}
.ap-in{border:1px solid var(--line);background:var(--surface);color:var(--text);border-radius:7px;padding:5px 8px;font:inherit;width:110px}
.seg button.on{background:var(--blue);color:#fff;border-color:var(--blue)}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;color:var(--muted);font-weight:600;font-size:12px;padding:8px 10px;border-bottom:1px solid var(--line);background:var(--soft)}
td{padding:9px 10px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
.sym{display:inline-block;font-weight:700;font-size:12px;padding:2px 8px;border-radius:6px;border:1px solid var(--sym-bd);color:var(--blue);background:var(--sym-bg)}
.side-L{color:var(--green);font-weight:700}.side-S{color:var(--red);font-weight:700}
.pos{color:var(--green)}.neg{color:var(--red)}
.empty{color:var(--muted);text-align:center;padding:26px 0}
.bar{height:8px;border-radius:99px;background:var(--soft);overflow:hidden;margin:6px 0 12px}
.bar>span{display:block;height:100%;border-radius:99px}
.mini{display:flex;justify-content:space-between;font-size:13px}
.note{background:var(--warn-bg);border:1px solid var(--warn-bd);color:var(--warn-fg);border-radius:10px;padding:10px 14px;font-size:13px;margin-bottom:14px}
.view{display:none}.view.on{display:block}
.controls-frame{width:100%;border:0;display:block;min-height:900px;background:var(--bg)}
svg text{font:11px "Segoe UI",system-ui,sans-serif;fill:var(--axis)}
.foot{position:fixed;bottom:0;left:0;right:0;background:var(--surface);border-top:1px solid var(--line);
  display:flex;justify-content:space-between;padding:6px 28px;font-size:12px;color:var(--muted)}
.foot b{color:var(--text)}
.toast{position:fixed;z-index:9999;right:20px;bottom:44px;background:var(--text);color:var(--bg);padding:10px 16px;border-radius:10px;display:none}
.row>*,.row2>*,.grid4>*{min-width:0}
.tscroll{overflow-x:auto;-webkit-overflow-scrolling:touch;margin:0 -4px;padding:0 4px}
.tscroll table{min-width:560px}
@media(max-width:1100px){
  .grid4{grid-template-columns:repeat(2,1fr)}.row,.row2{grid-template-columns:1fr}
  /* Menu không bị ẩn nữa: xuống hàng riêng, vuốt ngang được */
  .top{flex-wrap:wrap;gap:8px 12px;padding:8px 16px}
  .tabs{order:3;flex:1 1 100%;justify-content:flex-start;overflow-x:auto;-webkit-overflow-scrolling:touch;
    scrollbar-width:none;padding-bottom:2px}
  .tabs::-webkit-scrollbar{display:none}
  .tab{flex:0 0 auto;padding:8px 14px}
  .brand,.right{min-width:0}
  main{padding:16px 16px 56px}
}
@media(max-width:640px){
  body{font-size:13px}
  .top{padding:8px 10px}
  .brand small{display:none}
  .right{gap:6px;margin-left:auto}
  .right .btn{padding:6px 9px;font-size:12px}
  .right a.btn{display:none}
  .tab{padding:9px 14px;font-size:14px}
  .tab.mob{display:inline-block}
  main{padding:12px 10px 60px}
  .hero{flex-direction:column;align-items:flex-start;gap:10px;padding:12px 14px}
  .hero .meta{flex-wrap:wrap;gap:8px}
  .grid4{gap:10px}
  .card{padding:12px 12px;border-radius:12px}
  .kpi .val{font-size:22px}
  .donut{flex-direction:column;align-items:stretch;gap:10px}.donut svg{align-self:center}
  .head{flex-wrap:wrap;gap:8px}
  th,td{padding:7px 8px}
  .foot{padding:6px 10px;font-size:11px;flex-wrap:wrap;gap:4px}
  .toast{left:10px;right:10px;bottom:52px}
  .controls-frame{min-height:700px}
}
</style>
</head>
<body>
<header class="top">
  <div class="brand"><div class="logo">TB</div><div><b>Trader Bot</b><small>Trading cockpit</small></div></div>
  <nav class="tabs">
    <button class="tab on" data-v="overview">Overview</button>
    <button class="tab" data-v="positions">Positions</button>
    <button class="tab" data-v="autopilot">AutoPilot</button>
    <button class="tab" data-v="lab">Strategy Lab</button>
    <button class="tab" data-v="controls">Điều khiển</button>
    <a class="tab mob" href="/logout">Đăng xuất</a>
  </nav>
  <div class="right">
    <button id="theme" class="btn" title="Đổi giao diện sáng/tối">🌙 Tối</button>
    <span id="run-chip" class="chip">…</span>
    <button id="toggle" class="btn">Pause</button>
    <a class="btn" href="/logout">Đăng xuất</a>
  </div>
</header>

<main>
  <section class="hero">
    <div><h1>Tổng quan giao dịch</h1><p>Số dư, PnL, vị thế đang mở và kết quả backtest chiến lược.</p></div>
    <div class="meta"><span><span class="dot" id="live-dot"></span>Cập nhật <b id="updated">--</b></span>
      <span>Scan #<b id="scan">0</b></span><button class="btn primary" id="refresh-btn" onclick="manualRefresh(this)">Làm mới</button></div>
  </section>
  <div id="warn" class="note" style="display:none"></div>

  <!-- OVERVIEW -->
  <div class="view on" id="v-overview">
    <div class="grid4">
      <div class="card kpi"><div class="lbl">Wallet balance</div><div class="val" id="k-bal">--</div><span class="pill flat" id="k-bal-sub">USDT</span></div>
      <div class="card kpi"><div class="lbl">PnL hôm nay</div><div class="val" id="k-today">--</div><span class="pill flat" id="k-today-sub">--</span></div>
      <div class="card kpi"><div class="lbl">Tổng PnL (net)</div><div class="val" id="k-total">--</div><span class="pill flat" id="k-total-sub">--</span></div>
      <div class="card kpi"><div class="lbl">Vị thế mở</div><div class="val" id="k-open" style="color:var(--blue)">--</div><span class="pill flat" id="k-open-sub">--</span></div>
    </div>

    <div class="row">
      <div class="card">
        <div class="head"><div><h3>Sức khỏe chiến lược</h3><div class="sub" id="donut-sub">Tỷ lệ thắng trên các lệnh đã đóng</div></div>
          <span id="health" class="badge warn">--</span></div>
        <div class="donut"><svg id="donut" width="150" height="150" viewBox="0 0 150 150"></svg>
          <div class="legend" id="donut-legend"></div></div>
      </div>
      <div class="card">
        <div class="head"><div><h3>Đường equity</h3><div class="sub">Số dư ví dựng lại từ các sự kiện tài chính</div></div>
          <div class="seg" id="range"><button data-r="1d">1D</button><button data-r="7d" class="on">7D</button><button data-r="30d">30D</button><button data-r="90d">90D</button></div></div>
        <svg id="equity" width="100%" height="220"></svg>
      </div>
    </div>

    <div class="row2">
      <div class="card">
        <div class="head"><div><h3>Lệnh đóng gần đây</h3><div class="sub">15 chu kỳ mới nhất</div></div></div>
        <div class="tscroll"><table><thead><tr><th>Coin</th><th>Side</th><th>Entry</th><th>Close</th><th>PnL</th><th>Thời gian</th></tr></thead>
          <tbody id="trades"></tbody></table></div>
      </div>
      <div class="card">
        <div class="head"><div><h3>PnL theo ngày</h3><div class="sub">7 ngày gần nhất</div></div><span class="chip live">● LIVE</span></div>
        <div id="daily"></div>
      </div>
    </div>
  </div>

  <!-- POSITIONS -->
  <div class="view" id="v-positions">
    <div class="card" style="margin-bottom:16px">
      <div class="head"><div><h3>Vị thế đang mở</h3><div class="sub">Giá mark và PnL chưa chốt</div></div>
        <button class="btn sm danger" id="close-all">Đóng tất cả</button></div>
      <div class="tscroll"><table><thead><tr><th>Coin</th><th>Side</th><th>Qty</th><th>Entry</th><th>Mark</th><th>Lev</th><th>PnL</th><th>%</th><th style="text-align:right">Thao tác</th></tr></thead>
        <tbody id="positions"></tbody></table></div>
    </div>
    <div class="card">
      <div class="head"><div><h3>Lệnh chờ</h3><div class="sub">Pending orders trên sàn</div></div>
        <button class="btn sm danger" id="cancel-all">Hủy tất cả</button></div>
      <div class="tscroll"><table><thead><tr><th>Coin</th><th>Side</th><th>Type</th><th>Giá</th><th>Qty</th><th style="text-align:right">Thao tác</th></tr></thead>
        <tbody id="pending"></tbody></table></div>
    </div>
  </div>

  <!-- FULL CONTROLS: all legacy functions, embedded in this single UI -->
  <div class="view" id="v-controls">
    <div class="note"><b>Điều khiển đầy đủ</b> · Toàn bộ chức năng của dashboard cũ nằm trong tab này. Các nút REAL vẫn giữ cơ chế xác nhận và mặc định tắt.</div>
    <iframe id="controls-frame" class="controls-frame" title="Điều khiển đầy đủ"></iframe>
  </div>

  <!-- AUTOPILOT -->
  <div class="view" id="v-autopilot">
    <div class="mini" style="margin-bottom:12px"><span><b>Phiên bản</b></span><div class="seg" id="ap-ver"><button data-ver="v1">v1 · chỉ LONG</button><button data-ver="v2" class="on">v2 · LONG+SHORT</button></div></div>
    <div class="note" id="ap-note">Đang tải AutoPilot…</div>
    <div class="grid4" id="ap-kpi"></div>
    <div class="row2">
      <div class="card">
        <div class="head"><div><h3>Cài đặt</h3><div class="sub" id="ap-desc"></div></div>
          <span id="ap-badge" class="badge warn">--</span></div>
        <div class="mini" id="ap-mode-row"><span>Chế độ</span><div class="seg" id="ap-mode"><button data-m="PAPER">PAPER</button><button data-m="REAL">REAL</button></div></div><br>
        <div class="mini"><span id="ap-knob-lbl">Đòn bẩy</span><div class="seg" id="ap-lev"></div></div><br>
        <div id="ap-lev2-row" style="display:none"><div class="mini"><span>Đòn bẩy sàn (chỉ đổi ký quỹ; SL xa nhất <b id="ap-maxsl">--</b>)</span><div class="seg" id="ap-lev2"></div></div><br></div>
        <div id="ap-min-row" style="display:none"><div class="mini"><span>Vốn nhỏ: tự nâng lên lệnh tối thiểu sàn (lỗ tối đa 3% vốn/lệnh)</span><div class="seg" id="ap-min"><button data-n="1">BẬT</button><button data-n="0">TẮT</button></div></div><br></div>
        <div id="ap-pyr-row" style="display:none"><div class="mini"><span>Nhồi lệnh khi lời (+1×ATR, tối đa 2 phần)</span><div class="seg" id="ap-pyr"><button data-y="1">BẬT</button><button data-y="0">TẮT</button></div></div><br></div>
        <div class="mini" id="ap-paper-row"><span>Vốn PAPER ($)</span><span><input class="ap-in" id="ap-paper" type="number" min="10" step="10"> <button class="btn sm" id="ap-paper-save">Lưu</button></span></div><br>
        <div class="mini"><span id="ap-real-lbl">Vốn REAL ($)</span><span><input class="ap-in" id="ap-real" type="number" min="0" step="10"> <button class="btn sm" id="ap-real-save">Lưu</button></span></div><br>
        <button class="btn primary" id="ap-toggle" style="width:100%">--</button>
        <div class="sub" style="margin-top:8px" id="ap-hint"></div>
      </div>
      <div class="card">
        <div class="head"><div><h3 id="ap-bt-title">Backtest</h3><div class="sub" id="ap-bt-sub"></div></div></div>
        <div class="tscroll"><table style="min-width:0"><thead><tr><th id="ap-bt-k">Đòn bẩy</th><th>Lợi nhuận</th><th>Max DD</th></tr></thead><tbody id="ap-bt"></tbody></table></div>
        <div class="sub" style="margin-top:8px" id="ap-bt-note"></div>
      </div>
    </div>
    <div class="card" id="ap-size-card" style="margin-bottom:16px;display:none">
      <div class="head"><div><h3>Mỗi lệnh vào bao nhiêu</h3><div class="sub" id="ap-size-sub"></div></div></div>
      <div class="tscroll"><table style="min-width:0"><thead><tr><th>Coin</th><th>Tín hiệu</th><th>SL cách</th><th>Giá trị lệnh</th><th>Ký quỹ</th><th>Dính SL mất</th><th>Ghi chú</th></tr></thead><tbody id="ap-size"></tbody></table></div>
    </div>
    <div class="row2">
      <div class="card">
        <div class="head"><div><h3>Lời/lỗ theo ngày &amp; tháng</h3><div class="sub">Lệnh đã chốt, giờ VN · lệnh đang mở xem ở Equity PAPER</div></div>
          <div class="seg" id="ap-per"><button data-p="day" class="on">Ngày</button><button data-p="month">Tháng</button></div></div>
        <div class="tscroll"><table style="min-width:0"><thead><tr><th id="ap-per-k">Ngày</th><th>Lời/lỗ</th><th>Lệnh</th><th>Thắng</th></tr></thead><tbody id="ap-per-rows"></tbody></table></div>
      </div>
      <div class="card">
        <div class="head"><div><h3>So với backtest</h3><div class="sub" id="ap-exp-sub"></div></div></div>
        <div id="ap-exp"></div>
      </div>
    </div>
    <div class="row2">
      <div class="card">
        <div class="head"><div><h3>Vị thế AutoPilot</h3><div class="sub">Tín hiệu nến 4h gần nhất: <b id="ap-signal">--</b></div></div></div>
        <div class="tscroll"><table><thead><tr><th>Coin</th><th>Side</th><th>Lev</th><th>Entry</th><th>SL</th><th>Giá trị</th><th>Ký quỹ</th><th>Mở lúc</th></tr></thead><tbody id="ap-pos"></tbody></table></div>
        <div class="head" style="margin-top:14px"><div><h3>Lệnh đã đóng</h3></div></div>
        <div class="tscroll"><table><thead><tr><th>Coin</th><th>Side</th><th>Chế độ</th><th>Entry</th><th>Exit</th><th>PnL</th><th>Lý do</th><th>Đóng lúc</th></tr></thead><tbody id="ap-closed"></tbody></table></div>
      </div>
      <div class="card">
        <div class="head"><div><h3>Nhật ký</h3></div></div>
        <div id="ap-events" style="max-height:520px;overflow:auto;font-size:12px"></div>
      </div>
    </div>
    <div class="card" id="bab-card" style="margin-top:16px">
      <div class="head"><div><h3>BAB (trung tính BTC)</h3><div class="sub">Long 3 coin beta thấp, short 3 coin beta cao so với BTC (beta 30 ngày) · rebalance mỗi ngày 00:05 UTC, trễ 1 ngày · SL khẩn cấp mỗi vị thế · sụt 30% từ đỉnh thì đóng hết và TẮT</div></div>
        <span id="bab-badge" class="badge warn">--</span></div>
      <div class="note" id="bab-note">Đang tải BAB…</div>
      <div class="mini" id="bab-kpi" style="flex-wrap:wrap;gap:14px"></div><br>
      <div class="mini"><span>% vốn AutoPilot v2 dành cho BAB</span><div class="seg" id="bab-pct"></div></div><br>
      <div class="mini"><span>Đòn bẩy (SL khẩn cấp cách <b id="bab-stop">--</b>%)</span><div class="seg" id="bab-lev"></div></div><br>
      <button class="btn primary" id="bab-toggle" style="width:100%">--</button>
      <div class="sub" style="margin-top:8px" id="bab-next"></div>
      <div class="sub" style="margin-top:4px" id="bab-cap"></div>
      <div id="bab-orphans" style="display:none;margin-top:8px"></div>
      <div class="head" style="margin-top:14px"><div><h3>Chân LONG / SHORT</h3><div class="sub" id="bab-sig"></div></div></div>
      <div class="tscroll"><table style="min-width:0"><thead><tr><th>Coin</th><th>Chân</th><th>Beta</th><th>Mục tiêu $</th><th>Đang giữ $</th><th>Chênh $</th></tr></thead><tbody id="bab-rows"></tbody></table></div>
      <div class="head" style="margin-top:14px"><div><h3>Vị thế BAB</h3></div></div>
      <div class="tscroll"><table style="min-width:0"><thead><tr><th>Coin</th><th>Side</th><th>Lev</th><th>Entry</th><th>SL</th><th>Giá trị</th><th>Chưa chốt</th></tr></thead><tbody id="bab-pos"></tbody></table></div>
      <div class="row2" style="margin-top:14px">
        <div><div class="head"><div><h3>Lệnh đã đóng (ước tính)</h3></div></div>
          <div class="tscroll"><table style="min-width:0"><thead><tr><th>Coin</th><th>Side</th><th>Entry</th><th>Exit</th><th>PnL</th><th>Lý do</th><th>Đóng lúc</th></tr></thead><tbody id="bab-closed"></tbody></table></div></div>
        <div><div class="head"><div><h3>Nhật ký BAB</h3></div></div>
          <div id="bab-events" style="max-height:360px;overflow:auto;font-size:12px"></div></div>
      </div>
      <div class="sub" style="margin-top:8px" id="bab-bt"></div>
    </div>
  </div>

  <!-- STRATEGY LAB -->
  <div class="view" id="v-lab">
    <div class="grid4" id="perf-kpi"></div>
    <div class="card">
      <div class="head"><div><h3>Hiệu quả từng chiến lược (lệnh thật)</h3><div class="sub" id="perf-sub">Đang tải…</div></div>
        <div class="seg" id="perf-per"><button data-p="today">Hôm nay</button><button data-p="7d">7 ngày</button><button data-p="30d">30 ngày</button><button data-p="all" class="on">Tất cả</button></div></div>
      <div class="tscroll"><table><thead><tr><th>Chiến lược</th><th>Lệnh</th><th>Thắng / Thua</th><th>Win rate</th><th>Lãi/lỗ ròng</th><th>Lời TB</th><th>Lỗ TB</th><th>Profit factor</th><th>Phí</th><th>Đang mở</th><th>Đóng gần nhất</th></tr></thead>
        <tbody id="perf-table"></tbody></table></div>
    </div>
    <div class="card">
      <div class="head"><div><h3>Lệnh đã đóng gần đây</h3><div class="sub" id="perf-rsub">Bấm một chiến lược ở bảng trên để lọc</div></div></div>
      <div class="tscroll"><table><thead><tr><th>Đóng lúc</th><th>Chiến lược</th><th>Coin</th><th>Side</th><th>Entry</th><th>Exit</th><th>Lãi/lỗ ròng</th></tr></thead>
        <tbody id="perf-recent"></tbody></table></div>
    </div>
    <div class="note" id="lab-note">Đang tải báo cáo…</div>
    <div class="grid4" id="lab-kpi"></div>
    <div class="row2">
      <div class="card">
        <div class="head"><div><h3>Xếp hạng chiến lược (out-of-sample)</h3><div class="sub" id="lab-sub"></div></div></div>
        <div class="tscroll"><table><thead><tr><th>Chiến lược</th><th>Lợi nhuận TEST</th><th>CAGR</th><th>Win rate</th><th>Profit factor</th><th>Max DD</th><th>Sharpe</th><th>Lệnh</th></tr></thead>
          <tbody id="lab-table"></tbody></table></div>
      </div>
      <div class="card">
        <div class="head"><div><h3>Chiến lược tốt nhất</h3><div class="sub" id="best-sub"></div></div></div>
        <div id="best"></div>
      </div>
    </div>
    <div class="card">
      <div class="head"><div><h3>Equity giai đoạn TEST (vốn 100)</h3><div class="sub">Top 3 chiến lược, so với mốc 100</div></div><div class="legend" id="lab-legend" style="flex:0;display:flex;gap:14px"></div></div>
      <svg id="lab-chart" width="100%" height="260"></svg>
    </div>
  </div>
</main>
<div class="foot"><span>Nguồn dữ liệu: <b id="src">--</b></span><span id="clock"></span></div>
<div class="toast" id="toast"></div>

<script>
const $=id=>document.getElementById(id);
const fmt=(v,d=2)=>v==null||isNaN(v)?'--':Number(v).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const sgn=v=>v==null?'--':(v>0?'+':'')+fmt(v);
const cls=v=>v>0?'pos':v<0?'neg':'';
const pill=(el,v,txt)=>{el.className='pill '+(v>0?'up':v<0?'down':'flat');el.textContent=txt};
let range='7d';
function paintTheme(){const d=document.documentElement.dataset.theme==='dark';$('theme').textContent=d?'☀️ Sáng':'🌙 Tối'}
function loadControls(force=false){const f=$('controls-frame'),theme=document.documentElement.dataset.theme;if(force||!f.src)f.src='/controls-panel?theme='+theme}
$('theme').onclick=()=>{const r=document.documentElement;r.dataset.theme=r.dataset.theme==='dark'?'light':'dark';
  localStorage.setItem('tb-theme',r.dataset.theme);paintTheme();if($('controls-frame').src)loadControls(true);};
addEventListener('message',e=>{if(e.origin===location.origin&&e.data&&e.data.type==='controls-height')$('controls-frame').style.height=Math.max(900,e.data.height+12)+'px'});
paintTheme();

async function j(url,opt){const r=await fetch(url,opt);if(r.status===401){location.href='/login';throw 0}return r.json()}
let toastT=0;function toast(t,ok=true){const e=$('toast');e.textContent=t;e.style.display='block';e.style.background=ok?'':'#b42318';clearTimeout(toastT);toastT=setTimeout(()=>e.style.display='none',3000)}

document.querySelectorAll('.tab[data-v]').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));b.classList.add('on');
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('on'));$('v-'+b.dataset.v).classList.add('on');
  if(b.dataset.v==='lab'){loadPerf().catch(()=>{});loadLab()}
  if(b.dataset.v==='controls')loadControls();
});
document.querySelectorAll('#range button').forEach(b=>b.onclick=()=>{
  document.querySelectorAll('#range button').forEach(x=>x.classList.remove('on'));b.classList.add('on');range=b.dataset.r;loadEquity();
});
$('toggle').onclick=async()=>{
  if(!confirm('Đổi trạng thái bot (Pause/Resume)?'))return;
  const r=await j('/api/toggle',{method:'POST'});toast(r.msg||'OK');loadState();
};

async function post(url,body){return j(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})}
async function act(btn,fn){btn.disabled=true;try{const r=await fn();toast(r.msg||(r.ok?'OK':'Lỗi'))}catch(e){toast('Lỗi kết nối')}finally{btn.disabled=false;loadState().catch(()=>{})}}
document.addEventListener('click',e=>{
  const c=e.target.closest('[data-close]'),x=e.target.closest('[data-cancel]');
  if(c){const s=c.dataset.close;if(confirm(`Đóng vị thế ${s} bằng lệnh MARKET?`))act(c,()=>post('/api/close',{symbol:s}))}
  if(x){const [s,id]=x.dataset.cancel.split('|');if(confirm(`Hủy lệnh chờ ${s} #${id}?`))act(x,()=>post('/api/cancel_order',{symbol:s,order_id:id}))}
});
$('close-all').onclick=async e=>{const b=e.currentTarget,ps=(window.__pos||[]);if(!ps.length)return toast('Không có vị thế');
  if(!confirm(`Đóng TẤT CẢ ${ps.length} vị thế bằng lệnh MARKET?`))return;
  act(b,async()=>{const rs=[];for(const p of ps)rs.push(await post('/api/close',{symbol:p.symbol}));
    return {msg:`Đã đóng ${rs.filter(r=>r.ok).length}/${ps.length} vị thế`+(rs.some(r=>!r.ok)?' · lỗi: '+rs.filter(r=>!r.ok).map(r=>r.msg).join('; '):'')}})};
$('cancel-all').onclick=async e=>{const b=e.currentTarget,os=(window.__pend||[]).filter(o=>o.order_id);if(!os.length)return toast('Không có lệnh chờ');
  if(!confirm(`Hủy TẤT CẢ ${os.length} lệnh chờ?`))return;
  act(b,async()=>{const rs=[];for(const o of os)rs.push(await post('/api/cancel_order',{symbol:o.symbol,order_id:o.order_id}));
    return {msg:`Đã hủy ${rs.filter(r=>r.ok).length}/${os.length} lệnh`+(rs.some(r=>!r.ok)?' · lỗi: '+rs.filter(r=>!r.ok).map(r=>r.msg).join('; '):'')}})};

function donut(win,loss){
  const s=$('donut'),tot=win+loss,R=58,C=2*Math.PI*R,pct=tot?win/tot:0;
  const col=pct>=.55?'#16a34a':pct>=.4?'#f59e0b':'#e5484d';
  s.innerHTML=`<circle cx="75" cy="75" r="${R}" fill="none" stroke="var(--track)" stroke-width="14"/>
   <circle cx="75" cy="75" r="${R}" fill="none" stroke="${col}" stroke-width="14" stroke-linecap="round"
    stroke-dasharray="${C*pct} ${C}" transform="rotate(-90 75 75)"/>
   <text x="75" y="76" text-anchor="middle" style="font-size:26px;font-weight:700;fill:var(--text)">${Math.round(pct*100)}%</text>
   <text x="75" y="96" text-anchor="middle" style="font-size:11px;font-weight:700;letter-spacing:.08em">WIN RATE</text>`;
  $('donut-legend').innerHTML=`<div><span><i style="background:#16a34a"></i>Lệnh thắng</span><b>${win}</b></div>
   <div><span><i style="background:#e5484d"></i>Lệnh thua</span><b>${loss}</b></div>
   <div><span><i style="background:#cbd5e1"></i>Tổng lệnh</span><b>${tot}</b></div>`;
  const h=$('health');h.textContent=pct>=.55?'Healthy':pct>=.4?'Watch':'Critical';h.className='badge '+(pct>=.55?'good':pct>=.4?'warn':'bad');
}

function lineChart(svg,series,opt={}){
  const W=svg.clientWidth||800,H=+svg.getAttribute('height'),P={l:52,r:14,t:12,b:26};
  const all=series.flatMap(s=>s.pts.map(p=>p.y));
  if(!all.length){svg.innerHTML=`<text x="${W/2}" y="${H/2}" text-anchor="middle">Chưa có dữ liệu</text>`;return}
  let lo=Math.min(...all,opt.base??Infinity),hi=Math.max(...all,opt.base??-Infinity);if(hi===lo){hi+=1;lo-=1}
  const pad=(hi-lo)*.08;lo-=pad;hi+=pad;
  const n=Math.max(...series.map(s=>s.pts.length));
  const X=i=>P.l+(W-P.l-P.r)*(n<2?0:i/(n-1)),Y=v=>P.t+(H-P.t-P.b)*(1-(v-lo)/(hi-lo));
  let g='';
  for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4,y=Y(v);g+=`<line x1="${P.l}" x2="${W-P.r}" y1="${y}" y2="${y}" stroke="var(--grid)"/><text x="${P.l-8}" y="${y+4}" text-anchor="end">${fmt(v,v>1000?0:1)}</text>`}
  if(opt.base!=null){const y=Y(opt.base);g+=`<line x1="${P.l}" x2="${W-P.r}" y1="${y}" y2="${y}" stroke="#94a3b8" stroke-dasharray="4 4"/>`}
  const lbl=series[0].pts;for(let k=0;k<5&&lbl.length;k++){const i=Math.round((lbl.length-1)*k/4);g+=`<text x="${X(i)}" y="${H-6}" text-anchor="middle">${lbl[i].x}</text>`}
  series.forEach(s=>{
    const d=s.pts.map((p,i)=>`${i?'L':'M'}${X(i).toFixed(1)},${Y(p.y).toFixed(1)}`).join('');
    if(s.fill)g+=`<path d="${d}L${X(s.pts.length-1)},${H-P.b}L${X(0)},${H-P.b}Z" fill="${s.color}" opacity=".08"/>`;
    g+=`<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2.2" stroke-linejoin="round"/>`;
  });
  svg.innerHTML=g;
}

async function loadState(){
  const s=await j('/api/state');
  if(s.error){$('warn').style.display='block';$('warn').textContent='Bot chưa khởi tạo: '+s.error;return}
  $('k-bal').textContent=fmt(s.wallet_balance);
  pill($('k-bal-sub'),0,'Khả dụng '+fmt(s.available_balance)+' USDT');
  $('k-today').textContent=sgn(s.today_net_pnl);$('k-today').className='val '+cls(s.today_net_pnl);
  pill($('k-today-sub'),s.unrealized,'Chưa chốt '+sgn(s.unrealized));
  $('k-total').textContent=sgn(s.total_pnl);$('k-total').className='val '+cls(s.total_pnl);
  pill($('k-total-sub'),-s.commission,'Phí '+fmt(s.commission)+' · Funding '+fmt(s.funding));
  $('k-open').textContent=(s.open_positions||[]).length;
  pill($('k-open-sub'),0,(s.pending_orders||[]).length+' lệnh chờ');
  const run=s.running;$('run-chip').textContent=run?'● Đang chạy':'● Tạm dừng';$('run-chip').className='chip '+(run?'live':'off');
  $('toggle').textContent=run?'Pause':'Resume';
  $('updated').textContent=new Date().toLocaleTimeString('vi-VN');$('scan').textContent=s.scan_no;
  $('src').textContent=(s.financial_source||'--')+(s.stale?' (stale)':'')+(s.synced_at?' · sync '+s.synced_at:'');
  donut(s.wins||0,s.losses||0);
  $('donut-sub').textContent=`Win rate ${fmt(s.win_rate,1)}% trên ${s.closed_cycles||0} chu kỳ đã đóng`;
  const w=[...(s.financial_warnings||[]),...(s.errors||[])];
  $('warn').style.display=w.length?'block':'none';$('warn').textContent=w.join(' · ');

  renderAutopilot(s.autopilot,'v1');renderAutopilot(s.autopilot_v2,'v2');renderBab(s.autopilot_bab);
  const t=s.trades_history||[];
  $('trades').innerHTML=t.length?t.map(x=>`<tr><td><span class="sym">${(x.symbol||'').replace('USDT','')}</span></td>
    <td class="side-${(x.side||'')[0]}">${x.side||''}</td><td>${fmt(x.entry,4)}</td><td>${fmt(x.close,4)}</td>
    <td class="${cls(x.pnl)}"><b>${sgn(x.pnl)}</b></td><td>${x.time||''}</td></tr>`).join(''):'<tr><td colspan="6" class="empty">Chưa có lệnh đóng</td></tr>';

  const p=s.open_positions||[];window.__pos=p;
  $('positions').innerHTML=p.length?p.map(x=>`<tr><td><span class="sym">${x.symbol.replace('USDT','')}</span></td>
    <td class="side-${x.side[0]}">${x.side}</td><td>${fmt(x.qty,4)}</td><td>${fmt(x.entry,4)}</td><td>${fmt(x.mark,4)}</td>
    <td>${x.lev}x</td><td class="${cls(x.pnl)}"><b>${sgn(x.pnl)}</b></td><td class="${cls(x.pct)}">${sgn(x.pct)}%</td>
    <td style="text-align:right"><button class="btn sm danger" data-close="${x.symbol}">Đóng lệnh</button></td></tr>`).join(''):'<tr><td colspan="9" class="empty">Không có vị thế mở</td></tr>';
  const po=s.pending_orders||[];window.__pend=po;
  $('pending').innerHTML=po.length?po.map(o=>`<tr><td><span class="sym">${(o.symbol||'').replace('USDT','')}</span></td>
    <td>${o.side||''}</td><td>${o.type||o.orderType||''}</td><td>${fmt(o.price||o.stopPrice||o.triggerPrice,4)}</td><td>${fmt(o.qty??o.origQty??o.quantity,4)}</td>
    <td style="text-align:right">${o.order_id?`<button class="btn sm" data-cancel="${o.symbol}|${o.order_id}">Hủy lệnh</button>`:''}</td></tr>`).join(''):'<tr><td colspan="6" class="empty">Không có lệnh chờ</td></tr>';
}

async function loadEquity(){
  const e=await j('/api/equity_curve?range='+range);
  lineChart($('equity'),[{color:'#1a73e8',fill:1,pts:(e.points||[]).map(p=>({x:p.time.slice(5,10),y:p.balance}))}]);
}

async function loadDaily(){
  const d=await j('/api/pnl_stats');const rows=(d.daily||[]).slice(0,7);
  const mx=Math.max(1,...rows.map(r=>Math.abs(r.pnl||0)));
  $('daily').innerHTML=rows.length?rows.map(r=>`<div class="mini"><span>${r.label} · ${r.trades} lệnh</span><b class="${cls(r.pnl)}">${sgn(r.pnl)}</b></div>
   <div class="bar"><span style="width:${Math.abs(r.pnl||0)/mx*100}%;background:${(r.pnl||0)>=0?'#16a34a':'#e5484d'}"></span></div>`).join(''):'<div class="empty">Chưa có dữ liệu</div>';
}

// ── Hiệu quả thật từng chiến lược (PnL ròng từ Binance) ──
let perfPer='all',perfData=null,perfPick='';
async function loadPerf(){
  const r=await j('/api/strategy-performance?period='+perfPer);perfData=r;
  document.querySelectorAll('#perf-per button').forEach(b=>b.classList.toggle('on',b.dataset.p===perfPer));
  if(!r.ok){$('perf-sub').textContent=r.error;$('perf-table').innerHTML='';$('perf-kpi').innerHTML='';$('perf-recent').innerHTML='';return}
  const T=r.total,S=r.strategies,act=S.filter(s=>s.trades);
  const best=act.length?act.reduce((a,b)=>b.net_pnl>a.net_pnl?b:a):null,worst=act.length?act.reduce((a,b)=>b.net_pnl<a.net_pnl?b:a):null;
  const k=(l,v,c,sub)=>`<div class="card kpi"><div class="lbl">${l}</div><div class="val ${c}">${v}</div><span class="pill flat">${esc(sub)}</span></div>`;
  $('perf-kpi').innerHTML=k('Lãi/lỗ ròng (tất cả chiến lược)',sgn(T.net_pnl)+' $',cls(T.net_pnl),T.trades+' lệnh đã đóng')
   +k('Win rate chung',T.win_rate_pct==null?'--':fmt(T.win_rate_pct,1)+'%','',T.wins+' thắng / '+T.losses+' thua')
   +k('Chiến lược lời nhất',best?sgn(best.net_pnl)+' $':'--',best?cls(best.net_pnl):'',best?best.strategy:'--')
   +k('Chiến lược lỗ nhất',worst?sgn(worst.net_pnl)+' $':'--',worst?cls(worst.net_pnl):'',worst?worst.strategy:'--');
  $('perf-sub').textContent=`PnL ròng = lãi thực hiện − phí − funding, lấy từ lịch sử khớp lệnh Binance · đồng bộ ${(r.last_sync||'').replace('T',' ').slice(0,19)} UTC · dữ liệu từ ${(r.window_start||'').slice(0,10)}`;
  const row=(s,tot)=>`<tr data-st="${tot?'':esc(s.strategy)}" style="cursor:${tot?'default':'pointer'}${perfPick&&perfPick===s.strategy?';background:var(--soft)':''}">
    <td>${tot?'<b>Tổng</b>':'<b>'+esc(s.strategy)+'</b>'}</td><td>${s.trades}</td><td><span class="pos">${s.wins}</span> / <span class="neg">${s.losses}</span></td>
    <td>${s.win_rate_pct==null?'--':fmt(s.win_rate_pct,1)+'%'}</td><td class="${cls(s.net_pnl)}"><b>${sgn(s.net_pnl)}</b></td>
    <td class="pos">${s.avg_win==null?'--':'+'+fmt(s.avg_win)}</td><td class="neg">${s.avg_loss==null?'--':fmt(s.avg_loss)}</td>
    <td class="${s.profit_factor==null?'':s.profit_factor>=1?'pos':'neg'}">${s.profit_factor==null?(s.wins&&!s.losses?'∞':'--'):fmt(s.profit_factor)}</td>
    <td>${fmt(s.fees)}</td><td>${s.open||''}</td><td>${tot?'':esc(s.last_closed_at||'--')}</td></tr>`;
  $('perf-table').innerHTML=S.length?S.map(s=>row(s)).join('')+row(T,true):'<tr><td colspan="11" class="empty">Chưa có lệnh đóng trong khoảng này</td></tr>';
  renderPerfRecent();
}
function renderPerfRecent(){
  const R=(perfData&&perfData.recent||[]).filter(x=>!perfPick||x.strategy===perfPick).slice(0,50);
  $('perf-rsub').textContent=perfPick?`Đang lọc: ${perfPick} · bấm lại để bỏ lọc`:'Bấm một chiến lược ở bảng trên để lọc';
  $('perf-recent').innerHTML=R.length?R.map(x=>`<tr><td>${esc(x.closed_at)}</td><td>${esc(x.strategy)}</td><td><span class="sym">${esc((x.symbol||'').replace('USDT',''))}</span></td>
    <td class="${x.side==='LONG'?'pos':'neg'}">${esc(x.side)}</td><td>${x.entry?(+x.entry).toPrecision(5):'--'}</td><td>${x.exit?(+x.exit).toPrecision(5):'--'}</td>
    <td class="${cls(x.net_pnl)}"><b>${sgn(x.net_pnl)}</b></td></tr>`).join(''):'<tr><td colspan="7" class="empty">Chưa có lệnh đóng</td></tr>';
}
$('perf-per').onclick=e=>{const b=e.target.closest('button[data-p]');if(!b)return;perfPer=b.dataset.p;loadPerf().catch(()=>{})};
$('perf-table').onclick=e=>{const t=e.target.closest('tr[data-st]');if(!t||!t.dataset.st)return;
  perfPick=perfPick===t.dataset.st?'':t.dataset.st;loadPerf().catch(()=>{})};
setInterval(()=>{if($('v-lab').classList.contains('on'))loadPerf().catch(()=>{})},60000);
let labLoaded=false;
async function loadLab(){
  if(labLoaded)return;const r=await j('/api/strategy-lab');
  if(!r.ok){$('lab-note').textContent=r.error;return}labLoaded=true;
  $('lab-note').innerHTML=`<b>Kết quả backtest</b> · ${r.symbols.length} coin · TRAIN ${r.train_window} · TEST ${r.test_window} · phí+trượt giá ${r.cost_round_trip_pct}%/vòng. `+r.notes.join(' ');
  const S=r.strategies,best=S[0],bh=r.benchmark_buy_hold_test,prof=S.filter(s=>s.test.total_return_pct>0).length;
  const k=(l,v,c,sub)=>`<div class="card kpi"><div class="lbl">${l}</div><div class="val ${c}">${v}</div><span class="pill flat">${sub}</span></div>`;
  $('lab-kpi').innerHTML=k('Tốt nhất (TEST)',sgn(best.test.total_return_pct)+'%',cls(best.test.total_return_pct),best.label)
   +k('Buy & Hold (TEST)',sgn(bh.total_return_pct)+'%',cls(bh.total_return_pct),'Max DD '+fmt(bh.max_drawdown_pct,1)+'%')
   +k('Chiến lược có lời',prof+' / '+S.length,'','Out-of-sample')
   +k('Win rate cao nhất',fmt(Math.max(...S.map(s=>s.test.win_rate_pct)),1)+'%','','Win rate cao ≠ có lời');
  $('lab-sub').textContent='Xếp theo Sharpe trên giai đoạn TEST · tạo lúc '+r.generated_at;
  $('lab-table').innerHTML=S.map(s=>{const t=s.test;return `<tr><td><b>${s.label}</b><br><small style="color:var(--muted)">${({trend:'Theo xu hướng',mean_reversion:'Bắt đảo chiều',momentum:'Xếp hạng coin',market_neutral:'Trung tính thị trường'})[s.kind]||s.kind}</small></td>
    <td class="${cls(t.total_return_pct)}"><b>${sgn(t.total_return_pct)}%</b></td><td class="${cls(t.cagr_pct)}">${sgn(t.cagr_pct)}%</td>
    <td>${fmt(t.win_rate_pct,1)}%</td><td class="${t.profit_factor>=1?'pos':'neg'}">${fmt(t.profit_factor)}</td>
    <td class="neg">-${fmt(t.max_drawdown_pct,1)}%</td><td>${fmt(t.sharpe)}</td><td>${t.trades}</td></tr>`}).join('');
  const bt=best.test,btr=best.train;
  $('best-sub').textContent=best.label;
  $('best').innerHTML=`<div class="mini"><span>Tham số</span><b>${Object.entries(best.params).map(([a,b])=>a+'='+b).join(', ')}</b></div><br>
    <div class="mini"><span>TRAIN lợi nhuận</span><b class="${cls(btr.total_return_pct)}">${sgn(btr.total_return_pct)}%</b></div><br>
    <div class="mini"><span>TEST lợi nhuận</span><b class="${cls(bt.total_return_pct)}">${sgn(bt.total_return_pct)}%</b></div><br>
    <div class="mini"><span>Coin có lời (TEST)</span><b>${best.symbols_profitable_test??'--'} / ${r.symbols.length}</b></div><br>
    <div class="mini"><span>Max drawdown</span><b class="neg">-${fmt(bt.max_drawdown_pct,1)}%</b></div><br>
    <div class="mini"><span>Win rate</span><b>${fmt(bt.win_rate_pct,1)}%</b></div>
    <div class="bar"><span style="width:${bt.win_rate_pct}%;background:#1a73e8"></span></div>
    <div class="mini"><span>Lời TB / Lỗ TB mỗi lệnh</span><b><span class="pos">+${fmt(bt.avg_win_pct)}%</span> / <span class="neg">${fmt(bt.avg_loss_pct)}%</span></b></div><br>
    ${r.robustness&&r.robustness.neighbourhood?`<div class="mini"><span>Tham số lân cận có lời</span><b>${r.robustness.neighbourhood.profitable} / ${r.robustness.neighbourhood.combos}</b></div><br>
    <div class="mini"><span>Nửa năm có lời</span><b>${r.robustness.half_years.filter(h=>h.total_return_pct>0).length} / ${r.robustness.half_years.length}</b></div><br>
    <div class="mini"><span>Phí x2 (TEST)</span><b class="${cls(r.robustness.cost_stress_2x.total_return_pct)}">${sgn(r.robustness.cost_stress_2x.total_return_pct)}%</b></div><br>`:''}
    <small style="color:var(--muted)">Chiến lược trend thắng ít lệnh nhưng lệnh thắng lớn hơn lệnh thua (profit factor ${fmt(bt.profit_factor)}).</small>`;
  const cols=['#1a73e8','#16a34a','#f59e0b'];
  const top=S.slice(0,3).map((s,i)=>({color:cols[i],pts:s.equity_curve_test.map(p=>({x:p.t.slice(2,7),y:p.equity}))}));
  lineChart($('lab-chart'),top,{base:100});
  $('lab-legend').innerHTML=S.slice(0,3).map((s,i)=>`<span style="white-space:nowrap;font-size:12px"><i style="background:${cols[i]}"></i>${s.key}</span>`).join('');
}

// ── AutoPilot (v1: chỉ LONG, chọn đòn bẩy · v2: LONG+SHORT, chọn rủi ro/lệnh) ──
const apT=t=>t?new Date(t*1000).toLocaleString('vi-VN',{hour12:false}):'--';
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let apVer=localStorage.getItem('tb-ap-ver')||'v2',apSnaps={},apLast=null,apEdit=false;
const AP={
  v1:{url:'/api/autopilot/config',knob:'leverage',lbl:'Đòn bẩy',opts:[1,2,3,4,5],fmt:v=>v+'x',bt:'lev',
      desc:'EMA20/100 + ADX&gt;20 + BTC trên EMA200 · nến 4h · chỉ LONG · 10 coin × 10% ký quỹ · SL 8%',
      note:'Đòn bẩy cao hơn 4x lời giảm, sụt vốn rất sâu; trên 7x là cháy. Quá khứ không đảm bảo tương lai.',
      hint:'Đổi chế độ / đòn bẩy chỉ khi AutoPilot không có vị thế. Tắt thì vị thế đang mở vẫn giữ SL.'},
  v2:{url:'/api/autopilot-v2/config',knob:'risk_pct',lbl:'Rủi ro mỗi lệnh',opts:[0.005,0.006,0.008,0.01,0.015,0.02,0.025,0.03],fmt:v=>(v*100).toFixed(1).replace('.0','')+'%',bt:'risk',
      desc:'EMA50/200 + ADX&gt;20 + BTC trên/dưới EMA200 · nến 4h · LONG+SHORT · SL 4×ATR, trailing 3×ATR · lệnh dính SL mất đúng % vốn đã chọn · giữ lệnh tới khi xu hướng đảo · lỗ xong coin nghỉ 1 ngày · nhồi 1 lần khi lời thêm 1×ATR, SL cả lệnh kéo lên · tổng rủi ro mở tối đa 12% vốn',
      note:'Nhồi lệnh: cùng mức sụt thì lời hơn không nhồi. Rủi ro càng cao lời càng nhiều nhưng sụt càng sâu. Quá khứ không đảm bảo tương lai.',
      hint:'Đòn bẩy sàn cố định 5x chỉ để giảm ký quỹ; rủi ro do % mỗi lệnh quyết định. Đổi chế độ chỉ khi không có vị thế. Tắt thì vị thế vẫn giữ SL.'}};
function apCfg(){return AP[apVer]}
function renderAutopilot(a,ver){
  apSnaps[ver]=a;if(ver!==apVer)return;
  apLast=a;const C=apCfg();
  document.querySelectorAll('#ap-ver button').forEach(x=>x.classList.toggle('on',x.dataset.ver===apVer));
  $('ap-desc').innerHTML=C.desc;$('ap-knob-lbl').textContent=C.lbl;$('ap-hint').textContent=C.hint;$('ap-bt-note').textContent=C.note;
  $('ap-bt-title').textContent='Backtest theo '+C.lbl.toLowerCase();$('ap-bt-k').textContent=C.lbl;
  if(!a||!a.available){$('ap-note').textContent='AutoPilot '+apVer+' chưa khởi động'+(a&&a.error?': '+a.error:'');return}
  const st=a.stats||{},paper=a.mode==='PAPER',np=Object.keys(a.positions||{}).length,kv=a[C.knob];
  const eq=paper?((a.equity||[]).slice(-1)[0]||[0,a.paper_capital])[1]:null;
  $('ap-note').innerHTML=`<b>${a.enabled?'Đang BẬT':'Đang TẮT'}</b> · ${apVer} · chế độ <b>${a.mode}</b> · ${C.lbl.toLowerCase()} ${C.fmt(kv)} · cập nhật ${apT(a.updated_at)}`+(a.error?` · <span class="neg">lỗi: ${esc(a.error)}</span>`:'');
  const k=(l,v,c,sub)=>`<div class="card kpi"><div class="lbl">${l}</div><div class="val ${c}">${v}</div><span class="pill flat">${sub}</span></div>`;
  const nBlocked=Array.isArray(a.blocked)?a.blocked.length:Object.keys(a.blocked||{}).length;
  $('ap-kpi').innerHTML=k(paper?'Equity PAPER':'Vốn REAL',paper?fmt(eq):(a.capital_auto&&apVer==='v2'?'Toàn bộ ví':fmt(a.real_capital)),'',paper?('Vốn đầu '+fmt(a.paper_capital)+' · đã chốt '+fmt(a.paper_cash)):(a.capital_auto?'Tự lấy theo số dư ví Futures':'Theo vốn đã nhập'))
   +k('PnL đã chốt',sgn(st.realized),cls(st.realized),(st.trades||0)+' lệnh')
   +k('Win rate',fmt(st.win_rate,1)+'%','',(st.wins||0)+' thắng')
   +k('Vị thế mở',np,'',nBlocked+' coin chờ reset sau SL');
  const b=$('ap-badge');b.textContent=a.enabled?(paper?'PAPER ON':'REAL ON'):'OFF';b.className='badge '+(a.enabled?(paper?'warn':'good'):'bad');
  document.querySelectorAll('#ap-mode button').forEach(x=>x.classList.toggle('on',x.dataset.m===a.mode));
  const v2=apVer==='v2';
  $('ap-pyr-row').style.display=v2?'':'none';$('ap-min-row').style.display=v2?'':'none';
  document.querySelectorAll('#ap-min button').forEach(x=>x.classList.toggle('on',(x.dataset.n==='1')===(a.min_lot!==false)));$('ap-lev2-row').style.display=v2?'':'none';
  $('ap-mode-row').style.display=v2?'none':'';$('ap-paper-row').style.display=v2?'none':'';
  $('ap-real-lbl').textContent=v2?'Vốn REAL ($, 0 = tự lấy toàn bộ số dư ví Futures)':'Vốn REAL ($, tối thiểu 50)';
  if(v2){$('ap-maxsl').textContent=(a.max_stop_pct??'--')+'%';
    $('ap-lev2').innerHTML=(a.leverage_choices||[]).map(l=>`<button data-l2="${l}" class="${+l===+a.leverage?'on':''}">${l}x</button>`).join('');}
  document.querySelectorAll('#ap-pyr button').forEach(x=>x.classList.toggle('on',(x.dataset.y==='1')===!!a.pyramid));
  $('ap-lev').innerHTML=C.opts.map(o=>`<button data-k="${o}" class="${+o===+kv?'on':''}">${C.fmt(o)}</button>`).join('');
  if(!apEdit){$('ap-paper').value=a.paper_capital;$('ap-real').value=a.real_capital}
  $('ap-toggle').textContent=apVer==='v2'
    ?(a.enabled?'TẮT lệnh kiếm tiền':'Bật lệnh kiếm tiền ('+a.mode+' · '+C.fmt(kv)+')')
    :(a.enabled?'TẮT AutoPilot '+apVer:'BẬT AutoPilot '+apVer+' ('+a.mode+' · '+C.fmt(kv)+')');
  $('ap-toggle').className='btn '+(a.enabled?'danger':'primary');
  const bt=a.backtest||{rows:[]},cur=r=>C.bt==='lev'?+r.lev===+kv:Math.abs(r.risk/100-kv)<1e-9;
  $('ap-bt-sub').textContent=`TEST ${bt.period} · vốn $${bt.capital}`+(bt.stop_pct?` · SL ${bt.stop_pct}%`:'');
  $('ap-bt').innerHTML=bt.rows.map(r=>`<tr style="${cur(r)?'font-weight:700':''}"><td>${C.bt==='lev'?r.lev+'x':r.risk+'%'}${cur(r)?' ◀':''}</td><td class="${cls(r.ret)}">${sgn(r.ret)}%</td><td class="neg">-${fmt(r.dd,1)}%</td></tr>`).join('');
  if(apVer==='v2'&&a.backtest_lev){$('ap-bt').innerHTML+=`<tr><td colspan="3" style="padding-top:12px"><b>Theo đòn bẩy (rủi ro 1%)</b></td></tr>`+a.backtest_lev.map(r=>`<tr style="${+r.lev===+a.leverage?'font-weight:700':''}"><td>${r.lev}x${+r.lev===+a.leverage?' ◀':''}<br><small style="color:var(--muted)">TRAIN ${sgn(r.train_ret)}% / -${fmt(r.train_dd,1)}%</small></td><td class="${cls(r.ret)}">${sgn(r.ret)}%</td><td class="neg">-${fmt(r.dd,1)}%</td></tr>`).join('')}
  const sig=a.last_signal||{},on=Object.keys(sig).filter(s=>sig[s]);
  const sideOf=v=>v>0?'LONG':v<0?'SHORT':'';
  $('ap-signal').textContent=Object.keys(sig).length?(on.length?on.map(s=>s.replace('USDT','')+(apVer==='v2'?' '+sideOf(sig[s]):'')).join(', '):'không coin nào'):'chưa có';
  const P=Object.entries(a.positions||{});
  $('ap-pos').innerHTML=P.length?P.map(([s,p])=>{const sd=sideOf(p.side??1);return `<tr><td><span class="sym">${esc(s.replace('USDT',''))}</span></td><td class="side-${sd[0]}">${sd}</td><td>${p.lev}x</td><td>${fmt(p.entry,5)}</td><td>${fmt(p.stop??p.sl,5)}</td><td>${p.notional?fmt(p.notional):'--'}</td><td>${fmt(p.margin)}</td><td>${apT(p.opened_at)}</td></tr>`}).join(''):'<tr><td colspan="8" class="empty">Chưa có vị thế</td></tr>';
  const CL=(a.closed||[]).slice().reverse();
  $('ap-closed').innerHTML=CL.length?CL.map(c=>{const sd=sideOf(c.side??1);return `<tr><td><span class="sym">${esc(c.symbol.replace('USDT',''))}</span></td><td class="side-${sd[0]}">${sd}</td><td>${c.mode}</td><td>${fmt(c.entry,5)}</td><td>${c.exit?fmt(c.exit,5):'--'}</td><td class="${cls(c.pnl)}"><b>${sgn(c.pnl)}</b></td><td>${esc(c.reason||c.note||'tín hiệu')}</td><td>${apT(c.closed_at)}</td></tr>`}).join(''):'<tr><td colspan="8" class="empty">Chưa có lệnh đóng</td></tr>';
  renderApPeriods(a);
  const SZ=a.sizing,PL=a.last_plan||{},held=a.positions||{};
  $('ap-size-card').style.display=apVer==='v2'&&SZ?'':'none';
  if(apVer==='v2'&&SZ){
    $('ap-size-sub').textContent=`Vốn đang dùng $${fmt(SZ.base)} (${SZ.auto?'tự lấy theo số dư ví Futures':'nhập tay'}) · rủi ro ${(SZ.risk_pct*100).toFixed(1).replace('.0','')}% → dính SL mất ~$${fmt(SZ.loss_per_trade)}/lệnh · ${SZ.leverage}x · số theo nến 4h gần nhất`;
    const rows=Object.entries(PL).sort((x,y)=>Math.abs(y[1].signal)-Math.abs(x[1].signal));
    $('ap-size').innerHTML=rows.length?rows.map(([s,r])=>{
      const sd=r.signal>0?'LONG':r.signal<0?'SHORT':'—';
      let note=held[s]?'Đang giữ':r.signal?'Sẽ vào':'Chờ tín hiệu';
      if(!held[s]&&r.notional<5)note=`Dưới $5 sàn → nâng lên mức sàn nếu ≤ $${fmt(r.min_lot_cap)} (lỗ ≤ 3%)`;
      return `<tr><td><span class="sym">${esc(s.replace('USDT',''))}</span></td><td class="side-${sd[0]}">${sd}</td><td>${fmt(r.sl_pct,1)}%</td><td><b>$${fmt(r.notional)}</b></td><td>$${fmt(r.margin)}</td><td class="neg">-$${fmt(r.loss)}</td><td><small>${note}</small></td></tr>`}).join(''):'<tr><td colspan="7" class="empty">Có số sau nến 4h kế tiếp</td></tr>';
  }
  const E=(a.events||[]).slice().reverse();
  $('ap-events').innerHTML=E.length?E.map(e=>`<div class="mini" style="padding:5px 0;border-bottom:1px solid var(--line)"><span>${apT(e.ts)}</span><b style="text-align:right;font-weight:500">${esc(e.msg)}</b></div>`).join(''):'<div class="empty">Chưa có sự kiện</div>';
}
let apPer='day';
const AP_EXP={v1:{3:{d:0.28,m:8.5,up:'6/17'},1:{d:0.11,m:3.5,up:'6/17'},2:{d:0.21,m:6.5,up:'6/17'},4:{d:0.29,m:9,up:'6/17'},5:{d:0.26,m:7.9,up:'6/17'}},
  v2:{0.005:{d:0.17,m:5.1,up:'9/17'},0.01:{d:0.37,m:11.2,up:'9/17'},0.015:{d:0.58,m:17.5,up:'8/17'}},
  v2p:{0.005:{d:0.33,m:10.0,up:'10/17'},0.006:{d:0.41,m:12.4,up:'10/17'},0.008:{d:0.58,m:17.5,up:'10/17'},0.01:{d:0.75,m:23.0,up:'10/17'},0.015:{d:1.15,m:35,up:'--'}}};
function renderApPeriods(a){
  if(!a||!a.available)return;
  const rows=(apPer==='day'?a.by_day:a.by_month)||[];
  $('ap-per-k').textContent=apPer==='day'?'Ngày':'Tháng';
  $('ap-per-rows').innerHTML=rows.length?rows.map(r=>`<tr><td>${r.key.split('-').reverse().join('/')}</td><td class="${cls(r.pnl)}"><b>${sgn(r.pnl)}</b></td><td>${r.trades}</td><td>${r.wins}</td></tr>`).join(''):'<tr><td colspan="4" class="empty">Chưa có lệnh chốt</td></tr>';
  const C=apCfg(),kv=a[C.knob],e=(AP_EXP[apVer==='v2'&&a.pyramid?'v2p':apVer]||{})[kv]||{},cap=a.mode==='PAPER'?a.paper_capital:a.real_capital,sc=(cap||0)/200;
  $('ap-exp-sub').textContent=`Backtest 07/2025–11/2026 · ${C.lbl.toLowerCase()} ${C.fmt(kv)} · quy theo vốn $${fmt(cap,0)}`;
  $('ap-exp').innerHTML=e.d?`<div class="mini"><span>Trung bình 1 ngày</span><b>${sgn(e.d*sc)}</b></div><br>
    <div class="mini"><span>Trung bình 1 tháng</span><b>${sgn(e.m*sc)}</b></div><br>
    <div class="mini"><span>Tháng có lời</span><b>${e.up}</b></div><br>
    <small style="color:var(--muted)">Lời không đều: phần lớn đến từ vài tháng có xu hướng mạnh, nhiều tháng lỗ hoặc đứng yên. Quá khứ không đảm bảo tương lai.</small>`:'<div class="empty">--</div>';
}
document.querySelectorAll('#ap-per button').forEach(b=>b.onclick=()=>{apPer=b.dataset.p;document.querySelectorAll('#ap-per button').forEach(x=>x.classList.toggle('on',x===b));renderApPeriods(apLast)});
async function apSet(btn,body){return act(btn,async()=>{const r=await post(apCfg().url,body);return {msg:r.ok?'Đã lưu':(r.error||'Lỗi')}})}
document.querySelectorAll('#ap-ver button').forEach(b=>b.onclick=()=>{apVer=b.dataset.ver;localStorage.setItem('tb-ap-ver',apVer);renderAutopilot(apSnaps[apVer],apVer)});
['ap-paper','ap-real'].forEach(id=>{$(id).onfocus=()=>apEdit=true;$(id).onblur=()=>setTimeout(()=>apEdit=false,300)});
const apRow=v=>((apLast&&apLast.backtest&&apLast.backtest.rows)||[]).find(r=>apCfg().bt==='lev'?+r.lev===+v:Math.abs(r.risk/100-v)<1e-9)||{};
document.querySelectorAll('#ap-mode button').forEach(b=>b.onclick=()=>{
  const m=b.dataset.m,C=apCfg();if(!apLast||m===apLast.mode)return;
  if(m==='REAL'&&!confirm(`Chuyển AutoPilot ${apVer} sang REAL (tiền thật)?\n\n${C.lbl} ${C.fmt(apLast[C.knob])}, vốn $${apLast.real_capital}.\nBacktest mức này sụt vốn tối đa ~${apRow(apLast[C.knob]).dd}%.`))return;
  apSet(b,{mode:m,confirm:m==='REAL'})});
$('ap-lev').onclick=e=>{const b=e.target.closest('button[data-k]');if(!b||!apLast)return;const C=apCfg(),v=+b.dataset.k;
  if(v===+apLast[C.knob])return;
  if(C.knob==='leverage'&&v>=4&&!confirm(`Đòn bẩy ${v}x: backtest sụt vốn tối đa ~${apRow(v).dd}%. Vẫn chọn?`))return;
  apSet(b,{[C.knob]:v})};
document.querySelectorAll('#ap-pyr button').forEach(b=>b.onclick=()=>{if(!apLast||apVer!=='v2')return;const v=b.dataset.y==='1';if(v===!!apLast.pyramid)return;apSet(b,{pyramid:v})});
document.querySelectorAll('#ap-min button').forEach(b=>b.onclick=()=>{if(!apLast||apVer!=='v2')return;const v=b.dataset.n==='1';if(v===(apLast.min_lot!==false))return;apSet(b,{min_lot:v})});
$('ap-lev2').onclick=e=>{const b=e.target.closest('button[data-l2]');if(!b||!apLast||apVer!=='v2')return;const l=+b.dataset.l2;if(l===+apLast.leverage)return;
  const r=(apLast.backtest_lev||[]).find(x=>+x.lev===l);
  if(l>10&&!confirm(`Đòn bẩy ${l}x: SL xa nhất chỉ ${(Math.min(18,90/l)).toFixed(1)}%, dễ bị quét SL hơn.`+(r?` Backtest TEST +${r.ret}% / sụt ${r.dd}%, TRAIN ${r.train_ret}%.`:'')+' Vẫn chọn?'))return;
  apSet(b,{leverage:l})};
$('ap-paper-save').onclick=e=>apSet(e.currentTarget,{paper_capital:+$('ap-paper').value});
$('ap-real-save').onclick=e=>apSet(e.currentTarget,{real_capital:+$('ap-real').value});
$('ap-toggle').onclick=e=>{if(!apLast)return;const on=!apLast.enabled,C=apCfg();
  const feature=apVer==='v2'?'lệnh kiếm tiền':'AutoPilot '+apVer;
  if(on&&apLast.mode==='REAL'&&!confirm(`BẬT ${feature} REAL (lệnh thật): ${C.lbl.toLowerCase()} ${C.fmt(apLast[C.knob])}, đòn bẩy ${apLast.leverage||'--'}x, vốn ${apLast.capital_auto&&apVer==='v2'?'= toàn bộ số dư ví Futures':'$'+apLast.real_capital}. Xác nhận bật?`))return;
  if(!on&&!confirm('Tắt '+feature+'? Vị thế đang mở giữ nguyên SL và tiếp tục được đối soát, không mở lệnh mới.'))return;
  apSet(e.currentTarget,{enabled:on,confirm:on&&apLast.mode==='REAL'})};

async function manualRefresh(b){b.disabled=true;const t=b.textContent;b.textContent='Đang tải…';
  try{await Promise.all([loadState(),loadEquity(),loadDaily()]);toast('Đã làm mới lúc '+new Date().toLocaleTimeString('vi-VN'))}
  catch(e){toast('Làm mới lỗi — kiểm tra mạng',false)}finally{b.disabled=false;b.textContent=t}}
// ── BAB (trung tính BTC) ──
const BAB_NOTE='Backtest 07/2025-11/2026: 50% v2 + 50% BAB +115%/sụt 17%; BAB riêng +33%/sụt 20%, năm 2026 −3.6%. Quá khứ không đảm bảo tương lai.';
const vnT=t=>t?new Date((t+7*3600)*1000).toISOString().slice(0,16).replace('T',' ')+' (giờ VN)':'--';
let babLast=null;
function babSet(btn,body){act(btn,()=>post('/api/autopilot-bab/config',body))}
function renderBab(b){
  babLast=b;
  if(!b||!b.available){$('bab-note').textContent='BAB chưa khởi động'+(b&&b.error?': '+b.error:'');$('bab-badge').textContent='--';return}
  const pct=Math.round((b.bab_pct||0)*100),pos=b.positions||{},np=Object.keys(pos).length;
  $('bab-badge').textContent=b.enabled?'BẬT':'TẮT';$('bab-badge').className='badge '+(b.enabled?'good':'warn');
  let note=`<b>${b.enabled?'Đang BẬT':'Đang TẮT'}</b> · ${pct}% vốn · ${b.leverage}x · ${np} vị thế`;
  if(b.close_all)note+=' · <span class="neg">Đang đóng vị thế…</span>';
  if(b.halted_reason)note+=` · <span class="neg">${esc(b.halted_reason)}</span>`;
  if(b.error)note+=` · <span class="neg">lỗi: ${esc(b.error)}</span>`;
  $('bab-note').innerHTML=note;
  $('bab-kpi').innerHTML=[`Vốn BAB <b>$${fmt(b.capital)}</b> (${pct}% × $${fmt(b.full_base)} vốn AutoPilot v2)`,
    `Equity <b>$${fmt(b.sleeve_equity)}</b> / đỉnh $${fmt(b.peak)} / sụt ${fmt(b.drawdown_pct,1)}%`,
    `Lời/lỗ đã chốt (ước tính) <b class="${cls(b.realized)}">${sgn(b.realized)}</b>`,
    `Chưa chốt <b class="${cls(b.unrealized)}">${sgn(b.unrealized)}</b>`].map(x=>'<span>'+x+'</span>').join('');
  $('bab-pct').innerHTML=[10,20,30,40,50].map(v=>`<button data-bp="${v}" class="${v===pct?'on':''}">${v}%</button>`).join('');
  $('bab-lev').innerHTML=(b.leverage_choices||[1,2,3,4,5]).map(v=>`<button data-bl="${v}" class="${v===b.leverage?'on':''}">${v}x</button>`).join('');
  $('bab-stop').textContent=fmt(b.stop_pct,1);
  $('bab-toggle').textContent=b.enabled?'TẮT BAB (đóng hết vị thế BAB)':'BẬT BAB (tiền thật)';
  $('bab-toggle').disabled=!!(b.close_all&&!b.enabled);
  $('bab-next').textContent='Lần rebalance tới: '+vnT(b.next_rebalance_ts);
  const c=(b.last_exec||{}).capacity||{};
  $('bab-cap').textContent=`Chỗ riêng của BAB: tối đa ${c.max||'--'}, còn trống ${c.free??'--'} (lần thực thi gần nhất) · coin BAB không tính vào 'Số lệnh tối đa' chung`;
  const orph=b.orphan_stops||[];
  $('bab-orphans').style.display=orph.length?'block':'none';
  $('bab-orphans').innerHTML=orph.length?'<div class="note"><b class="neg">SL cũ của BAB chưa hủy được</b>: '+orph.map(o=>esc((o.symbol||'').replace('USDT',''))+' từ '+apT(o.since)+(o.kept?' (giữ đến khi vị thế đóng)':'')).join(' · ')+'</div>':'';
  const sig=b.signal||{};
  $('bab-sig').textContent=sig.day?('Tín hiệu ngày '+vnT(sig.day/1000).slice(0,10)+(sig.weights&&Object.keys(sig.weights).length?'':' · phẳng: '+(sig.flat_reason||''))):'Chưa có tín hiệu';
  const rows=b.rows||[];
  $('bab-rows').innerHTML=rows.length?rows.map(r=>`<tr><td><span class="sym">${esc(r.symbol.replace('USDT',''))}</span></td><td class="side-${r.leg[0]}">${r.leg}</td><td>${r.beta==null?'--':fmt(r.beta,2)}</td><td>${fmt(r.target_notional)}</td><td>${fmt(r.held_notional)}</td><td class="${cls(r.diff)}">${sgn(r.diff)}</td></tr>`).join(''):'<tr><td colspan="6" style="color:var(--muted)">Chưa có chân</td></tr>';
  const pk=Object.keys(pos);
  $('bab-pos').innerHTML=pk.length?pk.map(s=>{const p=pos[s];return `<tr><td><span class="sym">${esc(s.replace('USDT',''))}</span></td><td class="side-${p.side>0?'L':'S'}">${p.side>0?'LONG':'SHORT'}</td><td>${p.lev}x</td><td>${fmt(p.entry,4)}</td><td>${p.unprotected?'<b class="neg">CHƯA CÓ SL</b>':fmt(p.stop,4)}</td><td>${fmt(p.notional)}</td><td class="${cls(p.upnl)}">${sgn(p.upnl)}</td></tr>`}).join(''):'<tr><td colspan="7" style="color:var(--muted)">Không có vị thế BAB</td></tr>';
  const cl=(b.closed||[]).slice(-20).reverse();
  $('bab-closed').innerHTML=cl.length?cl.map(x=>`<tr><td><span class="sym">${esc((x.symbol||'').replace('USDT',''))}</span></td><td>${x.side>0?'LONG':'SHORT'}</td><td>${fmt(x.entry,4)}</td><td>${fmt(x.exit,4)}</td><td class="${cls(x.pnl)}">${sgn(x.pnl)}</td><td>${esc(x.reason)}</td><td>${apT(x.closed_at)}</td></tr>`).join(''):'<tr><td colspan="7" style="color:var(--muted)">Chưa có</td></tr>';
  $('bab-events').innerHTML=(b.events||[]).slice(-20).reverse().map(e=>`<div style="padding:4px 0;border-bottom:1px solid var(--line)"><span style="color:var(--muted)">${apT(e.ts)}</span> <b>${esc(e.kind)}</b> ${esc(e.msg)}</div>`).join('')||'<div style="color:var(--muted)">Chưa có</div>';
  $('bab-bt').textContent=b.backtest_note||BAB_NOTE;
}
$('bab-pct').onclick=e=>{const t=e.target.closest('button[data-bp]');if(t)babSet(t,{bab_pct:+t.dataset.bp/100})};
$('bab-lev').onclick=e=>{const t=e.target.closest('button[data-bl]');if(t)babSet(t,{leverage:+t.dataset.bl})};
$('bab-toggle').onclick=e=>{const b=babLast;if(!b||!b.available)return;
  if(!b.enabled){const pct=Math.round(b.bab_pct*100),cap=fmt(b.full_base*b.bab_pct),lev=b.leverage;
    if(!confirm(`BẬT BAB (tiền thật): long 3 coin beta thấp, short 3 coin beta cao, vốn $${cap} (${pct}% vốn AutoPilot v2), đòn bẩy ${lev}x. AutoPilot v2 còn dùng ${100-pct}% vốn.`))return;
    babSet(e.currentTarget,{enabled:true,confirm:true})}
  else{const n=Object.keys(b.positions||{}).length;
    if(!confirm(`TẮT BAB sẽ ĐÓNG HẾT ${n} vị thế BAB ngay. Tiếp tục?`))return;
    babSet(e.currentTarget,{enabled:false})}};
function refreshAll(){loadState().catch(()=>{});loadEquity().catch(()=>{});loadDaily().catch(()=>{})}
refreshAll();setInterval(()=>loadState().catch(()=>{}),5000);setInterval(()=>{loadEquity().catch(()=>{});loadDaily().catch(()=>{})},60000);
setInterval(()=>$('clock').textContent=new Date().toLocaleString('vi-VN'),1000);
window.addEventListener('resize',()=>{loadEquity().catch(()=>{});if(labLoaded){labLoaded=false;loadLab()}});
</script>
</body>
</html>"""
