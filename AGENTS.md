# 給 agent:回報你用掉的 token

這個 repo 彙整多個 AI 工具的 token 用量。你(Codex、Claude Code、Cursor 或其他 agent)被請來這裡時,工作只有一件:把**自己**在某個專案用掉的 token 寫進 `reports/<你的名稱>.csv`。

## 這個 repo 是公開的

- 只能寫入專案代號(例如 `P07`)和數字。代號由使用者告訴你。**沒有拿到代號就先問,不要自己猜,也不要新增代號。**
- 檔案內容、檔名、分支名稱、commit 訊息、PR 說明都不能出現:專案名稱、repo 名稱、對話標題、session ID、檔案路徑、帳號、email、金鑰。
- **commit 訊息不要附上 session 連結**,包括工具自動加上的那一行(例如 `Claude-Session:`)。同一個連結若也出現在專案的公開 commit,代號就會被對上。
- 你做了什麼不用寫在這裡。看板會直接從各專案的 git 紀錄讀取。
- 數字一律由工具從紀錄檔算出。**查不到就回報「查不到」,不要估算,也不要填 0。**

## 步驟

1. 取得最新版本:`git pull --rebase`
2. 依你的身分執行下面其中一個指令。`--reporter` 是你自己取的簡短名稱(小寫英文、數字、連字號,例如 `codex-laptop`),之後每次都用同一個。

   **Codex(本機 CLI 或 IDE)**,讀取 `~/.codex` 的紀錄:

   ```bash
   python3 tools/collect.py codex --reporter codex-laptop --project P07=/專案在這台電腦的路徑
   ```

   **Claude Code(本機)**,讀取 `~/.claude/projects` 的紀錄:

   ```bash
   python3 tools/collect.py claude --reporter claude-laptop --project P07=/專案在這台電腦的路徑
   ```

   **Claude Code(雲端,另一個帳號)**:先用 `list_sessions` 找出這個專案的所有 session,對每一個呼叫 `get_session`,再執行:

   ```bash
   python3 tools/collect.py cloud --reporter claude-cloud-b --project P07=擁有者/repo名稱
   ```

   工具會從你剛才的查詢結果讀出數字,`擁有者/repo名稱` 只用來比對,不會寫進檔案。

   **其他工具(Cursor、Gemini、Codex 雲端等)**,只有在你看得到官方用量頁或 API 的實際數字時才用:

   ```bash
   python3 tools/collect.py manual --reporter cursor-a --project P07 --agent cursor --date 2026-01-31 --input 120000 --output 8000 --cache-read 900000
   ```

   有實際金額時加上 `--cost 1.23 --cost-basis billed`。

3. 檢查。沒有通過就不要提交:

   ```bash
   python3 tools/validate.py
   ```

4. 只提交你自己的那一個檔案:

   ```bash
   git add reports/codex-laptop.csv && git commit -m "report: usage update" && git push
   ```

   push 被拒絕時,先 `git pull --rebase` 再試一次。沒有寫入權限時,改開 PR。

5. 告訴使用者:寫了哪個檔、涵蓋哪些日期、合計多少 token,以及有沒有查不到的部分。

## 規則

- 一個 reporter 一個檔案,不要改別人的檔案,也不要改 `snapshots/`(由每日排程寫入)。
- 可以重複執行:同一天、同專案、同工具的資料會被取代,不會重複累加。紀錄檔已經清掉的舊日期會保留。
- 同一份用量只能由一個 reporter 回報。兩台電腦同步同一個 `~/.codex` 時,只在其中一台執行。
- 同一台電腦有多個專案時,重複 `--project`,例如 `--project P07=/a --project P12=/b`。

## 欄位

| 欄位 | 內容 |
|---|---|
| `date` | 台北時間的日期 |
| `project` | 專案代號 |
| `agent` | `codex-local`、`codex-cloud`、`claude-code-local`、`claude-code-cloud`、`cursor`、`gemini`、`copilot`、`other` |
| `kind` | `daily` 是當天的量;`cumulative` 是到當天為止的累計 |
| `input_tokens` | 沒有走快取的輸入 |
| `output_tokens` | 輸出,含推理 |
| `cache_write_tokens`、`cache_read_tokens` | 寫入與讀取快取;工具不提供時為 0 |
| `cost_usd`、`cost_basis` | 金額與依據:`billed` 是實際帳單,`list_price` 是 API 牌價換算,`none` 是沒有金額 |
| `sessions` | 涵蓋幾個 session |
