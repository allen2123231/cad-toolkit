---
name: autocad-drafting
description: 透過 AutoCAD MCP 建立或修改圖面、圖層、物件及標註，並讀回驗證 CAD 實體。
---

# AutoCAD 圖面操作

Toolkit 同時辨識 Windows AutoCAD 與 AutoCAD LT；LT 使用 `acadlt.exe`。依 `get_application_state` 回傳視窗的 product 確認版本，不把 MCP 安裝成功當成軟體已連線。LT 透過每份圖面自動載入的 AutoLISP／file IPC 連線，不能使用外部 COM 附加，也不提供完整 AutoCAD 的 3D 實體、曲面或 .NET 能力。自動偵測找不到非預設安裝位置時，引導使用者在 Toolkit 按「選擇程式」，不要要求輸入路徑或 APPLOAD 指令。完整版與 LT 同時開啟時，核對產品與路徑，不依前景視窗猜測。

建模前先以 `get_application_state(wait_seconds=0)` 確認可見主視窗。尚未開啟或只有背景視窗時，呼叫 `open_application`，再用 `get_application_state(wait_seconds=45)` 等待 window_open；starting 時繼續等待，不啟動第二個程序。不要自行使用 shell 或隱藏模式啟動軟體。視窗出現後再檢查 MCP 橋接與目前文件。

AutoCAD／LT 只有一個視窗時自動連線。多視窗時查看 `list_windows()` 或 `SELECT_TARGET`、`request_window_binding()` 回傳的 `windows`，依 `document` 和 `documentPath` 比對工作目標。能唯一辨識時直接呼叫 `request_window_binding(window_name="AutoCAD 01")`，換成實際視窗名稱。只有無法判斷時才在 AI 對話內列出各 `window_name`、檔名及必要路徑供使用者選擇，再依回答綁定。不要請使用者開啟 Toolkit 選窗。僅在使用者明確要求桌面選窗時使用 `open_picker=true`，並以同一個 `request_id` 查詢 `get_window_binding`。閒置連線可自動接手。同視窗切換分頁後，修改前重新讀取目前圖面。

AutoCAD／LT 回傳 `RECOVERY_REQUIRED` 時，不要求使用者點選 Toolkit。先用 `get_recovery_state` 確認中斷的 `request_id`、視窗與圖面，再以 `drawing.info`、`entity.list`、`layer.list` 或 `block.list` 唯讀核對變更是否生效。呼叫 `unlock_recovery(request_id=...)` 讓原生橋接隔離舊指令並自動解除寫入暫停。解除後再次讀回，只繼續已確認安全的新工作。絕不重送逾時指令，回覆時說明核對結果及仍無法確認的部分。遇到 `CAD_BUSY` 時先檢查是否有彈窗，若無則等待指令結束，不代為取消。

開圖停住時，在原視窗用 `inspect_cad_dialog(window_name="AutoCAD 01")` 檢查。第 1 級可依設定自動處理外來 DWG、缺少 SHX、未解析外參和代理資訊。字型清單有預設字型（通常為 `chineset.shx`）就選取並確定。尚無清單且有「忽略」才略過，清單缺少預設字型時不自行改選。檢查開圖回覆的 `dismissed_dialogs`，向使用者說明略過的項目，核對文字與外參是否完整。

第 1 級僅依 `recommended_action` 呼叫 `respond_cad_dialog(dialog_token=..., button=..., selection=...)`，沒有選項時省略 `selection`，沒有建議動作時不猜測。第 2 級（含安全警告、覆寫及未知對話框）先在對話內列出完整路徑與選項，取得明確同意後才加上 `confirmed_by_user=true`。第 3 級（未儲存變更、授權或登入）禁止代點，請使用者親自處理。遇到 `DIALOG_CHANGED` 重新檢查，不沿用舊決定。

01 作圖、02 審圖時保留 AutoCAD 01 綁定。確認目前來源 DWG 已儲存、沒有未儲存變更，且 AutoCAD 02 是未綁定的完整版，再用 `open_review_drawing(path, window_name="AutoCAD 02")` 唯讀開啟。保留原圖與分頁。

先用 `system` status 與 `drawing` info 確認 backend、文件與單位；實機操作需 `file_ipc`。工具參數以目前暴露的 schema 為準。

修改前辨識使用者指定的物件、圖層及範圍；既有圖面做大範圍修改時先建立備份。尺寸從實際幾何取得，不從畫面像素推估。

使用 `entity`、`layer`、`block`、`annotation`、`view` 等工具完成請求。必要時使用 `system` 的 `execute_lisp`；目前封裝使用 `data.code`，先確認 schema，不套用其他版本的 `code_file` 參數。

先讀回物件數量、座標、尺寸、圖層與必要的版面；有出圖要求時檢查比例、遮擋及文字。成功回應不等於圖面正確；交付時說明實際修改與驗證結果。
