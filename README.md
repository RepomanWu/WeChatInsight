# WeChatInsight

> 把本机微信的群聊/私聊消息变成可查询、可总结、可推送、可备份的本地数据资产。

WeChatInsight 是一个**完全本地运行**的 Windows 桌面级 Web 工具（Python + Flask + SQLite），面向需要长期跟踪大量微信群/私聊的人：运营、销售、项目交付、社群管理、个人知识管理。

它直接读取本机微信 4.x 的加密数据库，在本地解密、建索引、生成日报/周报，并把关注的会话推送到邮箱或企业机器人；同时提供媒体备份、图片解密导出、缓存清理与彻底删除等运维能力。所有数据留在本机，服务只监听 `127.0.0.1`。

---

## 目录

- [功能总览](#功能总览)
- [特点与优势](#特点与优势)
- [系统要求](#系统要求)
- [安装](#安装)
- [启动与开机自启](#启动与开机自启)
- [首次使用](#首次使用)
- [使用指南](#使用指南)
- [配置说明](#配置说明)
- [HTTP API 一览](#http-api-一览)
- [MCP / CowAgent 接入](#mcp--cowagent-接入)
- [安全与隐私](#安全与隐私)
- [常见问题](#常见问题)
- [项目结构](#项目结构)
- [免责声明](#免责声明)

---

## 功能总览

### 1. 会话纳管与消息同步

- 从本机微信会话列表批量选择要纳管的群聊/私聊，支持「全选」「按名称筛选」「加入所选」即时反馈。
- 单群同步与「一键同步所有会话」；同步过程解密分片、增量读取、写入本地 SQLite，并建立 FTS5 全文索引。
- 会话列表分页、可搜索下拉，几百个会话也能快速定位。
- 查询条件：时间范围、关键词、主题、发言人、消息类型；结果支持「上下文」（前后各若干条）与导出 Markdown / CSV。

### 2. 主题与关注点

- 主题管理：给一个主题配置一组关键词（如「AI 与大模型」：AI、GPT、Claude、DeepSeek、智能体），跨群检索命中消息。
- 焦点词与发言人统计：从历史消息里挖掘高频关注点，按发言人聚合发言量与活跃度。

### 3. 日报 / 周报

- 按天、按周生成 Markdown 报告，自动落盘到报告库并入库。
- 报告库支持分页、预览、单份下载、ZIP 打包、重新生成、批量删除。
- 日报/周报会统计消息量、活跃成员、主题分布与技术焦点，可直接作为团队例会的输入。

### 4. 定时任务与自动推送

- 定时日报（每天 / 每 N 天，指定时间）与周报（指定星期与时间）。
- 到点后固定四步：**同步全部会话 → 逐群生成报告 → 打包附件 → 推送**；报告时间窗以同步完成时刻为终点（日报前 24h、周报前 7 天）。
- 推送渠道可同时启用：SMTP 邮件（可带 ZIP 附件）、企业微信机器人、飞书机器人（支持签名）、钉钉机器人（支持加签）。
- **推送范围可筛选**：全部会话 / 仅推送选中会话 / 推送选中以外的会话。未进入推送范围的报告照常生成并保存在报告库，只是不发送。
- 同步失败不阻断：该步骤标记「同步失败，继续生成报告」，用已有数据分析并照常推送。

### 5. 智能问答（Web + 机器人）

- `/qa` 页面：选群 → 直接提问，先从本地消息检索，再交给大模型作答；未配置大模型时走规则摘要。
- 自动识别时间范围：今天、昨天、前天、本周、上周、本月、上个月、最近 N 天、`2025-03-03`、`3月3日`、全部，默认近 7 天。
- 回答附带引用消息，可一键查看上下文；问「生成昨天的日报」「总结这周」会按需生成报告并给出链接。
- 机器人接口 `/api/qa/bot`：Token 鉴权、跳过 CSRF、仅监听本机，方便接入 CowAgent、飞书事件订阅等。

### 6. 媒体盘点、备份与清理

- 媒体盘点：按会话统计图片/文件/视频数量与体积。
- 备份：先演练再执行，目录结构 `备份根\群名\年-月\{images|files|videos}`，生成 SHA-256 索引；可选写入云盘同步目录并打 `.ok` 标记。
- 图片解密：本机微信图片是 V2 加密 `.dat`，工具可在内存中取密钥，支持预览与批量导出可预览图片。
- 缓存清理：扫描并清理微信缓存文件（支持演练），清理前需退出微信。
- 隔离区：删除的文件先进入 `data\quarantine`，保留期满复查哈希后再永久删除。
- 彻底删除本机会话数据：7 步流程（校验 → 备份 → 删除媒体 → 明文表 → 数据库 → 清理 → 审计），需显式开启开关并要求微信已退出；不删除聊天文本、不修改 `db_storage`。

### 7. 任务中心

- 所有长任务（同步、备份、导出、清理、删除、定时任务）统一进入任务中心。
- **步骤化进度**：运行中显示「3/4 步 · 备份媒体文件 · 会话 2/496 · 120/500」，结束后保留「4/4 步完成」或「中断于 3/4 步 · 备份媒体文件」。
- 「详情」弹窗按时间线展示每步状态（完成/进行中/跳过/失败）、明细与耗时；失败信息直接定位到具体步骤。
- 支持取消运行中的任务，任务列表分页（20 条/页）。

### 8. 其他

- 版本更新提示：`/api/version` 读取配置的更新地址，有新版本时页面提示。
- 飞书文档导出：`export_feishu.py` 把报告库 Markdown 批量导入飞书云文档，支持断点续跑。
- 全局体验：可搜索下拉、离开页面未保存提醒、按钮防重、移动端适配。

---

## 特点与优势

| 优势 | 说明 |
|---|---|
| 本地优先 | 服务仅监听 `127.0.0.1`，消息、报告、备份、密钥都留在本机，不依赖任何云端服务 |
| 数据可控 | 只读为主；删除、导出等写操作有独立开关与多重校验（SHA-256、微信进程、隔离区、审计记录） |
| 长任务可观测 | 所有多步骤任务都有步骤位置、明细、耗时与失败定位，不再「跑完不知道走到哪一步」 |
| 增量与断点 | 同步按分片增量、备份有运行记录、飞书导出有已导出清单，可中断后继续 |
| 关注点过滤 | 报告全量生成，但推送可按会话白名单/黑名单过滤，机器人里只看到你关心的总结 |
| 零常驻依赖 | 单机 venv + Windows 计划任务即可开机自启、后台运行、无黑窗口 |
| 可扩展 | 提供 HTTP API、机器人问答接口与 MCP Server，可接入 CowAgent、飞书、自建系统 |
| 面向真实数据 | 直接解析微信 4.x 加密库，不依赖导出文件；支持 FTS5 全文检索，几百万条消息依然可查 |

---

## 系统要求

- Windows 10 / 11（需要本机登录微信 4.x）
- Python 3.11+（实测 3.13）
- 本机已安装 [wechat-decrypt](https://github.com/AndSociety/wechat-decrypt) 或同类解密工具（默认 `D:\Tools\wechat-decrypt`）
- 微信数据目录默认 `D:\Program Files\Tencent\xwechat_files`

---

## 安装

```powershell
git clone https://github.com/RepomanWu/WeChatInsight.git D:\Tools\WeChatInsight
cd D:\Tools\WeChatInsight

# 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

准备配置：

```powershell
copy config.example.json config.json
notepad config.json
```

至少修改：

- `wechat_tool_dir`：解密工具目录
- `wechat_data_root`：微信数据根目录
- `account`：微信账号目录名（`xwechat_files` 下那个 `wxid_xxx` 目录）
- `backup_root` / `report_root`：备份与报告存放目录

---

## 启动与开机自启

### 后台静默启动（推荐）

双击 `start_silent.vbs`（或 `start.bat`）：无黑窗口，服务在后台运行，启动完成后自动打开 <http://127.0.0.1:8760>。

命令行等价写法：

```powershell
wscript scripts\run_hidden.vbs          # 后台启动，不开浏览器
wscript scripts\run_hidden.vbs open     # 后台启动并等端口就绪后打开浏览器
```

- 已在运行时不重复启动，直接复用现有实例
- 每次启动在 `data\app.log` 写一行 `[时间] ---- start ----`，便于定位
- 日志超过 5 MB 自动轮转为 `data\app.log.1`，不会无限增长
- 日志按 UTF-8 写入，中文/表情不会导致进程报错

停止后台服务：

```powershell
wscript scripts\stop_hidden.vbs   # 或双击 stop_silent.vbs
```

只结束本目录 `.venv` 下运行 `app.py` 的进程，不影响其他 Python 程序。

### 前台启动（调试用）

```powershell
.\.venv\Scripts\python.exe app.py
```

浏览器访问 <http://127.0.0.1:8760>。同一时间只能运行一个实例。

### 开机自启（推荐）

不想每次开机手动点，可注册一个「登录后自动后台启动」的计划任务，无黑窗口、日志落盘：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
```

- 注册任务名 `WeChatInsight`，登录 Windows 后 20 秒自动启动（隐藏窗口）
- 已运行则不会重复启动（检查 8760 端口）
- 服务崩溃时计划任务会尝试重启（最多 3 次，间隔 1 分钟）
- 输出日志：`data\app.log`

取消自启并停止服务：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
```

> 手动后台启动：`wscript scripts\run_hidden.vbs`

---

## 首次使用

1. 打开首页，确认「解密密钥 / 明文数据库 / 微信进程 / 磁盘余量」四项状态正常。
2. 进入「群聊与查询」，从本机会话列表加入要管理的群/私聊（可全选），等待同步完成。
3. 进入「主题管理」，为主题配置关键词。
4. 打开群详情，按日期、主题、关键词、发言人查询；点「上下文」查看前后消息。
5. 点「生成总结」，选择按天/按周，报告进入「报告库」。
6. 在「设置」里配置定时任务、推送渠道与推送范围。

---

## 使用指南

### 群聊与查询

- 时间范围支持自然语言与日期选择；关键词可配合主题使用。
- 「导出」生成 Markdown 或 CSV（CSV 带 BOM，Excel 直接打开不乱码）。
- 会话下拉与所有「选择一个对话」的位置都支持「全部会话」与名称搜索。

### 媒体与备份

1. 先「盘点」，确认数量与体积。
2. 勾选「只演练」执行一次，确认路径与范围。
3. 取消演练执行真实备份；如需云盘，在设置里填写云同步目录，备份时同步写入并生成 `.ok` 标记。
4. 图片导出前先「检查密钥 / 获取图片密钥」，再预览或批量导出。
5. 缓存清理与彻底删除均建议先用「预览 / 演练」确认范围。

### 设置

- 路径与保留天数：报告目录、备份根、云盘目录、隔离区保留天数。
- 删除规则：允许删除、本地备份后删除、云交接后删除；彻底删除需单独开关。
- 大模型：`base_url`、`model`、`api_key`（OpenAI 兼容接口）。
- 定时任务：日报开关/时间、周报开关/星期/时间、是否生成日报。
- 报告推送：邮件 SMTP、企微/飞书/钉钉 Webhook、推送范围（全部/仅选中/排除选中）。
- 版本更新：更新检查地址。

### 任务中心

- 进度列为单行摘要，完整步骤见「详情」。
- 运行中的任务可取消；失败任务的消息首行给出「第 i/n 步「步骤名」失败：原因」。

---

## 配置说明

`config.json`（已被 `.gitignore` 忽略，请勿提交）：

| 字段 | 说明 | 示例 |
|---|---|---|
| `wechat_tool_dir` | 解密工具目录 | `D:\\Tools\\wechat-decrypt` |
| `wechat_data_root` | 微信数据根目录 | `D:\\Program Files\\Tencent\\xwechat_files` |
| `account` | 账号目录名 | `wxid_xxxxxxxx` |
| `backup_root` | 备份根目录 | `D:\\WeChatBackup` |
| `cloud_sync_dir` | 云盘同步目录，空为不启用 | `D:\\BaiduSyncdisk\\WeChatBackup` |
| `report_root` | 报告库目录 | `D:\\WeChatInsight\\reports` |
| `quarantine_retention_days` | 隔离区保留天数 | `7` |
| `host` / `port` | 监听地址与端口 | `127.0.0.1` / `8760` |

其余运行期配置（推送、定时、大模型、删除开关等）保存在 `data\app.db` 的 `settings` 表里，通过设置页修改，不要手工编辑数据库。

---

## HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（密钥、明文库、微信进程、磁盘余量） |
| GET | `/api/groups` | 已纳管会话 |
| POST | `/api/groups/add`、`/add_batch` | 加入会话 |
| POST | `/api/groups/<gid>/sync`、`/api/groups/sync_all` | 单群/全部同步 |
| GET | `/api/groups/<gid>/messages` | 消息查询 |
| GET | `/api/messages/context` | 上下文 |
| GET | `/api/export` | 导出 Markdown / CSV |
| GET/POST/DELETE | `/api/topics` | 主题管理 |
| GET/POST/DELETE | `/api/focus` | 焦点词 |
| GET | `/api/senders` | 发言人统计 |
| POST | `/api/reports/generate` | 生成日报/周报 |
| GET | `/api/reports`、`/api/reports/<id>` | 报告列表/详情 |
| POST | `/api/schedule/run` | 立即同步并生成日报/周报 |
| GET | `/api/schedule/status` | 定时状态 |
| POST | `/api/qa`、`/api/qa/bot` | 智能问答（Bot 需 `X-QA-Token`） |
| GET/POST | `/api/media/*` | 盘点、密钥、预览、图片导出 |
| POST | `/api/backup` | 执行备份 |
| GET/POST | `/api/cache/*`、`/api/hard-delete/*` | 缓存清理、彻底删除 |
| GET | `/api/jobs/<id>`、`POST /cancel` | 任务进度与取消 |
| GET/POST | `/api/settings` | 设置读写 |
| GET | `/api/version` | 版本与更新检查 |

所有写请求需要带 `X-CSRF-Token`（取自页面 `<meta name="csrf">`）；`/api/qa/bot` 例外，用 `X-QA-Token`。

---

## MCP / CowAgent 接入

`mcp_server.py` 把本地群聊与报告库以 MCP（stdio）暴露给 Agent 客户端，支持双向问答：既能查历史、读上下文，也能按需生成总结报告。

- 只读工具：`list_groups`、`search_messages`、`get_context`、`get_stats`、`list_reports`、`get_report`
- 写入工具：`generate_report`（唯一会写数据的工具）
- 自检：`.\.venv\Scripts\python.exe mcp_server.py --selftest`
- 工具清单：`.\.venv\Scripts\python.exe mcp_server.py --tools`

CowAgent 的 `mcp.json`：

```json
{
  "mcpServers": {
    "wechatinsight": {
      "command": "D:\\Tools\\WeChatInsight\\.venv\\Scripts\\python.exe",
      "args": ["D:\\Tools\\WeChatInsight\\mcp_server.py"]
    }
  }
}
```

---

## 安全与隐私

- 仅监听 `127.0.0.1`，不对外提供网络访问。
- POST/DELETE 带 CSRF 校验；机器人接口使用独立 Token，且跳过 CSRF 时仍校验 Token。
- 明文库、密钥、报告、备份均在本地磁盘，工具不会上传任何数据（仅在你配置了推送渠道/大模型时发送对应文本）。
- 删除流程：默认关闭 → 需显式开启 → 校验 SHA-256 → 要求微信退出 → 先进隔离区 → 到期复查后再永久删除，并写审计记录。
- 工具不删除聊天文本，不修改微信 `db_storage`；清空聊天记录请在微信内操作。

---

## 常见问题

**关掉黑窗口服务就停了？**
用 `scripts\install_autostart.ps1` 注册计划任务，登录后自动在后台运行；日志见 `data\app.log`。

**提示端口 8760 被占用？**
已有实例在运行。先运行 `scripts\uninstall_autostart.ps1` 停止，或手动结束占用端口的进程。

**首页显示密钥缺失 / 明文库为 0？**
重新取密钥（会强制关闭微信，随后从桌面重启微信）：

```powershell
cd D:\Tools\wechat-decrypt
$env:WECHAT_DATA_ROOT = 'D:\Program Files\Tencent\xwechat_files'
.\.venv\Scripts\python.exe scripts\windows\extract_raw_key.py 240
.\.venv\Scripts\python.exe scripts\windows\decrypt_all.py
```

**备份出来的图片打不开？**
微信图片是 V2 加密 `.dat`，备份保存的是密文原件与索引；预览/导出请用「图片解密」功能。

**微信升级后同步失败？**
解密工具可能失效，需按上面的流程重新取密钥；必要时更新解密工具版本。

**报告生成了但没收到推送？**
检查：推送渠道是否启用、推送范围是否把该会话排除、机器人 Webhook/签名是否正确；任务中心「详情」会显示推送结果。

---

## 项目结构

```
WeChatInsight/
├─ app.py                  # Flask 入口与全部路由
├─ mcp_server.py           # MCP（stdio）服务
├─ export_feishu.py        # 报告导入飞书文档
├─ config.example.json     # 配置模板（复制为 config.json）
├─ start_silent.vbs        # 一键后台启动（无窗口，自动开浏览器）
├─ stop_silent.vbs         # 一键停止后台服务
├─ start.bat               # 同上（批处理入口）
├─ scripts/
│  ├─ run_hidden.vbs       # 隐藏窗口启动（支持 open 参数、日志轮转）
│  ├─ stop_hidden.vbs      # 按虚拟环境路径精确停止进程
│  ├─ install_autostart.ps1
│  └─ uninstall_autostart.ps1
├─ core/                   # 配置路径、SQLite 访问、步骤化进度
├─ jobs/                   # 任务池（排队、取消、步骤快照）
├─ services/               # 同步之外的业务：报告、定时、推送、问答、备份、删除
├─ wechat/                 # 解密桥接、消息入库、检索、媒体索引、图片解密
├─ templates/              # 页面模板
├─ static/                 # 样式、脚本、logo
└─ data/                   # 运行时数据（数据库、日志、隔离区、导出，已忽略）
```

---

## 免责声明

本项目仅用于**个人本机数据整理**。请确保你对自己微信账号内的数据拥有合法处理权限，并遵守当地法律法规与企业合规要求。因使用本工具造成的任何数据丢失、账号风险或法律纠纷，作者不承担责任。使用前请先备份重要数据，删除类操作务必先演练。
