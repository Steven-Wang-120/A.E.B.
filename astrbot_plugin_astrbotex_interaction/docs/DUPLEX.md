# 双工语音接入与分轮验收

## 部署边界

EX 的可选插件 astrbotex_voice_duplex 持有声卡。A.E.B 的 duplex 包持有模型长连接、工具权限和当前会话。语音不再经普通聊天入口转发给第二个 LLM。启用专家和任务规划后，文字模型可按需参与。常规 AstrBot 会话、Upper 和旧音频通道保留原有入口。

媒体经一条独立的 ZeroMQ DEALER / ROUTER 连接传输。默认 TCP 8775，仅接纳一台双向校验密钥的 EX。每条消息第一帧为 v=1、sid 和 type 的 JSON 头，音频为可选第二帧。上行 16 kHz 单声道 PCM16 每 20 ms 一帧，下行 24 kHz PCM16 以 20 ms 为上限分片，A.E.B 预送约 100 ms。EX 依据流编号处理 finish、flush 与 played。播放回执根据设备队列和输出延迟估算，不能证明实际听感。网络或采集异常产生新会话，不重放旧音频。任务控制仍由原 HostTask 走原有文本与决策通道。

## 配置和回退

1. 在 AstrBot 插件环境安装 requirements.txt。EX 按对应插件 README 安装依赖。两端分别在受保护的本地终端运行一次下方命令，各保管自己的私钥，只交换公钥。避免将终端输出写入日志或仓库。

```sh
python -c "import zmq; p,s=zmq.curve_keypair(); print('public',p.decode()); print('secret',s.decode())"
```

| 进程 | 运行环境变量 |
| --- | --- |
| A.E.B | AEB_DUPLEX_SECRET 本端私钥，ASTREX_DUPLEX_PUBLIC 对端公钥，DOUBAO_DUPLEX_API_KEY 豆包密钥 |
| EX | ASTREX_DUPLEX_SECRET 本端私钥，AEB_DUPLEX_PUBLIC 对端公钥 |

2. A.E.B 配置 duplex_enabled 打开监听。duplex_bind_host 默认 127.0.0.1，duplex_port 默认 8775。跨主机指定可达的受控内网接口。duplex_provider 默认 doubao，duplex_model 默认 1.2.6.1，duplex_voice 使用账号获准的音色。更改后重新加载插件。先保持 history、expert 和 tasks 三项关闭。EX 手动开启连续对话才建立云会话，可能产生费用。
3. 可选 duplex_history 通过现有 public_turn 读取双工专用会话 astrbotex:FriendMessage:duplex_default 的近期公开文本，连同人格发送给模型。仅在用户转写、助手文本和对应播放回执都齐备后写入。切换会话后需重连。没有自动合并 QQ 等其他身份的历史。duplex_expert 提供 ask_expert，经当前文字供应商生成建议。未授权任何执行工具。
4. 需要复用记忆或查询插件时，由受信任插件调用 A.E.B 实例的 `register_duplex_reader("read_memory", "查找当前用户的公开记忆", handler)`。handler 为异步函数，接收 origin 和 query，返回允许向用户和云端公开的纯文本。卸载时调用返回的注销函数，新增工具在下次连线生效。仅接入只读实现，未自动导出全部 AstrBot 工具或消息钩子。
5. 启用 duplex_tasks 前需完成原有 EX 平台、HostTask、规划供应商和执行权限配置，显式指定 ASTRBOTEX_TASK_PEER_ID 与 ASTRBOTEX_TASK_ROBOT_ID。模型只能提出 create、update、cancel、review 意图。EX 管理页的确认窗口为 45 秒，每次仅一项。确认前后重新校验绑定与目标，超时、打断、断线使旧提议失效。确认后通过 HostTaskOperations 入库。开麦者身份不能代替管理页确认。
6. TaskStore 提交变更后唤醒订阅者。A.E.B 复核归属，投影任务状态到 EX，并支持 task_status 查询。wait=true 时最多异步等待下一次变更 15 秒。完成要求已核实的动作证据。断线不会主动重发 Goal，重连后仅查找本身份在途任务。服务重启后沿用 resume_review。豆包通过原 call_id 接收工具结果，不使用虚构回调主动插播。后台状态更新显示在 EX，模型需查询才能获取后续状态。HostTask 原有公开消息与回执机制保留。
7. 回退时先确认在途任务处置，再停止连续语音，停用 EX 双工插件和 A.E.B 的 duplex_enabled，重载后选回原插件。无需删除或迁移任务记录。

## 本轮离线验收

