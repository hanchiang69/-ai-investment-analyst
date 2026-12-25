# AI Investment Analyst v0.5.0-dev.2 — 行情品質與原幣估值完善

目前開發分支已完成第一階段離線驗收，第二階段待 Windows 複驗。正式版仍為 v0.4.0。目標為投資分析、持股管理與損益計算、可驗證及可追蹤的投資建議。以客觀證據輔助決策，追求獲利與長期資產成長。長期規範、原幣管理原則及各階段界線見 [v0.5 規格](docs/v0.5.md)。本階段沒有新增投資建議、下單或匯率功能。

新行情批次保留整體嚴格驗收，另以 `0.5.0-1` 核對開、高、低、收、量及共同安全條件。收盤估值及各指標只依必要欄位與期間授權。美東同日 Twelve Data 日線若無法證實最終發布，先隔離。舊批次按舊規則核對，離線報告另列逐欄比較，不自動升級歷史授權。

## 第二階段　原幣資產配置及報告改善

`value` 與 `export` 依 TWD、USD 分別列示持股、已知費稅、已記錄股利、原幣淨值及期間績效。現金未知仍可看純持股配置。缺核准市值時只列核准部位的獨立分母及排除原因。缺匯率不阻擋原幣用途。未記錄股利不代表沒有股利。持股成本報酬率與時間加權績效分列。

