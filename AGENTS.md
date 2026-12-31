# 給 agent:回報你用掉的 token

這個 repo 彙整多個 AI 工具的 token 用量。你(Codex、Claude Code、Cursor 或其他 agent)被請來這裡時，工作只有一件：把這台電腦或這個帳號用掉的 token 寫進 `reports/`。

你不需要知道專案代號，也不用問使用者有哪些專案。工具會從紀錄檔找出每一筆用量屬於哪個 repo，再用使用者給的對應金鑰換成一串編號。

## 這個 repo 是公開的

- 檔案內容、檔名、分支名稱、commit 訊息、PR 說明都不能出現：專案名稱、repo 名稱、對話標題、session ID、檔案路徑、帳號、email，以及**對應金鑰**。
- 工具會在畫面上列出專案名稱和資料夾，那是給使用者看的，不要貼進檔案或 commit。
- **commit 訊息不要附上 session 連結**，包括工具自動加上的那一行(例如 `Claude-Session:`)。
- 數字一律由工具從紀錄檔算出。**查不到就回報「查不到」，不要估算，也不要填 0。**

## 步驟

1. 取得最新版本：`git pull --rebase`
2. 執行。`<金鑰>` 在使用者給你的訊息裡，沒有就先問：

   ```bash
   python3 tools/collect.py --key <金鑰>
   ```

   | 你在哪裡 | 工具讀什麼 | 你要先做的事 |
   |---|---|---|
   | 使用者的電腦 | 這台電腦上所有 Codex(`~/.codex`)和 Claude Code(`~/.claude`)的紀錄 | 無。同一台電腦由任何一個 agent 執行一次就夠 |
   | Claude Code 雲端 | 這個帳號所有雲端 session 的用量 | 先呼叫 `list_sessions` 讀完所有頁，再對每個 session 呼叫 `get_session` |
   | 其他(Codex 雲端、Cursor、Gemini 等) | 沒有可讀的紀錄 | 看下面「沒有紀錄檔的工具」 |

3. 看畫面最後的「Counted as (no repository)」。那些資料夾已經搬走、刪除或沒有 git remote。你確定它屬於哪個專案時，加上 `--map` 再跑一次；不確定就保留原樣，並告訴使用者：

   ```bash
   python3 tools/collect.py --key <金鑰> --map "/舊資料夾=擁有者/repo名稱"
   ```

4. 檢查。沒有通過就不要提交：

   ```bash
   python3 tools/validate.py
   ```

5. 只提交工具剛才寫的那一個檔案，檔名在畫面最後一行：

   ```bash
   git add reports/檔名.csv && git commit -m "report: usage update" && git push
   ```

   push 被拒絕時，先 `git pull --rebase` 再試一次。沒有寫入權限時，改開 PR。

6. 告訴使用者：涵蓋哪些專案和日期、各用了多少 token，以及哪些查不到。

## 每天自動回報(只限 Claude Code 雲端)

雲端只查得到每個 session 的累計值，所以每天回報一次，相減之後才有每天的用量。**使用者的訊息有要求時才建立排程**，而且要先成功回報過一次。

1. 用 `list_triggers` 確認還沒有名為「每日 token 回報」的排程。已經有就不要再建。
2. 用 `create_trigger` 建立，綁定目前這個對話，名稱「每日 token 回報」，時間 `CRON_TZ=Asia/Taipei 41 4 * * *`。這個時間要早於 05:17 的彙整，不要改晚。
3. 排程內容寫：`git pull --rebase`；`list_sessions` 讀完所有頁，每個 session 各呼叫一次 `get_session`；執行上面步驟 2、4、5；不改其他檔案、不開新 session；有任何一步失敗就告訴使用者是哪一步，不要補造數字。金鑰可以寫在排程內容裡，那裡只有使用者看得到。
4. 告訴使用者排程名稱和下次執行時間。

## 沒有紀錄檔的工具

只有在你看得到官方用量頁或 API 的實際數字時才用。看不到就回報「查不到」：

```bash
python3 tools/collect.py manual --key <金鑰> --repo 擁有者/repo名稱 --agent cursor --date 2026-01-31 --input 120000 --output 8000 --cache-read 900000
```

有實際金額時加上 `--cost 1.23 --cost-basis billed`。

## 規則

- 檔名由工具決定，同一台電腦或同一個帳號每次都相同。不要改別人的檔案，也不要改 `snapshots/`(由每日排程寫入)。
- 可以重複執行：同一天的資料會被取代，不會重複累加。工具自己刪掉的舊紀錄，先前回報過的數字會保留。
- 工具說「already in …」時，代表同一份紀錄已經用另一個檔名回報過，照畫面上的指令執行。
- 工具說「already recorded by the daily snapshot」時，代表這個帳號已由每日排程記錄，不用回報。

## 欄位

| 欄位 | 內容 |
|---|---|
| `date` | 台北時間的日期；`claude-code-cloud` 的一天算到隔天早上 6 點 |
| `project` | `X` 開頭的編號，由對應金鑰算出；沒有金鑰無法知道是哪個專案 |
| `agent` | `codex-local`、`codex-cloud`、`claude-code-local`、`claude-code-cloud`、`cursor`、`gemini`、`copilot`、`other` |
| `kind` | `daily` 是當天的量；`cumulative` 是到當天為止的累計 |
| `input_tokens` | 沒有走快取的輸入 |
| `output_tokens` | 輸出，含推理 |
| `cache_write_tokens`、`cache_read_tokens` | 寫入與讀取快取；工具不提供時為 0 |
| `cost_usd`、`cost_basis` | 金額與依據：`billed` 是實際帳單，`list_price` 是 API 牌價換算，`none` 是沒有金額 |
| `sessions` | 涵蓋幾個 session |
