# Mini Tool：前台 API 併發註冊

獨立的 Python 3.12／PySide6 桌面工具。所有程式碼與環境設定都在本工具目錄內。

雙擊 `啟動工具.command`，選擇 SIT／QAT、郵箱／手機，輸入 **1～1000** 筆後按「開始註冊」。程式透過前台 API 註冊，使用 `concurrent.futures.ThreadPoolExecutor(max_workers=10)`，同時最多執行 10 筆。

## 本地設定

只讀取工具目錄的 `.env.sit` 或 `.env.qat`，兩個環境彼此獨立。既有本地設定保留不變。新安裝可依 `.env.example` 建立設定檔，新帳號密碼預設 `qa0000`。

可選設定 FRONT_BASE_URL、ADMIN_BASE_URL、REGISTER_EMAIL_DOMAIN、REGISTER_COUNTRY_CODE、REGISTER_INVITATION_CODE、REGISTER_TRADE_PASSWORD。主機留空時使用環境內建網址。國碼由 `/uc/country-list` 對應為前台要求的 countryEnName。

若目前環境要求註冊驗證碼，才需要 ADMIN_USERNAME、ADMIN_PASSWORD（以及視環境需求填入 ADMIN_GOOGLE_CODE、ADMIN_CAPTCHA）。後台帳號需具備讀取驗證碼及驗證設定的權限。不要求驗證碼時，不會登入後台。

## API 與併發行為

- 郵箱：`POST /uc/register/email`；手機：`POST /uc/register/phone`。
- 每筆使用自己的 requests Session 與 CSRF Cookie，不共用可變的 HTTP Session。
- 前台註冊送出 password、verifyCode、promotion、tradePassword，以及 email 或 phoneNumber／countryEnName。
- 若啟用驗證碼，透過 `/uc/verify-code/email` 或 `/uc/verify-code/phone` 發碼，再讀取本次隨機帳號的後台驗證碼。發碼保留至少 10 秒間隔；等待驗證碼和註冊可併發。工具不變更後台驗證開關或角色權限。
- 最多保持 10 筆待完成工作，不會一次排入 1000 筆。當一筆完成後才補入下一筆。
- 帳號在本批次內保持唯一；結果依完成順序顯示，序號代表原始派送順序。
- CSV 由單一協調執行緒寫入，介面事件輸出使用共用鎖，避免併發互相覆寫或訊息交錯。
- 註冊和發碼 POST 不自動重試，避免未知結果重複送出。

## 結果與停止

結果逐筆寫入 `results/` 的 CSV，包含帳號及密碼，建立時檔案權限為 0600。結果表格會顯示註冊帳號與密碼，郵箱及手機註冊皆適用。

發生錯誤時標記「待確認」，停止派送新工作，並等已執行中的其他工作結束及寫入結果。若送出註冊後逾時，帳號可能已建立，請先核對。已執行中的其他註冊仍可能成功，因此失敗後不一定立即停止所有結果。

「停止後續註冊」同樣停止派送新工作，最多等待 10 筆已派送工作完成（包含發碼冷卻及網路等待），不撤銷已建立帳號。執行中關閉視窗也採相同方式，停止後可再次關閉。避免與其他使用相同後台帳號的工作同時執行，以免登入互相失效。

## 程式結構

- `main.py`：PySide6 介面、數量限制、完成數與執行中數量。
- `worker.py`：10 執行緒工作池、有界派送、停止控制與 CSV 寫入。
- `mini_core/registration.py`：直接呼叫前台註冊 API。
- `mini_core/admin_client.py`、`api_endpoints.py`：驗證碼所需的後台 API。
- `mini_core/settings.py`：本地環境設定。
- `mini_core/http.py`、`rate_limit.py`：requests Session／CSRF 及發碼間隔。

不需要 Playwright、Chromium 或 JYS_e2e 專案。

## 安裝與移動

