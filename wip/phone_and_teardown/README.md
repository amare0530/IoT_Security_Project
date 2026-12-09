# 未完成：拆機對照與手機攻擊頁（沒有接進展示）

2026-12-09 做到一半、決定口試不展示的兩個功能。這個資料夾裡的檔案**不會被執行**，
`python -m demo` 用的是 `demo/` 底下的版本；這裡只是保存當時的完整程式，之後要接回去時參考。

## 內容

1. **拆機（attack lab）**：攻擊者拆開「傳統設備」讀出 flash 裡的金鑰並冒充成功；
   拆開我們的設備只讀到 UID 與 helper data，換晶片重建失敗。
   - `demo/attacks.py`：`teardown()`、`Net.legacy_login()`
   - `demo/server.py`：`legacy_challenge()`、`legacy_response()`（獨立的對照路徑，`iot/legacy/#`）
   - `demo/legacy/flash.json`：模擬的傳統設備 flash 內容
2. **手機攻擊頁**：`--lan` 啟動時，評審掃 QR Code 用自己的手機打開 `/phone`，
   看到一把只有真正設備能打開的「門鎖」，並可重放、拆機、換晶片、亂輸密碼。
   - `demo/web_server.py`：`--lan`、`lan_addresses()`、`phone_links()`、`/phone`、`/api/phone/*`，
     網路上的裝置只能存取手機頁與四個動作
   - `demo/web/phone.html`、`demo/web/index.html`（QR Code 視窗）、`start_demo_phone.bat`
   - 需要多裝 `segno`（產生 QR Code）

## 狀態

- 在雲端環境測過：攻擊結果正確、網路存取限制正確。
- 沒在 Windows 筆電與真實手機熱點上測過（防火牆、學校 Wi-Fi 隔離是主要風險）。
- 完整版本也在 git 歷史：commit `c22a8da`。
