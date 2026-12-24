# OpenQuantLab MCP

这是一套独立的 MCP 适配层，部署源码位于 /root/openquantlab/finance/mcp_service。它复用 /root/openquantlab/finance 的 Dash 数据、回测、AI 分析和图表代码。Dash 继续使用原有 IP 和端口。

## 版本化文件

| 文件 | 作用 |
| --- | --- |
| server.py | Streamable HTTP、角色认证、工具注册和结果归属 |
| operations.py | 现有报表和设置适配、六项 cron 的固定脚本和参数验证 |
| jobs.py | AI 分析和手动 cron 的后台状态、结果和本地日志生命周期 |
| charts.py / chart.html | 复用 Dash 的 Plotly 构建器，在短生命周期子进程生成图表，提供 MCP Apps 和浏览器视图 |
| provision.py | 创建、列出和撤销普通用户或 superadmin 的 MCP 身份 |
| requirements-mcp.txt | 独立 MCP 环境的依赖锁定 |
| openquantlab-mcp.service / install.sh | 安装依赖、配置入口并用 systemd 管理服务 |
| Caddyfile / openquantlab-mcp-https.service | 提供公网 443 的 TLS 与自动续证，将 MCP 和图表代理到回环地址 |
| smoke.py | 在已部署服务上验证权限、图表、配置无变更保存和 cron 预览 |
| smoke_accounts.py | 在已部署服务上验证账号级并发：同令牌下不同账号各自计量、任务互不可见、拒绝原因直达调用方 |

部署源文件和 unit 模板都在 /root/openquantlab/finance/mcp_service。安装脚本把生效的 unit 注册到 /etc/systemd/system。虚拟环境 .venv 由脚本生成。令牌和已配置的公网 IP 位于 /etc/openquantlab-mcp，任务状态和临时图表位于 /var/lib/openquantlab-mcp，HTTPS 私钥与 ACME 状态由 Caddy 保存在 /var/lib/openquantlab-mcp-https。将仓库源文件提交到 Git，部署凭据、私钥和运行状态留在服务器。

## 安装或更新

前提是此机已部署 Dash，TCP 443 未被其他服务占用，云安全组或主机防火墙允许公网 TCP 443，服务器可以访问 GitHub 和 Let's Encrypt。Dash 继续使用原来的 80 端口。以 root 执行：

    cd /root/openquantlab/finance/mcp_service
    sh install.sh PUBLIC_IPV4

脚本创建独立 Python 环境，拉取固定版本 Caddy，安装并启动 systemd 服务。默认复用 Dash Python /root/miniconda3/envs/dash_env/bin/python，可用 DASH_PYTHON 指定不同路径。已有 MCP 角色凭据保留。省略 IP 时沿用已配置的 IP。首次安装也可省略 IP，此时只启用本机回环服务。

手动重启 MCP 服务并确认服务状态：

    systemctl restart openquantlab-mcp.service
    systemctl is-active openquantlab-mcp.service

查看 MCP 日志用 journalctl -u openquantlab-mcp。查看签发和续证日志用 journalctl -u openquantlab-mcp-https。Let's Encrypt 使用 TCP 443 的 TLS-ALPN 验证公网 IP 并签发、续期短期证书。证书签发后，用 curl -i https://PUBLIC_IPV4/mcp 检查，未带令牌返回 401。

## 连接 Mac 或 PC

Codex 配置示例：

    [mcp_servers.openquantlab]
    url = "https://PUBLIC_IPV4/mcp"
    bearer_token_env_var = "OPENQUANTLAB_MCP_TOKEN"

客户端选择 Streamable HTTP，并使用对应角色的 Bearer 令牌。初始令牌位于 /etc/openquantlab-mcp/local-user.token 和 /etc/openquantlab-mcp/local-superadmin.token。公网 HTTPS 配置生效后，Mac/PC 可以直接连接。工具输出的浏览器图表链接使用相同 HTTPS 入口，持有图表链接的人可以在 15 分钟内查看它。

## 角色与工具

- 普通用户可以查看策略和图表、读取设置、提交回测并查看本身份提交的结果。
- superadmin 另外可以调用 AI Analysis、Custom Query、保存线上参数，以及按名称执行已配置的六项 cron 任务。
- MCP 角色独立于 Dash 浏览器登录。服务端根据令牌身份返回不同工具目录，并在执行管理操作时校验角色。
- Dash 与 Strategy Assistant 共用角色令牌，因此会在仅本机回环的请求里附带 `X-OpenQuant-Account` 说明实际操作者，任务、回执和额度据此归属到具体账号；来自非回环地址的该声明一律忽略，退回令牌身份。凭据或额度问题只让当次分析返回具体原因，MCP 的其余工具不受影响。
- Strategy Assistant 每轮通过 MCP `tools/list` 获取当前角色可用的工具，并将工具描述和输入 schema 动态提供给规划器；`server.py` 中的工具 docstring、类型标注和 schema 是接口定义的事实来源，不另维护一份重复的静态工具目录。复杂返回结构应使用明确的返回类型或在工具描述中说明；角色权限、写操作确认和参数校验始终由服务端执行。
- 如需给不同人或客户端单独发放凭据，可通过 provision.py add NAME user 或 provision.py add NAME superadmin 创建。provision.py revoke NAME 可撤销；服务会在下次请求时生效。完整命令的 Python 为 /root/openquantlab/finance/mcp_service/.venv/bin/python，脚本路径为 /root/openquantlab/finance/mcp_service/provision.py。

