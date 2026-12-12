#!/usr/bin/env python3
"""ver1.5.26 ブラウザ確認(使い捨てDB専用・check_ver1525_browser.py から派生)。
  C1 日ごとの記録に「最終 HH:MM:SS」(日本時間)が出る(last_seenのUTCを+9時間)
  C2 last_seenが無い旧記録・開始日の印は「時刻不明」
  C3 記録が1日だけのIPでも「日ごとの記録（1日）」が出る(従来は2日以上のときだけ)
  C7 開始日の印(件数0)の行は「（動き始めの印）」と出る
  C4 11日以上あるIPは「最新10日分／全N日」
  C5 PC1280/スマホ390でページが横にはみ出さない
  C6 外部への通信を1件も通していない(ホスト名が127.0.0.1/localhostかつ自サーバーのポートのみ許可。gtag.jsも通さない)
使い方(本番・開発DBには絶対に向けない。表の中身を消して作り直す):
  S=<使い捨てDATA_DIR> ; PY=<repo>/.venv/bin/python
  ALLOW_FRESH_DB=1 MULTIUSER=1 SESSION_SECRET=preview OPENAI_API_KEY=preview-not-used DATA_DIR=$S $PY -m uvicorn app.main:app --port 8796 &
  SESSION_SECRET=preview DATA_DIR=$S $PY scripts/check_ver1526_browser.py --base http://127.0.0.1:8796 --shots <保存先>
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

ap = argparse.ArgumentParser()
ap.add_argument("--base", required=True)
ap.add_argument("--shots", default="")
a = ap.parse_args()
base = a.base.rstrip("/")
assert urlparse(base).hostname in ("127.0.0.1", "localhost"), "隔離したローカルサーバー以外には向けない"
assert os.environ.get("DATA_DIR") and os.environ.get("SESSION_SECRET"), "サーバーと同じDATA_DIR/SESSION_SECRETが要る"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import sync_playwright  # noqa: E402

from app.database import db  # noqa: E402
from app.services import auth, ip_blocks  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    RESULTS.append((bool(cond), name))
    print(("  OK   " if cond else "  NG   ") + name + (f"  [{detail}]" if detail and not cond else ""))
    return bool(cond)


def utc(days_ago=0, minutes_ago=0):
    return ip_blocks.fmt_utc(ip_blocks.utc_now() - timedelta(days=days_ago, minutes=minutes_ago))


# ---- データ投入(サーバーと同じ使い捨てDB。本番・開発DBには触れない)
IP_REPEAT, IP_ONE, IP_MANY = "45.33.32.156", "185.220.101.5", "91.92.109.43"
def jst_time(u):
    return (datetime.strptime(u, "%Y-%m-%d %H:%M:%S") + timedelta(hours=9)).strftime("%H:%M:%S")
NOW5 = utc(minutes_ago=5)
with db() as conn:
    row = conn.execute("SELECT id FROM users WHERE username = 'adm_browser'").fetchone()
    if row:
        uid = row["id"]
    else:
        r = auth.create_user(conn, "adm_browser", "Passw0rd!x1", role="admin")
        uid = r["id"] if isinstance(r, dict) else r
    for t in ("suspicious_access", "suspicious_access_days", "security_events", "ip_geo_cache"):
        conn.execute(f"DELETE FROM {t}")
    for ip, probe in ((IP_REPEAT, 5), (IP_ONE, 2), (IP_MANY, 3)):
        conn.execute(
            "INSERT INTO suspicious_access (ip, first_seen, last_seen, total, probe, authfail, ratelimited, errors4xx, paths, ua, exempt) "
            "VALUES (?, ?, ?, 40, ?, 0, 0, 0, '[]', 'curl/8.0', 0)", (ip, utc(minutes_ago=30), NOW5, probe))
        conn.execute("INSERT INTO suspicious_access_days (ip, day, total, probe, last_seen) VALUES (?, ?, 40, ?, ?)",
                     (ip, ip_blocks.jst_day(NOW5), probe, NOW5))
        conn.execute("INSERT INTO ip_geo_cache (ip, country, region, city, org) VALUES (?, 'Germany', 'Bavaria', 'Augsburg', 'Example Hosting')", (ip,))
    for d in (3, 10):   # 旧記録(last_seenなし)
        conn.execute("INSERT INTO suspicious_access_days (ip, day, total, probe) VALUES (?, ?, 20, 4)", (IP_REPEAT, ip_blocks.jst_day(utc(days_ago=d))))
    # 開始日の印(件数0・時刻なし)=日をまたいだ窓の最初の日
    conn.execute("INSERT INTO suspicious_access_days (ip, day) VALUES (?, ?)", (IP_REPEAT, ip_blocks.jst_day(utc(days_ago=1))))
    for d in range(1, 12):   # 計12日
        conn.execute("INSERT INTO suspicious_access_days (ip, day, total, probe, last_seen) VALUES (?, ?, 20, 4, ?)",
                     (IP_MANY, ip_blocks.jst_day(utc(days_ago=d)), utc(days_ago=d)))
    conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('suspects_last_at', datetime('now'))")
    conn.commit()
    secret = auth.get_session_secret(conn)
    epoch = auth.get_session_epoch(conn, uid)
token = auth.make_session_token(secret, uid, epoch, int(time.time()))

shots = Path(a.shots) if a.shots else None
if shots:
    shots.mkdir(parents=True, exist_ok=True)
allowed_log: list[str] = []
blocked_log: list[str] = []


def run(pw, width: int, height: int, tag: str):
    u = urlparse(base)
    browser = pw.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": height}, locale="ja-JP")

    def guard(route):
        x = urlparse(route.request.url)
        if x.hostname in ("127.0.0.1", "localhost") and x.port == u.port:
            allowed_log.append(route.request.url)
            return route.continue_()
        blocked_log.append(route.request.url)
        return route.abort()

    ctx.route("**/*", guard)
    ctx.add_cookies([{"name": auth.SESSION_COOKIE, "value": token, "url": base}])
    p = ctx.new_page()
    p.on("dialog", lambda d: d.dismiss())
    p.goto(base + "/?tab=admin", wait_until="load")
    p.wait_for_selector('#adminTabs .step-chip[data-sec="logs"]', timeout=20000)
    p.click('#adminTabs .step-chip[data-sec="logs"]')
    p.evaluate("document.querySelector('#logSuspectsDetails').open = true")
    p.wait_for_selector("#suspectsWrap table", timeout=15000)
    p.wait_for_timeout(500)
    return browser, ctx, p


with sync_playwright() as pw:
    browser, ctx, p = run(pw, 1280, 900, "pc")
    p.evaluate("document.querySelectorAll('#suspectsWrap details').forEach(d => d.open = true)")
    p.wait_for_timeout(300)
    rows = p.evaluate("""() => [...document.querySelectorAll('#suspectsWrap tbody tr')].map(tr => {
        const tds = [...tr.children]; return {ip: tds[2].textContent.trim(), hist: tds[4].innerText.replace(/\\s+/g,' ').trim()}; })""")
    by = {r["ip"]: r["hist"] for r in rows}
    check("[C0] 3件とも表に出る", len(rows) == 3, str(rows))
    t = jst_time(NOW5)
    check(f"[C1] 当日の行に『最終 {t}』(日本時間)", f"最終 {t}" in by.get(IP_REPEAT, ""), by.get(IP_REPEAT, ""))
    check("[C2] last_seenの無い旧記録・開始日の印は『時刻不明』(3行)", by.get(IP_REPEAT, "").count("時刻不明") == 3, by.get(IP_REPEAT, ""))
    check("[C2] 再来の判定は従来どおり(🔁 再来)", "🔁 再来" in by.get(IP_REPEAT, ""), by.get(IP_REPEAT, ""))
    check("[C7] 開始日の印の行は『（動き始めの印）』", "（動き始めの印）" in by.get(IP_REPEAT, ""), by.get(IP_REPEAT, ""))
    check("[C3] 1日だけのIPでも『日ごとの記録（1日）』と最終時刻", "日ごとの記録（1日）" in by.get(IP_ONE, "") and f"最終 {t}" in by.get(IP_ONE, ""), by.get(IP_ONE, ""))
    check("[C4] 12日のIPは『最新10日分／全12日』", "最新10日分／全12日" in by.get(IP_MANY, ""), by.get(IP_MANY, ""))
    ov = p.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    check("[C5] PC幅1280: ページ全体は横にはみ出さない", ov <= 1, str(ov))
    if shots:
        p.evaluate("document.querySelector('#suspectsWrap').scrollIntoView()")
        p.locator("#suspectsWrap").screenshot(path=str(shots / "v1526_pc_table.png"))
    ctx.close(); browser.close()

    browser, ctx, p = run(pw, 390, 844, "sp")
    p.evaluate("document.querySelectorAll('#suspectsWrap details').forEach(d => d.open = true)")
    p.wait_for_timeout(300)
    ov = p.evaluate("""() => { const w = document.querySelector('#suspectsWrap'); const cs = getComputedStyle(w);
        return {page: document.documentElement.scrollWidth - window.innerWidth, wrapOverflowX: cs.overflowX, wrapScroll: w.scrollWidth - w.clientWidth}; }""")
    check("[C5] スマホ幅390: ページ全体は横にはみ出さない", ov["page"] <= 1 and (ov["wrapOverflowX"] in ("auto", "scroll") or ov["wrapScroll"] <= 1), str(ov))
    txt = p.inner_text("#suspectsWrap")
    check("[C5] スマホ幅でも最終時刻・時刻不明が読める", f"最終 {t}" in txt and "時刻不明" in txt)
    if shots:
        p.evaluate("document.querySelector('#suspectsWrap').scrollIntoView()")
        p.screenshot(path=str(shots / "v1526_sp.png"))
    ctx.close(); browser.close()

external = [u for u in allowed_log if urlparse(u).hostname not in ("127.0.0.1", "localhost")]
check("[C6] 外部へ通した通信は0件(許可はホスト名が127.0.0.1/localhostで自分のサーバーのポートだけ)", not external, str(external[:3]))
print(f"       (遮断した外部通信 {len(blocked_log)}件・通した自サーバーへの通信 {len(allowed_log)}件)")
ng = [n for ok_, n in RESULTS if not ok_]
print(f"\n{len(RESULTS) - len(ng)} OK / {len(ng)} NG")
sys.exit(1 if ng else 0)
