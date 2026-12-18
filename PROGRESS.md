# AI Investment Analyst v0.1 開發進度

更新日期為 2026-12-18。從 `codex/v0.1-checkpoint` 的 `100a2bd` 繼續處理 v0.1 行情可靠性。PR #1 留在草稿，不合併至 main。

## 目前完成範圍

- 支援 0050、009816、2885、2890、NVDA、VOO 日 K、台股法人買賣超及 USD/TWD 銀行間收盤匯率。未開發交易策略、券商連線或自動下單。
- 以市場當地日期判斷交易日和交易時段，檢查缺漏、重複、價格範圍、成交量及來源差異。指定日缺報時留空，衝突保留原值並標記。各標的的輸出採單一日 K 來源。
- 支援有限重試、備援、SQLite 增量更新、指定歷史日期、原始回應保存、CSV、JSON、繁體中文日誌及品質報告。

## 資料來源與限制

|來源|用途|目前狀態|
|---|---|---|
|FinMind|台股日 K、交易日曆與法人資料|匿名額度實測成功，可選填 FINMIND_TOKEN|
|TWSE|指定月日成交表、指定日 T86 法人日報|四檔核對成功。雲端代理曾回覆 403，重試後成功|
|Twelve Data|美股日 K 優先來源|官方目錄兩檔均為 Basic。Windows 個人金鑰實測 HTTP 200，已取得兩檔各 250 筆，VOO 一日量差待查|
|yfinance|台美股備援|美股也用於獨立逐日核對。0050 短區間探測曾缺收盤值|
|台灣中央銀行|USD/TWD 公開日表|已取得 250 筆，尚無獨立外匯休市曆|

來源規格、額度、價格調整口徑及限制見 [API 文件](docs/API.md)。安裝、命令列參數、資料目錄與結束碼見 [README](README.md)。

## 原始保存點驗收（修正前）

- 2026-12-17 實際結果共 1,460 筆日 K。009816 自可查首日 2026-02-03 起共 210 筆，其餘五檔各 250 筆。四檔台股共 960 筆法人。指定月 52 筆日 K 和指定日四檔法人與證交所一致，詳見 [驗收摘要](docs/驗收.md)。
- 同一日期重跑只重新查詢末兩個交易日的日 K 和法人。央行重查第一頁。行情擷取與離線模擬測試分開執行。
- 暫停前在 Linux、Python 3.12.14 重新執行 22 項離線單元測試，全數通過。離線驗收也通過，核對 SQLite、JSON、CSV 識別欄位與 31 份引用原始回應的雜湊。此次未重新下載行情。
- 保存前已逐檔比對原始專案備份及本機行情備份。Git 僅收錄程式、測試、文件、依賴清單、忽略規則及空白設定範例。完整驗收數值、行情檔、原始回應、快取、日誌、壓縮檔、資料庫及本機憑證留在版控外。重新複製儲存庫不會包含個人資料庫。

## Windows 11 問題定位

- 使用者實機為 64 位元 Python 3.12.10。虛擬環境、依賴安裝、pip check 及 .env 忽略檢查均通過。原有測試 22/22，耗時 0.315 秒。原版完整重查約 19 秒，四檔台股符合預期。
- 個人金鑰查 NVDA 和 VOO 都是 HTTP 200，各 249 筆，涵蓋 2025-12-19 至 2026-12-16。與 250 個預期交易日比對，兩者都只缺 2026-12-17，沒有重複或越界。
- NVDA 實際為 XNGS，舊版僅接受 XNAS。VOO 的 ARCX 符合規則，但缺期末交易日，舊版選用具有完整資料的 yfinance。原本只印最終來源，無法從日誌辨識這個過程。
- 使用官方示範權限，以 AAPL 對照相同區間。純日期 end_date 得到 249 筆且止於 12 月 16 日，改成交易所當地 12 月 17 日 23 時 59 分 59 秒後得到 250 筆且包含指定日。此結果支持日期邊界的診斷。後續實測已取得兩檔指定日。

## 前次修正與已執行測試

- 依商品目錄修正 Nasdaq MIC，分欄記錄預期值與實際值。結束參數改用當地日末，仍檢查交易日集合、指定日、時區、重複、越界和 OHLCV。禁止由快取補回本次重查缺少的日期。
- 一般流程會核對兩個美股來源，即使主來源資料完整也查 yfinance。保留每個來源的回應與選用原因。另可用獨立模式重新查詢，不更新正式 SQLite。
- Linux、Python 3.12.14 離線測試 42/42 通過，含原有 22 項及新增 20 項。回歸案例包括 249 筆缺末日、舊快取、錯誤 MIC、日期邊界、重複、異常量、價格衝突、分割及憑證遮蔽。
- 雲端未使用個人金鑰。全量重查取得四檔台股合計 960 筆日 K、兩檔美股各 250 筆 yfinance 日 K、960 筆法人及 250 筆央行匯率。資料庫與 23 份引用原始檔離線核對通過。獨立模式在缺少主來源時回報未通過並回傳 2。這項測試不代表雙來源實機驗收已完成。

## 最新進度與待辦

