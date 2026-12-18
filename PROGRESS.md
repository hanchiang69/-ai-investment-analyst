# AI Investment Analyst v0.1 開發進度

更新日期為 2026-12-18。開發已暫停，保存分支為 `codex/v0.1-checkpoint`，基準為 `main` 的 `d886600`。本次保存不變更程式邏輯。分支及 PR 保留供後續檢閱，不合併。

## 目前完成範圍

- 支援 0050、009816、2885、2890、NVDA、VOO 日 K、台股法人買賣超及 USD/TWD 銀行間收盤匯率。未開發交易策略、券商連線或自動下單。
- 以市場當地日期判斷交易日和交易時段，檢查缺漏、重複、價格範圍、成交量及來源差異。指定日缺報時留空，衝突保留原值並標記。各標的的輸出採單一日 K 來源。
- 支援有限重試、備援、SQLite 增量更新、指定歷史日期、原始回應保存、CSV、JSON、繁體中文日誌及品質報告。

## 資料來源與限制

|來源|用途|目前狀態|
|---|---|---|
|FinMind|台股日 K、交易日曆與法人資料|匿名額度實測成功，可選填 FINMIND_TOKEN|
|TWSE|指定月日成交表、指定日 T86 法人日報|四檔核對成功。雲端代理曾回覆 403，重試後成功|
|Twelve Data|美股日 K 優先來源|官方示範權限回覆 401，尚待使用個人免費金鑰 TWELVE_DATA_API_KEY 實測|
|yfinance|台美股備援|兩檔美股均為單一來源。0050 短區間探測曾缺收盤值|
|台灣中央銀行|USD/TWD 公開日表|已取得 250 筆，尚無獨立外匯休市曆|

來源規格、額度、價格調整口徑及限制見 [API 文件](docs/API.md)。安裝、命令列參數、資料目錄與結束碼見 [README](README.md)。

## 驗收與保存狀態

- 2026-12-17 實際結果共 1,460 筆日 K。009816 自可查首日 2026-02-03 起共 210 筆，其餘五檔各 250 筆。四檔台股共 960 筆法人。指定月 52 筆日 K 和指定日四檔法人與證交所一致，詳見 [驗收摘要](docs/驗收.md)。
- 同一日期重跑只重新查詢末兩個交易日的日 K 和法人。央行重查第一頁。行情擷取與離線模擬測試分開執行。
- 暫停前在 Linux、Python 3.12.14 重新執行 22 項離線單元測試，全數通過。離線驗收也通過，核對 SQLite、JSON、CSV 識別欄位與 31 份引用原始回應的雜湊。此次未重新下載行情。
- 保存前已逐檔比對原始專案備份及本機行情備份。Git 僅收錄程式、測試、文件、依賴清單、忽略規則及空白設定範例。完整驗收數值、行情檔、原始回應、快取、日誌、壓縮檔、資料庫及本機憑證留在版控外。重新複製儲存庫不會包含個人資料庫。

## Windows 11 重現方式

需要 64 位元 Python 3.11 以上，建議 3.11 或 3.12。SQLite 使用 Python 內建模組。requests、pandas、exchange-calendars、tzdata、beautifulsoup4、python-dotenv、yfinance 的版本以 requirements.txt 為準。僅在需要連線擷取時設定網路與可選的環境變數。可依 .env.example 在本機建立 .env，勿提交金鑰。

在根目錄開啟 PowerShell，安裝依賴後執行隔離測試。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tests
```

下次需要重現指定日驗收時，先查詢再離線核對。若已還原該日完整資料庫及輸出，可直接執行第二行。

```powershell
.\.venv\Scripts\python.exe -m analyst --date 2026-12-17
.\.venv\Scripts\python.exe -m analyst.verify
```

執行 `python -m analyst` 可更新各市場最近已收盤日。請使用已安裝依賴的虛擬環境。

## 尚待處理與下次順序

1. 在 Windows 11 實機驗證安裝、繁體中文輸出和同日重跑。目前只完成 Windows 64 位元 Python 3.11 套件解析預檢。
2. 使用個人免費 Twelve Data 金鑰確認 NVDA、VOO 歷史可用範圍，逐日核對備援價格、成交量及分割調整差異。
3. 釐清 XTAI 與 FinMind 在 2026-07-10、2026-10-23 的交易日差異，目前採 FinMind。再評估上市與停牌主檔、外匯營業日曆及公司行動修訂追蹤。
