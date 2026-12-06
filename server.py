# -*- coding: utf-8 -*-
"""交易新聞監測：啟動這個檔案即可（python server.py）。

預設只監聽本機 127.0.0.1，資料存在同資料夾的 news.db，設定存在 config.json。
放到雲端主機 24 小時執行時，可以把 settings.bind 改成 0.0.0.0 並設 settings.api_token，
對外就只開一個唯讀的純文字摘要網址 /feed/<通行碼>（給其他程式或 AI 讀）；
儀表板畫面和所有會改資料的操作仍然只接受本機連線。
"""
import argparse
import hmac
import json
import os
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from config import ConfigError, market_list
from events import EventError
from monitor import Monitor, log
from enrich import Enricher
from translate import Translator
import ai_digest

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_PATH = os.path.join(BASE_DIR, "static", "index.html")
MAX_BODY = 1024 * 1024
BUILD = "2026-11-30.2"   # 必須跟 static/index.html 裡的 BUILD 一致；網頁用它偵測「檔案只更新了一半」


def _one(qs, key, default=None):
    v = qs.get(key)
    return v[0] if v else default


def _int(v, default=0, lo=None, hi=None):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


SENT_VALUES = ("pos", "neg", "neutral")


FEED_TZ = timezone(timedelta(hours=8))   # 一律用台北時間輸出：雲端主機的時區可能是 UTC 或日本時間


def _feed_time(ts):
    return datetime.fromtimestamp(int(ts or 0), FEED_TZ).strftime("%m-%d %H:%M")


def _feed_line(a):
    """一則新聞一段：第一行是中繼資料，第二行標題，再來網址，最後（有的話）摘要。
    刻意寫成給人／給 AI 讀的純文字，不是給網頁用的。"""
    bits = [a["source"]]
    if a.get("markets"):
        bits.append("／".join(a["markets"]))
    if a.get("tags"):
        bits.append("標的：" + "、".join(a["tags"]))
    if a.get("official"):
        bits.append("官方")
    sent = a.get("sentiment") or 0
    if sent > 0:
        bits.append("多方")
    elif sent < 0:
        bits.append("空方")
    elif a.get("neutral"):
        bits.append("中性")
    if a.get("dups"):
        bits.append("另有 %d 則相同報導" % len(a["dups"]))
    out = ["- %s ★%d %s" % (_feed_time(a.get("published")), a.get("importance") or 1, "｜".join(bits)),
           "  %s" % a["title"]]
    if a.get("title_zh"):
        out.append("  （中譯）%s" % a["title_zh"])
    out.append("  %s" % a["url"])
    if a.get("summary"):
        out.append("  %s" % a["summary"])
    return "\n".join(out)


def render_feed(store, params, limit, fmt, hours):
    res = store.query(params, sort="time", limit=limit, offset=0)
    items = res["items"]
    if fmt == "json":
        return (json.dumps({"generated": int(time.time()), "hours": hours,
                            "shown": len(items), "total": res["total"], "items": items},
                           ensure_ascii=False),
                "application/json; charset=utf-8")
    head = ["# 交易新聞監測摘要",
            "",
            "產生時間：%s（台北時間 UTC+8）" % datetime.now(FEED_TZ).strftime("%Y-%m-%d %H:%M"),
            "範圍：最近 %d 小時｜重要度 %d 以上%s｜顯示 %d 則／符合條件共 %d 則（相同報導已合併）"
            % (hours, params.get("min_imp") or 1,
               "｜只看重要消息來源" if params.get("important") else "",
               len(items), res["total"]),
            "",
            "★ 是程式依關注清單與關鍵字算的重要度（1～5），不是新聞媒體給的。",
            "標題是各家媒體原文，簡繁都有；摘要有些來源沒有。",
            ""]
    if not items:
        return "\n".join(head + ["（這段時間內沒有符合條件的新聞）", ""]), "text/plain; charset=utf-8"
    top = [a for a in items if (a.get("importance") or 1) >= 4]
    rest = [a for a in items if (a.get("importance") or 1) < 4]
    body = []
    if top:
        body += ["## 重點（重要度 4 以上，共 %d 則）" % len(top), ""]
        body += [_feed_line(a) for a in top] + [""]
    if rest:
        body += ["## 其餘（依時間，新到舊，共 %d 則）" % len(rest), ""]
        body += [_feed_line(a) for a in rest] + [""]
    return "\n".join(head + body), "text/plain; charset=utf-8"


