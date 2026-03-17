# Telegram 私信自动回复管理系统

基于 **Flask + Telethon** 的多账号 Telegram 私信自动回复管理后台，支持扫码 / 手机号登录多个账号、可视化管理消息组、按时间间隔循环自动发送消息，仅回复私聊消息，不干扰群组/频道。

## 功能特性

- **多账号管理**
  - 支持通过手机号验证码或 Telegram 扫码登录多个账号
  - 每个账号可单独开启 / 关闭自动回复
  - 账号信息与会话 `session_string` 持久化到 `data/accounts.json`

- **仅处理私聊**
  - 监听 Telethon 的 `NewMessage` 事件
  - 严格只处理私聊 (`event.chat_id > 0` / `is_private`)，忽略群组和频道

- **消息组编排 & 循环发送**
  - 可以创建多个 **消息组**（组 1、组 2、组 3...）
  - 每个消息组内可添加多条 **文本 / 音频 / 视频** 消息
  - 新用户私信后：
    - 立即发送 **消息组 1**
    - 按配置的时间间隔依次发送组 2、组 3…
    - 发送到最后一组后，按 **1→2→3→1→2→3…** 的顺序循环

- **媒体库管理**
  - 上传音频 / 视频 / 文本文件到 `media/` 目录
  - 前端媒体库列表支持一键选择填入消息组（无需手动复制文件名）

- **时间与轮次调度**
  - 全局配置「消息组发送间隔（分钟）」
  - 后台守护线程每 60 秒检查一次待发送队列
  - 每个会话维护 `last_sent` 和 `group_index`，精确控制当前发到第几组

- **代理支持**
  - 全局代理配置：类型（`socks5` / `http`）、host、port、账号密码
  - 所有 Telethon 客户端均通过统一的 `get_proxy_config()` / `get_proxy_candidates()` 创建
  - 内置 `/test_telegram` 接口 + Web 按钮，一键检测当前网络/代理是否可访问 Telegram

- **本地一键运行 / 打包**
  - `run.py` 封装启动逻辑，启动 Flask 后自动打开浏览器 `http://127.0.0.1:5000`
  - 支持使用 PyInstaller 打包为单个 `run.exe`，用户双击即可使用，无需手动安装依赖

## 目录结构

```text
tg/
├── app.py              # 核心后端逻辑（Flask 路由 + Telethon 客户端 + 定时调度）
├── run.py              # 启动脚本，便于本地运行 / 打包
├── requirements.txt    # Python 依赖列表
├── templates/          # 前端页面（Flask Jinja2 模板）
│   ├── index.html      # 管理后台主界面（账号 / 消息组 / 媒体库 / 系统设置）
│   ├── add_account.html
│   ├── verify_code.html
│   ├── verify_password.html
│   └── qr_login.html
├── media/              # 媒体文件存储（音频 / 视频 / 文本）
│   ├── audio/
│   ├── video/
│   └── text/
├── data/
│   ├── accounts.json   # 已登录账号信息（包含 session_string）
│   └── config.json     # 系统配置（消息组、间隔、代理、媒体库索引）
└── sessions/           # Telethon 原始会话文件（可选）
```

## 核心实现原理概述

### 1. 会话与账号管理

- 使用 Telethon 的 `StringSession` 对每个 Telegram 账号建立独立会话。
- 登录成功后，将以下数据持久化到 `data/accounts.json`：
  - `api_id` / `api_hash`
  - `phone`
  - `user`（昵称或用户名）
  - `session_string`
  - `auto_reply_enabled`（自动回复开关）
- 重启应用时，通过 `load_accounts()` 重新加载账号列表。

### 2. Telethon 客户端与事件循环

- 为每个账号创建一个独立的 `TelegramClient`、事件循环和线程：
  - `init_client(account_id, loop=None)`：从 `accounts` 里读取 `session_string` 和 API 信息，结合代理配置创建客户端。
  - `start_client(account_id)`：
    - 新建线程 + 新事件循环
    - 连接 Telegram 并检查 `is_user_authorized()`
    - 注册 `@client.on(events.NewMessage(incoming=True))` 监听器
    - 将 `client` 与 `loop` 存入全局 `clients` / `client_loops`

- 监听器 `handle_new_message` 只处理：
  - 私聊：`chat_id > 0`
  - 已开启自动回复的账号：`auto_reply_enabled=True`
  - 初次接收私信时：
    - 发送 **消息组 1** 的所有消息（文本直接 `respond`，媒体通过 `send_file`）
    - 在 `message_queue[account_id][chat_id]` 中记录：
      - `last_sent = time.time()`
      - `group_index = 0`

### 3. 定时调度与消息组循环

- 后台有一个守护线程 `schedule_messages()`：
  - 每 60 秒醒一次
  - 根据 `config['interval_minutes']` 计算 `interval_sec`
  - 遍历 `message_queue`：
    - 跳过自动回复关闭的账号
    - 使用 `group_index` + `sorted_groups` 得到「下一条要发送的消息组」
    - 条件满足：`current_time - last_sent >= interval_sec` 时发送下一组

- 消息组按 `order` 字段排序：
  - `get_sorted_message_groups()` 负责返回有序的消息组列表
  - 发送逻辑采用循环索引：

```python
next_index = (group_index + 1) % len(groups)
```

这样即可实现 **组 1 → 2 → 3 → 1 → 2 → 3 …** 的无限循环。

### 4. 代理与网络鲁棒性

- 所有 Telethon 客户端创建时都使用：
  - `get_proxy_config()`：从全局 `config['proxy']` 读取启用状态和基本配置。
  - `get_proxy_candidates()`：针对 Clash / mixed 端口，按 `socks5` / `http` 多种组合依次尝试，自动选择可用的代理配置。
- 连接时配合 `asyncio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT_SECONDS)` 控制超时时间，避免“长时间卡住不返回”。
- 对常见错误（如 `TimeoutError` / `IncompleteReadError` / `ApiIdInvalidError` / `FloodWaitError`）进行了更友好的错误提示和日志处理。

### 5. Web 管理界面

- 使用 Flask + Jinja2 渲染单页管理后台 `index.html`：
  - 左侧深色侧边栏：模块导航（账号、消息组、媒体库、系统设置）
  - 右侧多卡片：
    - 账号管理表格（含自动回复开关、删除）
    - 消息组列表与拖动顺序（通过「上移 / 下移」按钮）
    - 媒体库展示与选择器（可从媒体库直接选择音频 / 视频到消息组）
    - 系统设置（时间间隔、代理配置、一键测试 Telegram 连接）

- 所有表单提交后统一重定向回首页，配合前端 Toast 和状态展示，确保用户操作简单清晰。

## 本地运行

```bash
pip install -r requirements.txt
python run.py
```

运行后浏览器会自动打开 `http://127.0.0.1:5000`。

## 打包为 exe（可选）

项目已经适配 PyInstaller 打包，示例命令：

```bash
pyinstaller -F -w ^
  --add-data \"templates;templates\" ^
  --add-data \"media;media\" ^
  --add-data \"data;data\" ^
  run.py
```

打包完成后在 `dist/run.exe` 即为单文件可执行程序。双击后会自动启动本地服务并打开浏览器，适合分发给不会配置 Python 环境的用户。

