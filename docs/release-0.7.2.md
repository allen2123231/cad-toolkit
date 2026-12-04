# MCP Toolkit 0.7.2

Windows x64 正式版。

## 新版內容

- AutoCAD 完整版與 AutoCAD LT 可各自偵測及啟動。完整版的獨立視窗可以分別綁定 Codex 對話。
- MCP 開檔及切回已開圖面後，會先核對作用中視窗與 DWG 完整路徑，再回報成功。關閉已綁定的視窗會明確回覆斷線。
- AutoCAD 和 LT 共用受保護的 Program Files 橋接。第一次安裝、升級和修復時，Windows 會要求管理員授權。升級會清除舊的 Toolkit 自動載入套件。AutoCAD 原有安全設定會保留。
- 更新錯誤會顯示原因並提供手動升級入口。程式會保留原安裝位置、各套 MCP 的啟用狀態及視窗名稱。

## 如何升級

先儲存並關閉 CAD。已使用 v0.7.1-r1 的使用者，可從 Toolkit 的「設定與更新」按「檢查更新」。原始 v0.7.0 或 v0.7.1 仍可能受到其內建 Windows 程式簽章要求限制，請直接下載 [v0.7.2 安裝程式](https://github.com/allen2123231/cad-toolkit/releases/download/v0.7.2/McpToolkitSetup.exe)，沿用原安裝位置。

手動升級時，把 [cad-toolkit-payload.zip](https://github.com/allen2123231/cad-toolkit/releases/download/v0.7.2/cad-toolkit-payload.zip) 和 EXE 放在同一資料夾，在該資料夾開啟 PowerShell：

~~~powershell
.\McpToolkitSetup.exe --apply-update --expected-version=0.7.2
~~~

若原安裝位置未自動找到，在命令最後加上 --root="D:\McpToolkit"，並換成你的原安裝路徑。更新完成後，請重新啟動 Codex。

更新清單有發布者簽章，安裝程式與 payload 會核對 SHA-256。Windows EXE 未加 Authenticode 程式簽章，公司電腦若有 Smart App Control 或程式簽章政策，請依公司 IT 流程部署。

## 驗收範圍

- 本機測試涵蓋 AutoCAD 2026 完整版、AutoCAD LT 2027 雙開路由、兩個完整版視窗、開檔、切回既有 C01、關窗後的舊綁定和獨立冷啟動。
- 完整版與 LT 都以 SECURELOAD=1 實測過 file_ipc 讀圖，無需在 LISP 警告按「載入一次」。
- v0.7.1 舊 AppData 橋接、授權取消、重複修復和移除已做隔離相容性測試。
