# Dash Financial Report

OpenQuantLab 的 Dash 应用提供策略报表、回测、设置和 Strategy Assistant。Dash 通过
FastAPI 和 Uvicorn 运行，浏览器回调使用 WebSocket。

## 本地运行

在仓库的 `openquantlab` 目录使用 Python 3.13。首次建立本地环境和账号库时执行：

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r finance/requirements.txt
python -m finance.dashreport.accounts init-admin
```

终端会提示输入两次 `superadmin` 的初始密码。本地普通用户默认使用
`$HOME/.local/share/openquantlab-dash/auth.sqlite3`。Linux 普通用户若已设置
`XDG_DATA_HOME`，默认路径为 `$XDG_DATA_HOME/openquantlab-dash/auth.sqlite3`。
已有本地账号库时，激活原环境，然后启动完整 Dash 应用：

```sh
python -m uvicorn finance.dashreport.app:server --host 127.0.0.1 --port 8050
```

登录后打开 [Settings → Users](http://127.0.0.1:8050/dash-financial-report/settings/users)
管理普通账号。策略数据的准备方式见 [项目 Quick start](../README.md#quick-start)。

原有调试入口 `python -m finance.dashreport.backtest_app` 也支持 **Settings → Users**，
沿用同一个账号库配置。

## 生产部署

以下命令使用现有生产目录 `/root/openquantlab` 和 Conda 环境 `dash_env`。旧站点升级前，
先按[迁移旧版账号](#迁移旧版账号)备份原账号文件。

### 准备 Python 环境

首次创建环境时运行 `conda create -n dash_env python=3.13`。然后执行：

```sh
cd /root/openquantlab
conda activate dash_env
python -m pip install -r finance/requirements.txt
```

Linux 上以 root 运行时，Dash 和账号管理命令默认使用
`/var/lib/openquantlab-dash/auth.sqlite3`，无需设置环境变量。初始化或迁移命令会创建
目录和数据库。账号库保存在 Git 仓库之外，目录权限为 `0700`，数据库文件权限为 `0600`。

使用自定义账号库时，在 Dash 服务的持久环境配置和执行账号管理命令的终端中设置同一个
`OPENQUANT_DASH_AUTH_DB` 绝对路径。例如：

```sh
export OPENQUANT_DASH_AUTH_DB=/var/lib/openquantlab/dash/auth.sqlite3
```

账号库由 Dash 运行用户持有，初始化、迁移和重设密码时也使用该用户。已有部署应继续使用
现有账号库路径。

### 初始化环境变量和调度任务

首次部署时，在安装 Python 依赖后、启动 Dash 和 MCP 前执行下列命令。使用准备运行
策略任务的 Linux 用户，并保持 `dash_env` 已激活，让新建的 crontab 使用同一个 Python
环境。

```sh
cd /root/openquantlab
conda activate dash_env
python -m finance.dashreport.bootstrap --dry-run
python -m finance.dashreport.bootstrap
```

初始化会在项目根目录配置 `.env`。交互执行时，`API_KEY` 采用隐藏输入，可以回车留空。
终端会提示选择下面两项开关。

| 变量 | 新部署默认值 | 用途 |
| --- | --- | --- |
| `FINANCE_LLM_STREAM_DEBUG` | `0` | `0` 关闭 LLM 流式调试，`1` 开启 |
| `OPENQUANT_MOBILE_CHAT_ENABLED` | `1` | `1` 启用 Strategy Assistant，`0` 关闭 |

留空 `API_KEY` 时，后续可在项目 `.env` 中补充凭据。聊天和 AI 分析使用模型供应商配置
指定的凭据。自动化部署可加 `--non-interactive`，按默认值补齐缺少的开关。若运行环境已经
设置 `API_KEY`，非交互初始化可用它补齐缺少的凭据字段。`--dry-run` 只预览将补齐的配置，
无需输入，也不会显示 API 密钥。

初始化补齐当前用户 crontab 中缺少的六项任务。任务包括 A 股策略、美股策略、国内代理、
海外代理和 A 股、美股除权。调度时间优先读取 `finance/utility/scoring_weights.json` 的
`schedule_settings`，缺少某个时间时采用仓库默认值。调度时间按服务器的 cron 时区解释。要沿用生产的北京时间，请确认新服务器的 cron 时区。

执行任务前请确认服务器已安装 Java 和 `crontab` 并运行 cron 服务。首次设置 Java 时，初始化
优先使用 `--java-home PATH` 指定的目录，其次使用有效的 `JAVA_HOME` 或从 `PATH` 找到的 Java。
生成的调度配置使用当前 Python 环境设置 `PATH`、`PYSPARK_PYTHON` 和
`PYSPARK_DRIVER_PYTHON`。只配置 `.env` 时可用 `--env-only`，之后用 `--cron-only`
补齐调度。

可以重复运行初始化。它保留已有 `.env` 值（包括空值）、已有的 cron 环境变量、匹配的任务
和其他 crontab 条目。新增任务使用补齐的环境变量。追加任务前会备份已有 crontab。
策略调度时间后续由 Dash 的 **Settings → Schedule** 或
Strategy Assistant 管理。

### 初始化管理员

全新部署在启动 Dash 前运行以下命令，在终端输入并确认密码。管理员用户名固定为
`superadmin`，密码以 Argon2id 哈希保存。

```sh
python -m finance.dashreport.accounts init-admin
```

### 迁移旧版账号

升级前在旧部署目录备份该站点的 `login.ini`：

```sh
cd /root/openquantlab
umask 077
legacy_dir="$(mktemp -d /root/openquantlab-dash-legacy.XXXXXX)"
install -m 600 finance/dashreport/login.ini "$legacy_dir/login.ini"
```

如果原文件已随更新移除，优先使用该站点的备份。若站点一直使用仓库基线账号，且 Git
检出包含迁移前提交，可把基线副本直接写入私有目录：

```sh
umask 077
legacy_dir="$(mktemp -d /root/openquantlab-dash-legacy.XXXXXX)"
git show ab863f0a:openquantlab/finance/dashreport/login.ini > "$legacy_dir/login.ini"
```

更新代码并按前文准备环境后，用迁移命令初始化账号库。如果换过终端，先将
`legacy_dir` 指向刚才的备份目录。

```sh
python -m finance.dashreport.accounts migrate-ini "$legacy_dir/login.ini"
```

迁移保留用户名、角色和原密码。旧 Werkzeug scrypt 哈希会在用户首次成功登录时升级为
Argon2id。迁移账号的到期时间初始为空，切换后的浏览器会话需要重新登录。

### 启动 Dash 和 MCP

在上述环境中执行 Dash 生产入口，监听端口 `80`：

```sh
python -m finance.dashreport.dash_wsgi
```

已有 Dash 服务由原有管理方式重启后，会加载新的账号库。使用 HTTPS 反向代理时，同时转发
Dash 的 HTTP 路由和 `/_dash-ws-callback` 的 WebSocket 升级。通过站点的 HTTPS 地址访问
`/dash-financial-report/a-share`。

需要 MCP 或 Strategy Assistant 时，在 Linux 生产服务器的 `/root/openquantlab` 目录
以 root 运行 MCP 安装脚本。首次仅启用回环服务时可省略参数，已有公网配置的服务器省略
参数时会沿用原 IP。

```sh
DASH_PYTHON="$(command -v python)" sh finance/mcp_service/install.sh
```

首次配置自带的公网 HTTPS 时，把以下命令中的 `PUBLIC_IPV4` 替换为服务器实际公网 IPv4。
端口和证书要求见 [MCP 安装说明](../mcp_service/README.md#安装或更新)。

```sh
DASH_PYTHON="$(command -v python)" sh finance/mcp_service/install.sh PUBLIC_IPV4
```

### 任务并发与账号配额

提交回测、AI 分析和任务日志监控都按**登录账号**计量，不按浏览器、设备或标签页计量；
Dash 与 Strategy Assistant 读取 `finance/conf/llm_config.yaml` 中同一个 `tasks` 段：

| 键 | 默认 | 作用 |
| --- | --- | --- |
| `per_account_concurrency` | 2 | 单账号同时运行的回测与 AI 分析总数 |
| `global_concurrency` | 6 | MCP 内 AI 分析的全局并发上限 |
| `global_backtest_concurrency` | 2 | 全服务器同时运行的回测数 |
| `cron_concurrency` | 1 | 手动调度任务的全局并发上限，仅超级管理员可运行 |
| `planner_slots` | 2 | Strategy Assistant 同时规划的消息数，内存紧张时可下调 |

表中“默认”是配置缺省时使用的值；本项目当前 `llm_config.yaml` 配置为每账号 2、
AI 分析 4、回测 2、调度任务 2、规划 2。

超过账号配额或全局任务并发上限时，新提交会被拒绝，Dash 卡片和聊天会返回具体原因，
不会排队等待已有任务完成。Strategy Assistant 的规划请求超过 `planner_slots` 时会等待空位。
未配置模型密钥或额度耗尽只让该次分析或该条回复失败，页面访问、登录与浏览不受影响。
LLM 配置异常不会让 Dash 的提交回测路径失败，回测仍走原有本地实现而不经过 MCP。
修改这些值后需重启 Dash 与 MCP 生效。

账号配额依赖两个进程读写**同一个**账号库（root 部署默认
`/var/lib/openquantlab-dash/auth.sqlite3`）。若 Dash 设置了 `OPENQUANT_DASH_AUTH_DB`，
必须在 MCP 的 systemd 环境里设置同样的路径；`finance/mcp_service/install.sh` 在安装时
打印两边解析到的路径与生效的上限，目录缺失或 `tasks` 段写错时直接终止安装。

### 备份 SQLite 状态库

账号库与其旁边的 `<账号库文件名>.chat.sqlite3` 现在使用 WAL 日志模式，备份必须交给
SQLite 做一致性快照，**不能直接 `cp`**：

```sh
sqlite3 /var/lib/openquantlab-dash/auth.sqlite3 \
  "VACUUM INTO '/backup/auth-$(date +%F).sqlite3'"