可將整個工具目錄複製到其他位置。使用原始碼時，跨電腦請略過 `.venv/`、`__pycache__/` 與 `.runtime/`，在目的電腦重新安裝 Python 相依套件。免安裝 Python 的 `.app` 請見下方 macOS 分享版。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py
```

離線測試（使用本機模擬 HTTP API，不建立真實帳號）：

```sh
QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v
```

參考：[ThreadPoolExecutor](https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.ThreadPoolExecutor)、[Requests Session](https://requests.readthedocs.io/en/latest/user/advanced/#session-objects)。

## 充值驗證

介面「執行功能」新增兩種選擇：

1. **指定帳號充值**：選擇環境及郵箱／手機登入，輸入帳號與密碼；手機另填國碼（預設讀取目前環境的設定，不含在號碼內）。先登入並核對會員身分，再建立一筆充值單。
2. **新建帳號後充值**：選擇郵箱或手機，輸入 1～1000 個新建帳號數量；每個帳號內依序完成註冊、登入、建立一筆充值單、審核與入帳驗證。充值金額是每個帳號各自的金額，留空每筆預設 100 USDT。

依 JYS_e2e 的充值成功情境，使用已啟用的 QUICK_DEPOSIT 人工入款渠道、USDT (TRC20)、TxId 1、空白憑證。充值金額可在介面自行輸入，留空預設 100 USDT，需大於 0、不超過 999999，且最多 8 位小數；兩種充值模式皆適用。這是測試環境的人工入款驗證，流程包含提交充值單、後台通過充值審核，以及確認餘額入帳；不發送鏈上轉帳。若渠道未啟用或缺少地址，會顯示具體錯誤，不變更全站渠道設定。

審核只處理這次提交後唯一比對成功的新訂單，核對會員 ID、帳號、時間、金額、地址及 TxId，並先確認同一登入會員的前台紀錄。排除已有訂單 ID，遇到不符或多筆匹配時停止審核。後台帳號需要現有充值查詢、更新審核狀態權限；工具不修改角色權限。

完成後核對前台可用餘額及錢包餘額、同筆充值紀錄與唯一資金流水。CSV 包含會員 ID、充值單 ID、金額、幣別、充值前後餘額與流水 ID，方便排查。未完成或未知結果顯示「待確認」，不自動重送充值及審核。

既有帳號充值每次執行一個帳號、一筆訂單；新建帳號充值使用 10 執行緒工作池，每個帳號一筆訂單。遇到錯誤即停止派送新帳號，已在執行中的工作會完成並逐筆保存結果。同一批次沿用單獨子程序執行。登入帳密透過 stdin 傳遞，不放入命令列。同一批次只建立一次後台登入狀態，各工作複製 Cookie 到獨立的 HTTP Session，避免重複登入互相失效。按停止會停止派送新帳號，未提交的充值會停止；已送出的充值會等待同筆訂單的審核及驗證結束，以便保存結果。

新增實作：`deposit_worker.py`、`mini_core/deposit.py`、`mini_core/deposit_admin.py`。所有程式及設定仍位於此工具目錄，不依賴 JYS_e2e 路徑。

## 建立上下級帳號

「執行功能」選擇 **建立上下級帳號**，選擇 SIT／QAT 與郵箱／手機，輸入 **1～20 層下級**。

層數不包含最上級：輸入 1 建立 2 個帳號；輸入 20 建立 21 個帳號。每層只有一個帳號，形成「最上級 → 第 1 層下級 → 第 2 層下級 → …」的一條鏈。

先註冊全部帳號並登入取得會員 ID，再以後台 API `POST /admin/member/update/agentInfo`，由上往下逐筆設定直屬上級。每次修改保留原角色與邀請碼，並回查後台會員資料確認 inviterId。只允許處理本次新建的會員 ID，不修改其他既有帳號。各帳號初始註冊沿用設定的初始邀請碼（若有），不再使用上一層邀請碼逐筆註冊。上下級功能可選填「每個帳號充值金額」：留空不充值；填寫後，在全部關係綁定成功後，對所有帳號（含最上級）各充值該數值。金額須大於 0、不超過 999999 USDT，最多 8 位小數。若註冊或綁定失敗，不開始充值。

每個註冊結果在設定關係前就存入 `results/hierarchy_*.csv`，同一帳號後續更新為最終結果，CSV 每個帳號僅一列。包含帳密、下級層數（最上級為 0）、會員編號、上級會員編號、上級帳號、邀請碼與角色編號；有充值時另保存金額、訂單 ID、充值狀態、前後餘額與流水 ID。任一註冊失敗時不執行關係修改；綁定失敗或停止後，其餘已建帳號會保留並標示待確認，不重送後台修改。後台帳號需具備查詢會員及修改代理資訊的既有權限。

實作在 `hierarchy_worker.py` 與 `mini_core/hierarchy.py`，不引用外部專案路徑。

## DNS 連線備援

HTTPS 連線先使用系統名稱解析。只有系統回報 DNS 解析失敗、尚未建立 socket 時，才透過 dnspython 直接查詢機器設定的 DNS 伺服器，再建立同一筆連線。使用 DNS 回覆及 TTL 快取，不固定寫死伺服器 IP；保留原網址、Host、TLS SNI 及 HTTPS 憑證驗證。不重送已提交的註冊、充值或審核，其他類型的連線錯誤不啟用此備援。

實作：`mini_core/dns_transport.py`。參考：[urllib3 Connection Pools](https://urllib3.readthedocs.io/en/stable/reference/urllib3.connectionpool.html)、[dnspython Resolver](https://dnspython.readthedocs.io/en/stable/resolver-class.html)。


## 執行秒數

結果表欄位為「序號、ID、帳號、密碼、狀態、說明」。所有功能匯出 CSV 表頭統一使用中文，不包含每筆執行時間、註冊時間、綁定時間或充值時間欄位。完成、停止、執行錯誤時，介面狀態及訊息區仍顯示整次「執行 X.XX 秒」，以實際經過時間計算。


充值餘額核對會同時讀取本次充值流水與提交後新增的 FIRST_DEPOSIT_REBATE 首充返利流水，逐筆驗證金額及前後餘額連續性，再核對目前錢包。返利記錄在「返利金額」；不會僅因餘額比預期多就判定成功。表格說明使用短句，例如「第 2 層 · 充值成功」；完整原始說明保留於滑鼠懸停提示及 CSV。


唯讀 GET 查詢在讀取逾時或暫時斷線時最多嘗試 3 次，重試間隔 0.3、0.6 秒；充值、審核與綁定等 POST 不自動重送。系統會區分 DNS 解析錯誤與讀取逾時。上下級表格固定按 depth 排列，最上級（0）永遠在第一列，之後第 1、2、3 層依序排列，併發完成順序不影響此順序。

## 交易所：一鍵托管

選「交易所 → 一鍵托管」，支援 SIT／QAT。可輸入 1～1000 筆托管（口令 : panda），使用前台 `/uc/custody/entrust` API。提交 API 業務碼 200 後，再由後台查核單號才列為成功；「托管單編號」保存後台 `orderSerialId`；CSV 不輸出系統 ID。本功能全部放在工具目錄內，不依賴 Locust、外部 CSV 路徑或外部 Token 腳本。

選郵箱／手機並輸入「托管筆數」1～1000，工具自動建立同數量的新帳號，註冊、登入並保存帳密與 Token，再由每個新帳號托管一筆。只支援新建帳號，不提供既有 CSV 匯入或帳號來源選擇；工作程序也會拒絕舊的 CSV 模式參數。

帳號檔為 `results/custody_accounts_環境_時間.csv`，未完成註冊或托管的資料可在本次結果報表查看狀態。登入資訊以暫存檔與原子替換保存，執行期間的備份及鎖檔會在成功、失敗或手動停止結束後清理，帳號 CSV 與結果報表保留。

提交前先使用工具內的後台登入設定，讀取 `/admin/custody/entrust/page-query` 的系統 ID 基準；後台無法登入或查詢時不提交托管。完成後以每頁 200 筆查詢新單，按會員 ID、panda 訊號與本次新增範圍核對，排除歷史訂單。前台若有回傳系統 ID，保留精確配對；若沒有，同會員的相同請求以本批新增訂單集合核對數量，依系統 ID 由小到大配置，每個單號只使用一次。單號空白、重複、查核逾時或同會員新增單數不符時標記待確認，不補猜單號、不重送托管。

所有帳號的登入準備完成且 Token 保存成功後才送出托管。每筆 Token 亦先保存到本次 `results/custody_環境_時間.csv` 恢復報表；如果帳號 CSV 保存失敗，已取得的新 Token 可從此報表找回，且不提交托管。登入或提交出錯時停止派送，收集執行中的結果；「停止後續步驟」同樣等待已送出的工作完成。托管 POST 失敗、斷線或逾時不會自動重送；待確認結果需人工核對，避免重複訂單。

帳號檔及結果報表皆存於 App 外的 results 資料夾，使用中文欄名，不含每筆秒數；介面顯示整批執行秒數。工具更新不覆蓋既有報表。

## 共用：提現地址產生器

選「專案選擇 → 共用 → 提現地址產生器」，按「產生地址」一次產生四組，可逐筆複製或複製全部；再次按下會重新產生。此功能離線執行，無需登入或環境設定，不建立帳號、不呼叫提現 API、不輸出帳號報表。銀行卡不包含在本功能。

| 合併顯示 | 產生格式 |
| --- | --- |
| USDT(TRC)、USDC(TRC)、TRX | TRON，T 開頭、34 字元、Base58Check |
| USDT(ERC)、USDT(Polygon)、USDT(BEP)、ETH、USDC(ERC)、USDC(Polygon)、XAUT(ERC) | EVM，0x + 40 位十六進位、EIP-55 大小寫校驗 |
| BTC | Legacy P2PKH，1 開頭、Base58Check |
| Ripple (XRP) | Classic r 地址、XRP 字母表與 Base58Check |

XAUT 依提供的 0x 範例使用 ERC 格式。輸出為隨機地址內容加正確校驗碼，僅供地址欄位測試，未產生私鑰或可操作的錢包，也未確認鏈上啟用狀態。格式通過不代表可實際收款，或必定通過專案額外的鏈上、白名單及業務驗證。

格式參考：[TRON](https://developers.tron.network/docs/encoding)、[EIP-55](https://github.com/ethereum/ercs/blob/master/ERCS/erc-55.md)、[Bitcoin P2PKH](https://developer.bitcoin.org/devguide/transactions.html#pay-to-public-key-hash-p2pkh)、[XRP Base58](https://xrpl.org/docs/references/protocol/data-types/base58-encodings)。

## macOS 分享版

正式分享包從公開倉庫的 [Releases](https://github.com/qajungyu0908/mini_tool/releases) 下載，不需要 GitHub 帳號或登入。

可分享封裝位於 `release/MiniTool-macOS-1.0.13.zip`，解壓後固定為 `MiniTool-macOS/`，內含 `Mini Tool.app` 與 `START-HERE.txt`；版本號只保留在 ZIP 檔名與工具內。工具內更新只替換 App，既有帶版號的外層資料夾不會自動更名，可自行改名並保留其中的 `results/`。本版含本機 OCR 原生相依套件，打包為 Apple Silicon（arm64），最低 macOS 13；Intel 需另於 Intel 主機建置。

打包版不需要安裝 Python。對方將 App 放入「應用程式」後開啟即可使用，首次啟動自動帶入建置時工具目錄的 `.env.sit`／`.env.qat`。依提供者設定，本分享包內建這兩份測試環境設定及帳密，公開提供下載；不包含歷史結果或虛擬環境。打包版環境設定預設放在 `~/Library/Application Support/MiniTool/`，可按「開啟設定資料夾」修改。結果 CSV 改存於 `Mini Tool.app` 所在資料夾下的 `results/`，例如 App 放在桌面時，結果就在桌面的 `results/`；可按「開啟結果資料夾」前往。請先將 App 解壓到可寫入的資料夾再執行。更新會補上缺少或空白的設定，保留使用者已有的非空白設定及結果。原始碼透過 command 啟動時仍使用原工具目錄。

重新建置：先於開發虛擬環境安裝 PyInstaller 6.x，再執行 `.venv/bin/python build_macos.py`，會自動產生 App 與 `release/MiniTool-macOS-版本號.zip`；每次從乾淨暫存目錄建立封裝，只放入 App 與使用說明。App 使用本機 ad-hoc 簽章，目前尚未提供 Developer ID 簽章及 Apple 公證；使用者應依包內說明與 [Apple 官方說明](https://support.apple.com/zh-tw/102445) 處理首次開啟。


## 檢查更新（v1.0.4 起）

啟動視窗約 1 秒後，背景查詢 GitHub Releases 的最新正式版本一次；開著時不定時輪詢。也可隨時按右上「檢查更新」，或使用「更新」選單。若新版號較大且有已上傳完成的 `MiniTool-macOS-版本號.zip`，App 版可選「下載更新」，直接在工具內下載並解壓；完成後按「重新啟動並更新」，由更新程序等舊版退出後替換並開啟新版。更新提示只提供「下載更新」與「稍後」，不需要登入 GitHub。下載期間顯示獨立進度條、百分比及取消按鈕；下載達 100% 後顯示「下載完成，正在解壓與檢查…」，通過檢查才提供安裝。原始碼執行或缺少校驗資訊時，僅顯示無法使用工具內更新的說明。

目前版號只需修改 `mini_core/version.py` 的 `APP_VERSION`，介面、更新判斷及打包的兩個版本欄位會一起使用。發布時 Tag 使用 `v版本號`，ZIP 名稱使用 `MiniTool-macOS-版本號.zip`，並設為最新正式 Release。草稿、預覽版及沒有 macOS ZIP 的版本不會提供下載提示。

自 v1.0.6 起，直接匿名查詢公開 GitHub Releases API，不需要 Git、GitHub CLI、GitHub 帳號或 token。已移除「設定 GitHub 授權」介面，不讀取先前的 `.env.update` 或 GitHub 登入。遇到 GitHub 的匿名 API 查詢限制時，會提示稍後重試；網路錯誤不影響註冊、充值功能。啟動時沒有新版或查詢失敗不彈出對話框，手動檢查會顯示結果。

舊 v1.0.3 沒有更新檢查功能，需先手動換成 v1.0.4 或以上，之後才能收到新版提示。


## 專案選擇與股票建帳（v1.0.7）

最上方「專案選擇」可切換「交易所／股票」。交易所保留原本 SIT／QAT 的註冊、充值與上下級功能。股票目前開放已提供的 SIT 後台建帳及上下級帳號建立。一般建帳數量 1～1000；不使用交易所的設定或前台註冊 API。

股票使用獨立的 `.env.stock.sit`（格式見 `.env.stock.example`），包括股票後台網址、登入帳密、選填谷歌驗證碼，以及新帳號密碼。分享版會帶入提供者的股票測試設定；這份實際設定仍不加入 Git。交易所 `.env.sit`／`.env.qat` 的預設註冊密碼也改為 `qa0000`，包括新建帳號充值及上下級的新帳號。打包版會將舊預設 `abc123` 更新為 `qa0000`，其他自訂非空白密碼保留。

股票從 `/admin/system/employee/login/captcha` 取得圖片和 captchaId，以本機 ddddocr 數字 OCR 辨識，使用同一 Session 的 multipart 表單登入 `/admin/system/employee/login`，再確認登入狀態。最多 10 次 OCR；只有錯誤碼 10004（圖形驗證碼錯誤）或不合四位數格式才重新取圖。帳密、動態驗證、登入審核等其他錯誤不重試。OCR 仍失敗時會彈出圖片讓使用者輸入，取消則停止；圖片不送到外部 OCR 服務。

整批只登入一次，各工作複製登入 Cookie 到獨立 Session。建帳沿用 `/admin/api/v1/member/test`，memberType 為 1、invitationCode 留空。手機使用 registerType 1 與 gecCode CA，帳號為隨機 10 位數；郵箱使用 registerType 2，不帶 gecCode，帳號為 10 碼前綴加設定的郵箱網域。新密碼及確認密碼皆取股票設定（預設 `qa0000`）。建帳 POST 不自動重送。

股票 API 會將手機帳號正規化成 `1-手機號碼`。建帳後用 `usernames` 查詢該會員，核對手機號碼與國碼 +1；表格的 ID 顯示後台可見的 `serial`，CSV 另存系統內部 `id` 及正規化後台帳號。股票報表檔名為 `stock_registration_sit_*.csv`，中文表頭且沒有每筆耗時。

OCR 模型及執行庫已內建於 App，執行端不需安裝 Python、OCR 或額外下載模型。開發端請依更新後的 requirements 安裝相依套件；打包架構取決於目前建置主機，這台產出的 ZIP 為 Apple Silicon 版。


## 股票上下級帳號（v1.0.8）

專案選「股票」，執行功能選「建立上下級帳號」，輸入 1～20 層下級。層數不含最上級：1 層共 2 個帳號；20 層共 21 個帳號。先建立所有帳號，再依序設定第 1 層的上級為最上級、第 2 層的上級為第 1 層，串成單一上下級鏈。

登入沿用股票 OCR 流程，整批只登入一次。關係透過 `PATCH /admin/api/v1/member/updateAgentIdByUsername` 設定，payload 為本筆下級的 `serial`、完整下級 `username`、完整上級 `agentUsername`；上級使用後台實際帳號（例如 `1-手機號碼`），不是會員 ID 或邀請碼。每次 PATCH 後回查並確認直屬上級的系統編號正確，PATCH 不自動重送。僅允許操作本批次新建立且帳號與編號均核對一致的會員。

建帳結果在修改關係前逐筆存檔，CSV 同一帳號只保留一列並依層數排序。若建帳不完整、不唯一或停止，整批不設定上下級；設定上級出錯或停止後，不再修改後續關係，已建帳號、已確認關係及未知結果均保留在報表。圖表與 CSV 均最上級在第一列，後續依第 1～20 層向下排列；結尾顯示最上級完整帳號、會員編號與整批執行秒數。

股票表格帳號欄顯示後台的完整帳號；CSV 另保留原始手機號碼、國碼、後台帳號、下級層數、上級會員編號及上級帳號。報表為 `stock_hierarchy_sit_*.csv`，表頭全中文、沒有每筆耗時欄位。股票上下級模式只建立關係，未接入交易所充值功能。


## 工具內自動安裝更新（v1.0.10 起）

App 版會顯示「下載更新／網頁下載／稍後」。工具內下載會顯示進度並可取消，完成後自動解壓，確認 GitHub Release 的 SHA-256、檔案大小、App 識別碼、版本、系統／晶片相容性及簽章，才提供「重新啟動並更新」。選「稍後」會保留已下載版本，重新開啟後仍可按「安裝更新」，不必重複下載。

只有批次未執行時才能下載或安裝，避免中斷已送出的註冊、充值或上下級工作。下載時暫停啟動新批次。更新程序位於設定資料夾的 `.updates/`，不依賴外部 Python；等原本的工具退出後才替換 App，先保留舊版備份，收到新版正常顯示視窗的啟動確認後才清除備份。新版未能啟動會恢復並開啟舊版。設定資料夾與 App 同一層的 results 不會被替換。

App 所在資料夾需可寫入，請先解壓並移到應用程式或其他可寫入的資料夾；唯讀磁碟或 App Translocation 路徑會顯示提示並保留舊版。以原始碼啟動時仍使用網頁下載，不會覆蓋 Git 工作目錄。

v1.0.9 與更早版本沒有工具內自動安裝功能，需先手動安裝 v1.0.10 或更新版本一次；之後的更新才可全程由工具完成。


## 股票郵箱／手機帳號（v1.0.11）

股票「帳號類型」可選郵箱註冊或手機註冊，預設保留手機。一般批次建帳及上下級建帳都使用所選類型，上下級同一批次全部使用相同帳號類型。郵箱後台帳號就是郵箱字串；手機後台帳號為 `1-手機號碼`，設定上級皆使用後台回傳的完整帳號。

郵箱自動產生 `qa` 加 8 碼十六進位字串，再接 `@qa.qa`；可在 `.env.stock.sit` 設定 `STOCK_REGISTER_EMAIL_DOMAIN` 修改網域。手機維持原本隨機 10 位數、CA 國碼 +1 的方式。股票 CSV 增加中文「帳號類型」欄位，郵箱的國碼留空，手機為 1，避免郵箱被誤加手機前綴。

交易所新建手機帳號使用隨機 10 位數字。托管註冊準備階段顯示「註冊與更新登入資訊中」，尚無實際進度時顯示活動進度條；註冊完成、取得登入資訊、驗證會員資料與保存完成各自更新進度，階段文案固定顯示，僅更新進度及完成數，不隨個別 API 回應切換。進度條以約 250 毫秒動畫平滑移向真實進度，重複的進度事件不會重啟動畫，不使用計時器虛增百分比；完成後切換為托管訂單進度。
