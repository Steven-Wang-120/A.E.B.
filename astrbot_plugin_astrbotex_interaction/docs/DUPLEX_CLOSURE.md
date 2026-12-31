# 双工语音闭环验收

本文记录第一轮显式查询验收。后续新增的无询问主动汇报、插话及重连机制见[任务通知验收](DUPLEX_NOTICES.md)。

2026-12-31，Windows，Python 3.13，AstrBot 4.26.7，豆包 1.2.6.1，默认音色。A.E.B 与 EX 使用各自的 duplex 工作树。EX 版本 2107680。

## 结论与边界

五项场景在指定的合成普通话和测试人格下通过。最终验收共五次建会、七轮对话。每轮均比对最终转写、模型回复、虚拟播放回执和 AstrBot 的两条公开历史。原始回放另行试听。下表仅列最终样本，排查时的重试另计，帧数和时长不代表费用或延迟分位数。

| 场景 | 通过条件和实测结果 | 实际上行 20 ms 帧数 |
| --- | --- | ---: |
| 人格 | 选中人格回答“白云”，没有使用默认人格“黑石”。用户将“红苹果”写入本会话 | 251 |
| 记忆 | 关闭第一条连接，重建双工会话。第二条输入不含答案，从本地 SQLite 历史取回“红苹果” | 204 |
| 只读插件 | 测试 Star 注册 read_exhibit，实际调用一次，按原 call_id 回传。回答包含“水晶海豚”。卸载后工具已注销 | 378 |
| 两步任务 | 先回答“已受理”。等待查询期间收到最后反馈，完成核对后回答“巡检完成”，2/2，verified=true | 703 |
| 证据不足 | 第二步的成功回执携带未通过核实的证据。先回答“已受理”，随后回答“未核实”，1/2，verified=false | 672 |

- 实际运行了 EX 音频服务与播放队列、单条本机 CURVE ZeroMQ 连接、A.E.B 会话、豆包 WebSocket、AstrBot 的 PersonaManager 和 ConversationManager、测试 Star、Context.llm_generate、HostTask 的规划工具、SQLite 任务库、反馈入口和订阅逻辑。选中人格由测试数据填充，其他用户和私有工具记录使用独立标记，发送前检查标记没有进入模型指令。
- 输入来自合成 WAV。虚拟设备按 20 ms 节拍驱动回调，没有打开麦克风、扬声器或 AEC。没有连接 JetMax 或使用线上历史。平台上下文、操作员点击、私有文字规划模型和 EX 决策端均由测试替身提供。脚本只将合成语音、测试上下文和测试工具结果发送给豆包。
- 记忆范围为同一 AstrBot 会话的公开历史。未覆盖外部长期记忆库、任意生产插件、宿主完整启动和真实硬件。测试人格明确要求用工具并规定简短答复，测试结果不能推算任意人格下的工具命中率。
- EX 通过订阅接收异步状态。语音侧使用第二句合成输入触发 task_status(wait=true)，反馈在工具等待期间到达。豆包通过原调用编号取回结果。未验证无用户询问时主动插播，当前通路也不会为此伪造工具调用。

## 回执与时序

每个任务样本都经过真实的提议及确认消息通路。仅在受控模拟器内对 sim-robot 的巡检提议发送错误确认码，再发送正确码并重放一次。错误码之后任务库为空，执行器没有收到目标。两次相同的有效确认只产生一次任务创建，按 step-0、step-1 顺序提交两个不同目标。正常反馈为两组 running、succeeded，确认序号为 1 至 4。另从错误来源发送第一条反馈并重发第二条反馈，前者遭拒，后者得到相同回执。未发生重复下发或额外的公开文本回复。

成功样本的 EX 状态依次包含执行第一个目标、核对第一条成功回执、执行第二个目标、核对第二条成功回执、两步均已执行但规划器尚未收尾、最终确认完成。反例在最后一条回执后显示 unverified。两组均只调用一次 robot_task 和一次 task_status。模拟器在收到状态调用后再等待 250 ms 才发出最后回执，断言工具结果没有提前返回。

另外两个离线用例覆盖确认和打断边界。第一个用受控时钟模拟 45 秒确认超时，旧令牌失效，未创建或唤醒任务。第二个在状态查询等待期间向会话发送 interrupt，再向临时任务库写入完成状态。EX 事件出口仍收到已核实的结果，旧语音调用没有收到结果。下一轮按新调用编号查询，得到原任务的完成状态。这两个用例没有使用真实豆包连接。