| 轮次 | 结果与证据 | 仍需现场验证 |
| --- | --- | --- |
| 1 音频服务 | test_duplex_audio.py 验证收放、丢帧、重采样、回执、回声参考。真实 WebRTC 处理 6 秒合成信号和 60 ms 固定延迟，末秒剩余能量低于输入十分之一 | 真机双讲、扬声器串音、漂移和底噪 |
| 2 通道 | test_duplex_wire.py 使用真实 CURVE 套接字，拒绝错误私钥，验证重复连接、回执、打断 | 跨机弱网和物理掉线 |
| 3 Provider | test_duplex_session.py 验证注册、重复调用去重、突发音频打断、丢弃迟到帧及回执后写历史 | 长时会话和厂商限流 |
| 4 豆包 | test_duplex_doubao.py 使用本地 WebSocket 服务验证请求、回包、取消、关闭 | 账号权限、真实工具协议、首音时延、费用 |
| 5 AstrBot | test_duplex_host.py 模拟上下文验证人格、历史、专家与只读工具注销 | 与实际部署版本、记忆插件对接 |
| 6 任务 | test_duplex_tasks.py 真实 SQLite 和 HostTaskOperations，模拟协调器和反馈，验证授权、重连及证据 | 原有完整规划器、EX 决策服务、设备安全停机 |
| 7 语音页及联调 | EX 语音页 HTTP、鉴权、互斥测试及 test_duplex_e2e.py 覆盖 EX 插件线程、真实双向加密传输、本地云端替身和合成声卡 | 浏览器实操、现场压力与成本 |

### 离线复现

在同时包含两个工作树的父目录使用 PowerShell。安装 pytest、两端依赖，并确保使用测试环境。跨仓测试要求 ASTREX_ROOT，否则会跳过。完整规划测试还需要匹配的 AstrBot 宿主依赖。

```powershell
$env:ASTREX_ROOT = (Resolve-Path ./AstrbotEX-duplex).Path
$env:PYTHONPATH = "$env:ASTREX_ROOT;$((Resolve-Path ./AEB-duplex).Path);$env:PYTHONPATH"
$a = "./AEB-duplex/astrbot_plugin_astrbotex_interaction"
$e = "./AstrbotEX-duplex"
$duplex = (Get-ChildItem "$a/tests/test_duplex_*.py").FullName
python -m pytest -q $duplex "$a/tests/test_task_store.py" "$a/tests/test_task_coordinator.py" "$e/tests/test_duplex_audio.py" "$e/tests/test_voice_dashboard.py" "$e/tests/test_voice_dashboard_http.py" "$e/tests/test_portable_voice.py" "$e/tests/test_interaction_core.py" "$e/tests/test_interaction_status.py"
node --check "$e/dashboard/app.js"
```

当前 Windows 测试环境缺少 astrbot。旧测试 test_provider_timeout_limit_waits_for_user 在原提交 ccf1e15 和本分支均失败，跟踪显示 run_planning_turn 导入 astrbot 时触发 ModuleNotFoundError，先于模拟超时返回 planning_failed。请在项目指定的完整宿主环境重跑。Windows 上 pyzmq 使用 Tornado 补充事件循环支持，会输出提示。

### 建议的现场放行步骤

- 首先只用耳机和测试账号，关闭任务工具。记录 30 轮中文对话的说话结束到首音、打断到静音的 P50 和 P95。分别统计误响应、漏响应、抢话和重复播报。检查每分钟实际账单。未确定预算前不要持续长跑。
- 改用外放，测试安静、音乐背景、旁人交谈、机器人说话中插话、纯回声四类以上场景。记录设备型号、采样率、音量、距离。定向判断仅靠模型提示，需验证误唤醒。
- 开启独立历史，核实切会话、打断、工具异常、卸载及重连不会混入其他用户内容。执行权限保持关闭，验证伪造调用不能触发动作。
- 使用模拟执行器验证确认超时、重复确认、断线、恢复审核和旧回执。重复动作、跨身份控制、无证据报完成均须为零。实际机器人需在现场人员确认安全条件后另行验收。
- 经过费用授权后开展连续运行测试，记录内存、队列拥塞、连接次数、异常次数和账单。任何意外控制均停止测试并回退。

[豆包全双工协议](https://docs.volcengine.com/docs/doubao-voice/end-to-end-real-time-voice-full-duplex-version?lang=zh) · [AstrBot 人格接口](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/persona_mgr.py) · [AstrBot 上下文](https://github.com/AstrBotDevs/AstrBot/blob/master/astrbot/core/star/context.py)
