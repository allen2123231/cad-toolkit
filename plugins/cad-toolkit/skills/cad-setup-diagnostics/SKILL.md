---
name: cad-setup-diagnostics
description: 檢查 CAD Toolkit 安裝、AutoCAD／Inventor／Rhino MCP 連線與目前文件，處理安裝及橋接問題。
---

# CAD 安裝與診斷

檢查是否可操作時，先用 `get_application_state(wait_seconds=0)` 確認可見主視窗；背景程序或舊橋接回應不代表可以使用。若使用者要求建模或開啟軟體，呼叫該軟體的 `open_application`，再用 `get_application_state(wait_seconds=45)` 等待 window_open；starting 時繼續有界等待，不要再啟動第二個程序。純診斷時不自動開啟軟體。不要自行以 shell 或隱藏視窗方式啟動 CAD。

先區分「已安裝」「MCP 可啟動」「CAD 已開啟」「橋接已連線」。工具沒有出現在對話中，不等於未安裝；檢查 Plugin 是否啟用，必要時在新對話驗證。

在 MCP Toolkit 新介面的「MCP 管理」按安裝／修復，程式會準備原生外掛、Plugin 與待啟用設定。Rhino 文件準備好後自動橋接；AutoCAD 的每份圖面由 ApplicationPlugins 套件載入；Toolkit 管理的 Inventor MCP 會附加到已正常開啟的軟體，使用者不需要輸入連線或啟動指令。初次安裝後若 Rhino／AutoCAD 已開啟，由使用者儲存並重開一次。

使用安裝管理程式的唯讀診斷。AutoCAD 必須是 `file_ipc` 並能讀取圖面資訊；離線 `ezdxf` 不能代表實機連線。Python 與 LISP 的 IPC 路徑必須相同。

AutoCAD 與 Rhino 只有一個視窗時自動連線。多視窗時查看 `list_windows()` 或 `SELECT_TARGET`、`request_window_binding()` 回傳的 `windows`，依 `document` 和 `documentPath` 比對工作目標。能唯一辨識時直接呼叫 `request_window_binding(window_name="Rhino 01")`，換成實際視窗名稱。只有無法判斷時才在 AI 對話內列出各 `window_name`、檔名及必要路徑供使用者選擇，再依回答綁定。不要請使用者開啟 Toolkit 選窗。僅在使用者明確要求桌面選窗時使用 `open_picker=true`，並以同一個 `request_id` 查詢 `get_window_binding`。Rhino 後續操作要帶上回傳的 `binding_id`，再呼叫 `describe_capabilities` 與 `get_document_summary` 核對版本及文件。

AutoCAD／LT 回傳 `RECOVERY_REQUIRED` 時，不要求使用者點選 Toolkit。先用 `get_recovery_state` 確認中斷的 `request_id`、視窗與圖面，再以 `drawing.info`、`entity.list`、`layer.list` 或 `block.list` 唯讀核對變更是否生效。呼叫 `unlock_recovery(request_id=...)` 讓原生橋接隔離舊指令並自動解除寫入暫停。解除後再次讀回，只繼續已確認安全的新工作。絕不重送逾時指令，回覆時說明核對結果及仍無法確認的部分。遇到 `CAD_BUSY` 時先檢查是否有彈窗，若無則等待指令結束，不代為取消。

AutoCAD、Inventor 或 Rhino 被彈窗擋住時，可直接用 `inspect_cad_dialog(window_name=...)` 檢查指定視窗，Rhino 可帶原 `binding_id`。這在 `CAD_BUSY` 或 `RECOVERY_REQUIRED` 期間也可使用，處理彈窗不會解除復原保護。第 1 級的自動處理依 `settings.auto_dismiss_low_risk` 決定。停用時不主動代點。

第 1 級僅依 `recommended_action` 呼叫 `respond_cad_dialog(dialog_token=..., button=..., selection=...)`，沒有選項時省略 `selection`，沒有建議動作時不猜測。第 2 級（含安全警告、覆寫及未知對話框）先在對話內列出完整路徑與選項，取得明確同意後才加上 `confirmed_by_user=true`。第 3 級（未儲存變更、授權或登入）禁止代點，請使用者親自處理。遇到 `DIALOG_CHANGED` 重新檢查，不沿用舊決定。

Inventor 先確認現有程序與文件。Toolkit 管理的版本只附加既有實例；其他獨立安裝版本的 `connect` 仍可能啟動軟體。授權元件異常時回報阻擋原因，避免重複啟動。

診斷不得改動、儲存或關閉文件。回報文件路徑、類型、單位及未儲存狀態；取不到的欄位標示未知。Rhino 依獨立視窗名稱選擇，不以檔案、PID 或端口命名。AutoCAD 與 Rhino 在同視窗切換文件不需要確認，需重新讀取文件身分。Inventor 視窗清單僅提供命名與定位，不能聲稱選取清單已切換 MCP 目標。
