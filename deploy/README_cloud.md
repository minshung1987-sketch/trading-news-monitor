# 放到雲端主機 24 小時執行（Oracle Cloud 免費方案）

目的：電腦關機後新聞監測照常抓，而且你的其他 Claude 對話可以直接讀到篩選後的新聞。

做完以後你會拿到一個網址，長這樣：

```
https://140-238-1-2.sslip.io/feed/一長串隨機字元
```

打開是純文字的新聞摘要。**整串網址就是密碼**，給誰就等於讓誰看到你的新聞和關注清單，不要貼到公開的地方。

---

## 先知道三件事

1. **開 Oracle 帳號要你本人來。** 要外幣實體信用卡驗證（會扣一筆約 1 美元再退還），這是帳號申請，我不會也不該代做。
2. **有些來源可能在雲端變差。** 機房在東京或新加坡，IP 是資料中心的，Google 新聞那條本來就常被擋（429），公開資訊觀測站從國外連也可能變慢。裝好以後用下面的「來源狀態」網址確認，壞掉的再告訴我。
3. **Oracle 免費機器閒置太久可能被回收。** 這個程式一直在抓新聞，CPU 不會完全閒置，風險不高，但這是 Oracle 的政策，不是我能保證的。

---

## 步驟一：開 Oracle Cloud 帳號與主機

1. 到 <https://signup.oraclecloud.com/> 註冊。
2. **區域（Home Region）選東京（Japan East (Tokyo)）**，離台灣最近。這個一旦選定不能改。
3. 進主控台後：Compute → Instances → Create instance。
   - Image：**Ubuntu 24.04**（不要用預設的 Oracle Linux，底下的指令是照 Ubuntu 寫的）
   - Shape：選 **Ampere（ARM）**，配到 1 OCPU／6 GB 就夠了。如果 ARM 一直顯示容量不足，改用 **VM.Standard.E2.1.Micro**（AMD，1 GB 記憶體）也跑得動。
   - 確認每一項都標著 **Always Free eligible**。
   - SSH key：選「Generate a key pair for me」，**把私鑰下載下來收好**，之後登入只能靠它。
4. 建好以後記下 **Public IP address**，底下都會用到。

## 步驟二：打開防火牆

Oracle 有兩層防火牆，兩層都要開，少一層就連不上。

**第一層（主控台）**：Networking → Virtual Cloud Networks → 你的 VCN → Security Lists → Default Security List → Add Ingress Rules，加兩條：

| Source CIDR | IP Protocol | Destination Port |
|---|---|---|
| 0.0.0.0/0 | TCP | 80 |
| 0.0.0.0/0 | TCP | 443 |

**第二層（主機裡面）**：登入主機後執行（見步驟三）：

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save
```

## 步驟三：登入主機

在你自己的 Windows 電腦開終端機（PowerShell）：

```powershell
ssh -i 私鑰檔案的路徑 ubuntu@你的公開IP
```

第一次會問 yes/no，輸入 `yes`。

## 步驟四：把你的關注清單帶上去（重要）

雲端是一台全新的機器，**沒有你的關注清單和關鍵字**，不做這步它只會用預設值。

先在你自己的電腦上，把 `config.json` 複製一份出來，**把裡面 `ai_digest` 的 `api_key` 清成空字串**（雲端用不到 AI 摘要，金鑰不要放上去）。然後在 Windows 的終端機執行：

```powershell
ssh -i 私鑰路徑 ubuntu@你的公開IP "mkdir -p ~/trading-news-monitor"
scp -i 私鑰路徑 config.json ubuntu@你的公開IP:~/trading-news-monitor/config.json
```

`news.db` 不用傳，雲端會自己重新累積。

## 步驟五：安裝

回到主機的畫面，執行：

```bash
curl -fsSL https://raw.githubusercontent.com/minshung1987-sketch/trading-news-monitor/main/deploy/setup_cloud.sh -o setup_cloud.sh
less setup_cloud.sh      # 先看一遍再跑（按 q 離開）
bash setup_cloud.sh 你的公開IP
```

跑完會印出你的摘要網址。**把它存起來。**

安裝腳本會自動做這些事：安裝程式、設成開機自動啟動、當掉自動重開、每天自動更新程式、用 Caddy 申請 HTTPS 憑證並自動換新。對外只開放 `/feed/` 這一個唯讀路徑，儀表板畫面和所有會改資料的操作都擋在外面。

## 步驟六：確認有在動

等五到十分鐘讓它抓第一輪，然後在瀏覽器打開：

```
https://你的IP換成橫線.sslip.io/feed/你的通行碼?view=sources
```

會列出每個來源是 OK 還是失敗。**把失敗的那幾條告訴我，我來調整。**

新聞摘要本身：

```
https://你的IP換成橫線.sslip.io/feed/你的通行碼
```

---

## 怎麼給其他 Claude 對話用

在那個對話裡直接說，例如：

> 讀這個網址拿我的新聞監測摘要，整理出跟台積電有關的部分：
> https://140-238-1-2.sslip.io/feed/你的通行碼?hours=12

可以加的參數：

| 參數 | 意思 | 預設 |
|---|---|---|
| `hours` | 最近幾小時 | 12（最多 336） |
| `min_imp` | 只看重要度幾以上（1～5） | 1 |
| `important=1` | 只看重要消息來源 | 關 |
| `market` | 只看某個市場，例如 `台股` | 全部 |
| `tag` | 只看某個關注標的，例如 `台積電` | 全部 |
| `limit` | 最多幾則 | 120（最多 400） |
| `format=json` | 改回傳 JSON | 純文字 |
| `view=sources` | 改看來源狀態 | — |

## 本機那一份怎麼辦

雲端跑的是「抓新聞 + 給資料」，**沒有儀表板畫面**。你自己要看畫面、按已讀、加星號、用 AI 摘要，還是開自己電腦上那一份，兩邊各自獨立，互不影響。

## 常用指令

```bash
systemctl status newsmonitor        # 看狀態
journalctl -u newsmonitor -f        # 看即時記錄（Ctrl+C 離開）
sudo systemctl restart newsmonitor  # 改完 config.json 後重開
```

改雲端的關注清單：編輯 `~/trading-news-monitor/config.json` 後重開服務，或在自己電腦改好再用上面的 `scp` 傳一次。

## 想停掉

```bash
sudo systemctl disable --now newsmonitor newsmonitor-update.timer
```

主機本身到 Oracle 主控台把 instance 刪掉就不會再有任何費用（Always Free 本來就不計費）。