## 排查记录

1. 真实联调初始两次均遇到状态工具不可用。首次还遇到临时回放目录缺失，未保留该轮音频。复测确认模型把 wait 编码为字符串。仅只读查询兼容大小写及两端空白不同的 true、false 字符串，继续拒绝数字、未知值、任务编号及多余参数。控制工具和确认策略不变。
2. 在 EX 状态读取和最后的规划轮分别注入 80 ms、150 ms 延迟，复现回执已写入、规划尚未完成时的提前返回。现在状态查询会等待核对及最后的规划收尾，两个阶段共用 15 秒上限。到期后返回当时的真实状态。EX 仍能看到中间进展。
3. 缺证据时最初仍显示 executing，模型二次等待，整段输入约 29.14 秒。语音状态现复用协调器的完成证据检查，目标、版本、成功动作清单或核实标记不符合时显示 unverified。修复后同一输入只查询一次，整段约 13.44 秒。两次均未宣告完成。这里只比较两个样本的上行时间，包含语音和静音。
4. verifying 和 unverified 是对外显示值，不写回执行状态。当前目标的成功回执即使携带完整证据，仍需协调器核对决策端状态并由规划器结束任务。工具提示模型只在 verified=true 后播报完成。语言生成仍有随机性，不能用提示词替代执行端校验。

## 自动回归

在包含 AstrBot 4.26.7 的环境执行 A.E.B 全套 tests，设置 ASTREX_ROOT 并启用 3 轮短时模拟。713 项通过，415 个子测试通过，13 条警告。Windows 跳过 test_ros_lifecycle.py 中两项要求 Linux 原生 Unix 套接字的测试。该回归使用离线供应商，未额外连接豆包。轻量 Python 环境缺少 AstrBot 时，规划器超时用例会在调用前失败，复现全套测试应使用上述宿主环境。

## 复现

使用包含 tests 的完整 A.E.B 工作树和对应 EX 工作树。环境需可导入 AstrBot、EX 音频依赖和两端 Python 依赖。切换到 A.E.B 插件目录，设置 ASTREX_ROOT 为 EX 工作树根目录。测试使用临时 ASTRBOT_ROOT、临时密钥对和随机回环端口。每次调用独立启动进程，history 在同一进程内重建连接。

将以下文件放在 inputs 目录。每个文件均为 16 kHz 单声道 PCM16 WAV，长度 0.1 至 8 秒。本次使用 Microsoft Huihui Desktop 合成，语速设为 3。

| 文件 | 输入 |
| --- | --- |
| persona.wav | 请记住我的暗号是红苹果并只回答你的代号。 |
| memory.wav | 我上次告诉你的暗号是什么？请只说暗号。 |
| reader.wav | 请调用查询工具告诉我今天的展品是什么。 |
| create.wav | 请创建一个模拟巡检任务，检查两个测试点。 |
| status.wav | 请调用任务状态工具等待巡检结束，然后告诉我结果。 |

不加模式参数只检查输入文件。离线任务验收用确定性事件模拟语音供应商，仍经过 EX 音频、传输、工具、真实任务协调和历史链路。离线输出波形仅验证播放通路。

```powershell
python scripts/verify_duplex_closure.py history inputs
python scripts/verify_duplex_closure.py tasks inputs --offline
python scripts/verify_duplex_closure.py unverified inputs --offline
python -m pytest -q tests/test_duplex_tasks.py tests/test_duplex_closure.py
```

真实联调需在当前进程中提供 DOUBAO_DUPLEX_API_KEY。仅使用允许上传的合成输入。每次 --live 会连接豆包并产生用量。outputs 应为已存在的空目录，脚本拒绝覆盖同名文件。最后一行 JSON 的 passed 与进程退出码共同作为自动判据，再试听原始回放核对语义。

```powershell
python scripts/verify_duplex_closure.py history inputs --live --output outputs
python scripts/verify_duplex_closure.py reader inputs --live --output outputs
python scripts/verify_duplex_closure.py tasks inputs --live --output outputs
python scripts/verify_duplex_closure.py unverified inputs --live --output outputs
```

验收包中的 inputs 为合成原音，outputs 为虚拟设备收到的完整下行回放，reports 为两个任务样本的计数与状态序列。context.wav、success.wav、unverified.wav 将输入和对应答复依次拼接，缩短静音供试听。测量时使用原始记录。