```

WAL 是数据库的持久属性：回滚代码不会让库退回 DELETE 模式，因此旧版本代码同样按上面的
方式备份。

### 管理用户与重设密码

`superadmin` 登录后在 **Settings → Users** 创建普通账号、修改用户名或密码、设置
到期时间、启停或删除账号。到期时间按北京时间填写，留空表示长期有效。停用、改密、到期
或删除后，相应的现有会话会失效。

重设 `superadmin` 密码时，在服务器终端激活 Dash 使用的环境。若服务使用自定义账号库
路径，沿用前文的环境变量设置：

```sh
cd /root/openquantlab
conda activate dash_env
python -m finance.dashreport.accounts reset-admin-password
```

输入并确认新密码后立即生效，管理员需要重新登录。

## 手机聊天

Strategy Assistant 的入口为 `/dash-financial-report/chat`，使用 Dash 账号登录。生产环境
通过已配置的 HTTPS 入口访问。本地可使用回环 HTTP 地址。普通用户可查询策略、图表和设置，
超级管理员还可确认保存参数或执行已配置的调度任务。

通过[部署初始化](#初始化环境变量和调度任务)设置 `OPENQUANT_MOBILE_CHAT_ENABLED`。
修改该值后重启 Dash。进程环境中的设置优先于项目 `.env`。

聊天默认调用内部地址 `http://127.0.0.1:8765/mcp`，使用
`/etc/openquantlab-mcp/local-user.token` 和 `/etc/openquantlab-mcp/local-superadmin.token`。
Dash 进程需要能读取这两个令牌文件。若使用专用凭据，可设置
`OPENQUANT_MOBILE_CHAT_USER_TOKEN_FILE` 和 `OPENQUANT_MOBILE_CHAT_SUPERADMIN_TOKEN_FILE`
指定服务器上的文件。浏览器只接收 Dash 会话 Cookie。

