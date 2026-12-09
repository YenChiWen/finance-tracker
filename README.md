# Finance Tracker

自架的個人記帳網站，用 FastAPI、SQLite 和 Jinja2/HTMX 寫成，可以用 Docker 部署到 NAS。

**功能**：日常收支、信用卡、外匯、股票（含申購、質押）、不動產、貸款、固定收支提醒、快捷鍵、首頁儀表板，以及現金流量表和資產負債表。

詳細操作見 [docs/USAGE.md](docs/USAGE.md)，資料模型見 [docs/DATA_MODEL.md](docs/DATA_MODEL.md)，部署到 Synology NAS 見 [docs/DEPLOY_NAS.md](docs/DEPLOY_NAS.md)。

## 快速開始

需要 Python 3.12 以上。

```bash
./start.sh          # 第一次會自動建立環境、資料庫和帳號，並打開瀏覽器
./start.sh --demo   # 示範模式：使用假資料，http://localhost:8001（demo / demo1234）
```

## Docker

```bash
cp .env.example .env    # 設定 FINANCE_SECRET_KEY
docker compose up -d --build
docker compose exec finance python -m app.cli set-password admin   # 預設管理員 admin/admin，先改密碼
docker compose exec finance python -m app.cli create-user <帳號>
```

容器啟動時會自動執行資料庫 migration。資料存在 `./data/`，備份在 `./backups/`。

## 常用指令

```bash
.venv/bin/python -m pytest              # 測試
.venv/bin/python -m app.cli backup      # 備份資料庫
.venv/bin/python -m app.cli migrate     # 升級資料庫結構
```

## 專案結構

```
app/
  routers/      網頁路由
  services/     商業邏輯
  templates/    Jinja2 樣板
  static/       CSS、JS
migrations/     Alembic 資料庫升級腳本
tests/
```
