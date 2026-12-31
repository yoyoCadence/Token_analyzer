# 每日快照流程

排程每天喚醒使用者建立看板的那個對話來執行，不另外開新的 session。工具只採用上次快照之後的查詢結果，所以每次都要重新呼叫下面的查詢工具。狀態檔(代號對照表、歷史數字)是私人的，放在使用者的私人看板頁裡，不在這個 repo。

以下用 `$W` 代表 repo 以外的工作資料夾。

1. 從私人看板頁取回 `state.json`、`commits.json`、`details.json`，放到 `$W/state.json`、`$W/site/commits.json` 和 `$W/site/details.json`。取不回來就停止並回報，**不要用空的狀態檔重建**，否則代號會全部重編。
2. 呼叫 `list_sessions`(limit 100，讀完所有頁)、`list_triggers`、`resolve_project_session`。`resolve_project_session` 若回傳 session，就對它呼叫 `get_session`；沒有回傳時略過，`plan` 會從 `list_triggers` 找出目前的總管對話。
3. 找出要更新的 session，逐一呼叫 `get_session`，再執行一次確認剩下 0 個。查不到的(not found)記下來，不要重試超過一次：

   ```bash
   python3 tools/snapshot.py plan --state $W/state.json
   ```

4. 更新各專案的 commit 紀錄。讀不到的私有 repo 會沿用上次的資料：

   ```bash
   python3 tools/snapshot.py clone --state $W/state.json --repos $W/repos
   ```

5. 寫出快照和看板資料：

   ```bash
   python3 tools/snapshot.py ingest --state $W/state.json --repos $W/repos --site $W/site
   ```

6. 檢查公開檔案沒有私人名稱。沒有通過就不要 push：

   ```bash
   python3 tools/snapshot.py leakcheck --state $W/state.json
   ```

7. 只提交 `snapshots/`，訊息用 `snapshot: 日期`，push 到 `main`。
8. 把 `state.json`、`data.json`、`commits.json`、`details.json` 發布回私人看板頁。看板頁的 `index.html` 不用動。
9. 使用者另有一頁給別人看的**分享版**，只有代號和數字。產生它的資料，再發布到分享版的頁面：

   ```bash
   python3 tools/snapshot.py share --state $W/state.json --site $W/site --out $W/share
   ```

   只發布 `$W/share` 裡的 `data.json` 和 `commits.json`。這一步失敗就不要更新分享版。**`$W/state.json` 和 `$W/site` 的檔案絕對不能放到分享版**：打得開頁面的人，讀得到旁邊的所有檔案。

10. 使用者手機上的**桌面小工具**顯示最後一天的花費。產生它的資料，再發布到小工具的頁面：

    ```bash
    python3 tools/snapshot.py widget --state $W/state.json --site $W/site --out $W/widget
    ```

    只發布 `$W/widget/data.json`，不要動小工具的其他檔案。裡面有對話名稱，所以小工具的頁面必須只有使用者本人能開。快照失敗時不要更新：小工具會自己顯示數字多久沒更新。

`state.json` 裡的 `report_key` 是各 agent 回報時用的對應金鑰，用來把 `reports/` 的編號換回專案。換掉它，舊的回報就對不回來。專案改過名字時，把舊的 `擁有者/repo名稱` 加進該專案的 `aliases`。

使用者的另一個 Claude 帳號由它自己的排程在 04:41 回報到 `reports/cloud-*.csv`。`ingest` 會自動併進看板資料，不用另外處理；`state.json` 和 `snapshots/` 仍然只有這個帳號。那個帳號沒有回報時，看板會標出它的資料到哪一天。

使用者電腦上的 Claude Code 由那台電腦回報到 `reports/pc-*.csv`。使用者說過它登入的是這個帳號，所以 `ingest` 把它算進這個帳號的每日用量和月費。沒有金額的列不會併入。

排程漏跑時不要補造快照。漏掉那幾天的增加量會合併成一筆，看板會標示起訖日期。

數字由工具從工具回傳的原始紀錄讀取，session 不需要也不應該自己抄寫或修改任何數字。
