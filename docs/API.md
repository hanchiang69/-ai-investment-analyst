# 行情來源及限制

查閱及實測日期為 2026-12-18。方案可能變動。文中「未列明」表示所查官方頁面沒有可據以承諾的數字。所有資料限個人使用，請遵循各來源授權。

|來源|免費使用與認證|限制及歷史範圍|ETF 與本系統使用方式|
|---|---|---|---|
|[FinMind 方案](https://finmind.github.io/Pricing/)、[技術面](https://finmind.github.io/tutor/TaiwanMarket/Technical/)、[籌碼面](https://finmind.github.io/tutor/TaiwanMarket/Chip/)|非商用免費。匿名每小時 300 次，註冊免費會員 600 次。選填 Bearer 權杖|日成交表自 1994-10-01，個股法人自 2005-01-01。文件列日 K 約 17 時 30 分、法人約 20 時更新，可能再修訂|0050、009816 兩個 ETF 日 K 及法人均以匿名實測。每次查單一代號，未使用需贊助的整市場批次下載|
|[TWSE OpenAPI](https://openapi.twse.com.tw/v1/swagger.json)、[日成交表](https://www.twse.com.tw/zh/trading/historical/stock-day.html)、[三大法人](https://www.twse.com.tw/zh/trading/foreign/t86.html)|公開頁面免金鑰，查閱頁未列明固定每分鐘上限。程式自行間隔至少 3.1 秒查詢報表|日成交表自 2010-01-04，T86 自 2012-05-02。OpenAPI 的 STOCK_DAY_ALL 沒有指定日期參數。歷史核對採官方網頁的 JSON 介面，可能改版|四檔均實測。月表逐日比對指定月可得的開高低收及成交股數，T86 比對指定日四項法人淨額|
|[Twelve Data 方案](https://twelvedata.com/pricing)、[認證](https://twelvedata.com/docs/introduction)、[日線](https://twelvedata.com/docs/market-data/time-series)、[最早資料](https://twelvedata.com/docs/discovery/earliest-timestamp)|Basic 免費個人方案，每分鐘 8 點、每日 800 點。以 Authorization 標頭帶入 apikey。每個代號每次 time_series 使用 1 點|每次 1 至 5,000 筆。最早日依商品、週期和權限而異，5,000 不是歷史年限。個人金鑰可用範圍未實測|定價頁列美股及 ETF。示範權限查 NVDA、VOO 均為 401。個人金鑰可用時優先查兩檔，日資料依交易所當地日期|
|[yfinance 套件說明](https://pypi.org/project/yfinance/1.9.0/)、[原始碼](https://github.com/ranaroussi/yfinance/blob/main/yfinance/scrapers/history.py)|開源套件，Yahoo Finance 個人使用。無需自備金鑰。沒有保證額度，可能限流或要求重新驗證|history 支援日線與 max。實際起點視標的而定，結束日排除在外。套件非 Yahoo 官方服務，沒有資料完整性保證|台股代號加 .TW。已實測兩市場 ETF。保留 chart 回應，驗證證券類別、交易所、時區及幣別。0050 備援短區間曾遇到空收盤|
|[中央銀行資料導覽](https://www.cbc.gov.tw/tw/cp-382-101257-f8c79-1.html)、[銀行間收盤日表](https://www.cbc.gov.tw/tw/lp-645-1.html)|官方公開 HTML 表，免金鑰。未列明數值配額。使用網頁明列的每頁 60 筆及下一頁連結|實查最新日表末頁至 2013-02-01。另有年度檔。本版查最多 60 頁，舊年度檔未串接|不涉及 ETF。欄位 NTD/USD 表示一美元對應新台幣，按央行發布日取 250 筆。無開高低、成交量、證交所或法人欄位|

## 介面與判讀規則

- FinMind 依文件使用 `GET https://api.finmindtrade.com/api/v4/data`，資料集為 TaiwanStockPrice、TaiwanStockInstitutionalInvestorsBuySell 和 TaiwanStockTradingDate。前兩者使用 data_id、start_date、end_date。只讀取成功回應的 data 陣列，核對 stock_id。原始日成交表未套用股息或分割還原。
- TWSE 依官方查詢表單的 data-api 和 [站台設定](https://www.twse.com.tw/res/js/main.js)、[報表請求腳本](https://www.twse.com.tw/res/js/web-report.js) 確認路徑。以 `/rwd/zh/afterTrading/STOCK_DAY` 傳入 date、stockNo、response，以 `/rwd/zh/fund/T86` 傳入 date、selectType=ALLBUT0999、response。實際回應為 fields 和 data，按欄名讀取，月表民國日期轉西元，T86 要求日期相同且單位為股。
- 法人淨額為買進股數減賣出股數。外資取 Foreign_Investor，即外陸資不含外資自營商。投信取 Investment_Trust。自營商取 Dealer_self 加 Dealer_Hedging，舊制用 Dealer。三者相加為合計。Foreign_Dealer_Self 不再加一次。缺少必要分類時相應欄位及合計留空。
- Twelve Data 依文件使用 `/time_series`、interval=1day、adjust=none，要求一般交易時段。讀取 meta 及 values，核對市場識別碼。Yahoo 透過 yfinance 的 history，關閉自動調整、反向調整、修復及延長交易，保留空值。直接讀取該次原始日 K，避免套件將缺量轉成零。雅虎 Close 依供應商的分割口徑，不使用含股息調整的 Adj Close。
- 日期依市場本地日曆。台股優先 FinMind 交易日清單，失敗時退回 XTAI 並標記。美股兩檔共用 XNYS 交易時段。臨時休市、個股停牌及資料商漏報仍需人工分辨。匯率按央行發布日去重及驗證正值，無獨立外匯休市曆，不能推定兩筆之間每個工作日皆有發布。
- 拒絕重複及超出請求範圍的日期。檢查正價、最高最低關係、股數為正整數，另設單日一千億股的異常門檻，這是本程式的警示值。台股以證交所股數交叉核對。美股以供應商 volume 按股記錄，無獨立單位或成交量確認。數值異常會保留標記，不補值。衝突保留選用來源數值、衝突欄位及官方原始檔，不計算平均值。
- requests 遇連線失敗、逾時、408、500、502、503、504 最多重試兩次，間隔 1、2 秒。401、403、429 不立即重送。Yahoo 使用套件內建連線處理，外層無無限重試。若主來源不完整，會另查整段備援，按期末有效、有效筆數、主來源優先的順序擇一。兩來源各自保存，匯出不拼接。相同日期的快取仍有歷史擷取時間，最後一日未重新取得會警示。核對衝突本身不會觸發換價。
