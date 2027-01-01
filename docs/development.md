# 開發與發布

控制面與更新改善測試分支 `feature/control-plane-updates` 的範圍、量測、驗簽遷移與驗收狀態見 [控制面與更新改善](control-plane-updates.md)。目前只完成開發與隔離測試；發布者公鑰、正式簽章及實機回歸尚未就緒，不得直接替換正式安裝或公開發布。

0.3 使用新安裝視窗及常駐程式，舊八步 WPF 精靈不再編入 EXE。CAD 檔案與原有設定保留，安裝交易仍共用生命週期後端。

## AutoCAD 通訊與中斷恢復修正分支

`fix/autocad-recovery` 用於修復 AutoCAD 通訊卡住、唯讀與修改隔離，以及不用關閉 CAD 的原視窗恢復。原名為 `feature/ai-block-library`，實際尚未加入圖塊功能；2026-11-23 依使用者要求改名。圖塊庫後續另開功能分支，不混入本次修復。此分支起點為已發布的 `0.6.1-beta.1` 後續文件提交。

新功能先在此分支開發、建置與驗證，再使用本機測試安裝包交由使用者測試。先確認測試安裝位置、既有設定與 AutoCAD 原生橋接的使用範圍，不假設兩套安裝可直接共用設定而互不影響。此次修正須驗證舊指令不重播、原生隔離證據與使用者確認流程。

使用者明確確認測試結果後，才合併到 `main` 並發布。測試分支不建立公開 Release、不推送版本標籤，也不替換已發布的下載附件。不可只改分支名稱或把版本標成 dev／Beta 就宣稱已隔離更新：目前更新器沒有分支專屬通道，公開的較高版本仍可能被其他 Beta 使用者取得。

預定流程：功能分支修改 → 自動與原生驗證 → 使用者本機安裝測試 → 使用者確認 → 合併 `main` → 發布新版本。尚未取得確認時，保留在測試分支，不以測試通過或沒有回覆代替使用者確認。2026-11-23 使用者已確認原視窗恢復可用，授權合併與發布本次修復。

## Rhino 單一系統匣測試分支

`fix/rhino-single-tray` 由已公開 0.6.2-beta.1 後續 main 建立；Toolkit 本機版本 0.6.3-dev.1，原生與 Python RhinoMCP 同步為 Toolkit 管理版 0.5.4。已完成本機安裝與原生驗證，詳見 [Rhino 單一系統匣驗證](validation-rhino-single-tray.md)。只推送測試分支，不合併 main、不建立 Release 或版本標籤；使用者確認後才發布。

重建測試：`python scripts/build_payload.py --dotnet <dotnet>`；管理外掛建置固定帶入 `ToolkitManagedBuild=true`，不能用僅重包 payload 的方式省略原生重建。修改 Rhino 原生程式時，由 pinned commit 的工作副本透過 `scripts/sync_rhino_patch.py` 更新 patch 與校驗值。

`dotnet run --project tests/rhino-tray/RhinoTrayChecks.csproj -c Release -p:RhinoPatchSource=<patched source>` 驗證與外掛共用的模式／啟動程式。`tests/native_rhino_single_tray.py` 是需明確執行的實機驗收工具，會開啟兩個新 Rhino，拒絕使用既有視窗，並只處理自己建立的測試物件。

## 程式結構

本機 `0.6.1-dev.1` 在相同測試分支加入 AutoCAD 唯讀與修改恢復隔離；實作與本機驗證見 [唯讀與中斷恢復驗證](validation-access-recovery.md)。dev 安裝檔僅供本機使用，沒有對應公開 Release；發布前需使用者確認並另行決定公開版本號。

`0.6.1-dev.2` 加入不關閉 AutoCAD 的原視窗恢復，使用原生撤銷證據與使用者確認，見 [原視窗恢復驗證](validation-inplace-recovery.md)。同樣只安裝本機，不發布；開發者 live 維護選項不代表一般更新器可在 CAD 開著時更新原生套件。

- `installer/ToolkitApplication.cs`：單一實例、系統匣、視窗及結束生命週期。
- `InstallWindow.cs`：選擇 MCP、安裝進度、完成／重試。一次 setup 完成外掛與 Plugin 設定。
- `ManagerWindow.cs`、`TrayPanel.cs`：完整管理及小型狀態面板。
- `RuntimeHost.cs`：從封裝資源取得後端、執行有界狀態檢查及安裝後自動啟用。
- `ToolkitVisuals.cs`：插頭標誌、設定齒輪及軟體／文件原生圖示。
- `engine/runtime.py`、`native_status.py`：唯讀狀態與程序隔離，背景檢查不啟動 CAD。
- `engine/rhino_instances.py`：以 PID 及建立時間驗證實例，目標存於 targets.json。
- `engine/relay.py`、`history.py`：透明 stdio 訊息轉送及 SQLite 命令收據，最多 2,000 筆、7 天。
- `engine/inventor_session.py`：包裝固定 Inventor 服務，僅附加現有實例，不以 COM 建立應用程式。
- `engine/autocad_setup.py`：使用者層級 ApplicationPlugins 套件，PerDocument=True。
- `engine/manager.py`：setup／install／diagnose／activate／rollback／uninstall。setup 把成功設定的元件列入 auto_enable_pending，通過橋接檢查後才啟用。
- `sources.json`、`locks/`：固定來源與套件依賴。相容版本使用套件 metadata，不把 SDK 的 serverInfo.version 當套件版本。

## 建置

開發機需要 Windows、Python 3.12+、.NET 8 SDK；使用者不需要開發工具。

```powershell
python -m pip install tomlkit==0.13.3
python scripts/create_content.py
python scripts/build_guides.py
python -m unittest discover -s tests -v
python scripts/build_payload.py
dotnet run --project tests/desktop/DesktopChecks.csproj -c Release -- test-results/desktop
dotnet publish installer/CadToolkitSetup.csproj -c Release -o dist/setup
python scripts/finalize_release.py
```

來源、原生套件及 runtime 沒有改變時可使用 `scripts/repack_payload.py` 更新後端與文件。輸出 `McpToolkitSetup.exe`、`McpToolkit.exe`、`cad-toolkit-payload.zip`、release-manifest.json 及 SHA256SUMS.txt。兩個 EXE 使用相同程式；首次安裝或傳入 `--setup` 會開新安裝視窗，安裝後預設進入管理視窗。`--background` 只開系統匣。

## 驗證

`scripts/smoke_install.py` 以隔離 CODEX_HOME 執行七種真實安裝組合、重複安裝與中斷續作，保留使用者 Codex 設定。不啟用元件或呼叫 CAD。介面測試使用 fixture 狀態，真實 CAD 驗證範圍另記於 validation.md。

公開圖片使用 fixture 文件名稱，不含使用者文件或帳號。原生圖示來源位於 installer/assets/icons/README.md；齒輪授權位於 installer/assets/lucide-LICENSE.txt 並嵌入 EXE。

AutoCAD 套件格式依 [Autodesk Components 參考](https://help.autodesk.com/cloudhelp/2024/ENU/AutoCAD-Customization/files/GUID-3C25E517-8660-4BB7-9447-2310462EF06F.htm)，不降低 SECURELOAD／TRUSTEDPATHS。無法載入時由使用者／管理員處理。
