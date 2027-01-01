# 控制面與更新改善

本次施工範圍為階段 0 至 2：建立本機基準、重用背景診斷程序、解耦更新來源並驗證簽署的更新清單。保留 WPF 與既有 Python CAD MCP，不改寫建模工具，不改變視窗綁定及中斷恢復規則。

## 階段 0 基準

以 Python 3.12.11 在 2026 年 11 月 27 日執行唯讀盤點。檔案大小為邏輯長度，未扣除硬連結，也不代表實際配置磁碟空間。

| 項目 | 實測 |
| --- | ---: |
| 安裝根目錄含歷史版本與快取 | 10,654,964,114 bytes，約 9.92 GiB |
| 現行完整版本目錄 | 510,755,529 bytes，約 487 MiB |
| AutoCAD venv | 164,666,065 bytes，約 157 MiB |
| Inventor venv | 54,164,784 bytes，約 52 MiB |
| Rhino venv | 56,823,952 bytes，約 54 MiB |
| payload Python runtime | 62,200,451 bytes，約 59 MiB |
| payload wheels | 87,058,051 bytes，約 83 MiB |
| 下載快取 | 2,561,252,277 bytes，約 2.39 GiB |
| 更新下載 | 874,632,305 bytes，約 834 MiB |
| 備份 | 1,586,256,884 bytes，約 1.48 GiB |

原生視窗掃描進行 10 輪比較：每次新啟動 Python 的中位數為 69.79 ms，已暖機 worker 為 2.44 ms；暖機後 10 次要求沒有重啟 worker。這只量測視窗掃描及程序傳輸，不代表完整 COM/MCP 健康檢查、整體桌面耗電或真實 CAD 開關反應。

既有外層計時器為 2 秒與 10 秒，理論排程合計 36 次／分鐘；重疊檢查會被合併，因此不能把這個數字寫成已觀察到的程序建立次數。完整快照另有隔離 row、版本與原生查詢程序。

現有已安裝 Toolkit 主程序的 5 秒抽樣增加 0.203125 CPU 秒，工作集約 195 MiB；抽樣未包含子程序，也未測改版後常駐 UI，不能據此宣稱 CPU 改善百分比。

重現盤點與比較：

```powershell
python -X utf8 scripts/measure_control_plane.py --output test-results/control-plane/baseline.json --rounds 10
```

腳本只列舉視窗，不附加 COM、不改視窗名稱、不使用正式 Toolkit 狀態進行健康探測，也不刪除版本。完整原始報告保留於本機 test-results。

## 階段 1 常駐監控

桌面視窗清單與完整狀態快照各使用一個獨立的 stdio worker，避免 COM 等待阻塞視窗更新。完整快照的三套 CAD row worker、原生 COM 查詢及唯讀 MCP 診斷 client 在健康時重用；套件版本僅快取不可變安裝的 metadata，CAD 文件及健康狀態每次重新查詢。以 Win32 Toolhelp 取代 tasklist 子程序。

每條連線序列化要求並驗證回應 ID。逾時、取消、EOF、解析錯誤或錯誤回應會作廢程序；本次要求不重送，下一次檢查才可重建。停止桌面監控會結束其 worker 程序樹。Python worker 收到 stdin EOF 時也會關閉自己擁有的子程序。

常駐入口只接受 snapshot、windows 及唯讀量測用 scan。選窗、確認文件、恢復、開啟 CAD 與其他使用者操作保持既有單次通道。監控失敗會清除視窗新鮮度或顯示檢查失敗，不把舊成功當作目前連線。

這一階段保留 2 秒與 10 秒的有界輪詢，先消除健康狀態下的程序冷啟動；尚未導入 WinEventHook 或檔案事件訂閱。C# 全面移植及 NativeAOT 不在本次範圍。

## 階段 2 更新信任

發布來源、可接受的資產倉庫及 Manifest 公鑰由建置時嵌入的更新政策提供。使用者安裝目錄中的設定只能選擇頻道，不能新增信任來源或簽章公鑰。建置、重包、最終清單及桌面發布連結共用來源政策，預設保留原倉庫。