superadmin 可用 `create_dash_user` 新增普通 Dash 登录账号，或用 `reset_dash_user_password`
修改普通账号密码。新增时可附带包含时区偏移的 ISO 8601 到期时间。改密会撤销该账号的旧登录会话，
并保留账号的到期和启用状态。在 Strategy Assistant 中输入操作意图，密码填写在确认卡的密码输入框。
这些工具与 `provision.py` 管理的 MCP 令牌独立。若 Dash 自定义了 `OPENQUANT_DASH_AUTH_DB`，
请在 MCP 的 systemd 环境配置中设置相同的绝对路径。

## 调用示例

- 列出美股主策略的图表，画行业利润树图。
- 用 2026-11-30 作为回测结束日，回测 AAPL 和 MSFT。完成后画收益和回撤，再画 AAPL K 线。
- 读取当前线上设置，把 stock_filter.quantile 调为 0.9，并返回保存版本。保存会影响后续线上任务。
- 预览一次美股任务，跳过数据抓取，运行动态策略，交易日偏移 2；确认参数之后再执行。
- 对美股动态策略的持仓执行 Custom Query，解释近一年的表现并返回来源。

cron 使用现有任务名和类型受限的参数，不执行自定义 shell。既有 crontab 本身继续运行。手动运行现有策略任务仍可能更新数据和发送它原本发送的报表。MCP 没有修改 cron 时间的接口。分析和 cron 用 get_job 读取结果；回测用 get_backtest 获取结果，并用 get_chart 展示图表。

云端 Agent 需要支持自定义 Streamable HTTP MCP 及 Bearer 令牌，才能直接使用此地址。

## 流式任务进度

调用 `submit_backtest` 后，用 `watch_backtest(run_id)` 接收阶段消息和最终摘要。
superadmin 调用 `submit_analysis` 或 `run_cron_task` 后，用
`watch_job(job_id)` 接收进度和最终结果。订阅使用原有身份校验，不会重新执行任务。
客户端可在 `tools/call` 的 `_meta.progressToken` 请求进度，服务端通过
Streamable HTTP 的 SSE 响应发送 `notifications/progress`。需要立即查询状态或
客户端没有进度展示时，继续使用 `get_backtest` 或 `get_job`。

## Strategy Assistant 的 Context 与 Memory

Strategy Assistant 区分请求级 Context 和会话级 Memory，不把一次请求的临时状态当成另一标签页或另一登录身份的长期记忆。

### Context：本轮请求使用的信息

- 浏览器每个标签页持有独立的 `conversation_id`。带有该 ID 的消息、确认、回执和任务恢复请求只属于该标签页；未启用标签页隔离的旧页面继续使用登录会话级所有权。
- 每轮请求最多携带最近 6 条会话历史文本；单条文本最多保留 1500 字符。请求还可携带当前策略页面、上次标的、上次定时任务和上次回测 ID。
- 正在追问的澄清问题会作为待续目标保留。市场或策略名称可以补全原目标，但后续用户明确改变目标时，原追问不能继续复用。
- 查询和行业目录只在需要时读取；规划轮最多使用配置的迭代次数。Agent 发现的观察结果、待定确认和分析范围只用于当前请求及可恢复的对话状态。

### Memory：对话中可引用的已验证状态

- 已执行的策略筛选结果保存为可引用的查询结果，并绑定原始查询、截止日期、总数和首批标的。
- 持仓明细、减仓明细和 A 股 ETF 明细的非空查询结果都保存为可引用的会话名单；后续组合筛选会保留原始查询条件并生成新的名单引用，可用于 AI 分析或回测。AI 分析、预设和回测各自仍需单独确认，单纯筛选不触发确认卡。
- 已核验的股票列表保存为按交易所和标的分组的 Instrument Set，包括行业成分股合并后的完整、去重且不超过 100 只的名单。
- 行业目录、待续澄清、当前股票名单和“第几组”的编号都属于该标签页的对话 Memory。
- 每个标签页最多保留的股票列表数由 `conf/llm_config.yaml` 的 `features.mobile_chat.max_stock_lists` 配置（默认 6，允许 1–100）；达到上限后保留最新列表并淘汰最旧列表。引用已淘汰的列表时会明确提示保存上限并要求重新查询。引用结果或股票列表时必须使用内存中已验证的 ID，不能用序号跨标签页猜测。
- 对话中的同一轮筛选、行业选择和分析可以组合使用。例如先筛出持仓，再用筛选结果的 `result_ref` 或编号执行分析；本轮已观察到的数据也可以直接用于下一轮筛选和分析。

### 边界、隔离和恢复

- 任务、回执与确认卡按**登录账号**归属：同一账号在另一浏览器、设备或标签页可以恢复并确认同一待办；其他账号读取时返回未找到。对话正文、结果引用与股票列表仍按 `conversation_id` 组织，新标签页开启的是新对话。
- 新标签页、弹出页和复制存储的标签页不会继承另一标签页的历史、回测上下文或股票引用；同一账号的待确认操作与任务除外，它们按账号归属，可在任意标签页确认。
- 标签页闲置 30 分钟后，对话中的查询和标的状态失效；全局最多保留 256 个对话槽位。服务重启后，已持久化且未过期的结构化 Memory 会从本地 Chat SQLite 状态库恢复。
- 操作确认预览有效期为 5 分钟，按登录账号保存在账号状态库中，因此 Dash 重启或另一台设备仍可恢复并确认，凭据字段不入库。确认提交后，一次性回执和已提交任务记录保留 24 小时，用于重载恢复、幂等确认和状态查询。
- 回执与任务按登录账号恢复：确认卡、`submission_id`、回测和分析任务由提交账号在任意浏览器或设备读取，其他账号读取时按未找到处理。普通用户只能恢复其角色允许的任务；superadmin 执行的管理任务仍校验角色。
- 重新登录会生成新的登录会话所有权和新标签页对话，不继承旧登录的历史或引用。后端不把密码、账户确认表单中的密钥或失效的临时确认参数写入对话 Memory。