def filters_from(qs):
    hours = _int(_one(qs, "hours"), 24, 0, 24 * 365)
    sent = _one(qs, "sent") or ""
    return {
        "market": _one(qs, "market") or None,
        "tag": _one(qs, "tag") or None,
        "q": (_one(qs, "q") or "").strip(),
        "min_imp": _int(_one(qs, "min_imp"), 1, 1, 5),
        "since": int(time.time()) - hours * 3600 if hours else 0,
        "unread": _one(qs, "unread") == "1",
        "starred": _one(qs, "starred") == "1",
        "source": _one(qs, "source") or None,
        "show_dups": _one(qs, "show_dups") == "1",
        "sent": sent if sent in SENT_VALUES else None,
        "important": _one(qs, "important") == "1",
        "sources": [s for s in (qs.get("sources") or []) if s] or None,
        "sources_none": _one(qs, "sources_none") == "1",        # 來源徽章「全不選」：一則都不要
    }


def make_handler(monitor):
    store = monitor.store
    translator = Translator(monitor)
    enricher = Enricher(monitor)

    class Handler(BaseHTTPRequestHandler):
        server_version = "TradingNewsMonitor/1.0"

        def log_message(self, *args):  # 不要在終端機洗版
            pass

        # -------------------------------------------------- 共用
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False))

        def _err(self, code, msg):
            self._json({"error": msg}, code)

        def _host_ok(self):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            return host in ("127.0.0.1", "localhost", "::1")

        # -------------------------------------------------- GET
        def do_GET(self):
            u = urlsplit(self.path)
            qs = parse_qs(u.query)
            path = u.path
            # 唯讀摘要：唯一允許從外面連進來的路徑，網址裡的通行碼就是密碼。
            # 放在主機名稱檢查之前，因為從外面連進來時 Host 是雲端主機的網域、不是 127.0.0.1。
            if path.startswith("/feed/"):
                return self._feed(path[len("/feed/"):], qs)
            if not self._host_ok():
                return self._err(403, "forbidden")
            try:
                if path in ("/", "/index.html"):
                    with open(INDEX_PATH, "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")
                if path == "/api/articles":
                    res = store.query(filters_from(qs), sort=_one(qs, "sort", "time"),
                                      limit=_int(_one(qs, "limit"), 100, 1, 300),
                                      offset=_int(_one(qs, "offset"), 0, 0))
                    return self._json(res)
                if path == "/api/stats":
                    return self._json(self._stats(qs))
                if path == "/api/digest":
                    hours = _int(_one(qs, "hours"), 12, 1, 24 * 7)
                    since = int(time.time()) - hours * 3600
                    return self._json(store.digest(since))
                if path == "/api/focus_stocks":
                    hours = _int(_one(qs, "hours"), 18, 1, 24 * 7)
                    since = int(time.time()) - hours * 3600
                    cfg = monitor.cfg
                    wl_markets = {it["name"]: it["market"] for it in cfg["watchlist"]}
                    cands = store.focus_candidates(since, wl_markets, cfg["settings"]["focus_weights"])
                    return self._json({"candidates": cands})
                if path == "/api/config":
                    return self._json(monitor.cfg)
                if path == "/api/events":
                    return self._json({
                        "events": monitor.events.list_events(archived=_one(qs, "archived") == "1"),
                        "ai_ready": bool(monitor.cfg["settings"]["ai_digest"]["api_key"]),
                    })
                self._err(404, "not found")
            except Exception as e:
                log("API 錯誤 %s：%s" % (path, e))
                self._err(500, str(e))

        def _feed(self, token, qs):
            want = monitor.cfg["settings"].get("api_token") or ""
            # 沒設通行碼就等於這個功能沒開；一律回 404，不告訴外面「密碼錯了」。
            if not want or not hmac.compare_digest(token.strip("/"), want):
                return self._err(404, "not found")
            try:
                if _one(qs, "view") == "sources":
                    # 放到雲端後看不到儀表板的「來源狀態」，用這個網址確認哪個來源壞了。
                    lines = ["# 來源狀態（%s 台北時間 UTC+8）" % datetime.now(FEED_TZ).strftime("%Y-%m-%d %H:%M"), ""]
                    for st in store.statuses():
                        lines.append("- %s %s｜上次取得 %d 則｜%s%s" % (
                            "OK  " if st.get("ok") else "失敗",
                            st.get("name", ""), st.get("count") or 0,
                            _feed_time(st["ts"]) if st.get("ts") else "尚未執行",
                            "｜%s" % st["error"] if st.get("error") else ""))
                    return self._send(200, "\n".join(lines) + "\n", "text/plain; charset=utf-8")
                hours = _int(_one(qs, "hours"), 12, 1, 24 * 14)
                params = filters_from(qs)
                params["since"] = int(time.time()) - hours * 3600
                params["unread"] = False          # 給外面讀的，不該受「已讀」影響
                params["starred"] = False
                text, ctype = render_feed(store, params,
                                          _int(_one(qs, "limit"), 120, 1, 400),
                                          "json" if _one(qs, "format") == "json" else "md",
                                          hours)
                return self._send(200, text, ctype)
            except Exception as e:
                log("摘要網址錯誤：%s" % e)
                return self._err(500, str(e))

        def _stats(self, qs):
            hours = _int(_one(qs, "hours"), 24, 0, 24 * 365)   # 0 = 全部保留的新聞
            since = int(time.time()) - hours * 3600 if hours else 0
            cfg = monitor.cfg
            counts = store.counts(since)
            out = {
                "now": int(time.time()),
                "max_id": store.max_id(),
                "unread": counts["total"],
                "markets": [{"name": m, "unread": counts["markets"].get(m, 0)} for m in market_list(cfg)],
                "watchlist": [{"name": it["name"], "market": it["market"], "unread": counts["tags"].get(it["name"], 0)}
                              for it in cfg["watchlist"]],
                "sent_counts": counts["sent"],
                "important_count": counts["important"],
                "important_sources": store.important_source_counts(since, cfg["important_sources"]),
                "sources": store.statuses(),
                "source_names": store.sources_in_use(since),
                "monitor": dict(monitor.state),
                "sentiment_hint": cfg["settings"]["sentiment_hint"],
                "build": BUILD,
            }
            after = _int(_one(qs, "after_id"), -1)
            if after >= 0:
                out["new"] = store.new_since(after, since)
            return out

        # -------------------------------------------------- POST
        def do_POST(self):
            if not self._host_ok():
                return self._err(403, "forbidden")
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc.rsplit(":", 1)[0].strip("[]").lower() not in ("127.0.0.1", "localhost", "::1"):
                return self._err(403, "bad origin")
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._err(415, "content-type must be application/json")
            n = _int(self.headers.get("Content-Length"), 0, 0)
            if n > MAX_BODY:
                return self._err(413, "too large")
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                return self._err(400, "invalid json")
            path = urlsplit(self.path).path
            try:
                if path == "/api/action":
                    return self._json(self._action(body))
                if path == "/api/translate":
                    ids = [i for i in (body.get("ids") or []) if isinstance(i, int)]
                    return self._json(translator.run(ids))
                if path == "/api/enrich":
                    ids = [i for i in (body.get("ids") or []) if isinstance(i, int)]
                    return self._json(enricher.run(ids))
                if path == "/api/refresh":
                    monitor.refresh_now()
                    return self._json({"ok": True})
                if path == "/api/ai_digest":
                    hours = _int(body.get("hours"), 12, 1, 24 * 7)
                    since = int(time.time()) - hours * 3600
                    d = store.digest(since)
                    ai_cfg = monitor.cfg["settings"]["ai_digest"]
                    try:
                        text = ai_digest.generate(d, hours, ai_cfg["api_key"], ai_cfg["model"])
                    except ai_digest.AiDigestError as e:
                        return self._err(400, str(e))
                    return self._json({"text": text})
                if path == "/api/config":
                    cfg = monitor.apply_config(body)
                    return self._json(cfg)
                if path == "/api/event":
                    return self._json(self._event_action(body))
                if path == "/api/event_ai":
                    return self._json(self._event_ai(body))
                self._err(404, "not found")
            except (ConfigError, EventError, ai_digest.AiDigestError) as e:
                self._err(400, str(e))
            except Exception as e:
                log("API 錯誤 %s：%s" % (path, e))
                self._err(500, str(e))

        def _event_action(self, body):
            ev, act = monitor.events, body.get("action")
            eid = _int(body.get("id"), 0)
            if act == "create":
                new_id = ev.create(body.get("name"), body.get("rules"))
                monitor.refresh_now()          # 立刻去抓這個事件的 Google 新聞搜尋
                return {"ok": True, "id": new_id}
            if act == "update":
                changed = ev.update(eid, body.get("name"), body.get("rules"))
                if changed:
                    monitor.refresh_now()
                return {"ok": True, "changed": changed}
            if act in ("archive", "unarchive"):
                ev.set_archived(eid, act == "archive")
                return {"ok": True}
            if act == "delete":
                ev.delete(eid)
                return {"ok": True}
            if act == "add_note":
                ev.add_note(eid, body.get("text"))
                return {"ok": True}
            if act == "del_note":
                ev.delete_note(_int(body.get("note_id"), 0))
                return {"ok": True}
            if act == "exclude":
                ev.exclude(eid, _int(body.get("article_id"), 0))
                return {"ok": True}
            if act == "save_ai":
                return {"ok": True, "ai": ev.save_ai(eid, body.get("ai"))}
            raise ValueError("unknown action")

        def _event_ai(self, body):
            eid = _int(body.get("id"), 0)
            name, items = monitor.events.ai_input(eid)
            ai_cfg = monitor.cfg["settings"]["ai_digest"]
            result = ai_digest.generate_event(name, items, ai_cfg["api_key"], ai_cfg["model"])
            return {"ok": True, "ai": monitor.events.store_ai_result(eid, result, len(items), ai_cfg["model"])}

        def _action(self, body):
            act = body.get("action")
            if act in ("read", "unread", "star", "unstar"):
                field = "starred" if act in ("star", "unstar") else "read"
                value = act in ("read", "star")
                return {"changed": store.set_flag(body.get("ids") or [], field, value)}
            if act == "read_all":
                f = body.get("filter") or {}
                sent = f.get("sent") or ""
                params = {
                    "market": f.get("market") or None, "tag": f.get("tag") or None,
                    "q": str(f.get("q") or ""), "min_imp": _int(f.get("min_imp"), 1, 1, 5),
                    "since": (int(time.time()) - _int(f.get("hours"), 0, 0, 24 * 365) * 3600) if f.get("hours") else 0,
                    "starred": bool(f.get("starred")), "source": f.get("source") or None,
                    "sent": sent if sent in SENT_VALUES else None,
                    "important": bool(f.get("important")),
                    "sources": [s for s in (f.get("sources") or []) if isinstance(s, str) and s] or None,
                    "sources_none": bool(f.get("sources_none")),
                }
                return {"changed": store.mark_all_read(params)}
            raise ValueError("unknown action")

    return Handler


