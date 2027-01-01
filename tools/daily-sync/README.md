# daily-sync：每天自動同步 LINE 存檔（macOS）

*A macOS launchd job that syncs every chat already in the local archive once a day, and lists chats
that are new to the account without reading or storing them. Read-only. Output is in Traditional Chinese.*

LINE 的訊息大約只留 14 天，PDF、Word 這類檔案大約 7 天（實測，不是 LINE 的承諾）。這支程式每天跑一次
技能的 `sync.py`，免得太久沒同步就拿不到。

## 它會做什麼

- 同步存檔裡**已經有資料夾**的聊天室，不會自己多存別的。
- 比對聊天室清單，新出現的群組或人只記名稱與 ID，跳一次 macOS 通知。LINE 的資料分不出官方帳號與
  真人，所以新加的官方帳號也會列出來。
- 訊息中間有缺口就往回補，補到為止；附件沒抓完，同一天的下一個時間再試。
- 登入失效馬上通知；其他問題持續約一天、至少遇到 3 次才通知。
- 全程唯讀：不送訊息、不標已讀、不登入、不登出。紀錄檔不含聊天室名稱。

## 安裝

需要 macOS、Python 3.11 以上、已登入的 `line`，而且存檔裡至少有一個聊天室。

1. 把 `com.example.line-daily-sync.plist` 複製到 `~/Library/LaunchAgents/`，將 `REPO_DIR` 換成這個 repo 的
   完整路徑（launchd 不認得 `~`）。Python 不在 `/opt/homebrew/bin/python3` 的話也要改。
2. 載入並立刻跑一次：

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.line-daily-sync.plist
   launchctl kickstart gui/$(id -u)/com.example.line-daily-sync
   ```

3. 看結果：`python3 tools/daily-sync/line_daily_sync.py status`。第一次執行只記下現有的聊天室當基準，
   之後多出來的才算新的。

範本設了三個時間（12:15、15:45、21:45）。當天成功過，後面的就直接結束。

停用：`launchctl bootout gui/$(id -u)/com.example.line-daily-sync`，再刪掉那個 plist。

## 日常使用

| 要做的事 | 指令 |
|---|---|
| 上次執行的結果 | `line_daily_sync.py status` |
| 還沒存檔的新聊天室 | `line_daily_sync.py new` |
| 現在就跑一次 | `line_daily_sync.py run --force` |
| 開始存某個聊天室 | `sync.py <ID> --backfill`，之後每天自動跟著更新 |

通知沒有跳出來時，到「系統設定 → 通知」看「工序指令編寫程式」（Script Editor）有沒有開。沒看到通知也
不會漏，`new` 和 `status` 都查得到。

## 設定與檔案

都在 `~/Library/Application Support/line-skill/daily-sync/`，只留在本機，**不要放進 git**：
`new-chats.json` 有聊天室名稱。

要避開的時段（只看平日，例如別的程式也在用同一個 LINE 登入時）寫在 `config.json`，沒有這個檔就不避開：

```json
{"avoid": [["08:45", "10:15"], ["12:45", "14:15"]]}
```

存檔位置固定用 macOS 的預設位置；`config.toml` 改過 `archive_root` 的話，這支程式不適用。
