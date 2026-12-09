# 給 AI 工具的說明

這是一個 SRAM-PUF 物聯網設備認證系統的畢業專題（論文 WASN-7，WASN MC 2026）。

- 先讀 `docs/PROJECT_GUIDE.md`：專案是什麼、怎麼運作、數字、限制、檔案地圖。
- 口試展示的操作與講稿：`docs/LIVE_DEMO.md`。
- 回答時以這兩份文件和程式碼為準，不要自己補數字；不確定就說不確定，並指出要看哪個檔案。
- 不要改動 `mqtt/server.py`、`mqtt/device.py`、`puf/`、`auth/`、`analysis/` 的行為；它們是論文實驗用的程式。
- `wip/` 裡是沒有接進展示的半成品，不會被執行。
- 測試：`python -m pytest -q`；展示自我檢查：`python -m demo --check`。