class _Server(ThreadingHTTPServer):
    # Windows 上開 SO_REUSEADDR 會讓兩個程式能綁同一個連接埠（Linux／Mac 上才是「TIME_WAIT 時能重新綁」的意思），
    # 所以 Windows 上關掉，讓第二個程式真的綁失敗、報「連接埠已被佔用」。
    allow_reuse_address = os.name != "nt"


def _port_in_use(port):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _peek_port():
    """還沒建立 Monitor 之前先從 config.json 看連接埠（讀不到就用預設值）。"""
    try:
        with open(os.path.join(BASE_DIR, "config.json"), "r", encoding="utf-8-sig") as f:
            return int(json.load(f).get("settings", {}).get("port", 8765))
    except Exception:
        return 8765


def main():
    try:
        # line_buffering=True：有些 Windows 終端機會把輸出整批緩衝住，不到一定份量或程式結束不會顯示，
        # 導致視窗看起來像卡住，其實只是還沒印出來。開這個讓每行印出來就立刻顯示。
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="交易新聞監測")
    ap.add_argument("--no-browser", action="store_true", help="啟動時不要自動開啟瀏覽器")
    ap.add_argument("--port", type=int, help="覆寫連接埠")
    ap.add_argument("--bind", help="覆寫監聽位址（雲端主機用 0.0.0.0；預設只聽本機 127.0.0.1）")
    args = ap.parse_args()

    if sys.version_info < (3, 8):
        print("需要 Python 3.8 或更新版本（目前是 %s）。" % sys.version.split()[0], flush=True)
        sys.exit(1)

    # 先確認沒有另一個監測程式已經在跑：Windows 上 socket 預設的 SO_REUSEADDR 允許兩個程式綁同一個連接埠，
    # 不會報「連接埠被佔用」，結果舊的那個還繼續提供網頁（舊程式碼、舊設定），新的在背景默默寫資料庫，
    # 畫面上看起來「更新沒生效」。在建立 Monitor（會讀寫資料庫、設定檔）之前就先擋下來。
    probe_port = args.port or _peek_port()
    if _port_in_use(probe_port):
        print("\n連接埠 %d 已經有一個程式在用：很可能是之前開的「交易新聞監測」還在執行（黑色視窗被縮小、"
              "或藏在工作列），舊版會繼續提供網頁，更新就不會生效。\n"
              "請先把舊的視窗關掉（或在工作管理員結束 python.exe），再重新啟動。\n" % probe_port, flush=True)
        sys.exit(1)

    print("正在啟動，請稍候…", flush=True)
    try:
        monitor = Monitor(BASE_DIR)
    except ConfigError as e:
        print("\n設定檔讀取失敗：\n%s\n" % e, flush=True)
        sys.exit(1)

    settings = monitor.cfg["settings"]
    port = args.port or settings["port"]
    bind = (args.bind or settings.get("bind") or "127.0.0.1").strip()
    local_only = bind in ("127.0.0.1", "localhost", "::1")
    # 對外監聽卻沒設通行碼＝整台機器的新聞（連帶你的關注清單）誰都看得到。直接擋下來，不要讓它跑起來。
    if not local_only and not settings.get("api_token"):
        print("\n監聽位址是 %s（不只本機），但 config.json 的 settings.api_token 是空的。\n"
              "沒有通行碼就對外開放等於誰都讀得到你的新聞與關注清單，所以不啟動。\n"
              "請先設一組夠長的隨機通行碼（例如用 python -c \"import secrets;print(secrets.token_urlsafe(32))\" 產生），"
              "或把 bind 改回 127.0.0.1。\n" % bind, flush=True)
        sys.exit(1)
    try:
        httpd = _Server((bind, port), make_handler(monitor))
    except OSError:
        print("\n連接埠 %d 已被佔用：可能已經開了另一個「交易新聞監測」視窗，請先關掉它；"
              "或用 python server.py --port 8800 換一個連接埠。\n" % port, flush=True)
        sys.exit(1)

    url = "http://127.0.0.1:%d/" % port
    print("=" * 56, flush=True)
    print("  交易新聞監測 已啟動", flush=True)
    print("  儀表板：%s" % url, flush=True)
    if not local_only:
        print("  監聽位址：%s（對外只開放唯讀摘要 /feed/<通行碼>）" % bind, flush=True)
    print("  關閉方式：關掉這個視窗，或按 Ctrl+C", flush=True)
    print("=" * 56, flush=True)
    monitor.start()
    if settings["open_browser"] and not args.no_browser and local_only:
        threading.Timer(1.2, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
