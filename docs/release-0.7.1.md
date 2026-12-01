# MCP Toolkit 0.7.1

## 一鍵升級

- 更新會沿用已安裝的 AutoCAD、Rhino 和 Inventor MCP，也會保留各套 MCP 原本的啟用狀態。
- 修正歷史安裝目錄讓已移除的 MCP 被誤列為更新目標的問題。若日後手動裝回該套 MCP，它會重新列入升級。
- 安裝前會等待舊版 Toolkit 結束。如果舊程序仍占用檔案，安裝程式會停止並顯示如何重試。

## AutoCAD LT 2027

- 驗收涵蓋開圖後的 Help 視窗，以及被動監控、開檔與另存時的 FILEDIA 保留行為。

## 更新方式

先儲存並關閉 AutoCAD／AutoCAD LT、Rhino 和 Inventor。

- 已安裝 **0.7.0** 的使用者請手動升級。從本頁同時下載 `McpToolkitSetup.exe` 和 `cad-toolkit-payload.zip`，放在同一資料夾。在該資料夾開啟 PowerShell，執行下列命令。更新模式會沿用原安裝位置、已安裝的 MCP 和設定。0.7.0 的一鍵更新要求 Windows 程式簽章，本次安裝程式沿用未簽章發行方式。
- 舊版 Beta 可先從「設定與更新」檢查 0.7.1，再使用一鍵更新。若更新畫面未完成，可採用相同的手動升級命令。
- 安裝完成後重啟 Codex，再從 Toolkit「設定與更新」確認版本為 0.7.1。若 Windows 或公司的程式簽章政策擋下安裝，請保留目前可用版本。

```powershell
.\McpToolkitSetup.exe --apply-update --expected-version=0.7.1
```

如果程式曾安裝在自訂位置而安裝程式未自動找到，可加上 `--root="D:\McpToolkit"`，將路徑換成原安裝資料夾。
