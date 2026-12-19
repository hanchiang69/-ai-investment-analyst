# 行情來源及限制

查閱及實測日期為 2026-12-18。方案可能變動。文中「未列明」表示所查官方頁面沒有可據以承諾的數字。所有資料限個人使用，請遵循各來源授權。

|來源|免費使用與認證|限制及歷史範圍|ETF 與本系統使用方式|
|---|---|---|---|
|[FinMind 方案](https://finmind.github.io/Pricing/)、[技術面](https://finmind.github.io/tutor/TaiwanMarket/Technical/)、[籌碼面](https://finmind.github.io/tutor/TaiwanMarket/Chip/)|非商用免費。匿名每小時 300 次，註冊免費會員 600 次。選填 Bearer 權杖|日成交表自 1994-10-01，個股法人自 2005-01-01。文件列日 K 約 17 時 30 分、法人約 20 時更新，可能再修訂|0050、009816 兩個 ETF 日 K 及法人均以匿名實測。每次查單一代號，未使用需贊助的整市場批次下載|
|[TWSE OpenAPI](https://openapi.twse.com.tw/v1/swagger.json)、[日成交表](https://www.twse.com.tw/zh/trading/historical/stock-day.html)、[三大法人](https://www.twse.com.tw/zh/trading/foreign/t86.html)|公開頁面免金鑰，查閱頁未列明固定每分鐘上限。程式自行間隔至少 3.1 秒查詢報表|日成交表自 2010-01-04，T86 自 2012-05-02。OpenAPI 的 STOCK_DAY_ALL 沒有指定日期參數。歷史核對採官方網頁的 JSON 介面，可能改版|四檔均實測。月表逐日比對各涵蓋月份可得的開高低收及成交股數，T86 比對指定日四項法人淨額|
|[Twelve Data 方案](https://twelvedata.com/pricing)、[認證](https://twelvedata.com/docs/introduction)、[日線](https://twelvedata.com/docs/market-data/time-series)、[最早資料](https://twelvedata.com/docs/discovery/earliest-timestamp)|Basic 免費個人方案，每分鐘 8 點、每日 800 點。以 Authorization 標頭帶入 apikey。每個代號每次 time_series 使用 1 點|每次 1 至 5,000 筆。最早日依商品、週期和權限而異，5,000 不是歷史年限。已實測兩檔指定區間，未測最早可用日|定價頁列美股及 ETF。示範權限查 NVDA、VOO 日線均為 401。個人免費金鑰兩檔均為 200，官方商品目錄列為 Basic，日資料依交易所當地日期|
|[yfinance 套件說明](https://pypi.org/project/yfinance/1.9.0/)、[原始碼](https://github.com/ranaroussi/yfinance/blob/main/yfinance/scrapers/history.py)|開源套件，Yahoo Finance 個人使用。無需自備金鑰。沒有保證額度，可能限流或要求重新驗證|history 支援日線與 max。實際起點視標的而定，結束日排除在外。套件非 Yahoo 官方服務，沒有資料完整性保證|台股代號加 .TW。已實測兩市場 ETF。保留 chart 回應，驗證證券類別、交易所、時區及幣別。0050 備援短區間曾遇到空收盤|
|[中央銀行資料導覽](https://www.cbc.gov.tw/tw/cp-382-101257-f8c79-1.html)、[銀行間收盤日表](https://www.cbc.gov.tw/tw/lp-645-1.html)|官方公開 HTML 表，免金鑰。未列明數值配額。使用網頁明列的每頁 60 筆及下一頁連結|實查最新日表末頁至 2013-02-01。另有年度檔。本版查最多 60 頁，舊年度檔未串接|不涉及 ETF。欄位 NTD/USD 表示一美元對應新台幣，按央行發布日取 250 筆。無開高低、成交量、證交所或法人欄位|

## 介面與判讀規則

- FinMind 依文件使用 `GET https://api.finmindtrade.com/api/v4/data`，日常行情資料集為 TaiwanStockPrice、TaiwanStockInstitutionalInvestorsBuySell 和 TaiwanStockTradingDate。前兩者使用 data_id、start_date、end_date。只讀取成功回應的 data 陣列，核對 stock_id。原始日成交表未套用股息或分割還原。
- TWSE 依官方查詢表單的 data-api 和 [站台設定](https://www.twse.com.tw/res/js/main.js)、[報表請求腳本](https://www.twse.com.tw/res/js/web-report.js) 確認路徑。以 `/rwd/zh/afterTrading/STOCK_DAY` 傳入 date、stockNo、response，以 `/rwd/zh/fund/T86` 傳入 date、selectType=ALLBUT0999、response。實際回應為 fields 和 data，按欄名讀取，月表民國日期轉西元，T86 要求日期相同且單位為股。
- 法人淨額為買進股數減賣出股數。外資取 Foreign_Investor，即外陸資不含外資自營商。投信取 Investment_Trust。自營商取 Dealer_self 加 Dealer_Hedging，舊制用 Dealer。三者相加為合計。Foreign_Dealer_Self 不再加一次。缺少必要分類時相應欄位及合計留空。
- Twelve Data 依文件使用 `/time_series`、interval=1day、adjust=none，要求一般交易時段。讀取 meta 及 values，核對市場識別碼。Yahoo 透過 yfinance 的 history，關閉自動調整、反向調整、修復及延長交易，保留空值。直接讀取該次原始日 K，避免套件將缺量轉成零。雅虎 Close 依供應商的分割口徑，不使用含股息調整的 Adj Close。
- 日期依市場本地日曆。台股優先 FinMind 交易日清單，失敗時退回 XTAI 並標記。美股兩檔共用 XNYS 交易時段。臨時休市、個股停牌及資料商漏報仍需人工分辨。匯率按央行發布日去重及驗證正值，無獨立外匯休市曆，不能推定兩筆之間每個工作日皆有發布。
- 拒絕重複及超出請求範圍的日期。檢查正價、最高最低關係、股數為正整數，另設單日一千億股的異常門檻，這是本程式的警示值。台股以證交所股數交叉核對。美股以兩個供應商的 volume 逐日核對股數。數值異常會保留標記，不補值。衝突保留選用來源數值、衝突欄位及官方原始檔，不計算平均值。
- requests 遇連線失敗、逾時、408、500、502、503、504 最多重試兩次，間隔 1、2 秒。401、403、429 不立即重送。Yahoo 使用套件內建連線處理，外層無無限重試。台股主來源不完整時另查備援，美股主來源成功時也會查第二來源，按期末有效、有效筆數、主來源優先的順序擇一。兩來源各自保存，匯出不拼接。台股保留同日快取並警示。美股重查區間不接受舊快取替代新回應。核對衝突本身不會觸發換價。

## 美股商品、邊界與交叉驗證

2026-12-18 依 [商品清單](https://twelvedata.com/docs/asset-catalogs/stocks-list)、[代號搜尋](https://twelvedata.com/docs/discovery/symbol-search) 及 [交易所](https://twelvedata.com/docs/markets/exchanges) 查核。以官方 `/stocks` 查 NVDA、`/etfs` 查 VOO，均使用 `show_plan=true`。兩筆美國主掛牌商品的 `access.plan` 均為 Basic。另以 `/symbol_search` 確認交易所與時區。個人帳戶仍受額度及實際權限限制。

|標的|官方商品資料|驗證條件|
|---|---|---|
|NVDA|NASDAQ、XNGS|允許該市場區段 XNGS 或 Nasdaq 營運 MIC XNAS，若提供名稱須為 NASDAQ|
|VOO|NYSE、ARCX|必須是 ARCX，若提供名稱須為 NYSE 或 NYSE Arca|

標的、MIC、USD、1day、America/New_York 均為必填。拒絕同名其他市場、錯誤或缺漏欄位。錯誤訊息逐項列出欄位、預期與實際值，敏感或不合格式字串遮蔽。

[Time series](https://twelvedata.com/docs/market-data/time-series) 接受日期及帶時間的查詢邊界，股票日線按交易所當地時間解讀。使用 `end_date=2026-12-17T23:59:59` 覆蓋指定日，仍為 `interval=1day`、`prepost=false`、`adjust=none`。這是查詢終點，不是收盤時刻。是否已收盤由紐約市場日曆判定。實測純日期及日末時間的差異見 PROGRESS.md。

一般模式與獨立模式都會核對兩邊有效交易日。四價以十進位四捨五入至美分，未達美分精度的差異另列，成交量要求整股完全相等。保留逐日原值、時間戳、來源索引與衝突欄位，不做平均、填補或跨來源拼接。遇 Yahoo 回應含分割事件，最後一次分割前的日期標為調整口徑待核。未收到公司行動事件仍有供應商資訊不完整的風險。獨立模式不沿用行情快取。

完整性與交叉驗證分開報告。雙來源通過要求兩檔皆有 250 個預期交易日，含指定日，所有比較均一致且無查詢錯誤、重複與越界。任何一天的成交量差異也會使雙來源驗證未通過。主來源失敗時仍保留可用的整段備援。

## 分級及資料來源獨立性

本次分級沿用既有行情介面，未新增 API 呼叫或金鑰。VOO 於 2026-10-13 的成交量在兩來源原始回應中不同，至今未確認統計口徑或正確值。另查 [FinMind USStockPrice](https://finmind.github.io/tutor/UnitedStatesMarket/Technical/) 的數值與 Yahoo 相符，仍未證明上游獨立。此資料未納入自動表決、補值或歷史拼接。

價格及成交量有效性分開檢查。資料品質門檻僅用於限制分析用途，不改變上述核對精度與嚴格驗收。詳見 [資料品質規則](資料品質.md)。

## v0.2 第一階段新增資料

- 依 [FinMind 基本面資料文件](https://finmind.github.io/tutor/TaiwanMarket/Fundamental/) 使用同一個 v4 介面。分割表 TaiwanStockSplitPrice 單次查詢後按代號與日期篩選。除權息計算結果表 TaiwanStockDividendResult 逐檔帶 data_id、start_date 及 end_date。四檔均以匿名請求實測，沿用原額度。未使用付費還原日線。空的除權息清單只表示查無事件，不保證供應商資料完整。
- 分割讀取 type、before_price、after_price。除權息保留 stock_or_cache_dividend、stock_and_cache_dividend、before_price、after_price、reference_price 和 open_price。因子採用前後價欄位，詳見 [2890 欄位核對](v0.2.md#公司行動與-2890)。
- 美股重讀 yfinance 保存的 chart 回應 events，股息取 dividends 的 amount，分割取 splits 的 numerator 和 denominator，時間戳轉紐約當地交易日。遇 capitalGains 暫停衍生序列。Twelve Data 維持 adjust=none。美股公司行動只有 Yahoo 一個來源。

## v0.2 第三階段公司行動來源評估

2026-12-19 查閱官方文件並實測匿名介面。歷史核對以 2026-12-17 截止，僅查來源可用性和欄位，未將今天下載的資料加入過去的行情、因子或指標。以下各 TWSE 網頁報表由 [報表索引](https://www.twse.com.tw/zh/report-index.html) 所列頁面核實表單與參數，屬公開網站介面，未見保證的配額或服務等級。後續若接入應與現有查詢共用節流和快取。

|來源與存取方式|實測及欄位|限制與判斷|
|---|---|---|
|[TWSE 除權息計算結果表](https://www.twse.com.tw/zh/announcement/ex-right/twt49u.html) `/rwd/zh/exRight/TWT49U`|免金鑰，startDate、endDate 用西元年月日八碼，response=json，歷史自 2003-05-05。代號、民國日期、權息類型、前收、除權息參考價、權值加息值、開盤競價基準、減除股利參考價。實測涵蓋 ETF 0050|不含部分減資併案，無收盤價時可能依法使用替代價格。附加的最近財報日期可能在截止日之後，不得拿來做歷史輸入|
|[TWSE 事件明細](https://www.twse.com.tw/zh/announcement/ex-right/twt49u-detail.html?2890,20261007) `/rwd/zh/exRight/TWT49UDetail`|免金鑰。由結果表「詳細資料」取得 STK_NO、T1，另帶 response=json。核對代號、每股股息、每千股無償配股、現金增資股數、認購價與每千股原股東認購數|明細需與主表代號、日期一同存證。每千股原股東認購數不能直接當全體現增率。兩張 TWSE 表共用來源|
|[ETF 恢復買賣參考價](https://www.twse.com.tw/zh/announcement/split/twtcau.html) 和 [分割預告](https://www.twse.com.tw/zh/announcement/split/twtc9u.html)|免金鑰，TWTCAU 以 startDate、endDate 查恢復日、類型、前收與參考價。TWTC9U 預告另有「新單位數／舊單位數」比率|歷史結果表無精確比率欄，個別類型為空。預告表沒有完整歷史查詢。價格取位後不可倒推股數，例如 0053 的比率 8 和前後價格 214.75、26.84|
|[變更面額恢復買賣參考價](https://www.twse.com.tw/zh/announcement/change/twtb8u.html)|免金鑰，TWTB8U 以日期區間查前收與恢復參考價|面額變更、ETF 分割及現金增資須分開處理，不可視為同一種分割|
|[TWSE OpenAPI](https://openapi.twse.com.tw/v1/swagger.json) 的 TWT48U_ALL、t187ap45_L|免金鑰。前者是除權息預告，後者是上市公司股利分派決議，分列現金、配股等項目|實測為當期快照。預告不保證最終執行，決議與生效日不同。公告日或出表日期晚於截止者不使用|
|[FinMind 基本面](https://finmind.github.io/tutor/TaiwanMarket/Fundamental/)|既有匿名資料集 TaiwanStockDividendResult、TaiwanStockSplitPrice。依保存原文逐筆比對|數值相符不足以證明與 TWSE 上游獨立。FinMind 的 after_price 在六筆樣本對應除權息參考價，open_price 對應開盤競價基準，均不能覆寫日 K|
|[Twelve Data 股息](https://twelvedata.com/docs/fundamentals/dividends)、[分割](https://twelvedata.com/docs/fundamentals/splits)|兩個端點官方均列個人 Grow 起，每檔各 20 點|排除付費路徑，既有 Basic 日 K 設定不變。Yahoo 原文仍為美股唯一已驗證可用的事件介面|

本環境的網路代理阻擋公開資訊觀測站、NVIDIA 投資人關係、Vanguard VOO 及 SEC 官網，未能核實其免費歷史事件覆蓋。此限制不代表外部網站本身需要付費。未申請金鑰、未訂閱、未將未核實的來源加入程式。

### 調整行情授權結論

截至指定日期，四檔台股六筆 FinMind 權息事件與官方主表在日期、代號、類型及五個數值欄位相符。來源獨立性、事件版本、確切股本與取位方式仍需分別核實。維持公司行動單一來源限制及調整價最高 C 級，禁止自動改用調整行情、跨事件縮短初始化期間或按價格因子重算股數。

後續須取得能核實最終執行條件的獨立發行人公告及版本，核對公告可用時間、生效日、股息、配股與認購基數、精確分割比率、價格精度。再按股本調整與含息調整分別核對全鏈，保留雙邊原文和不同版本，逐欄評定最嚴使用限制。股數可比性須獨立驗證。任何解除限制的規則變更需另行確認。