- 使用者在 Windows 11 驗證 `100a2bd`，NVDA 與 VOO 各有兩來源 250 筆有效日線，12 月 17 日均一致。NVDA 全期一致，VOO 有一天成交量衝突。原本步驟 5 結束碼為 2，尚未執行原步驟 6。
- VOO 的 2026-10-13 成交量差異約 0.16732882%，兩批 Twelve Data 原始回應數值相同，Yahoo 歷史快照也可重現另一數值。口徑未證實，維持 OPEN。沒有任一方被裁定為正確。資料留在本機，不把實際行情檔或金鑰提交至 GitHub。
- 已實作 [四級品質規則](docs/資料品質.md)、分欄限制、實際條件重算介面、獨立 SQLite 追蹤、舊美股報告離線重播，以及 JSON、Markdown 和離線驗收。無新依賴。未實作交易、指標或投資分析。
- Linux Python 3.12.14 執行 pip check 通過、離線合成案例 65/65 通過，含原有 42 項。涵蓋相同量差不同條件、缺漏、價格重大衝突、跨標的隔離、分割、日期、快取、重複匯率、歷史紀錄與竄改偵測。
- 雲端獨立目錄實際全量及增量測試均取得 1,460 筆日 K、960 筆法人及 250 筆央行匯率。兩次資料庫及輸出檢查分別核對 23、31 份原始檔。四檔台股指定日價格、成交量和法人各為 A。雲端沒有個人 Twelve Data 金鑰，美股均為 yfinance 單一來源 C，嚴格驗收未通過，兩次行情與新版離線驗收均回傳 2。未在雲端實測個人金鑰或此版本的 Windows 操作。
- 待辦為在 Windows 執行下列程序，保存原衝突、比對新批次及再查資料商量能口徑。未確認前不結案。後續需評估不同市況下的分級門檻、公司行動版本、外匯日曆及人工結案流程。PR #1 維持草稿。

## Windows 11 重新驗收

在現有專案根目錄的 PowerShell 5.1 執行。保留 .env、.venv 與 data，不必重新安裝。若有本機程式異動或 Git 更新失敗，先停下來檢閱，不要強制覆蓋。每個區塊分開執行，1 代表有錯誤需查明，2 需核對原因。不要分享設定檔、原始回應或完整日誌。

### 1. 取得分支並執行隔離測試

```powershell
git status --short --branch
git switch codex/v0.1-checkpoint
git pull --ff-only origin codex/v0.1-checkpoint
git log -1 --oneline
git check-ignore .env
$py = ".\.venv\Scripts\python.exe"
& $py --version
& $py -m pip check
& $py -m tests
```

應看到 .env 被忽略、依賴無衝突及 65 項通過。以下步驟使用同一個 PowerShell 視窗。

### 2. 重查前先離線重播原步驟 5 的結果

```powershell
& $py -m analyst.review
$LASTEXITCODE
```

讀取最近的指定日獨立報告與原始檔，僅寫入 data/quality.sqlite3。預期舊資料重播回傳 2，且有一筆 VOO 的 2026-10-13 成交量 B、OPEN。重複執行同一批次不重複建檔。若顯示無法重播，先檢查原 data/us-checks 和 data/raw，保留原目錄。全新安裝且沒有舊資料可略過。

### 3. 連網重查兩個美股來源

```powershell
& $py -m analyst --check-us --date 2026-12-17
$LASTEXITCODE
$run = Get-ChildItem .\data\us-checks -Directory | Sort-Object Name -Descending | Select-Object -First 1
Get-Content (Join-Path $run.FullName '品質報告.md') -Encoding UTF8
```

若來源數值未修訂，應為兩檔各兩來源 250 筆、NVDA 一致 250 日、VOO 一致 249 日，指定日均一致。VOO 全期價格 A、成交量 B，指定日兩組均 A。嚴格結果應為 2，確認只有上述差異後可繼續。若新結果改變，檢查日期與欄位，勿手動覆寫原值。429 請等額度恢復。

### 4. 一般模式完整重查與離線驗收

```powershell
& $py -m analyst --date 2026-12-17 --refresh
$LASTEXITCODE
$run = Get-ChildItem .\data\runs -Directory | Sort-Object Name -Descending | Select-Object -First 1
Get-Content (Join-Path $run.FullName '品質報告.md') -Encoding UTF8
& $py -m analyst.verify
$LASTEXITCODE
```

若資料齊備、僅有原本的 B 級衝突，一般模式回傳 0，嚴格離線驗收核對完輸出與原始檔後回傳 2。這兩個結果可以同時成立。報告中的「限制全期成交量」必須保留，因為目前尚無實際條件可證明結論不變。

### 5. 增量更新與確認歷史 OPEN

```powershell
& $py -m analyst --date 2026-12-17
$LASTEXITCODE
& $py -m analyst.verify
$LASTEXITCODE
& $py -I -S -B -c "import sqlite3; db=sqlite3.connect('file:data/quality.sqlite3?mode=ro',uri=True); print(db.execute('SELECT code,day,field,status,count(*) FROM data_conflicts GROUP BY code,day,field,status ORDER BY day').fetchall()); db.close()"
```

最後一行只列代號、日期、欄位、狀態及觀察批次數。若原差異持續，應保留同一個 OPEN 編號的多筆批次觀察。若來源後來修訂而一致，先前已記錄的 OPEN 仍保留。各批次的數值與原因可依 [追溯查詢](docs/資料品質.md) 核對。
