# Dash Financial Report

This is a demo of the [Dash] financial report app developed in Plotly.


## Getting Started

### Running the app locally

At openquantlab directory, execute the command "sudo nohup /home/ubuntu/miniconda3/bin/python -m finance.dashreport.dash_wsgi > dash.log 2>&1 &"

Debug command "sudo nohup /home/ubuntu/miniconda3/bin/python -u -m finance.dashreport.dash_wsgi 2>&1 | tee dash.log &"

First create a virtual environment with conda or venv inside a temp folder, then activate it.

```
virtualenv venv

# Windows
venv\Scripts\activate
# Or Linux
source venv/bin/activate

```

Clone the git repo, then install the requirements with pip

```

git clone https://github.com/KumailQazi/dash-financial-report1 
cd dash-financial-report
pip install -r requirements.txt

```

Run the app

```

python app.py

```

## About the app

This is an interactive, multi-page report which displays a variety of tables, bullet points, and Plotly interactive plots in a report format. The app incorporates custom local and external CSS to display distinct pages for PDF print.



## Built With

- [Dash](https://dash.plot.ly/) - Main server and interactive components
- [Plotly Python](https://plot.ly/python/) - Used to create the interactive plots

The following are screenshots for the app in this repo:

## 手机聊天

手机聊天入口为 `/dash-financial-report/chat`。通过现有 Caddy 公网 HTTPS 访问，使用 Dash
账号登录。普通用户可查询策略、图表和设置，超级管理员还能确认并保存参数或重跑已配置的任务。

在已有 Dash 和 MCP 的服务器上部署本次代码后，从项目目录执行：

```sh
cd /root/openquantlab
conda activate dash_env
python -m pip install -r finance/requirements.txt
```

在 `/root/openquantlab/.env` 中设置 `OPENQUANT_MOBILE_CHAT_ENABLED=1`，然后用原来的
命令重启 Dash。若使用 nohup：

```sh
pkill -f 'python -m finance.dashreport.dash_wsgi'
nohup python -m finance.dashreport.dash_wsgi > dash.log 2>&1 &
```

聊天默认调用内部地址 `http://127.0.0.1:8765/mcp`，使用
`/etc/openquantlab-mcp/local-user.token` 和 `/etc/openquantlab-mcp/local-superadmin.token`。
Dash 进程需要能读取这两个令牌文件。若使用专用凭据，可设置
`OPENQUANT_MOBILE_CHAT_USER_TOKEN_FILE` 和 `OPENQUANT_MOBILE_CHAT_SUPERADMIN_TOKEN_FILE`
指定服务器上的文件。浏览器只接收 Dash 会话 Cookie。

聊天模型使用 `finance/conf/llm_config.yaml` 的 `features.mobile_chat`，默认沿用现有
LLM provider 及其 API 凭据。可为这一功能单独指定 `provider`。部署后用手机打开
`https://公网IP/dash-financial-report/chat`，已有的旧会话需要重新登录一次。

第一版适用于现有单进程 Dash。操作预览五分钟有效，每次只能确认一次。浏览器刷新后，
同一登录会话可以恢复正在跟踪的重跑任务。重启 Dash 或重新登录后，网页中的预览和
任务跟踪记录会失效，已提交到 MCP 的任务仍由 MCP 管理。页面展示 MCP 上报的进度，
以及任务成功、失败或最终结果。
