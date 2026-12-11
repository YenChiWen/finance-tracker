# 資料模型

資料庫是 SQLite（WAL 模式），結構由 `migrations/versions/` 管理，定義在 `app/models.py`。
除了 `users` 以外，每張表都有 `user_id`，使用者之間的資料互相看不到。

## 核心原則

1. **餘額不另外儲存**：帳戶餘額＝期初餘額＋所有模組（交易、股票、外匯、貸款……）對這個帳戶的現金流，一律即時計算，不會出現餘額和明細對不上的情況。
2. **支出、收入、轉帳**：
   - 支出、收入一定要有分類。
   - 轉帳是錢在自己的帳戶之間移動，例如繳卡費、提款、還貸款本金，不算收入也不算支出。
3. **信用卡是負債帳戶**：刷卡記在信用卡帳戶，繳卡費是從銀行轉帳到信用卡，支出不會重複計算。
4. **投資和資產轉換獨立記錄**：換匯、股票、不動產買賣都不算收入或支出，只影響資產負債表。
5. **金額用整數**：新台幣以「元」儲存，外幣以「百分之一單位」儲存（USD 12.34 → 1234），避免浮點誤差。

## 資料表

### 基本

| 資料表 | 用途 | 主要欄位 |
|---|---|---|
| `users` | 使用者 | `username`、`password_hash`、`display_name`、`preferences`（導覽列等設定，JSON） |
| `accounts` | 帳戶 | `name`、`type`、`institution`、`opening_balance`、`opening_date`、`is_active`、`track_balance`、`managed` |
| `categories` | 收支分類（可兩層） | `kind`（expense／income）、`parent_id`、`name`、`icon`、`is_active` |
| `transactions` | 收入、支出、轉帳 | `date`、`type`、`amount`、`account_id`、`to_account_id`、`category_id`、`note`、`deleted_at` |
| `recurring_rules` | 固定收支 | `type`、`amount`、`account_id`、`to_account_id`、`category_id`、`day`、`next_date`、`end_date`、`auto` |
| `shortcuts` | 快捷鍵 | `name`、`icon`、`auto`、`data`（步驟清單，JSON） |

`accounts.type`：`cash` 現金、`bank` 銀行、`stored_value` 電子支付、`credit_card` 信用卡、`loan` 貸款、`property` 不動產、`other_asset` 其他資產。

帳戶的其他欄位：
- 信用卡：`statement_day` 結帳日、`due_day` 繳款日、`default_payment_account_id` 預設繳款帳戶。
- 外匯與股票開關：`use_fx`、`use_stock`。
- 股票手續費：`stock_fee_discount` 折數、`stock_min_fee` 最低手續費、`stock_fixed_fee` 固定手續費。
- `managed`：代管帳戶（幫別人操作），會照樣記錄，但不算進自己的資產與收支。

`transactions.type`：`expense`、`income`、`transfer`，以及 `adjustment`（不動產、其他資產的價值調整，只影響資產負債表）。

### 外匯

| 資料表 | 用途 | 主要欄位 |
|---|---|---|
| `fx_trades` | 換匯、外幣利息 | `kind`（exchange／interest）、`form`（spot 即期／cash 現鈔）、`from_currency`、`from_amount`、`to_currency`、`to_amount`、`rate`、`account_id` |
| `fx_rates` | 匯率紀錄 | `currency`、`date`、`rate` |

### 股票

| 資料表 | 用途 | 主要欄位 |
|---|---|---|
| `stock_trades` | 買進、賣出、股利 | `kind`（buy／sell／cash_dividend／stock_dividend）、`account_id`、`symbol`、`shares`、`price`、`fee`、`tax`、`amount`；現金股利存到別的帳戶時記 `cash_account_id`（空的＝存進交割戶）；`ex_date`、`div_per_share`、`div_expected`、`div_fee`：除息日、每股配息、理論金額（除息日前一天持股 × 每股配息 − 匯費；合併匯款只扣一次）、匯費 |
| `stock_prices` | 收盤價 | `symbol`、`date`、`price` |
| `stock_subscriptions` | 申購抽籤 | `symbol`、`shares`、`price`、`deducted`、`result`（pending／lost／won）、`refund_date`、`refund`、`trade_id`（中籤後對應的買進） |
| `stock_deposits` | 投入本金（入金紀錄） | `account_id`、`date`（可空白）、`amount`，只用來計算報酬率，不影響餘額；`trade_id` 有值的是股利存到別的帳戶時自動產生的出金／入金，跟著那筆股利一起改、刪 |
| `stock_rebates` | 股票手續費折讓 | `account_id`、`date`、`amount`（> 0）；存入帳戶、算進股票總報酬與現金流量表的「財務與投資活動」，不算收入 |
| `stock_pledges` | 股票質押借款 | `account_id`、`symbol`、`shares`、`principal`、`loan_account_id`、`rate`、`lender` |
| `stock_pledge_events` | 質押後續事件 | `pledge_id`、`kind`（repay／interest／add／release）、`amount`、`shares` |

### 不動產與貸款

| 資料表 | 用途 | 主要欄位 |
|---|---|---|
| `properties` | 房屋、土地、車位 | `kind`、`date`、`price`、`costs`、`pay_account_id`、`sold_date`、`sale_price`、`sale_costs` |
| `property_values` | 估價紀錄 | `property_id`、`date`、`value` |
| `loans` | 房貸、信貸、個人借貸 | `kind`（mortgage／credit／personal）、`direction`（借入／借出）、`principal`、`paid_before`、`rate`、`term_months`、`grace_months`、`method`（annuity 本息平均／principal 本金平均／free 不固定）、`pay_day`、`property_id` |
| `loan_payments` | 繳款紀錄 | `loan_id`、`date`、`principal`、`interest`、`fee`、`account_id` |

貸款繳款時，本金是還債，不算支出；利息和手續費才算支出。借出去的錢列為資產，收到的利息算收入。
