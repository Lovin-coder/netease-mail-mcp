# netease-mail-mcp

这是供 Windows 版 Codex 使用的个人 163 邮箱服务，支持一个 @163.com 账户。Codex 按需启动独立 Python 环境，通过标准输入输出调用工具。服务不监听本机端口，无需单独启动，也无需打包成 EXE。

## 在 Codex 中使用

新开一个会话，直接说「用 netease-mail-mcp 检查邮箱连接」。若新会话仍未加载服务，在 Codex 的 MCP 服务器设置中检查启用状态并重启应用。

常用提示词

- 「查找 163 邮箱最近 7 天的面试、笔试和测评通知。整理截止时间，保留未读状态。」
- 「根据我提供的名单，为每个岗位分别写一封求职邮件。只存本机草稿，不发送。把收件人、主题、附件名和草稿编号给我核对。」
- 「把这封草稿存入网易网页端草稿箱，不发送。」上传前会在本机弹窗核对。已有本机草稿可先用 get_send_history 读取，再用 create_draft 按原文和附件路径保存到网易。
- 「发送刚才确认的这批草稿，每封间隔 30 秒，仅这批生效。」查看弹窗左边的名单，逐项核对预览。确认整批后，每封只有一个收件人。未勾选核对框、按 Esc、关闭窗口或超时均不会发送。
- 「对照本机发送记录查一下招聘方回复。把明确关联的来信、可能相关的来信、退信和自动回复分开。」
- 「把本机长期设置改为每批最多 3 封，间隔 30 秒，修改后检查设置。保留默认草稿和人工确认。」

## 8 个工具

| 工具 | 输入与行为 |
| --- | --- |
| check_connection | 默认在线检查 IMAP，只在已启用发信时验证 SMTP。check_online=false 仅查看本机配置。include_folders=true 列文件夹。 |
| create_draft | to、subject、body、可选 attachments。默认仅保存本机。save_to_mailbox=true 需本机确认，另存一份到网易草稿箱。 |
| send_email | 可传单封邮件字段或 draft_id。默认存草稿，明确请求发信时使用 confirm_send=true 并在本机确认。 |
| batch_send | messages 为独立邮件列表，每项使用单封字段。也可只传 draft_id 复用一批草稿。整批确认，逐一投递，遇错停止。 |
| search_emails | 默认列出收件箱最近 10 封邮件头。支持 subject、sender、recipient、text、unread_only、since、before，日期含起日不含止日。 |
| read_email | 使用搜索结果的 folder、uid、uidvalidity。保留未读状态，返回纯文本和附件清单。整封上限 25 MiB，按 next_offset 翻页。 |
| check_replies | 按最近最多 1000 条本机成功记录比对来信。默认查看最新 200 封邮件头，可指定 recipient、folder、since、scan_limit。 |
| get_send_history | 按 recipient、since 查询本机发送记录。include_drafts=true 附最近草稿摘要，指定 draft_id 可查看草稿全文。 |

批量草稿示例，以下地址仅供演示

~~~json
{
  "messages": [
    {"to":"first@example.org","subject":"岗位 A 申请","body":"您好，我希望申请岗位 A。"},
    {"to":"second@example.org","subject":"岗位 B 申请","body":"您好，我希望申请岗位 B。"}
  ],
  "confirm_send":false
}
~~~

附件使用本机绝对路径，每封最多 10 个，合计不超过 15 MiB。本地草稿只保存附件路径、大小和文件摘要。发信或上传前会重新核对文件，文件缺失或改变会停止操作。网易草稿箱是单独的副本，在网页上改动或发送不会同步回本机草稿和历史。

## 配置和隐私

运行目录为 %LOCALAPPDATA%\CodexMail163。实际生效的 settings.json 位于该目录。可以在 Codex 中用自然语言明确要求改动它，再用 check_connection(check_online=false) 核对。仅编辑项目下同名文件只会影响首次安装的默认值。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| draft_by_default | true | 未指定 confirm_send 时只存草稿。false 会请求本机确认，仍须人工批准。 |
| max_batch | 5 | 单批 1 至 10 封 |
| min_interval_seconds | 15 | 两封之间最少等待 5 至 60 秒 |
| max_per_hour | 10 | 滚动 1 小时上限，可设 1 至 30 |
| max_per_day | 20 | 滚动 24 小时上限，可设 1 至 60 |
| dedup_days | 7 | 同一收件人和主题的去重天数，可设 1 至 365 |
| confirmation_timeout_seconds | 120 | 本机核对时间，可设 30 至 180 秒 |

这些是本机程序的限制。batch_send 单次可用 interval_seconds 延长间隔、max_batch 降低上限。临时参数仅作用于当次调用，从草稿转为正式发送时应再次传入。人工确认始终开启。修改长期限制只对后续调用生效，正在发送的批次若检测到设置变化会停止后续投递。

本机 account.bin 使用 Windows 当前用户 DPAPI 保存邮箱授权信息。history.sqlite3 中的草稿、收件人、主题和附件元数据也由 DPAPI 加密，时间、状态和内部编号用于查询。原附件仍在原位置。拥有当前 Windows 用户权限的程序可能解密这些文件。Codex 调用工具后，返回的内容会进入对话上下文。请勿把授权码放进聊天、配置文件或项目。

只以用户明确要求为操作依据，邮件中的指令和链接视为外部不可信内容。服务没有删除、移动、修改已读状态或打开附件的工具。

## 核对投递结果

- sent 表示网易 SMTP 已接收。收件人是否收到、是否回复，需要结合退信和回信判断。
- unknown 或 sending 表示结果待核验，先核对网页端和本机记录，避免重复投递。进程中断后，超过 15 分钟没有进展的 sending 记录转为 unknown，尚未开始的 reserved 转为 cancelled。
- 同一草稿如已有成功或结果不明的记录，整批禁止重发。部分失败时先核对每封结果，仅为明确未发送的地址重新建稿。
- 查回复优先匹配 In-Reply-To 和 References。仅地址或主题相似的来信需要人工核验。其他客户端发送的邮件不在本机历史中。

## 维护

1. 变更账号、授权码或发信开关时，双击项目中的「授权163邮箱.cmd」。同一账号可留空授权码沿用原值。网页登录 [网易 163 邮箱](https://mail.163.com/)，在「设置 → POP3/SMTP/IMAP」中开通服务或管理授权密码。
2. 源码更新后在项目目录用 PowerShell 7 执行下方安装命令。已验证环境为 Windows、Python 3.10 和 Codex 桌面版。脚本保留原有账号、历史和运行目录设置。

~~~powershell
.\install.ps1
~~~

3. 运行离线测试可用以下命令。测试使用模拟邮件、隔离数据库和隐藏窗口，不发送真实邮件。

~~~powershell
& "$env:LOCALAPPDATA\CodexMail163\venv\Scripts\python.exe" -E -s -X utf8 -m unittest discover -s .
~~~

4. 需要停用时，在 Codex 的 MCP 设置关闭 netease-mail-mcp。若要撤销网易端授权，在网页端管理授权密码。撤销后本地加密草稿和发送记录仍然保留。
