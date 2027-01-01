# MCP Toolkit 0.8.0

Windows x64 正式版。升級前請儲存圖面並關閉 AutoCAD、AutoCAD LT、Inventor 和 Rhino。請保留原安裝目錄，無需先解除安裝。

## 如何更新

- **0.7.2、0.7.1-r1**。開啟 MCP Toolkit 的「設定與更新」，按「檢查更新」，確認版本為 0.8.0 後按「一鍵更新」。
- **原始 0.7.0、0.7.1 或其他無法使用內建更新的版本**。下載 [McpToolkitSetup.exe](https://github.com/allen2123231/cad-toolkit/releases/download/v0.8.0/McpToolkitSetup.exe) 和 [cad-toolkit-payload.zip](https://github.com/allen2123231/cad-toolkit/releases/download/v0.8.0/cad-toolkit-payload.zip)，放在同一資料夾，保留 ZIP 原檔。在該資料夾開啟 PowerShell，執行下方指令。

~~~powershell
.\McpToolkitSetup.exe --apply-update --expected-version=0.8.0
~~~

若安裝程式未找到原目錄，請在指令最後加上 `--root="D:\McpToolkit"`，並換成實際安裝路徑。更新沿用已安裝的元件及設定。Windows 可能會要求管理員授權以更新 AutoCAD 共用外掛。完成後重新啟動使用中的 AI 平台，開啟 CAD 圖面，在「MCP 狀態」按「重新檢查」。

第一次安裝只需執行 [Windows 安裝程式](https://github.com/allen2123231/cad-toolkit/releases/download/v0.8.0/McpToolkitSetup.exe)，安裝程式會下載所需元件。

## 新功能與修正

- AutoCAD 完整版可讓不同對話指定不同視窗並行執行 LISP 與存檔。同一視窗仍依序操作。新增閒置釋放和在另一個視窗檢視已儲存圖面的功能。
- 改善中斷恢復。完成核對後不再重複顯示同一筆提示。收起提示會保留寫入保護，未確認的舊指令不會重送。
- 改善管理介面、系統匣視窗選擇、Rhino 路由及 AI 平台設定。修正 AutoCAD 關閉後殘留的程序紀錄阻止安裝與更新的問題。

## 診斷與相容性

當操作長時間沒有回應或停在等待輸入時，Toolkit 可能自動擷取指定 AutoCAD 視窗。圖片可能含圖面與指令列，預設存於安裝目錄的 `diagnostics\autocad`，保留最近 10 張，可自行刪除。AI 使用截圖工具時可能取得視窗影像。

本版有更新清單簽章及 SHA-256 校驗。Windows EXE 未加 Authenticode 程式簽章，部分舊版更新器因此無法自動安裝。若公司政策限制執行，請依 IT 部署流程處理。
