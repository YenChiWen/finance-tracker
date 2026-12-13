# 部署到 Synology NAS

適用 x86 機型、DSM 7.2 以上。直接在 NAS 上用 Container Manager 建置。

## 事前準備

在 DSM「套件中心」安裝：

- **Container Manager**：執行這個 app。
- **VPN**（建議）：從外面連回來時使用，不必在路由器開 port。
- **Hyper Backup**（建議）：把備份再複製一份到外接硬碟或雲端。

## 1. 建立資料夾

在 File Station 建立以下資料夾（`docker` 共用資料夾通常在安裝 Container Manager 時就已經建好）：

```
/docker/finance-tracker/
  data/
  backups/
```

## 2. 上傳程式

把專案裡的這些檔案和資料夾上傳到 `/docker/finance-tracker/`：

```
app/  migrations/  Dockerfile  docker-compose.yml  requirements.txt  alembic.ini  .env.example
```

## 3. 建立 `.env`

複製 `.env.example` 為 `.env`，修改以下設定：

- `FINANCE_SECRET_KEY`：產生一組新的隨機字串，不要沿用開發環境的值：
  ```bash
  python3 -c "import secrets; print(secrets.token_urlsafe(32))"
  ```
- `FINANCE_DEBUG=false`
- `FINANCE_SECURE_COOKIES`：用 `http://` 連線時保留 `false`；改用 HTTPS 連線時改成 `true`。

資料庫路徑、備份路徑和時區已經寫在 `docker-compose.yml`，不需要在 `.env` 設定。

## 4. 搬移資料庫

SQLite 開著 WAL 模式，**不要直接複製 `finance.db`**，最近的寫入可能還在 `-wal` 檔裡。請先停止原本執行的 app，再用 `.backup` 匯出一份：

```bash
sqlite3 data/finance.db ".backup finance-for-nas.db"
```

把 `finance-for-nas.db` 上傳到 NAS 的 `data/` 資料夾，並改名為 `finance.db`。

## 5. 建立並啟動容器

Container Manager →「專案」→「新增」：

- 專案名稱：`finance-tracker`
- 路徑：`/docker/finance-tracker`
- 來源：使用現有的 `docker-compose.yml`

建置完成後會自動啟動。每次啟動都會先把資料庫升級到最新結構。

## 6. 測試

在家裡的網路打開 `http://<NAS 的 IP>:8000` 並登入，確認帳戶餘額正確。

## 7. 從外面連線

- 透過 VPN 連回家裡的網路，再用 NAS 的內部位址連線。
- **不要在路由器設定 port 轉發**，也不要把服務直接公開到網際網路。
- 改用 HTTPS 連線時，把 `.env` 的 `FINANCE_SECURE_COOKIES` 改成 `true`，然後在 Container Manager 停止專案、「清除」後再啟動（只按重新啟動不會讀新的 `.env`）。
- `docker-compose.yml` 已設定 `FORWARDED_ALLOW_IPS`，經過 HTTPS 反向代理時 `/admin` 的樣式才能正常載入。

## 8. 每日備份

DSM「控制台 → 任務排程表」→「新增 → 排程的任務 → 使用者定義的指令碼」：

- 使用者：`root`
- 排程：每天，例如 03:00
- 指令：
  ```bash
  docker exec finance python -m app.cli backup
  ```

備份會存到 `backups/`，預設保留最近 30 份（`.env` 的 `FINANCE_BACKUP_KEEP`）。接著用 Hyper Backup 把 `backups/` 資料夾再備份到別處。

## 之後更新程式

1. 上傳新版的 `app/`、`migrations/` 等檔案，覆蓋舊的，**不要動 `data/` 和 `backups/`**。
2. 執行一次備份（步驟 8 的指令）。
3. Container Manager →「專案」→ `finance-tracker` →「動作 → 建置」，完成後重新啟動。

## 注意事項

- NAS 上的資料庫就是唯一的正式資料，**不要在其他地方同時記帳**。
- 時區已設為 `Asia/Taipei`，日期、每天 15:00 後更新行情、到期提醒都依台灣時間計算。
