# 拓元票券監測器

監測 tixcraft 區域頁上指定票種的剩餘數量，在「售完 → 有票」或「剩餘數增加」時發出通知。

**只做監測與通知，不會自動購買、不會破解驗證碼。**

> 這個資料夾已經完成安裝（Python 虛擬環境與套件都在 `.venv`），
> 可以直接雙擊 **`run.bat`** 開始。若之後換電腦，再照下面的安裝步驟做一次。

---

## 快速開始

### 1. 啟動監測

雙擊 `run.bat`。

第一次啟動時會開啟一個 Edge 視窗，並停在「購票驗證」頁。請在那個視窗輸入**大港人購票專屬 CODE** 並送出。程式偵測到驗證完成後會自動開始監測，之後每隔約 10 秒檢查一次。

> - 監測期間請不要關閉那個 Edge 視窗。
> - 如果畫面出現英文的「Let's Get Your Identity Verified」，那只是網站的例行檢查，請在同一個視窗完成它，程式會自動繼續。
> - 程式使用獨立的 Edge 設定檔（`browser-profile/`），不會動到你平常的瀏覽器。若頁面要求登入，請在監測視窗登入一次即可。
> - 程式停止後才能關閉該視窗。

### 2. 確認抓得到票種

如果一直沒通知，先雙擊 `list.bat`。若它說需要 CODE，改成在專案資料夾執行：

```powershell
.venv\Scripts\python.exe monitor.py list --wait
```

它會列出頁面上所有分類與區域，確認 `config.yaml` 的 `match` 和實際文字一致。

### 3. 測試通知

```powershell
.venv\Scripts\python.exe monitor.py test-notify
```

應該會跳出 Windows 通知並有聲音。

---

## 安裝（換電腦時才需要）

雙擊 `setup.bat`。

如果電腦沒有 Python，先在 PowerShell 執行：

```powershell
winget install -e --id Python.Python.3.12
```

安裝完關掉終端機，再雙擊 `setup.bat`。

---

## 設定

打開 `config.yaml`：

```yaml
event_name: "2027 大港開唱"
url: "https://tixcraft.com/ticket/area/27_megaport/24352"

interval_seconds: 10
jitter_seconds: 3

targets:
  - name: "雙日聯票"
    match: "雙日聯票"
  - name: "船鳴套票"
    match: "船鳴套票"
```

- `url`：要監測的區域頁。之後想改監測一般預售，换成 `.../27_megaport/24353` 即可。
- `match`：列文字包含這個字串就算命中。名稱有前綴（例如「大港人雙日聯票」）也可以只填「雙日聯票」。
  如果頁面把票種放在「分類標題」（例如 `雙日聯票 $4,600`），程式會自動把該分類底下所有區域的剩餘數加總。
- `interval_seconds`：建議 10 秒以上，不要調太低。
- `notify_on_start`：啟動時若已經有票，是否先通知一次。

### 通知方式

| 方式 | 設定 |
|---|---|
| Windows 桌面通知 + 聲音 | 預設開啟，不用設定 |
| Telegram | `notify.telegram.enabled: true`，填 `chat_id`，並在 `.env` 填 `TELEGRAM_BOT_TOKEN` |
| ntfy 手機推播 | `notify.ntfy.enabled: true`，填 `topic`（手機安裝 ntfy App 並訂閱同一個 topic） |
| Discord 頻道 | `notify.discord.enabled: true`，並在 `.env` 填 `DISCORD_WEBHOOK_URL` |

#### Telegram 取得方式

1. 在 Telegram 搜尋 `@BotFather`，執行 `/newbot`，取得 Bot Token。
2. 把 Token 填到 `.env` 的 `TELEGRAM_BOT_TOKEN=`。
3. 跟你的 bot 隨便說一句話。
4. 開啟 `https://api.telegram.org/bot<你的TOKEN>/getUpdates`，找到 `"chat":{"id":...}`。
5. 把 id 填到 `config.yaml` 的 `notify.telegram.chat_id`，並把 `enabled` 改成 `true`。

#### ntfy 取得方式

1. 手機安裝 **ntfy** App。
2. 訂閱一個只有你知道的 topic，例如 `tixcraft-sce-7f3a9c`。
3. 在 `config.yaml` 填入同樣的 topic，`enabled: true`。
4. 可以先執行 `python monitor.py test-notify` 測試。

#### Discord 取得方式

1. 在 Discord 打開你要收通知的伺服器 → 伺服器設定 → **整合** → **Webhook** → **新 Webhook**。
2. 選擇要發到哪個頻道，複製 **Webhook URL**（長得像 `https://discord.com/api/webhooks/…`）。
3. 把網址貼到 `.env` 的 `DISCORD_WEBHOOK_URL=`。
4. 打開 `config.yaml`，把 `notify.discord.enabled` 改成 `true`。
5. 想 tag 人時，在 `mention` 填入 `<@使用者ID>` 或 `<@&身分組ID>`；留空就不 tag。
6. 執行 `.venv\Scripts\python.exe monitor.py test-notify` 測試。

> Webhook URL 等於這個頻道的發言權限，不要貼到公開場合。它只存在你電腦的 `.env`。

---

## 指令

```powershell
.venv\Scripts\python.exe monitor.py watch          # 開始監測
.venv\Scripts\python.exe monitor.py watch --once   # 只檢查一次
.venv\Scripts\python.exe monitor.py list           # 列出目前頁面所有區域
.venv\Scripts\python.exe monitor.py list --wait    # 需要驗證時等待手動輸入
.venv\Scripts\python.exe monitor.py login          # 只開瀏覽器完成驗證
.venv\Scripts\python.exe monitor.py test-notify    # 測試通知
```

> 也可以直接雙擊對應的 `.bat`。

---

## 檔案說明

```
monitor.py          主程式
config.yaml         設定
.env                選填：CODE、Telegram Token（不要外流）
state.json          上次狀態（自動產生）
browser-profile/    瀏覽器登入狀態（自動產生）
logs/monitor.log    執行紀錄
logs/dump-*.html    抓取失敗時的除錯檔
```

---

## 常見問題

**Q：一直顯示「需要購票驗證」**
請在監測用的 Edge 視窗完成驗證。若視窗已被關掉，重新啟動 `run.bat`。

**Q：list 顯示「找不到符合的列」**
執行 `list.bat` 看實際列文字，把 `config.yaml` 的 `match` 改成頁面上真正的名稱。

**Q：Windows 沒有跳出通知**
到「設定 → 系統 → 通知」確認 Python / 應用程式通知沒有被關閉。也可以先執行 `test-notify`。

**Q：可以背景執行嗎？**
可以，但**不要用 headless**。網站在無頭瀏覽器下容易擋。可以把 Edge 視窗最小化，程式仍會運作。

**Q：電腦關機或休眠會怎樣？**
監測會停止。請確認電源設定不要休眠；重新啟動後要重新驗證。

---

## 注意

- 這是低頻率的個人監測工具。請勿改成大量掃票、多帳號或轉售用途。
- 自動化存取可能受平台會員條款限制，帳號風險請自行評估。
- 搶票成功與否取決於很多因素，本工具只負責「盡快通知你」。
