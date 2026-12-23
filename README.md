# token_analyzer

每天記錄一次 AI coding 工具的 token 用量，供查核用。

這個 repo 是公開的，所以只有代號和數字。專案名稱、對話標題、工作明細和代號對照表都在擁有者的私人看板。

| 位置 | 內容 | 由誰寫入 |
|---|---|---|
| `snapshots/日期.csv` | 當天每個 Claude Code session 的累計用量 | 每日排程 |
| `reports/名稱.csv` | 其他工具或帳號自行回報的用量 | 各 agent，見 [AGENTS.md](AGENTS.md) |
| `tools/` | 收集、快照與檢查工具，只需要 Python 3 | |

## 看數字前先知道

- 快照是**累計值**。某一天用了多少，要用兩天相減。
- `cost_usd` 是用 API 牌價換算的等值金額，**不是訂閱方案的帳單**。
- `unavailable` 代表查不到，不代表 0。
- `reports/` 的專案編號(`X` 開頭)是用一把私人金鑰算出來的，和 `snapshots/` 的代號不同。兩者的對照只在擁有者的私人看板。
- 這裡做的是去識別化，不是匿名化：有人若同時看得到專案本身的活動時間，仍可能推測出代號對應哪個專案。

## 檢查

```bash
python3 tools/validate.py
```

```bash
python3 -m unittest discover -s tests
```
