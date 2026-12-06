#!/usr/bin/env bash
# 把「交易新聞監測」裝到一台雲端 Linux 主機上，24 小時執行。
#
# 適用：Ubuntu 22.04／24.04（Oracle Cloud Always Free 的 ARM 或 AMD 機器都可以）。
# 用法：以一般使用者（例如 ubuntu）登入主機後執行
#     curl -fsSL https://raw.githubusercontent.com/minshung1987-sketch/trading-news-monitor/main/deploy/setup_cloud.sh -o setup_cloud.sh
#     less setup_cloud.sh          # 先看過再跑，這是好習慣
#     bash setup_cloud.sh 你的主機公開IP
#
# 這支腳本會做的事（每一步都會印出來）：
#   1. 安裝 python3、git、caddy（caddy 負責 HTTPS 憑證，自動申請、自動換新）
#   2. 把程式抓到 ~/trading-news-monitor
#   3. 產生一組隨機通行碼，寫進 config.json，並設定成對外監聽
#   4. 設成系統服務：開機自動啟動、當掉自動重開
#   5. 每天凌晨自動更新程式
#   6. 最後印出你的摘要網址
#
# 這支腳本不會碰你本機電腦上的任何東西。
set -euo pipefail

IP="${1:-}"
if [ -z "$IP" ]; then
  echo "用法：bash setup_cloud.sh <主機的公開IP>"
  echo "例如：bash setup_cloud.sh 140.238.1.2"
  exit 1
fi
HOSTNAME_FOR_TLS="$(echo "$IP" | tr '.' '-').sslip.io"   # sslip.io 會把 1-2-3-4.sslip.io 解析成 1.2.3.4
REPO="https://github.com/minshung1987-sketch/trading-news-monitor.git"
DIR="$HOME/trading-news-monitor"

echo "==> 1/6 安裝需要的軟體"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv git curl debian-keyring debian-archive-keyring apt-transport-https
if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y caddy
fi

echo "==> 2/6 取得程式"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi

echo "==> 3/6 產生設定（通行碼只會產生一次，重跑不會換掉）"
cd "$DIR"
python3 - <<'PY'
import json, os, secrets
p = "config.json"
cfg = json.load(open(p, encoding="utf-8-sig")) if os.path.exists(p) else {}
s = cfg.setdefault("settings", {})
if not s.get("api_token"):
    s["api_token"] = secrets.token_urlsafe(32)
s["bind"] = "0.0.0.0"          # 讓 caddy 轉進來
s["port"] = s.get("port", 8765)
s["open_browser"] = False      # 主機上沒有瀏覽器
s["images"] = False            # 省流量：雲端不需要圖表預覽，其他 Claude 對話讀的是文字
json.dump(cfg, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("通行碼：" + s["api_token"])
PY
TOKEN="$(python3 -c "import json;print(json.load(open('config.json',encoding='utf-8-sig'))['settings']['api_token'])")"
PORT="$(python3 -c "import json;print(json.load(open('config.json',encoding='utf-8-sig'))['settings'].get('port',8765))")"

echo "==> 4/6 設成系統服務"
sudo tee /etc/systemd/system/newsmonitor.service >/dev/null <<EOF
[Unit]
Description=交易新聞監測
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/server.py --no-browser
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now newsmonitor

echo "==> 5/6 設定 HTTPS（caddy 會自動申請憑證）"
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$HOSTNAME_FOR_TLS {
	# 只把唯讀摘要轉進去。儀表板與所有會改資料的操作都不對外開放。
	@feed path /feed/*
	handle @feed {
		reverse_proxy 127.0.0.1:$PORT
	}
	handle {
		respond "not found" 404
	}
}
EOF
sudo systemctl reload caddy || sudo systemctl restart caddy

echo "==> 6/6 設定每天自動更新程式"
sudo tee /etc/systemd/system/newsmonitor-update.service >/dev/null <<EOF
[Unit]
Description=交易新聞監測：更新程式

[Service]
Type=oneshot
User=$USER
WorkingDirectory=$DIR
ExecStart=/usr/bin/git -C $DIR pull --ff-only
ExecStartPost=/usr/bin/systemctl restart newsmonitor
EOF
sudo tee /etc/systemd/system/newsmonitor-update.timer >/dev/null <<EOF
[Unit]
Description=交易新聞監測：每天更新程式

[Timer]
OnCalendar=*-*-* 19:40:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now newsmonitor-update.timer

cat <<EOF

========================================================
  裝好了。

  你的摘要網址（整串就是密碼，不要貼到公開的地方）：

  https://$HOSTNAME_FOR_TLS/feed/$TOKEN

  常用指令：
    systemctl status newsmonitor      看服務狀態
    journalctl -u newsmonitor -f      看即時記錄（Ctrl+C 離開）
    sudo systemctl restart newsmonitor  重開

  還要做一件事：到 Oracle 雲端主控台把防火牆打開
  （VCN -> Security List -> Ingress Rules，加 0.0.0.0/0 的 TCP 80 和 443）。
  另外主機本身的 iptables 也要放行，指令在 deploy/README_cloud.md 裡。
========================================================
EOF
