# 双工语音接入与分轮验收

首次评审请从[技术说明与验证范围](DUPLEX_ARCHITECTURE.md)开始。JetMax 现场部署与实测记录表随 [EX #12](https://github.com/Steven-Wang-120/AstrbotEX/pull/12) 提供。

操作员首次接入时，请先按[管理页面与不开麦检查](DUPLEX_ADMIN.md)分别验证 EX 通信和模型授权，再决定是否启动连续对话。

## 部署边界

EX 的可选插件 astrbotex_voice_duplex 持有声卡。A.E.B 的 duplex 包持有模型长连接、工具权限和当前会话。语音不再经普通聊天入口转发给第二个 LLM。启用专家和任务规划后，文字模型可按需参与。常规 AstrBot 会话、Upper 和旧音频通道保留原有入口。

媒体经一条独立的 ZeroMQ DEALER / ROUTER 连接传输。默认 TCP 8775，仅接纳一台双向校验密钥的 EX。每条消息第一帧为 v=1、sid 和 type 的 JSON 头，音频为可选第二帧。上行 16 kHz 单声道 PCM16 每 20 ms 一帧，下行 24 kHz PCM16 以 20 ms 为上限分片，A.E.B 预送约 100 ms。EX 依据流编号处理 finish、flush 与 played。播放回执根据设备队列和输出延迟估算，不能证明实际听感。网络或采集异常产生新会话，不重放旧音频。任务控制仍由原 HostTask 走原有文本与决策通道。

## 配置和回退

本轮回归与合成语音验收见[断句、旁人响应与快速降音](DUPLEX_TURNS.md)。前期记录保留原始失败数据。

使用合成语音验证会话、只读工具和 HostTask 的步骤及实测结果见[双工语音闭环验收](DUPLEX_CLOSURE.md)。

1. 在 AstrBot 插件环境安装 requirements.txt。EX 按对应插件 README 安装依赖。两端分别在受保护的本地终端运行一次下方命令，各保管自己的私钥，只交换公钥。避免将终端输出写入日志或仓库。

```sh
python -c "import zmq; p,s=zmq.curve_keypair(); print('public',p.decode()); print('secret',s.decode())"
```

| 进程 | 运行环境变量 |
| --- | --- |
| A.E.B | AEB_DUPLEX_SECRET 本端私钥，ASTREX_DUPLEX_PUBLIC 对端公钥，DOUBAO_DUPLEX_API_KEY 豆包密钥（推荐，管理页也可单独保存） |
| EX | ASTREX_DUPLEX_SECRET 本端私钥，AEB_DUPLEX_PUBLIC 对端公钥 |

2. A.E.B 配置 duplex_enabled 打开监听。duplex_bind_host 默认 127.0.0.1，duplex_port 默认 8775。跨主机指定可达的受控内网接口。duplex_provider 默认 doubao，duplex_model 默认 1.2.6.1，duplex_voice 使用账号获准的音色。更改后重新加载插件。先保持 history、expert 和 tasks 三项关闭。手动开启连续对话或在 A.E.B 确认「测试模型」会建立云会话，可能产生费用。EX 检查通信不会调用模型。
3. 可选 duplex_history 通过现有 public_turn 读取双工专用会话 astrbotex:FriendMessage:duplex_default 的近期公开文本，连同人格发送给模型。仅在用户转写、助手文本和对应播放回执都齐备后写入。切换会话后需重连。没有自动合并 QQ 等其他身份的历史。duplex_expert 提供 ask_expert，经当前文字供应商生成建议。未授权任何执行工具。
4. 需要复用记忆或查询插件时，由受信任插件调用 A.E.B 实例的 `register_duplex_reader("read_memory", "查找当前用户的公开记忆", handler)`。handler 为异步函数，接收 origin 和 query，返回允许向用户和云端公开的纯文本。卸载时调用返回的注销函数，新增工具在下次连线生效。仅接入只读实现，未自动导出全部 AstrBot 工具或消息钩子。
5. 启用 duplex_tasks 前需完成原有 EX 平台、HostTask、规划供应商和执行权限配置，显式指定 ASTRBOTEX_TASK_PEER_ID 与 ASTRBOTEX_TASK_ROBOT_ID。模型只能提出 create、update、cancel、review 意图。EX 管理页的确认窗口为 45 秒，每次仅一项。确认前后重新校验绑定与目标，超时、打断、断线使旧提议失效。确认后通过 HostTaskOperations 入库。开麦者身份不能代替管理页确认。
6. TaskStore 提交变更后唤醒订阅者。A.E.B 复核归属，向 EX 提供任务状态，并支持 task_status 查询。wait=true 最多等待下一次进展 15 秒。核对回执期间的 verifying 和全部步骤结束后的短暂 planning 共用原等待期限。证据不足时返回 unverified。只有 verified=true 才能播报完成。显式查询仍通过原 call_id 返回。HostTask 原有公开消息与回执机制保留。
   启用 duplex_tasks 后，豆包默认在对话空闲时主动汇报结果。将 duplex_task_notifications 设为 false 并重载可仅保留查询。无需增加端口或独立 TTS。断线不重发 Goal。短时重连可找回同一身份的在途任务和未播结果。服务重启后沿用 resume_review，不补读历史通知。详见[主动汇报与插话验收](DUPLEX_NOTICES.md)。
7. 回退时先确认在途任务处置，再停止连续语音，停用 EX 双工插件和 A.E.B 的 duplex_enabled，重载后选回原插件。无需删除或迁移任务记录。

## 本轮离线验收

| 轮次 | 结果与证据 | 仍需现场验证 |
| --- | --- | --- |
| 1 音频服务 | test_duplex_audio.py 验证收放、丢帧、重采样、回执、回声参考。真实 WebRTC 处理 6 秒合成信号和 60 ms 固定延迟，末秒剩余能量低于输入十分之一 | 真机双讲、扬声器串音、漂移和底噪 |
| 2 通道 | test_duplex_wire.py 使用真实 CURVE 套接字，拒绝错误私钥，验证重复连接、回执、打断 | 跨机弱网和物理掉线 |
| 3 Provider | test_duplex_session.py 验证注册、重复调用去重、突发音频打断、丢弃迟到帧及回执后写历史 | 长时会话和厂商限流 |
| 4 豆包 | test_duplex_doubao.py 使用本地 WebSocket 服务验证请求、回包、取消、关闭 | 账号权限、真实工具协议、首音时延、费用 |
| 5 AstrBot | test_duplex_host.py 覆盖两版人格接口、专家与只读工具注销。verify_duplex_history.py 使用 AstrBot 4.26.7 真实 ConversationManager、会话锁与 SQLite | 在部署环境验证选定人格和第三方记忆插件 |
| 6 任务 | test_duplex_tasks.py 真实 SQLite 和 HostTaskOperations，模拟协调器和反馈，验证授权、重连及证据 | 原有完整规划器、EX 决策服务、设备安全停机 |
| 7 语音页及联调 | EX 语音页 HTTP、鉴权、互斥测试与 Edge 页面保存回读。test_duplex_e2e.py 覆盖 EX 插件线程、真实双向加密传输、本地模型替身、合成声卡和强制断线重连 | 现场压力与成本 |

### 早期验收记录

以下数字对应早期版本和不同测试子集。最新完整回归与已解决问题见[通知验收](DUPLEX_NOTICES.md)和[历史回归](DUPLEX_TURNS.md)，不能将各阶段的测试数量相加。

| 检查 | 实测结果 |
| --- | --- |
| EX 语音、交互、管理鉴权、插件和 Edge 浏览器 | 103 项通过，含浏览器设置保存与重载，使用隔离数据目录 |
| A.E.B 双工与任务定向回归 | 81 项通过，含 AstrBot 4.26.7 实际事件绑定、规划工具、任务存储与跨仓连接 |
| 独立宿主验证 | 使用真实 PersonaManager、ConversationManager 和临时 SQLite。会话人格、两轮写入、重新读取和切换会话后拒绝迟到写入均通过 |
| 60 秒离线连续运行 | 一条会话完成 60 轮，300 个下行播放帧，60 次播放后记录，6 组重复调用各只回传一次 |
| 扩大回归范围 | 在 A.E.B 任务定向测试基础上纳入原 test_task_admission.py 和 test_chat_tasks.py 全部用例，93 项通过、11 项失败。用相同依赖在基线 ccf1e15 单独执行这两个文件，12 项通过、同名 11 项失败。两组结果有重叠，不能相加 |

初次扩大回归出现的 11 项失败已在后续修复。普通平台成员不可使用控制工具，操作员还须通过任务归属校验。以上离线检查未连接 JetMax、麦克风或付费服务。[第一轮真实 API 验收](DUPLEX_LIVE.md)保留原始数据。

### 离线复现

在同时包含两个工作树的父目录使用 PowerShell。安装 pytest、两端依赖，并确保使用测试环境。跨仓测试要求 ASTREX_ROOT，否则会跳过。完整规划测试还需要匹配的 AstrBot 宿主依赖。

```powershell
$env:ASTREX_ROOT = (Resolve-Path ./AstrbotEX-duplex).Path
$env:PYTHONPATH = "$env:ASTREX_ROOT;$((Resolve-Path ./AEB-duplex).Path);$env:PYTHONPATH"
$a = "./AEB-duplex/astrbot_plugin_astrbotex_interaction"
$e = "./AstrbotEX-duplex"
$duplex = (Get-ChildItem "$a/tests/test_duplex_*.py" -Exclude test_duplex_soak.py).FullName
python -m pytest -q $duplex "$a/tests/test_task_store.py" "$a/tests/test_task_coordinator.py" "$a/tests/test_planning_tools.py" "$a/tests/test_task_turn_sync.py" "$a/tests/test_host_foundation.py" "$a/tests/test_task_contracts.py" "$a/tests/test_task_admission.py::AdmissionTests::test_duplex_task_uses_bound_host_event_and_requires_one_confirmation"
python -m pytest -q "$e/tests/test_duplex_audio.py" "$e/tests/test_voice_dashboard.py" "$e/tests/test_voice_dashboard_http.py" "$e/tests/test_portable_voice.py" "$e/tests/test_interaction_core.py" "$e/tests/test_interaction_status.py" "$e/tests/test_duplex_browser.py" "$e/tests/test_local_plugins_config.py" "$e/tests/test_dashboard_auth.py" "$e/tests/test_plugin_actor.py"
$env:DUPLEX_SOAK_ROUNDS = "60"
python -m pytest -q -s "$a/tests/test_duplex_soak.py"
node --check "$e/dashboard/app.js"
python "$a/scripts/verify_duplex_history.py"
```

初次在缺少 astrbot 的解释器中测试时，旧测试 test_provider_timeout_limit_waits_for_user 在原提交 ccf1e15 和本分支均失败。使用隔离的 AstrBot 4.26.7 环境重跑后通过。Windows 上 pyzmq 使用 Tornado 补充事件循环支持，会输出提示。

额外测试使用以下环境变量。

- DUPLEX_SOAK_ROUNDS 控制 test_duplex_soak.py 的持续轮数。每秒一轮，每十轮重复发送同一个工具调用，检查只回传一次。测试只连接本地替身，不使用云端密钥或物理设备。
- 将 DUPLEX_BROWSER 设为 Chromium 或 Edge 可执行文件路径，并确保 Node 可加载 Playwright。运行 EX 的 tests/test_duplex_browser.py，会建立临时认证服务并检查页面切换、配置持久化和开麦状态。DUPLEX_SCREENSHOT 可选，指定截图文件。
- 语音页按当前媒体连接显示已发送和接收的音频时长，最近一次转写完成到首包音频的间隔不含前端断句和声卡延迟。费用以厂商用量记录为准。

### 豆包单次线上验证

在 A.E.B 插件根目录执行 scripts/verify_doubao_live.py。凭据从当前进程的 DOUBAO_DUPLEX_API_KEY 获取，勿放入命令行参数或版本库。使用已开通 Seeduplex 的豆包语音 API Key。默认只校验输入文件，显式传 --live 才连接云端，每次仅创建一个会话，最多推送 16 秒音频，可能产生费用。此脚本直接使用 A.E.B 的 Doubao 实现，不读取对话历史、麦克风或真实任务。输入为 0.1 到 8 秒的 16 kHz 单声道 PCM16 WAV，输出选项只在通过时创建一个新的 WAV 文件。

按下表依次验收。每一项先检查 passed、转写和音频标志，再人工试听回包，确认通过后才开始下一项。

| 阶段 | 输入建议 | 通过条件 |
| --- | --- | --- |
| basic | 你好豆包，请只回答四个字，测试成功。 | 转写非空，回复文本包含“测试成功”，有非静音音频和结束事件 |
| tool | 你好，请调用查询工具，告诉我今天的测试口令是什么。 | 只调用一次本地 read_phrase，回传同一 call_id，回答包含“蓝色风筝” |
| interrupt | 你好，请从一数到二十，慢慢地数。 | 收到语音后发送取消请求并收到 response.canceled。实际声卡静音和语音插话另行验证 |

```powershell
python scripts/verify_doubao_live.py basic basic.wav
python scripts/verify_doubao_live.py basic basic.wav --live --output basic-reply.wav
```

first_audio_ms 从建会成功后算起，包含发送输入语音的时间。asr_to_first_audio_ms 以最终转写为起点。usage 仅在服务端返回并且本次捕获到时记录，不作为正式账单。测试异常仅保留异常类型、HTTP 状态与数字错误码。

自然插话使用 scripts/verify_duplex_barge.py。它还会运行 EX 的播放队列、ZeroMQ 和 A.E.B 会话。输入两段 WAV 后先在本地检查格式。显式传入 --live 才发送语音。[复现方法和判定条件](DUPLEX_LIVE.md)。

### 建议的现场放行步骤

- 首先只用耳机和测试账号，关闭任务工具。记录 30 轮中文对话的说话结束到首音、打断到静音的 P50 和 P95。分别统计误响应、漏响应、抢话和重复播报。检查每分钟实际账单。未确定预算前不要持续长跑。
- 改用外放，测试安静、音乐背景、旁人交谈、机器人说话中插话、纯回声四类以上场景。记录设备型号、采样率、音量、距离。分别检验自然对话和指定称呼模式的误唤醒与漏响应。
- 开启独立历史，核实切会话、打断、工具异常、卸载及重连不会混入其他用户内容。执行权限保持关闭，验证伪造调用不能触发动作。
- 使用模拟执行器验证确认超时、重复确认、断线、恢复审核和旧回执。重复动作、跨身份控制、无证据报完成均须为零。实际机器人需在现场人员确认安全条件后另行验收。
- 经过费用授权后开展连续运行测试，记录内存、队列拥塞、连接次数、异常次数和账单。任何意外控制均停止测试并回退。

[豆包全双工协议](https://docs.volcengine.com/docs/doubao-voice/end-to-end-real-time-voice-full-duplex-version?lang=zh) · [AstrBot 人格接口](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/persona_mgr.py) · [AstrBot 上下文](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/star/context.py)