验证“状态跟账号走”可执行 `python finance/dashreport/smoke_devices.py read`（不消耗模型
额度）；`preview` 与 `restore` 两个模式用于在重启 Dash 前后确认同一张操作卡仍可被同账号的
另一台设备恢复或取消，凭据通过 `SMOKE_USER`、`SMOKE_PASSWORD` 环境变量传入。

聊天模型由 `finance/conf/llm_config.yaml` 的 `features.mobile_chat` 选择，启动 Dash 前
需配置所选 provider 对应的 API 凭据。Dash 账号库与 MCP 服务令牌分别管理。

Strategy Assistant 可以根据只读 MCP 调用返回的数据继续规划。直接展示表格、图表或任务状态
通常只需一次规划。缺少关键参数时，聊天会询问需要补充的信息。启动分析、回测或调度任务以及
保存配置都需要通过确认卡提交。

超级管理员也可以在 Strategy Assistant 请求新增普通用户或重置普通用户的密码。助手打开账号卡，
在卡片中填写用户名和密码。新增用户时可以指定北京时间到期时间。密码由账号表单提交，重置后该用户
原有的登录会话会失效。自定义 Dash 账号库路径时，Dash 和 MCP 服务应使用同一个绝对路径。

在 `finance/conf/llm_config.yaml` 中设置 `features.mobile_chat.max_iterations` 可调整每条消息
允许的规划轮数，默认为 4，可配置为 1 到 8 的整数。每条消息开始时读取该设置，首次规划也计入
上限。设置为 1 时，每条消息只规划一次。

