# ZgoVPS 补货监控（Los Angeles Global VPS）

这是一个轻量级的本地 Python 补货监控脚本（**纯标准库，无需 `pip install` 任何包**），专门适配 ZgoVPS 的 HostBill 购物车页面，默认监控：

- **ZgoVPS 洛杉矶全球 VPS**：`https://clients.zgovps.com/index.php?/cart/los-angeles-global-vps/`

## 方案一：GitHub Actions 免费云端 24 小时监控 + 推送到手机（推荐）

电脑和手机都可以关机，由 GitHub 免费服务器每 5 分钟自动检测一次，有货立刻推到微信或 iPhone。

### 1. 准备手机推送凭证（任选一种，只需 1 分钟）
- **微信接收（安卓 / iPhone 通用，推荐）**：
  - 打开 [PushPlus](https://www.pushplus.plus/) 微信扫码登录，复制你的 **Token**（或用 [Server酱](https://sct.ftqq.com/) 复制 **SendKey**）。
- **iPhone 强提醒（推荐）**：
  - App Store 搜索安装免费软件 **Bark**，打开复制推送链接（形如 `https://api.day.app/你的Key`）。
- **企业微信 / 钉钉 / 飞书群机器人**：复制群机器人 Webhook 链接。

### 2. 上传代码到 GitHub
1. 登录 GitHub，点击右上角 `+` → **New repository**。
2. 仓库名随便填（例如 `zgovps-monitor`），建议选 **Public（公开）**：
   - **公开仓库** GitHub Actions **完全免费且不限时长**（密钥存在 GitHub Secrets 里，别人看不到，代码里不含任何隐私）。
   - 如果选 **Private（私有）**，免费账号每月限 2,000 分钟，建议把 `.github/workflows/stock-monitor.yml` 里的 `*/5 * * * *` 改成 `*/10 * * * *` 就不会超额。
3. 把本目录里的文件上传到仓库（至少包含 `monitor.py`、`config.json`、`.github/workflows/stock-monitor.yml`、`.gitignore`）。

### 3. 填入手机推送密钥（Secrets）
进入仓库页面 → 顶部 **Settings** → 左侧 **Secrets and variables** → **Actions** → 点击 **New repository secret**，按你选的方式**任填一个**即可：

| 推送方式 | Secret 名称（严格区分大小写） | Value 填什么 |
| :--- | :--- | :--- |
| PushPlus（微信） | `PUSHPLUS_TOKEN` | 你的 PushPlus Token |
| Server酱（微信） | `SERVERCHAN_SENDKEY` | 你的 SendKey |
| Bark（iPhone） | `BARK_URL` | `https://api.day.app/你的Key` |
| Telegram | `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID` | 机器人 Token 与 Chat ID |
| 飞书 / 钉钉 / 企微 | `WEBHOOK_URL`（可选 `WEBHOOK_TYPE`） | Webhook 链接；type 填 `feishu` / `dingtalk` / `wecom` |

> 可选：如果只想蹲 `$8/季` 入门款，在 **Variables** 标签页新建变量 `WATCH_PLANS`，值填 `Starter` 即可（不填则监控全部 4 款）。

### 4. 一键测试手机能不能收到推送
1. 点仓库顶部 **Actions** → 左侧选中 **ZgoVPS 补货监控**。
2. 点右侧 **Run workflow** → 勾选 **`test_notify`** → 点绿色 **Run workflow**。
3. 等大约 15 秒，手机收到“ZgoVPS 补货监控：测试提醒”就全部搞定了！之后每 5 分钟会自动在后台静默运行。

---

## 本地电脑运行（Windows）

1. **先测一下提醒**：双击 `测试提醒.bat`，确认有提示音和桌面弹窗。
2. **先查一次当前库存**：双击 `单次检测.bat`，可以看到 `Starter / Standard / Pro / Premium` 的实时状态、配置和价格。
3. **挂机持续监控**：双击 `启动监控.bat`，保持窗口最小化即可（按 `Ctrl+C` 停止）。
   - 日志保存在 `monitor.log`
   - 上次状态保存在 `state.json`（重启后不会误报重复通知）

> 如在其他电脑上运行且 Python 不在默认路径，可把 `启动监控.bat` 里的 `PY=` 改成你本机的 `python.exe` 路径，或直接执行 `python monitor.py`。

## 常用配置说明（编辑 `config.json`）

- `check_interval_seconds`：检测间隔（默认 `60` 秒，程序最低限制 `15` 秒，并自动加 `0~10` 秒随机浮动）。**不建议调得太短**，以免触发 Cloudflare 限流。
- `watch_plans`：关注哪些套餐。
  - `[]`（默认）：监控该页面下的**所有套餐**（包括以后新增的特价款）。
  - 如果只想蹲 `$8/季` 的入门款，可以改成 `["Starter"]`。
- `notify.open_browser_on_restock`：改成 `true` 可在检测到补货时自动用默认浏览器打开购买页。
- `notify.repeat_notify_seconds`：默认 `0`，即**每次从无货变成有货时只提醒一次**，避免一直弹窗；如果改成 `300`，则在持续有货期间每 5 分钟再提醒一次。
- **手机推送（国内免代理推荐）**：
  - `pushplus`：填 PushPlus 的 `token`，微信接收提醒。
  - `serverchan`：填 Server酱 的 `sendkey`，微信接收提醒。
  - `bark`：填你的 Bark 推送地址（iOS），如 `https://api.day.app/你的Key`。
  - `webhook`：支持 `feishu`（飞书）、`dingtalk`（钉钉）、`wecom`（企业微信）或 `generic`（通用 JSON）。
  - `telegram`：填 `bot_token` 和 `chat_id`（需要本机 `proxy` 配置能连上 Telegram API）。

## 监控其他 ZgoVPS 分类

只要把别的 ZgoVPS HostBill 购物车 URL 加到 `config.json` 的 `targets` 数组里即可，例如以后想顺便蹲洛杉矶 `9929 & CMIN2` 优化线，复制一条把 `url` 和 `name` 改掉保存重开就行。

## 安全与防坑说明

- **不绕过反爬/验证码**：如果遇到 HTTP 403/429/503 或 Cloudflare 安全校验页，脚本会**主动放慢并在连续 3 次后自动暂停并通知你**，不会硬闯。
- **下单防砍单**：收到补货通知抢购时，请保持**国内直连 IP**，并让注册/账单国家与手机号归属地一致，避免触发 ZgoVPS 的 MaxMind 自动反欺诈。
