# line-cli-skills：LINE 與媒體附件的 Claude Code skills

[English](README.md) | 繁體中文（台灣） | [日本語](README.ja.md) | [ภาษาไทย](README.th.md)

[![CI](https://github.com/Sung-tsan/line-cli-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/Sung-tsan/line-cli-skills/actions/workflows/ci.yml)

讓 Claude Code 操作**個人 LINE 帳號**，並處理你收到的媒體附件的 skills。

這是 Tim Liu 的 [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills)（以 v0.4.0 為基礎）的**修改版 fork**，透過另一個程式 [kongesque/line-cli](https://github.com/kongesque/line-cli) 與 LINE 連線。本 fork 獨立維護，差異見[這個 fork 多了什麼](#這個-fork-多了什麼)。

版本：**line-cli 0.4.0+sung.4、media-digest 0.4.0（早期軟體）**。讀取、同步與發送已在 macOS 上用真實帳號使用過；有些部分只用模擬的 `line` 測試過。詳見[狀態](#狀態)。

<a id="disclaimer"></a>

## 免責聲明

- **非官方專案。** 與 LINE Corporation／LY Corporation 沒有任何關係，也未獲其認可或贊助。「LINE」是其所有人的商標，本專案僅用來描述軟體所操作的對象。
- 本專案依賴**非官方**的 [kongesque/line-cli](https://github.com/kongesque/line-cli) 用戶端，它在官方 App 之外與 LINE 連線。**使用它可能導致你的 LINE 帳號被停權。** 風險自負，建議使用一個即使損失也能承受的帳號。
- 存檔的聊天紀錄是**私人對話**。請把存檔放在本 repo 之外，**絕對不要 commit 或公開**。

## 這個 fork 多了什麼

與 [timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills) v0.4.0 相比：

- **會影響到別人的動作，執行前都先預覽。** 技能的發送指令第一次執行不會送出，只會給你預覽（聊天室、確切文字；傳檔案時還有路徑與 SHA-256）和一組核准碼。要有這組核准碼才能送出；它只能用一次，24 小時後失效，文字或檔案一改就不能用。回應表情、收回、已讀、群組邀請與封鎖也一樣：先讓你看到聊天室和那則訊息（或那個人）。這能防出錯，擋不住不理會技能、直接呼叫 `line` 的助理。
- **送出檔案前先檢查。** 私鑰、檔名像金鑰或密碼檔的檔案、隱藏檔、符號連結，以及聊天存檔裡的任何檔案都會拒絕。一般檔案裡夾帶的機密不會被偵測到。你也可以限定只能從哪些資料夾傳檔。
- **附件不會無聲消失。** 沒存到的附件都會記錄原因。只要 LINE 還保留，之後的同步會再試，每次有數量上限。有些永遠抓不到，例如超過 20 MiB 的檔案。
- **把存檔搬到新的聊天室 ID。** 從 Chrome 版 LINE 的登入換到新的登入方式時，聊天室 ID 會改變。`migrate_archive.py` 先給你預覽，你同意後才把配對得到的舊資料夾接回去。
- **選用的 macOS 每日同步。** [`tools/daily-sync/`](tools/daily-sync/README.md) 每天同步一次你已經存檔的聊天室，新出現的聊天室只列出名稱與 ID，不讀訊息。全程唯讀，不屬於外掛，需要自行設定（說明與輸出為繁體中文）。

完整清單見[變更紀錄](CHANGELOG.md)中帶 `+sung` 的版本。

## 本 repo 的內容

兩個彼此獨立的 Claude Code plugin：

- **line-cli** - 透過 [kongesque/line-cli](https://github.com/kongesque/line-cli) 用戶端，讀取與搜尋你的**個人 LINE** 聊天室、群組與聯絡人、下載附件，並且（每次都需明確確認）發送、回應表情或收回訊息。
  - 以白話文引導首次設定：你同意後會替你安裝 `line`（固定版本、以檢查碼驗證、不需系統管理員權限），接著帶你完成登入。
  - 設計上力求安全：Claude 會先顯示聊天室、確切文字與動作，等你說「好」才執行。寫入操作永遠不會自動重試。發送預設要求端對端加密：聊天室沒有的話，除非你明確同意不加密發送，否則不會送出。傳訊息給單一聊天室前會先給你預覽（聊天室、確切文字、隱藏字元，或檔案的路徑與 SHA-256），你的「好」只對這份預覽有效、只能送一次，而且預覽 24 小時後就失效：內容改了、要再送一次或預覽過期，都得重新同意。這能防出錯，擋不住不照指示做事的助理。
  - 聊天室名稱會解析為 ID；若名稱有歧義，或查詢沒能完整完成，會交由你決定，絕不猜測。
  - 本機存檔：`sync.py` 會把每個聊天室的訊息（一份 `.jsonl` 紀錄加上一份易讀的 `.md`）存到你電腦上的資料夾，並立即下載新附件，讓 Claude 能告訴你有哪些新訊息。先前同步時沒存到的附件，只要 LINE 還保留（PDF 等檔案大約 7 天，照片與影片大約 14 天），之後的同步會補抓；每次同步補抓的數量有上限，結果會說明還剩幾個。同步會往前翻頁讀取 LINE 仍提供的歷史，直到接上你已有的存檔，所以兩次同步之間漏掉的訊息會自動補齊，歷史紀錄也從你開始同步的那天起持續保留；第一次同步預設只讀最新 100 則，加上 `--backfill` 才會讀更早的歷史。重新登入後 LINE 的 ID 改變時，已存下的傳訊者名字與「Me」仍會正確顯示。聊天室 ID 也會變：`migrate_archive.py` 會把既有資料夾改接到新 ID（先預覽，你同意後才執行），並說明哪些配對無法證實、哪段期間的訊息缺漏。
  - 誰回覆、誰按了表情：`thread.py` 列出某則已存檔訊息的回覆與表情回應；`emoji.py` 為同步時（每種表情只存一次、各聊天室共用）快取的 LINE 表情圖保存簡短標籤。
  - 群發、即時存檔與 VIP 通知：`broadcast.py` 把同一則訊息傳給多個聊天室（先試跑、你說「好」才送出、遇到第一個失敗就停、絕不重試）；`watch.py` 在背景為你選定的聊天室即時存檔（其他聊天室一律忽略）、漏掉事件後補同步，並對 VIP 聊天室的新訊息顯示 Windows 通知；只有同步在接上存檔前就停下時（例如達到頁數上限），才會回報 `gap`；調高 `--max-pages` 再同步一次即可補上。群發附檔會先檢查（金鑰、隱藏檔、連結與存檔一律拒絕），但擋不住本來就能在你電腦下指令的人：同意之前請看清楚檔案路徑。
- **media-digest** - 把影片與音訊轉成關鍵影格，加上附時間戳的逐字稿，供 Claude 閱讀。適用於任何本機檔案，不限 LINE。
  - 影片：以場景偵測擷取關鍵影格（附時間戳），並產生逐字稿，合併成一份 `digest.md` 時間軸。
  - 音訊與語音訊息：附時間戳的逐字稿。
  - 可替換的語音轉文字引擎：本機的 `faster-whisper` 與 `whisper.cpp`、任何 OpenAI 相容服務（OpenAI、Groq、vLLM、Speaches），或你自己的程式。預設優先使用本機；只有你設定了雲端服務才會使用雲端。
- 圖片與 PDF 不需要額外處理，Claude 可以直接讀取。

`line-cli` 不依賴 `media-digest`。若兩者都已安裝，Claude 會用 `media-digest` 處理 LINE 的影片與語音訊息。

### 需求

- Claude Code，以及 PATH 中可用的 Python 3.11 或更新版本（Windows、macOS 或 Linux）。
- `line-cli` plugin：需要 `line` 程式。你不必手動安裝，Claude 會主動詢問是否協助安裝。
- `media-digest` plugin（皆為選用，需要時 Claude 會提議協助安裝各項）：影片與音訊需要 `ffmpeg`；逐字稿需要 `uv` 加上一個語音轉文字引擎（預設為本機模型，約 1.6 GB 的下載）。

## 安裝

**方式 A（建議）：在 Claude Code 裡面輸入。** 開啟 Claude Code（終端機版，或 Claude 桌面版的 Code 分頁），在它的對話框一行一行輸入，每行按 Enter：

```text
/plugin marketplace add Sung-tsan/line-cli-skills
/plugin install line-cli@line-cli-skills
/plugin install media-digest@line-cli-skills
```

接著開一個新的 Claude Code 對話，外掛才會載入。

**方式 B：從終端機輸入。** 已安裝 `claude` 指令的話，開啟 PowerShell、Terminal 或 bash 執行：

```bash
claude plugin marketplace add Sung-tsan/line-cli-skills
claude plugin install line-cli@line-cli-skills
claude plugin install media-digest@line-cli-skills
```

**注意：** 以 `/` 開頭的行**不是**終端機指令。貼到 PowerShell、Terminal 或 bash 會出現「'/plugin' is not recognized」。它們只能在 Claude Code 裡面用；在終端機請用方式 B 的 `claude plugin ...`。

**方式 C：其他 AI 代理（Codex、Gemini CLI、Cursor、Copilot、OpenCode…）。** 兩個技能都採用開放的 [Agent Skills](https://agentskills.io) 格式，支援該格式的代理都能使用。在終端機執行（需要 Node.js）：

```bash
npx skills add Sung-tsan/line-cli-skills
```

- 它會找到兩個技能（`line-cli`、`media-digest`），詢問要裝給哪些代理，並安裝到 `.agents/skills/`（再連結到各代理自己的技能資料夾，Claude Code 是 `.claude/skills/`）。
- 範圍：預設只裝在**目前的專案資料夾**；加上 `-g`（`npx skills add -g Sung-tsan/line-cli-skills`）則裝給**所有專案**（`~/.agents/skills/`）。
- 之後用 `npx skills update` 更新。
- **同一台電腦不要用兩種方式安裝同一個技能。** 若已用方式 A 或 B，又用方式 C，Claude Code 會看到兩個 `line-cli` 技能。請擇一；要換方式，先移除另一種（`claude plugin uninstall line-cli@line-cli-skills`，或 `npx skills remove line-cli`）。

**已經裝了原版？** 兩者的 marketplace 名稱都是 `line-cli-skills`，只能擇一。請先移除原版（會一併解除安裝它的外掛，不影響你的 LINE 登入與存檔），再加入本 fork：

```bash
claude plugin marketplace remove line-cli-skills
claude plugin marketplace add Sung-tsan/line-cli-skills
claude plugin install line-cli@line-cli-skills
claude plugin install media-digest@line-cli-skills
```

### 快速上手

1. 在 Claude Code 中可以這樣說，例如：「幫我看一下 LINE 群組 Family 有沒有新訊息。」
2. 第一次使用時，Claude 會檢查 `line` 是否存在，用白話說明它將安裝什麼，並請你同意。接著會請你登入：會開啟一個新的終端機視窗，讓你用手機掃描 QR Code。**登入會在你的 LINE 帳號新增一台額外的 Android 裝置，並可能讓同類型的另一個 LINE 登入（例如另一台電腦上的 line-cli）登出；手機與 Chrome 版 LINE 不受影響。**
3. 之後照常提問即可：讀取聊天室、查找聯絡人、「Anna 傳的那支影片在講什麼？」（需要 `media-digest`），或「回覆 Anna 說 OK」。任何發送、回應表情或收回訊息的動作，每次都會先與你確認。

詳細說明、設定與疑難排解，請見[使用指南](docs/GUIDE.zh-TW.md)。

## 狀態

**這是早期軟體。** 目前版本是 line-cli 0.4.0+sung.4 與 media-digest 0.4.0。各部分的測試程度如下：

- **已在 Windows 實測**（真實 LINE 帳號，由原專案以較早的 `line` 版本測試）：引導式安裝、登入、聊天室名稱解析、同步與存檔、附件下載、群組名稱。
- **已在 macOS 實測**（真實 LINE 帳號，由本 fork 以 line-cli v0.9.2 測試）：QR Code 登入、聊天室名稱解析、同步與存檔、附件下載、每日同步，以及兩段式發送。發送實際用過文字與檔案各一則，LINE 都已收下，且為端對端加密。引導式安裝沒有在 macOS 上試過。
- **Linux：** 只有自動測試，尚未用真實帳號試過。自動測試設定在 Ubuntu、macOS 與 Windows 上執行（最新結果見頁首的標章）；測試使用模擬的 `line`，不會連到 LINE。
- **發送可正常使用**（已在 Windows、line-cli v0.4.0 實測：文字訊息成功送達一對一聊天室，並為端對端加密；v0.5.0 也已在群組實測，包含 @提及、@All 與回覆較舊的訊息；v0.9.0 也實測了傳文字到群組）。只有對方的 Letter Sealing 金鑰是舊版時才會失敗（LINE 以 TalkException 86 拒絕，上游不會降版重試；v0.9.0 起已在上游修正這個問題，但尚未用這類對象重新測試；目前固定的版本是 v0.9.2）。此時訊息不會送出，Claude 會明確告訴你「沒有送出」，請改用 LINE App 傳送。回應表情與收回已實作（每次都需確認），尚未實測。從 v0.5.0 起，若 LINE 回報聊天室沒有端對端加密，`line` 會自動改走 HTTPS/TLS（沒有端對端加密，LINE 讀得到內容）；本技能預設擋下這種情況（`--require-e2ee`）：發送會以 `encryption_required` 失敗、什麼都不會送出，只有你明確同意，Claude 才會在沒有端對端加密下發送。圖片預設以檔案傳送；只有你要求直接顯示在聊天室時才用 `--image`：一樣要你確認，對方收到的是重新編碼的版本（較小的 JPEG、移除中繼資料），且尚未實測。
- **只用模擬的 `line` 測試過：** 把存檔搬到新的聊天室 ID（真實存檔上只跑過預覽）、補抓先前同步沒存到的附件，拒絕不該送出的檔案，以及回應表情、收回、已讀、邀請與封鎖的預覽。
- **media-digest：** 關鍵影格擷取是用 ffmpeg 產生的合成媒體測試的，尚未用真實錄影測試。語音轉文字轉接器（faster-whisper、whisper.cpp、OpenAI 相容服務、自訂指令）**尚未**對真實的引擎或服務執行過；它們的單元測試只使用模擬（fake）物件。
- **Evals：** 7 個 plugin eval（[docs/EVALS.md](docs/EVALS.md)）在 v0.1.0 時各執行過一次（每個案例跑 3 次），7 個全數通過；之後沒有再跑過。它們檢查的是 skill 的觸發與寫入前先詢問的行為，並不涉及 LINE 本身。
- **已知限制：** 上游 `chats --search` 失敗時，名稱搜尋只涵蓋活躍聊天室（使用指南的疑難排解表另有兩項相關修正）。
- **@提及：** 可以真正提及對方：Claude 會用 `line members` 查出成員並組出提及（群組也支援 @All）；只輸入純文字的「@名字」仍不會通知任何人。
- **已知限制：** 一次只能一台裝置。LINE 會把 line-cli 的登入顯示為一台額外的 Android 裝置，並可能登出同類型的另一個登入，所以在第二台電腦用 line-cli 登入，第一台可能會被登出（之後會出現「LINE session was invalidated or replaced by another client」）。Claude 重新登入前會先詢問你，因為那可能讓另一台裝置登出。用 line-cli v0.8.0 或更早版本存下的登入仍是 Chrome 版 LINE，LINE 會在 2027-01-26 終止它；`setup.py --doctor` 會標示出來，要切換就得先 `line logout` 再重新登入（Claude 會先詢問）。

詳見[使用指南](docs/GUIDE.zh-TW.md)與[變更紀錄](CHANGELOG.md)。

## 致謝

- **Tim Liu**，[timliudev/line-cli-skills](https://github.com/timliudev/line-cli-skills) 的作者。兩個外掛、存檔格式與四種語言的文件都源自該專案。
- **Kongesque**，[kongesque/line-cli](https://github.com/kongesque/line-cli)（MIT 授權）的作者，實際與 LINE 連線的是這個程式。本 repo 不包含它的程式碼；`line` 需由你自行安裝。

**意見回報：** 遇到問題或有建議，請開 [Issue](https://github.com/Sung-tsan/line-cli-skills/issues)。也歡迎以 [pull request](https://github.com/Sung-tsan/line-cli-skills/pulls) 提交修正，請見 [CONTRIBUTING.md](CONTRIBUTING.md)。除非原版也有同樣的問題，否則請不要向原作者回報本 fork 的問題。公開回報時，請勿貼上聊天內容、帳號名稱或 ID。

## 授權

MIT，沿用原專案的授權與著作權聲明，詳見 [LICENSE](LICENSE)。