Strategy Assistant 在同一登录、同一标签页刷新后恢复近期聊天记录、标的和待澄清的对话。
浏览器保留最近 20 轮，较大的查询结果受浏览器存储大小限制。筛选范围引用由 Dash 在当前
对话中保留，仍按原快照校验。Dash 重启或引用过期后，重新查询即可建立筛选范围。
内置分析的确认卡区分预设默认范围与已查询的筛选结果。

未提交的操作预览按**登录账号**保存在账号库旁的 `<账号库文件名>.chat.sqlite3` 对话状态中，
有效期为五分钟；Dash 重启或同一账号在另一台设备、另一浏览器打开聊天时，仍可恢复这张卡并
确认或取消，卡内的密码等凭据字段不会写入状态库。确认后，Dash 在同一状态库记录提交和任务归属，
MCP 在其状态目录内的 `chat-submissions.sqlite3` 记录回执。同一确认 ID 用于回执查询和幂等校验。
响应丢失时可以查询原提交的状态。状态未知时应先核查回执和任务列表，再发起新的操作。

同一账号刷新或换设备打开聊天时，按**真实时间顺序**恢复该账号的历史：问答轮次、任务卡、
确认/回执卡，以及每轮出现过的表格与图表。`/conversation` 返回按墙上时钟排序的 `entries`
时间线（`turns` 字段保留不变，供旧客户端使用）。表格按其分页参数、图表按其 `get_chart`
参数重新请求渲染（`POST /dash-financial-report/chat/table-page`、`POST /dash-financial-report/chat/charts`），而不是搬运早已
过期的 `view_url`（图表产物仅有效 900 秒）或大段行数据，因此第二台设备看到的是同一账号
重新生成的等价内容；服务端只保存可重新请求的稳定引用与提交时间，不保存图表快照或整表正文。
AI 分析摘要与回测图表随任务卡从 `/jobs/{id}` 恢复。保留轮数由
`features.mobile_chat.max_history_turns` 配置（默认 20，允许 1–100），该值独立于规划器
读取的最近轮数，调大它只影响跨设备恢复，不改变送给模型的上下文。任务执行状态由 MCP
管理，MCP 重启时，未完成的分析或手动调度仍按服务中断处理。
