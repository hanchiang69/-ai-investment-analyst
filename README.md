# AI Investment Analyst v0.1

個人用台美股日線、台股法人及美元兌新台幣收盤資料工具。僅擷取、檢核、儲存與匯出。無券商連線、下單、策略、指標或圖形介面。

## Windows 11 快速開始

安裝 64 位元 Python 3.11 或 3.12，將專案解壓後在含有本檔的資料夾開啟 PowerShell。以下用 3.11，若已安裝 3.12，可將第一行改成 `py -3.12 -m venv .venv`。不必變更 PowerShell 執行原則。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tests
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17
.\.venv\Scripts\python.exe -m analyst.verify
```

第一個測試指令只跑隔離的模擬案例。行情指令需要網路。最後一行離線驗收最近完成的 **2026-12-17** 結果，核對六檔的預期筆數、來源、日期、台股法人合計與指定日證交所狀態、匯率、SQLite、CSV 識別欄位、JSON 與原始檔雜湊。若來源還未發布指定日，驗收會指出報告尚有待處理項目。資料齊備和美股雙來源驗證分開顯示。詳細重測步驟見 [PROGRESS.md](PROGRESS.md)。

### 免費金鑰

不填金鑰也能執行。FinMind 使用匿名額度，Twelve Data 會略過並記錄原因。欲測試美股主來源，請使用自己的免費金鑰。在專案目錄執行以下指令，將值填到本機設定檔，然後重新執行行情指令。

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

可直接設定環境變數 `FINMIND_TOKEN`、`TWELVE_DATA_API_KEY`。已存在的環境變數優先於 .env。請勿把金鑰寫在程式碼、指令參數、截圖、錯誤回報或 Git。預設資料、快取和 .env 均已忽略。自訂資料目錄請放在版控外。

### 美股交叉驗證與離線診斷

```powershell
.\.venv\Scripts\python.exe -m analyst --check-us --date 2026-12-17
.\.venv\Scripts\python.exe -m analyst --diagnose-us --date 2026-12-17
```

- `--check-us` 獨立重查 NVDA 和 VOO 的兩個來源。結果在 `data/us-checks/<UTC時間>/`，與一般報告分開，使用記憶體資料庫。缺少主來源時會保留備援資料並回傳 2。
- `--diagnose-us` 不連網，讀取 `data/runs/` 中指定日最新的一般報告與對應原始檔，檢查雜湊後僅輸出受限欄位、狀態與日期統計。舊報告也能檢查。增量查詢只顯示當次請求區間。
- 一般模式會查兩個美股來源，按交易日比對開高低收與成交量。收盤日缺少時不以其他日期代替。請分別查看「完整性」和「美股交叉驗證結果」。若已設定 Twelve Data 金鑰且雙來源驗證未通過，一般模式也會回傳 2。未設定金鑰時仍可執行單來源資料驗收。

### 日常與歷史更新

```powershell
.\.venv\Scripts\python.exe -m analyst
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17 --refresh
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17 --data-dir data\check
.\.venv\Scripts\python.exe -m analyst.verify data\check
```

- 未指定日期時，依各交易所時區選最近已結束的一般交易日。美股使用紐約時間，已考慮夏令時間及提前收盤。兩市場的預設日期可能不同。
- 指定日期時只以該日做收盤驗收。週末、未來、盤前、盤中、未上市、指定日缺報都不會用前一天價格替代。歷史檔仍可包含先前已結束的交易日。盤後只收一般時段日 K，不抓延長時段報價。
- 首次依交易日曆下載最多 250 日，009816 以兩來源查得的首個成交日 2026-02-03 為界。其他五檔的早年上市日尚未建檔，極早日期可能顯示未上市時段缺漏。主要驗收範圍是目前六檔和上述日期。
- 平時重查末兩個交易日，若有缺漏或異常，從最早問題日重查到期末。備援用自己的快取。若 Yahoo 重疊日收盤改變，重取整段避免分割口徑混雜。遇到修訂或公司行動，可用 `--refresh` 重新查詢全段。舊資料不因本次網路故障而消失，請查看擷取時間和快取警示。
- 執行結束碼 0 表示預期筆數與指定日齊備，仍須閱讀單一來源等警示。2 表示有缺漏、衝突、未能核對台股或其他待處理項目。1 表示參數或執行錯誤。PowerShell 可用 `$LASTEXITCODE` 檢查。
- 403 可能來自服務或代理，429 表示限流。請查看日誌，稍後重跑同一日期。401 請檢查金鑰。請勿停用憑證驗證。網路需可連線至 api.finmindtrade.com、www.twse.com.tw、api.twelvedata.com、www.cbc.gov.tw 及 Yahoo Finance 相關主機。
- 開啟 CSV 時請在 Excel 的「資料」→「從文字/CSV」將股票代號設為文字，保留 0050 和 009816 前導零。JSON 保留字串代號及原始精度。摘要表將價格顯示到小數第二位，匯率到第三位。

## 專案結構

```text
AI-Investment-Analyst/
├─ analyst/
│  ├─ __main__.py       命令列、日誌與匯出
│  ├─ model.py          標的、時區、日曆及檢核
│  ├─ sources.py        資料來源、重試、原始回應
│  ├─ twelve.py         Twelve Data 格式與欄位檢查
│  ├─ us.py             美股雙來源逐日核對
│  ├─ diagnose.py       離線診斷
│  ├─ pipeline.py       增量、備援、交叉核對及統計
│  ├─ store.py          SQLite 與檢視表
│  └─ verify.py         本機驗收
├─ tests/               模擬測試，使用暫存目錄和記憶體資料庫
├─ docs/                API 比較及實測紀錄
├─ requirements.txt
├─ .env.example
├─ .gitignore
├─ README.md
└─ data/                首次執行時建立，不進入 Git
   ├─ market.sqlite3
   ├─ us-checks/        獨立美股驗證輸出
   ├─ raw/              以 SHA-256 命名的原始回應本文
   ├─ yf-cache/         套件私有快取，請勿分享
   └─ runs/<UTC時間>/   每次獨立輸出
      ├─ 日K.csv、日K.json
      ├─ 法人.csv、法人.json
      ├─ 匯率.csv、匯率.json
      ├─ 品質報告.md、品質報告.json
      └─ 執行.log
```

## 閱讀及核對

先看最新的 `品質報告.md`，再從同目錄的 `品質報告.json` 找缺漏日期、衝突欄位、來源狀態及查詢紀錄。每筆日 K、匯率與法人紀錄都指向原始檔。原始檔為解壓縮後的回應本文，若回應包含金鑰會遮蔽。Yahoo 僅留行情回應。SQLite 儲存各來源各日的最新快照，歷次輸出及原始檔仍可回溯。

SQLite 的 `observations` 主鍵包含類別、代號、來源與日期。查詢時務必限定來源。另有 `bars`、`institutions`、`fx` 三個檢視表。

```sql
SELECT code, day, close, volume, status
FROM bars
WHERE code = '0050' AND source = 'FinMind'
ORDER BY day DESC LIMIT 10;
```

詳見 [API 文件與限制](docs/API.md) 及 [2026-12-17 驗收紀錄](docs/驗收.md)。