[新版格式與分母](docs/v0.5.md#第二階段原幣資產配置及報告改善) 保留舊版報告唯讀驗證能力。私人帳本 v3 不遷移。正式發布前仍須實測新版美股實際日線與收盤授權。

**Windows 第二階段離線驗收**　使用現有環境及原保存批次，無須金鑰或私人帳本。完整步驟見 [驗收紀錄](docs/驗收.md#v050-第二階段)。嚴格驗收 2 仍表示未通過。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m analyst.accept --data-dir data\v02-accept --date 2026-12-17 --run 20261219T141036_627395Z
```

## v0.4.0 正式版 — 持股管理與資產損益計算

**Windows 11 最終功能複驗已通過。** [最終複驗](docs/驗收.md#windows-11-發布前最終複驗) 確認公司行動損益誤判的發布阻擋條件已解除。估值 `0.4.0-3.1` 會核對歷次持有期間的公司行動證據，包含已出清部位。缺少證據時，受影響的損益、總額及績效留空並顯示原因。詳見[修正及複驗紀錄](docs/驗收.md#發布前公司行動證據修正)及[正式發布說明與步驟](docs/v0.4.0-release.md)。

舊版快照與報告不會自動改寫。若曾在公司行動證據不足時匯出報告，請勿沿用該報告的損益判定。待資料補齊後，在本機以新版重新估值、另批匯出。`verify-export` 只核對檔案，`balances` 僅供核對帳面紀錄。核對公司行動及受限損益請用 `value`。

## 第四階段　資產報告及匯出

[第三階段 Windows 驗收](docs/驗收.md#第三階段-windows-11-離線驗收通過) 已通過。第四階段新增 [私人資產報告與核對指令](docs/v0.4.md#第四階段資產報告及匯出)。`export` 產生繁體中文摘要、九張 CSV 表、JSON、獨立 SQLite 與檢查碼。`verify-export` 可再核對整批檔案。報表含私密金額，只能留在本機。**進行離線功能驗收只需下方的 `analyst.accept`，不必匯出私人資料。**

從 [v0.3.0](https://github.com/hanchiang69/-ai-investment-analyst/releases/tag/v0.3.0) 續作。已支援手動或 CSV 建立期初庫存、成本狀態、完整修正版、稽核、備份、還原及遷移。第二階段增加買賣、股利、分割、增資、存提與換匯、修正與撤銷，依事件日期重播原幣成本與現金。[第三階段估值及損益](docs/v0.4.md#第三階段估值及損益) 支援當日原始收盤估值、價格與匯兌損益、股利、配置、期間績效與選用本機快照。央行 C 級不換算，現金未知不顯示完整總額，有存提但無分段淨值時不計時間加權報酬率。詳見 [四階段規格與計算公式](docs/v0.4.md) 和 [私人帳本操作手冊](docs/v0.4.md#第一階段操作手冊)。

第一階段 [Windows 離線功能驗收](docs/驗收.md#windows-11-離線功能驗收) 已通過 230 項測試，包含 38 項虛構持股案例。使用者另已確認私人帳本核對通過。新帳本請依 [本機初始化與核對](docs/v0.4.md#本機初始化與核對) 操作。

**舊帳本不必重新初始化。** 第二階段的私人備份及版本 3 遷移已由使用者確認通過。正式驗收工具 `0.4.0` 預設離線，只重播既有行情及暫存虛構帳本，無須匯出私人資料。Windows 受測版 `0.4.0-dev.5`（`498f643`） 通過 405／405，含原 379 項與公司行動證據回歸 26 項。六檔公司行動涵蓋及收盤授權均通過，央行 C 級未換算，VOO 量差 B 級 OPEN，嚴格及工具結束碼均為 2。下方保留[原批次複驗指令](docs/v0.4.md#windows-11-離線驗收)供日後核對。

[第二階段交易操作](docs/v0.4.md#第二階段交易操作) 說明 `post`、`journal`、`balances`、`correct` 和 `cancel`。先在模擬帳本練習。版本 2 日後使用交易功能前須另行備份並明確執行 `migrate` 升至版本 3。請勿分享任何私人明細。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m analyst.accept --data-dir data\v02-accept --date 2026-12-17 --run 20261219T141036_627395Z
```

僅限尚未建檔的新帳本，請在私人環境執行 `.\.venv\Scripts\python.exe -X utf8 -m analyst.portfolio init --real`，依提示貼上完整清單。模擬操作另選 `--simulation`。私人資料位於對應的 `data/portfolio/` 子目錄，不加入 Git。資料庫與備份未加密，請勿上傳。

## Windows 11 單一指令離線驗收

已有 [v0.2.0](https://github.com/hanchiang69/-ai-investment-analyst/releases/tag/v0.2.0) 的虛擬環境及驗收資料時，先停止行情更新。在專案根目錄用 PowerShell 5.1 執行下列指令即可，無需重新擷取或重新安裝套件。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m analyst.accept --data-dir data\v02-accept --date 2026-12-17
```

若資料放在別處，請將 `--data-dir` 換成同時包含 `runs`、`raw` 與兩個 SQLite 檔案的資料夾，含空格時加雙引號。預設離線，不讀取 `.env`、不要求金鑰、不呼叫行情 API、不改寫行情庫、不上傳報告。驗收目前限指定日 2026-12-17。

終端會列出 **功能驗收、日常可用性、嚴格資料一致性** 與輸出位置。`data/acceptance-reports/<UTC 識別碼>/` 內有 `驗收摘要.md`、`驗收明細.json`、`驗收紀錄.log`。回報時只需分享摘要。工具結束碼 0 代表功能與嚴格均通過，2 代表嚴格未通過或證據不足，1 代表執行或核對錯誤。舊批次的一般模式結束碼顯示「未記錄」。詳見 [驗收方法和限制](docs/實機驗收報告規劃.md)。

驗收器自 `0.3.0` 起會在摘要列出 Git 工作目錄狀態。純 LF／CRLF 轉換經內容比對確認後會單獨標示，其他異動保留警告。要複驗上次指定的 Windows 批次，請用 [同批離線指令與實測紀錄](docs/驗收.md#windows-11-同批複驗)。

## v0.2.0 既有功能基準

Windows 11 在 `0ee7e65` 完成指定日 2026-12-17 的功能驗收。151 項測試通過，174 項指標含允許 119、不適用 27、暫停 27、限制 1。一般模式 0，嚴格行情一致性未通過（2）。VOO 2026-10-13 成交量仍為 B 級 OPEN，成交量 MA60 受限。2885、2890 跨除權的相關指標維持 D 級暫停，調整行情最高 C 級。詳見 [驗收證據與發布評估](docs/驗收.md)。

既有 Windows 環境請直接看 [技術指標與 Windows 驗收](docs/延伸指標.md#windows-11-驗收)。升級前請停止程式，在本機備份設定檔及整個 data 目錄。沿用原目錄以保留資料庫、起算日及原始證據。上一版為 [v0.1.1](https://github.com/hanchiang69/-ai-investment-analyst/releases/tag/v0.1.1)。

個人用台美股日線、台股法人及美元兌新台幣收盤資料工具。一般模式會擷取、檢核、儲存行情，依用途限制計算並匯出指定日技術指標。無券商連線、下單、選股策略或圖形介面。

## Windows 11 快速開始

安裝 64 位元 Python 3.11 或 3.12，將專案解壓後在含有本檔的資料夾開啟 PowerShell。以下用 3.11，若已安裝 3.12，可將第一行改成 `py -3.12 -m venv .venv`。不必變更 PowerShell 執行原則。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tests
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17
.\.venv\Scripts\python.exe -m analyst.verify
```

第一個測試指令只跑隔離的模擬案例。行情指令需要網路。最後一行離線驗收最近完成的 **2026-12-17** 結果，核對六檔的預期筆數、來源、日期、台股法人合計與指定日證交所狀態、匯率、SQLite、CSV 識別欄位、JSON 與原始檔雜湊。若來源還未發布指定日，驗收會指出報告尚有待處理項目。資料齊備和美股雙來源驗證分開顯示。已完成本次驗收的環境無需重抓行情。如需整合測試、重算與報告，請使用頁首的 `analyst.accept`。

### 免費金鑰

不填金鑰也能執行。FinMind 使用匿名額度，Twelve Data 會略過並記錄原因。欲測試美股主來源，請使用自己的免費金鑰。在專案目錄執行以下指令，將值填到本機設定檔，然後重新執行行情指令。

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

可直接設定環境變數 `FINMIND_TOKEN`、`TWELVE_DATA_API_KEY`。已存在的環境變數優先於 .env。請勿把金鑰寫在程式碼、指令參數、截圖、錯誤回報或 Git。預設資料、快取和 .env 均已忽略。自訂資料目錄請放在版控外。

### 資料品質與使用限制

先看品質報告的「嚴格驗收」、「日常批次」及「資料品質與分析使用限制」。按標的、日期及欄位分開判定。A 允許，B 須確認兩個來源在指定期間與條件下結論一致才警告允許，C 限制，D 暫停。沒有實際條件時，B 維持限制。即使整段成交量有差異，雙來源已驗證的價格仍可使用。系統目前不產生投資分析或買賣建議。

- 一般模式回傳 0 表示批次可繼續，仍須依報告限制個別用途。若只有孤立 B 級衝突，嚴格驗收仍未通過，日常批次可回傳 0。台股日 K 依實際範圍跨月逐日核對。歷史法人、央行匯率及公司行動僅單一來源時列 C。
- 一般模式回傳 2 表示有待處理項目，例如美股來源不足、重大差異、缺報或指定日無法確認。正常標的照常處理及輸出。獨立驗收、離線重播及新版離線驗收以嚴格結果回傳 0 或 2。1 代表參數、執行或檔案核對錯誤。
- 每個可比但不一致的欄位保留兩份原值與 OPEN 狀態。衝突資料庫只追加紀錄，不會因再查一致就自動結案。細節及查詢方式見 [分級與追溯](docs/資料品質.md)。

### 美股交叉驗證與離線診斷

```powershell
.\.venv\Scripts\python.exe -m analyst --check-us --date 2026-12-17
.\.venv\Scripts\python.exe -m analyst --diagnose-us --date 2026-12-17
```

- 若已有上一版 2026-12-17 的完整雙來源獨立報告，先執行 `python -m analyst.review` 離線核對原始回應並建立衝突紀錄。此步驟不連網、不載入 .env。首次安裝可略過。
- `--check-us` 獨立重查 NVDA 和 VOO 的兩個來源。結果在 `data/us-checks/<UTC時間>/`，與一般報告分開，行情使用記憶體資料庫，衝突寫入獨立追蹤庫。缺少主來源時會保留備援資料並回傳 2。
- `--diagnose-us` 不連網，讀取 `data/runs/` 中指定日最新的一般報告與對應原始檔，檢查雜湊後僅輸出受限欄位、狀態與日期統計。舊報告也能檢查。增量查詢只顯示當次請求區間。
- 一般模式會查兩個美股來源，按交易日比對開高低收與成交量。收盤日缺少時不以其他日期代替。未設定金鑰時仍保留單來源行情，列為 C，雙來源驗收未通過。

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
- PowerShell 可在每道指令後立即執行 `$LASTEXITCODE` 檢查結束碼。
- 403 可能來自服務或代理，429 表示限流。請查看日誌，稍後重跑同一日期。401 請檢查金鑰。請勿停用憑證驗證。網路需可連線至 api.finmindtrade.com、www.twse.com.tw、api.twelvedata.com、www.cbc.gov.tw 及 Yahoo Finance 相關主機。
- 開啟 CSV 時請在 Excel 的「資料」→「從文字/CSV」將股票代號設為文字，保留 0050 和 009816 前導零。JSON 保留字串代號及原始精度。摘要表將價格顯示到小數第二位，匯率到第三位。

### 跨月與公司行動

首次核對 2026-12-17 會查詢四檔共 50 份 TWSE 月表。因請求間隔至少 3.1 秒，請預留數分鐘。下次沿用同一個資料目錄，程式會檢查既有月表的有效期、日曆、欄位及原始檔。若需專門檢查十月修訂，執行以下指令。

```powershell
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17 --recheck-month 2026-10 --data-dir data\check
```

報告會列出每個月份的查詢或快取狀態、修訂、公司行動及各指標的資料需求。日 K 保留來源口徑。調整日 K 以指定日為基準、僅供核對，不能與日 K 拼接。SQLite 新增 twse_months、revisions、corporate_actions、adjusted_bars，沿用既有資料庫時自動建表。詳見 [口徑、預熱與驗收](docs/v0.2.md)。

### 指定日技術指標

一般模式提供 MA5／20／60／120／200、EMA12／26、MACD 12／26／9、20 日布林通道、Wilder RSI14、成交量均線、相對成交量、成交量變化率、有效上漲波段、六個回撤價與止跌狀態。每檔 29 項，輸出到技術指標 CSV、JSON、品質報告及 SQLite indicators 表。原始行情的嚴格驗收、衝突及調整口徑維持原規則。請先查看「使用」與「原因」。空值可能表示資料受限、無適用波段或公式未定義。詳見 [核心公式](docs/技術指標.md) 和 [延伸指標與 Windows 驗收](docs/延伸指標.md)。

請沿用同一資料目錄。EMA 與 MACD 按標的及公式版本固定起算日，SQLite 的 ema_anchors 與 ema_windows 保存起點與各批證據。缺乏連續且獲准的歷史就停止相關計算。RSI14 仍從當批最早預期日初始化。調整行情最高 C，未用於指標。

## 專案結構

```text
AI-Investment-Analyst/
├─ analyst/
│  ├─ __main__.py       命令列、日誌與匯出
│  ├─ portfolio/        獨立帳本、期初、交易、版本遷移與成本重播
│  ├─ model.py          標的、時區、日曆及檢核
│  ├─ sources.py        資料來源、重試、原始回應
│  ├─ twelve.py         Twelve Data 格式與欄位檢查
│  ├─ us.py             美股雙來源逐日核對
│  ├─ quality.py        日期、欄位與使用條件分級
│  ├─ report.py         分級報告及嚴格與日常結果
│  ├─ review.py         舊版獨立報告離線重播
│  ├─ diagnose.py       離線診斷
│  ├─ history.py        月表快取與同來源修訂
│  ├─ adjustments.py    公司行動與調整價格
│  ├─ readiness.py      交易日、預熱及品質檢查
│  ├─ technical.py      數值公式、波段、回撤及止跌條件
│  ├─ recursive.py      固定起算、跨批證據與修訂重驗
│  ├─ indicators.py     依品質與期間核准計算、記錄使用限制
│  ├─ pipeline.py       增量、備援、交叉核對及統計
│  ├─ store.py          SQLite 與檢視表
│  ├─ verify.py         既有嚴格驗收
│  ├─ accept.py         批次選擇、環境與測試、判定
│  ├─ accept_replay.py  唯讀快照、分段重播及獨立核算
│  └─ accept_report.py  安全欄位與繁體中文報告
├─ tests/               模擬測試，使用暫存目錄和記憶體資料庫
├─ docs/                API 比較及實測紀錄
├─ requirements.txt
├─ .env.example
├─ .gitignore
├─ README.md
├─ PROGRESS.md          開發進度與歷史驗收
└─ data/                首次執行時建立，不進入 Git
   ├─ acceptance-reports/  本機驗收摘要、明細及日誌
   ├─ portfolio/        真實與模擬帳本及各自的備份
   ├─ quality.sqlite3   跨批次衝突紀錄 data_conflicts
   ├─ market.sqlite3
   ├─ us-checks/        獨立美股驗證輸出
   ├─ raw/              以 SHA-256 命名的原始回應本文
   ├─ yf-cache/         套件私有快取，請勿分享
   └─ runs/<UTC時間>/   每次獨立輸出
      ├─ 技術指標.csv、技術指標.json
      ├─ 日K.csv、日K.json
      ├─ 公司行動.csv、公司行動.json
      ├─ 調整日K.csv、調整日K.json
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
