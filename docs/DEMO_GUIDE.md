# 展示方式總覽

## 口試現場展示（主要）

一台筆電、一個視窗、三個程式（設備、伺服器、攻擊者），按 Enter 導覽，評審可以直接打字攻擊。
操作手冊、講稿與出狀況的處理方式見 `docs/LIVE_DEMO.md`。

```powershell
setup_demo.bat          # 第一次：安裝套件並自我檢查
start_demo.bat          # 導覽模式，按 Enter 下一步
start_demo_auto.bat     # 自動播放，約 5 分鐘
```

## 離線命令列 Demo

不需要資料集與 broker，用合成資料跑一次註冊、重建、HMAC 與重放拒絕：

```powershell
python scripts/run_offline_demo.py --output-dir demo-output
```

## 兩台電腦的 MQTT Demo

Server 端（需要 Mosquitto，設定檔 `mosquitto-demo.conf`）：

```powershell
python -m mqtt.server --uid <UID> --key-registry demo_bundle/server/key_registry.csv
```

Device 端：

```powershell
python -m mqtt.device --uid <UID> --broker <Server 的 IP>
```

攻擊腳本：`python scripts/demo_attack.py replay|forge|tamper|expired --uid <UID> --broker <IP>`。
資料包由 `scripts/export_demo_bundle.py` 從資料集匯出。

## 必須使用的說法

請使用：**以資料集為基礎的 system-level SRAM-PUF 認證原型**。

請不要宣稱：已完成 live hardware key reconstruction、helper data 完全零洩漏，
或 Inter-HD 已達理想的 0.5。
