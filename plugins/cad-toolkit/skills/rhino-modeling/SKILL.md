---
name: rhino-modeling
description: 使用 Rhino MCP 建立、編輯與檢查曲線、曲面、Brep 和圖層，並確認 Rhino 文件及物件身分。
---

# Rhino 建模

Rhino 只有一個視窗時自動連線。多視窗時查看 `list_windows()` 或 `SELECT_TARGET`、`request_window_binding()` 回傳的 `windows`，依 `document` 和 `documentPath` 比對工作目標。能唯一辨識時直接呼叫 `request_window_binding(window_name="Rhino 01")`，換成實際視窗名稱。只有無法判斷時才在 AI 對話內列出各 `window_name`、檔名及必要路徑供使用者選擇，再依回答綁定。不要請使用者開啟 Toolkit 選窗。僅在使用者明確要求桌面選窗時使用 `open_picker=true`，並以同一個 `request_id` 查詢 `get_window_binding`。單一視窗可省略 `binding_id`，指定視窗後則帶上回傳的 `binding_id`。

不要自行以 shell 或隱藏模式啟動 Rhino。軟體啟動中時以 `get_application_state` 等待，不能重開第二個程序。

接著呼叫 `describe_capabilities` 與 `get_document_summary`，確認連線、版本、文件、單位與公差。視窗名稱與檔名分開；不可把檔名當成視窗名稱，也不得依端口或另一段對話的識別切換目標。

同視窗切換文件不需要確認。切換後重新讀取文件資訊，重新辨識物件，不沿用之前的 GUID 或幾何判斷。視窗關閉或綁定失效時重新要求選窗。只有使用者要求結束或轉交時才解除綁定。

依工作主題使用 `get_modeling_guidance` 讀取 transforms、planar_regions、organization、verification 或 recovery 指引。此指引本身不能證明 Rhino 已連線。

修改前確認使用者指定的 GUID、名稱、圖層與選取範圍。建立或刪除幾何時只影響要求的物件；大量修改先備份文件或受影響物件。

幾何完成後檢查 validity、連通性及 solid 狀態。開放 Brep 不視為封閉實體；布林失敗時先檢查相交、公差與方向，避免重複盲目執行。

以實際讀回與必要的視圖驗證完成狀態；未儲存狀態取不到時明確標示未知。

跨軟體工作中，以下恢復流程僅適用於 AutoCAD 服務。Rhino 逾時時先讀回模型，切勿重送或用其他服務解除保護。

AutoCAD／LT 回傳 `RECOVERY_REQUIRED` 時，不要求使用者點選 Toolkit。先用 `get_recovery_state` 確認中斷的 `request_id`、視窗與圖面，再以 `drawing.info`、`entity.list`、`layer.list` 或 `block.list` 唯讀核對變更是否生效。呼叫 `unlock_recovery(request_id=...)` 讓原生橋接隔離舊指令並自動解除寫入暫停。解除後再次讀回，只繼續已確認安全的新工作。絕不重送逾時指令，回覆時說明核對結果及仍無法確認的部分。遇到 `CAD_BUSY` 時先檢查是否有彈窗，若無則等待指令結束，不代為取消。

Rhino 被對話框擋住時，用 `inspect_cad_dialog(binding_id=...)` 檢查原視窗，或用明確的 `window_name`。回應時帶相同的視窗參數。缺貼圖屬第 1 級，可依設定略過並回報缺少的影像。匯入選項、單位與公差屬第 2 級，先確認設定，以免改變模型比例。

第 1 級僅依 `recommended_action` 呼叫 `respond_cad_dialog(dialog_token=..., button=..., selection=...)`，沒有選項時省略 `selection`，沒有建議動作時不猜測。第 2 級（含安全警告、覆寫及未知對話框）先在對話內列出完整路徑與選項，取得明確同意後才加上 `confirmed_by_user=true`。第 3 級（未儲存變更、授權或登入）禁止代點，請使用者親自處理。遇到 `DIALOG_CHANGED` 重新檢查，不沿用舊決定。
