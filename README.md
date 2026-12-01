# MCP Toolkit

Windows 右下角的 MCP 管理程式，整合 **Rhino、AutoCAD、Inventor**。

點系統匣圖示查看小型狀態面板，需要時再開完整管理視窗。顯示目前文件、連線方式／端口、MCP 版本、安裝狀態與最近指令。

**0.7.1** 修正一鍵升級時誤納已移除 MCP。0.7.0 加入 AutoCAD 寫入期間的鍵鼠鎖定與中斷核對，改善 AutoCAD LT 2027 開檔與另存，並清理重複的安裝快取。舊版 Beta 可從「設定與更新」檢查升級。0.7.0 請依本版說明手動升級。

**Windows 相容性**。本版程式未加 Windows 程式簽章。執行 Smart App Control 或公司程式簽章政策的電腦可能會阻擋安裝或載入部分元件。 [程式簽章說明](docs/windows-signing.md)

**[下載 Windows 安裝程式](https://github.com/allen2123231/cad-toolkit/releases/tag/v0.7.1)** · **[新版內容與舊版升級](docs/release-0.7.1.md)** · **[第一次使用](docs/getting-started.md)**

<img src="docs/images/mcp-install.png" width="620" alt="MCP Toolkit 新安裝介面，實際 WPF 渲染，示範資料">

<img src="docs/images/mcp-tray.png" width="350" alt="MCP Toolkit 系統匣狀態面板，實際 WPF 渲染，示範資料">

<img src="docs/images/mcp-window-picker.png" width="520" alt="Rhino 對話選窗及文件切換確認，實際 WPF 渲染，示範資料">

## 安裝

1. 下載並開啟 `McpToolkitSetup.exe`。
2. 選擇安裝位置（預設 `AppData/Local/McpToolkit`，可輸入或瀏覽變更），勾選要使用的 MCP，按「安裝所選 MCP」。環境、外掛與 Codex 工具設定一起完成。
3. 開啟軟體；若安裝時 Rhino／AutoCAD 已開啟，先自行儲存並重新開啟一次。
4. Toolkit 在連線檢查通過後自動啟用元件。到 Codex 開啟新對話，以自然語言提出需求。

日常不需要輸入 `mcpstart`、`APPLOAD`，也不用拖曳 `.rhp`。首次仍需自己的 CAD 授權及 Codex 登入。

Windows x64，約 3 GB 空間。不需要自行安裝 Python、Git 或 .NET SDK；程式會使用 Codex 桌面應用程式內附的工具設定功能。

## 日常使用

- **小型面板**：三套 MCP 的狀態、文件、端口與相容版本。
- **完整管理**：各套獨立安裝／修復、Rhino 每段對話獨立選窗、三套軟體視窗命名與定位、最近指令、Windows 登入時啟動、還原／解除設定。
- **視窗綁定**：Rhino 首次操作時彈出 Toolkit 選窗面板，一窗一連線；視窗名稱可改名並同步到標題列，檔名只作附加資訊。文件切換需確認，舊指令不自動重播。AutoCAD、Inventor 此階段先提供視窗命名與定位，多視窗對話路由尚未開放。
- **背景監控**：每輪檢查有時間界限；未開啟、無文件、忙碌或未回應會分別顯示，不把歷史成功當作目前連線。
- **自動開啟**：AI 使用 Toolkit 的啟動工具顯示 CAD 主視窗；已有背景視窗時先顯示，啟動中不重複開啟。Rhino 選窗要求會自動開啟軟體，再讓使用者選擇。
- **自動連線**：Rhino 8 隨外掛啟動；AutoCAD 以每份圖面自動載入套件連線；Inventor MCP 自動附加正常開啟的 Inventor，避免 COM 冷啟動。
- **更新與通知**：每天檢查、同版本只通知一次，按一下更新並保留原位置、MCP 啟用狀態及視窗名稱。0.4.1 及更早版本可使用 GitHub 上的安裝程式手動升級。
- **完整解除安裝**：移除 Toolkit 管理的 MCP 與外掛，備份設定並保留 CAD 本體、工作文件與其他 MCP。
- **本機紀錄**：只保存工具名稱、視窗與連線名稱、時間、成功／失敗與耗時；保留 7 天、最多 2,000 筆，不記錄參數、提示詞或完整輸出。

AutoCAD 使用檔案 IPC、Inventor 使用 COM，兩者不虛構網路端口。版本顯示採 Toolkit 的固定相容組合，不代表各上游的即時最新版。既有獨立 MCP 可以唯讀檢查；完成 Toolkit 安裝及啟用的新對話才會有完整指令紀錄。

## 安裝環境

整合 AutoCAD MCP 3.2.0、RhinoMCP 0.5.3、Inventor MCP 0.1.0。

MCP Toolkit 本身尚未簽章，完整乾淨 Windows 與真人新手驗收尚待完成。軟體登入、授權或公司外掛政策仍需使用者／管理員處理。程式不強制結束 CAD，也不降低 AutoCAD 安全設定。

離線安裝可把同版本 `cad-toolkit-payload.zip` 放在 EXE 旁。CAD 授權及帳號登入仍可能需要網路。

[開發文件](docs/development.md) · [本版更新](docs/release-0.7.1.md)

三套 MCP 分開維護：[Rhino](https://github.com/allen2123231/rhinomcp) · [AutoCAD](https://github.com/allen2123231/autocad-mcp) · [Inventor](https://github.com/allen2123231/inventor-mcp)。圖示及產品名稱屬各原權利人，必要授權文件隨套件保留。