- stable 僅接受正式版本；beta 接受正式與 beta；preview 明確接受開發預覽。beta 不再取得 dev、preview 或其他預發布標籤。
- 舊版 Beta 偏好遷移至 stable 或 beta；preview 必須明確選擇。切換頻道清除舊的可用更新及通知狀態，重新查詢。
- release-manifest.json 的原始 UTF-8 bytes 以 ECDSA P-256/SHA-256 驗證；release-manifest.sig 包含 algorithm、key_id 及 Base64 P1363 簽章。
- 選用 .NET 內建 ECDSA，避免本階段新增 Ed25519 密碼學依賴。不同於原藍圖的 Ed25519，兩者的簽章檔不相容。
- 清單的版本必須與 Release tag 一致，channel 必須與版本類型一致，資產必須位於嵌入白名單及相同版本路徑，下載後再驗證 SHA-256。
- 啟動下載的安裝程式前，正式政策還要求 Windows Authenticode 信任驗證。CI 保留完整 payload 巢狀二進位檔簽章盤點與公開 Release 阻擋門檻。
- 不接受缺少簽章、未知金鑰、錯誤簽章或錯誤頻道；驗簽失敗不降級為未簽署更新，也不保留可安裝的舊更新候選。

### 發布前的必要設定

目前公鑰集合刻意保持空白，未建立正式發布者私鑰。此分支是開發實作，不能直接部署為已就緒的自動更新版本；公開發布管線在缺少 Manifest 私鑰或可信程式簽章時拒絕發布。

1. 發布者於受控環境建立 P-256 金鑰，把公鑰與固定 key_id 加入嵌入政策。私鑰不得提交倉庫。
2. 設定 Actions secret MANIFEST_SIGNING_KEY_PEM 及 variable MANIFEST_SIGNING_KEY_ID。若使用外部簽章服務，可替換簽署步驟，但必須產生相同驗簽格式。
3. 先完成 EXE 與原生內容的 Authenticode 簽署，再產生最終雜湊、Manifest 及其簽章；簽署後不得再改動檔案。
4. 同時發布 JSON 與 detached signature。首次過渡版仍使用原倉庫與原資產名稱，讓舊版 SHA-256 更新器可升級；舊版不會因此獲得 Manifest 驗簽能力。
5. 先完成使用者升級測試再改名。若要遷移新倉庫，過渡版本需先加入新倉庫的資產白名單及相容 Feed 來源安排，不能只依賴 GitHub redirect。
6. 輪替時先發布同時信任新舊公鑰的版本，之後才以新金鑰簽署；撤銷舊金鑰需再發布移除它的政策。私鑰外洩或長期離線使用者的帶外復原另行處理。

本次不替使用者建立或申請 Trusted Signing 帳戶，也不放寬既有簽章發布門檻。SAC、真實 CAD 及舊版升級驗收仍需發布前實測。開發仍使用現有 .NET 8 專案與 SDK；正式發布前另需將桌面程式遷移至仍受支援的 .NET 版本，CAD 程序內外掛依各 SDK 相容性處理。

### 回退與檔案保留

下載暫存與雜湊錯誤、驗簽錯誤、網路失敗或取消都不替換現有安裝。既有安裝交易與 rollback 保留；新增原始碼可在測試分支回退。沒有同時提供可重播的舊要求佇列。

安裝程式取得已驗證的解壓內容後，會回收下載目錄中已有完整解壓副本的重複 ZIP。解壓內容保留供離線修復。進行中、標記不一致及連結指向的快取會保留。已安裝版本仍由原有回退機制管理。

2026-11-30，隔離測試通過後已更新本機。桌面程式啟動後移除 7 個重複 ZIP，實際回收 971,735,521 bytes，下載 ZIP 總量從 1,110,577,249 降至 138,841,728 bytes。安裝狀態檔雜湊一致。見 [本機回收數據](../test-results/v070-production-20261130/cache-live.json)。

## 驗證

```powershell
python -X utf8 -m unittest discover -s tests -q
dotnet run --project tests/monitoring/MonitoringChecks.csproj -c Release
dotnet run --project tests/updates/UpdateChecks.csproj -c Release
dotnet run --project tests/updates/UpdateChecks.csproj -c Release -- --repro-update-feedback
dotnet run --project tests/desktop/DesktopChecks.csproj -c Release -- test-results/control-plane/desktop
dotnet run --project tests/desktop/DesktopChecks.csproj -c Release -- test-results/control-plane/recovery --repro-autocad-inplace
```

本次驗證結果：187 項 Python 測試、12 項監控生命週期與真實 RuntimeHost 整合檢查、43 項更新檢查、32 項桌面檢查及 12 項 AutoCAD 恢復介面檢查通過。更新回饋測試完成 96 MiB fixture 下載與交接，UI 事件 10 次。簽章腳本已用臨時測試金鑰完成簽署與驗證，私鑰於測試後移除；此結果不是正式發布者簽章。

桌面測試以 fixture 資料產生 96、144、192 DPI 圖片；已檢視新增頻道選擇器的 144 DPI 設定頁。尚未安裝此分支到正式環境，未以新 worker 完成三套真實 CAD／LT 回歸、完整舊版升級或 SAC 驗收。開發修改未合併 main，未建立公開 Release。
