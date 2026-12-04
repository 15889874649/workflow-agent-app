# workflow-agent-app —— Agent 引擎 + 可导入工作流包

架构（2026-12-04 定）：**Agent 引擎是基础框架，工作流是可导入的包**。

- **引擎层**（`core/` + `config/`）：Agent 注册/校验/运行/留痕、API 配置档、
  skills 与插件机制、审片关状态机与分级放行、项目状态存储、生图通道、
  通用校验与导出底座。引擎只认「工作流包」这个抽象，对任何具体工作流
  （有几步、叫什么、审什么）**零认知**——`core/` 里没有任何步骤 id 硬编码。
- **工作流包**（`workflows/<包目录>/`）：一个目录 = 一个工作流，含
  `workflow.yaml` 清单（步骤、关口、步骤→Agent 绑定、所需 skills）与
  包自带的 `templates/`。引擎启动时扫描 `workflows/`，逐包校验
  （引用到的 Agent / skills / 模板文件缺一报一项），列出可用包供选择；
  zip 包可用 `core/workflows.import_package()` 导入。包格式见下文专节。

现有两个包：`story_shortfilm_v61`（AI 故事短片九步流水线，由原
pipeline.yaml + templates/ 整体迁移，内容原样搬家）与 `story_card_demo`
（2 步 + 1 关的极简演示包，证明换包即换流程、引擎零改动）。
不含 GUI。

## 流水线完成度（九步）

（以下为工作流包 `story_shortfilm_v61` 的完成度；模板路径均相对包目录
`workflows/story_shortfilm_v61/`。）

| 步骤 | 状态 | 落点 / 说明 |
|---|---|---|
| Step1 立项 | 已实现 | templates/steps/step1_analysis.md，Agent project_analyst |
| Step2 画风 | 已实现 | templates/steps/step2_style.md + templates/styles/ 画风库 |
| Step3 剧本 | 已实现 | templates/steps/step3_script.md，产出后冻结连续性锁定书 |
| Step4 分镜 | 已实现 | templates/steps/step4_storyboard.md（v3，含导演审片约束）+ storyboard_check / progression_check 两闸 |
| Step5 资产 | 已实现 | 资产注册表（core/store.py）+ registry_check |
| Step6 工程骨架 | 已实现 | core/zzdh.create_skeleton（骨架源 resources/工程骨架），business/run_engine.py step6 驱动 |
| Step7 生图 | 已实现（真实生图已接，入口受审片关口拦截） | core/image_stage：任务规划（角色→场景→道具、版式、道具筛选）与落位/缩略图已实现；ApiImageProvider 已对接生图配置档（默认 xinnanz_image / gpt-image-2.6，¥0.02/张），ReuseImageProvider 仍可复用既有图片。用哪个由 app.yaml 的 image_provider 切换（默认 reuse），来源在状态里如实标注。执行入口先过生图前总关：审片未 pass 且无用户 override 时拒绝运行（见下文「审片关口」） |
| Step8 提示词 | 已实现 | templates/steps/step8_prompts.md + 装配器 core/prompts.py，逐组过 prompt_check；business/run_engine.py step8 经 AgentRunner 通道执行 |
| Step9 导出 | 已实现 | core/zzdh.export_project / validate_project / package_zip（组装逻辑移植自 zizi-convert 已验证路径），出厂校验逐项留档 |

端到端现状：《把星星放回去》已在框架内跑完九步（Step1–5 既有产物 +
本轮 Step6→9），Step9 校验 18/18 通过，工程包在
`projects/把星星放回去/exports/`。本地代码步（6/7/9）与全量 Step8 的驱动入口是
`business/run_engine.py <项目目录> <step6|step7|step8|step9|all>`。

## Step7 生图（真实 API）

- **两个 provider，配置切换**：`config/app.yaml` 的 `image_provider` 选
  `reuse`（复用既有图片，默认）或 `api`（真实生图）；`image_profile` 指定
  生图配置档（默认 `xinnanz_image`：OpenAI 兼容，默认模型 **gpt-image-2.6**，
  用户指定；该中转生图 **¥0.02/张**，按张计费，跑量前先算账）。
  doctor 的「Step7 生图」一节可查当前选型与密钥状态。
- **调用口径**：POST `{base_url}/images/generations`，body 带 job 拼好的
  完整提示词（画风+资产描述+版式分区+状态锁）与 size；响应兼容
  `b64_json`（解码）与 `url`（下载）两种形态，落盘统一转 PNG 并生成
  thumbnails_500 缩略图（与复用落位同一口径）。每张的模型/尺寸/耗时/
  响应形态记进 `artifacts/step7_images.json`（Step7 审计记录）。
- **尺寸映射**：aspect → size 走 `core/image_stage.DEFAULT_SIZE_MAP`
  （16:9→1536x864、9:16→864x1536、1:1→1024x1024；口径：长边 1536、
  两边取 16 的倍数，与 gpt-image 系列常见尺寸同量级），表外比例等比
  换算；可用 app.yaml 的 `image_size_map` 覆盖。
- **失败口径**：只调用一次、不重试。错误分类抛 `ImageGenerationError`
  （config/auth/balance/model/size/api），服务端原文随消息带回；
  size 被拒也只上报，不静默换尺寸——先给人看，再决定。

## 审片关口（导演审片员，生图之前步步设审）

审片绝不能等全部完成才审——生图（Step7）要花真钱，**审片不过，生图不许开跑**。
因此生图之前的每一步之后都设了一道导演审片关（定义在工作流包
`workflows/story_shortfilm_v61/workflow.yaml` 的 `gates` 段，与 steps 并列；
执行与状态流转在引擎 `core/review_gate.py`——引擎只提供关口机制，
关口位置、审什么、拦哪一步全由包声明）：

| 关口 | 位置 | 审什么（清单对应） |
|---|---|---|
| gate_step1_analysis | Step1 后 | 题材与节拍规划（分步要点 · Step1） |
| gate_step2_style | Step2 后 | 画风与故事的匹配、风险是否落成约束（分步要点 · Step2） |
| gate_step3_script | Step3 后 | 情绪曲线与表演细节、锁定书四要素（分步要点 · Step3、清单第二维） |
| gate_step4_storyboard | Step4 后 | 叙事推进与镜头语言（分步要点 · Step4、清单一/三/四/五维） |
| gate_step5_assets | Step5 后 | **生图前总关**：资产一致性锚点够不够支撑生图，并复核分镜+注册表+锁定书全套；`blocks: step7_images` |
| gate_step8_prompts | Step8 后 | 提示词审片（次关口，不烧钱、不设硬拦截）：逐 shot 锚点与对齐（清单 5.4） |

- **审片员**：`director_reviewer`（导演审片员），就是 `config/agents.yaml`
  里的一条普通 Agent 记录——用已完善的 Agent 模块按字段全表定义出来的，
  没有为它写任何专用代码。它的 system prompt 写明：导演视角、过闸≠过审、
  每条问题必须同时给出约束修改建议与定向修正点（不许整步退回重来）。
- **执行方式**：每道关走主从复核（`run_with_review`）——被审步的执行方
  Agent 原样提交定稿产物，审片员按《导演审片清单》
  （包内 `templates/review/director_checklist.md`，含「分步审查要点」小节）出
  结构化意见 `{verdict, issues[{item, reason, constraint_fix, patch}], summary}`。
  审片记录落项目 `audit/reviews/<gate>_r<轮>.json/.md`，状态写 `state.json`
  的 `gates` 段；驱动入口 `business/run_review.py <项目目录> <gate_id|all>`。
- **拦截规则**：verdict 不是 pass，管线停在该关（状态 `awaiting_fix`）；
  按意见改进约束、定向修正后复审，复审最多 2 轮，仍不过升级为
  `pending_user`（待用户裁决，不许自动放行）。生图前总关未 pass 时，
  Step7 的两个入口（PipelineRunner 步前检查、`run_engine.py` 的 step7）
  都会拒绝运行并报「审片未过，禁止生图」，拦截事件留痕
  （`state.gates_blocked_log` + `audit/audit_log.md`）；只有总关 pass，
  或用户显式 override（`run_review.py --override <gate_id> --by 用户
  --reason …`，留痕且不改 verdict）才放行。从未审过片的项目同样拦下。
- **改审片标准**：改包内 `templates/review/director_checklist.md` 即可（清单即
  标准）；改关口位置/维度改包内 `workflow.yaml` 的 `gates` 段；都不用动代码。
- **拦截文案**：通用文案由引擎生成；某关要定制（如总关的「审片未过，
  禁止生图」），在包的关口定义里写 `block_message`（支持
  `{gate_name}/{gate_id}/{status}/{verdict}` 占位），引擎不写死任何步骤语义。

## 架构总览

```
config/    app.yaml（应用级，含 workflows_dir / default_workflow） / api_profiles.yaml（API 配置档） / agents.yaml（Agent 注册表，引擎层）
core/      config_loader（配置+密钥约定） / api_client（OpenAI 兼容客户端） / agent（Agent 与运行器）
           workflows（工作流包：格式/加载/校验/扫描/zip 导入/解析）
           skills（SkillLoader） / plugins（PluginManager） / pipeline（管线运行器） / store（项目落盘）
           prompts（提示词装配器） / zzdh（字字动画工程导出底座：骨架/组装/校验/打包，移植自已验证代码）
           image_stage（生图通道） / project_view（工程只读读取器，校验用）
           review_gate（审片关口机制：执行/状态流转/硬拦截/override/分级放行）
workflows/ 工作流包目录（引擎扫描入口；一个子目录 = 一个包）
           story_shortfilm_v61/  workflow.yaml + templates/（步骤模板/审片清单/画风/分镜模板/版式）
           story_card_demo/      演示包：2 步 + 1 关，证明换包即换流程
business/  check.py（校验闸运行器） / run_engine.py（Step6/7/8/9 引擎阶段驱动） / run_review.py（审片关口驱动） / run_real.py（真跑驱动）
           —— 驱动按项目所属工作流包解析步骤/关口/模板（core/workflows.resolve_package）
resources/ 工程骨架（字字动画空工程骨架，源自旧应用已验证的 resources/工程骨架）
skills/    一个文件夹 = 一个 skill（SKILL.md + 可选 scripts/）   —— storyboard_check / progression_check / registry_check / prompt_check 四道校验闸
plugins/   一个文件夹 = 一个插件（plugin.yaml + 入口 py）        —— run_stats（运行统计）/ step_timing（耗时统计）
cli.py     doctor 体检 / workflows 列包 / run 按包运行 / demo 跑演示包
tests/     selftest.py 框架自检（全程 mock）
projects/  运行时项目目录（状态与产物落盘，已 gitignore）
```

## 工作流包格式（workflow.yaml）

一个包 = 一个目录（可 zip 后导入），引擎只认清单：

```yaml
id: my_workflow          # 必填，全框架唯一，字母开头 [A-Za-z0-9_-]
name: 我的工作流          # 必填
version: "1.0"           # 必填，包自己的版本号
description: 一句话说明   # 可选
requires:                # 可选：依赖声明（引用的 skill 必须已在引擎注册）
  skills: [skill_a]
steps:                   # 必填，顺序即执行顺序
  - id: step_one         #   包内唯一
    name: 第一步
    agent: some_agent    #   执行 Agent id（必须已在引擎注册表）
    template: templates/steps/one.md   # 可选，包内相对路径，必须存在
    skills: [skill_a]    #   可选，本步挂的校验 skill
    outputs: [artifacts/step_one.md]   # 可选，产出物定义
gates:                   # 可选：审片关口（与 steps 并列，关口不算步）
  - id: gate_one
    after: step_one      #   挂在哪一步之后
    reviewer: reviewer_id    # 审片 Agent id
    executor: some_agent     # 被审步骤的执行方 Agent id
    checklist: templates/review/checklist.md   # 可选，包内相对路径
    blocks: [step_two]       # 可选，本关不过时硬拦截的步骤
    block_message: "……"      # 可选，定制拦截文案（占位 {gate_name} 等）
    focus: |                 # 可选，本关审查重点
      ……
```

- **校验**：`core/workflows.py` 的 `validate_manifest()` 逐项查——步骤/关口
  id 唯一、Agent 与 skills 引用存在、模板与清单文件存在、关口 `after` /
  `blocks` 指向已声明步骤；缺什么报什么（字段级，如 `steps[1].agent: …`）。
  坏包不会拖垮扫描：它以「校验未通过 + 错误清单」的形态被 doctor 列出。
- **导入**：zip 解开 → 定位 workflow.yaml（根目录或唯一顶层目录）→
  校验 → 落位到 `workflows/<id>/`；路径穿越被拦截，同 id 拒绝静默覆盖。
- **解析**：驱动按「显式指定 > 项目 state 的 workflow_id > app.yaml 的
  default_workflow」选包（`resolve_package()`）。
- **边界**：引擎侧有 Agent/skills/插件/API 档/关口机制/存储/生图/导出
  底座；包侧有步骤与关口定义、绑定、模板与清单。Agent 记录里**没有**
  steps 字段——绑定只存在于包侧，Agent 对工作流零认知。

## 四大能力

### 1. Agent（一等公民）
- 定义在 `config/agents.yaml`，字段齐全且加载时做字段级校验（详见下文「Agent 模块」专节）。
- `core/agent.py` 是通用可复用模块：定义层 / 注册表 / 运行器 / 两种协作机制（顺序交接、主从复核），
  本身不含任何具体业务 Agent——任何 Agent 都靠它来定义和运行。
- 多 Agent 按管线协作 = `PipelineRunner` 按工作流包清单的步骤顺序逐个调用，每步绑定一个 Agent
  （绑定只写在包侧；Agent 不声明自己负责哪些步骤）。

### 2. 可配置第三方 API
- 配置档在 `config/api_profiles.yaml`，可配多个：名称、base_url、协议（目前 `openai_compatible`）、默认模型、超时。
- **密钥永不写明文**：`key_source` 只允许两种写法——`type: env`（只写环境变量名）或
  `type: file`（指向本地 `config/secrets.json` + 键名，该文件已被 .gitignore 排除）。
- `core/api_client.py`：`list_models()` 拉 `/v1/models` 供选择（失败抛错，界面层降级为手动填写）；
  `chat_text()` 优先流式，流式失败自动降级非流式；HTTP 层可注入 transport 做 mock。

配置示例（环境变量方式）：

```bash
export WORKFLOW_API_KEY="sk-你的密钥"   # 只存在于你的环境，不进任何文件
```

### 3. Skills（可加载）
- 放进 `skills/<name>/`：`SKILL.md`（frontmatter 写 name/适用步骤 steps/启用开关 enabled，正文是给 Agent 的指令），
  可选 `scripts/check.py` 提供 `run(payload) -> dict` 被程序调用。
- `core/skills.py` 的 `SkillRegistry.load()` 扫描加载，`set_enabled()` 运行时启停，
  `call()` 调用脚本；步骤声明的 skills ∩ Agent 可用的 skills 才会被真正触发。

### 4. 插件系统
- 放进 `plugins/<name>/`：`plugin.yaml`（name/entry/enabled/hooks）+ 入口模块提供 `register() -> {钩子名: 函数}`。
- 钩子：`on_pipeline_start`、`on_step_start`、`on_step_end`、`on_pipeline_end`，
  context 含 event、project_dir、store、step、state。
- `core/plugins.py` 的 `PluginManager.dispatch()` 负责分发；**单个插件抛错只记录、绝不拖垮主流程**。

## Agent 模块（通用可复用）

`core/agent.py` 只提供机制，不预置任何业务 Agent。公共 API（业务层只用这些，
带 `_` 前缀的是内部实现）：`AgentDef`、`AgentConfigError`、`validate_agent_dict`、
`AgentRegistry`、`AgentRunner`、`run_sequence`（顺序交接）、`run_with_review`（主从复核）。

### 定义字段全表（config/agents.yaml 一条记录）

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 唯一标识，字母开头，只允许字母/数字/下划线/连字符；重复会被注册表拦截 |
| `name` | 否 | 显示名，缺省用 id |
| `role` | 否 | 角色说明；也是 system prompt 的兜底（两者都空且无文件 → 完整度报错） |
| `system_prompt` | 否 | 内联系统提示词 |
| `system_prompt_file` | 否 | 系统提示词文件（长提示词用它），相对路径以应用根目录为基准；与内联同给时文件优先；文件不存在在加载时报错 |
| `profile` | 否 | 绑定的 API 配置档名（默认 `default`），不存在的档名在加载时报错 |
| `model` | 否 | 模型名，空 = 用 profile 的默认模型 |
| `temperature` | 否 | 生成参数，0~2 的数字；不填 = 不下发、用厂商默认 |
| `max_tokens` | 否 | 生成参数，正整数 |
| `params` | 否 | 其它生成参数透传（对象），合并进请求体，但覆盖不了 model/messages/stream |
| `skills` | 否 | 可用 skill 名列表；引用的 skill 未注册会在加载时报错 |
| `input_contract` | 否 | 输入契约：它吃什么。协作交接与复核时随产出一起传递 |
| `output_contract` | 否 | 输出契约：它吐什么 |
| `enabled` | 否 | 启用开关（默认 true）；禁用后注册表保留、doctor 会标注、运行器拒绝执行 |

加载时逐条做字段级校验：缺 id、字段类型错、拼写错的未知字段（如 `temperatrue`）、
temperature 越界、profile/skill 引用不存在，都会在启动时一次性报出
`agents[序号].字段名: 具体问题`，不会拖到运行时才崩。

### 如何新增一个 Agent（只改配置）

1. 在 `config/agents.yaml` 的 `agents:` 下加一条记录（照字段全表填，至少给 id + 提示词来源）。
2. 在目标工作流包的 `workflow.yaml` 里把某步的 `agent:` 指向它的 id（或用它组协作链）。
3. 跑 `python3 cli.py doctor` 确认它被列出且没有「完整度问题」标注，即完成。

注册表也支持代码方式：`AgentRegistry.add()`（重复 id 抛错，覆盖需显式 `replace=True`）、
`update()`（不存在报错）、`remove()`、`get()`、`ids()`、
`validate()`（完整度检查，doctor 的标注就来自它）。

### 运行层（AgentRunner）

- 统一入口 `run_step(agent_id, step_id, prompt, skill_names=None, context=None, trace_dir=None)`。
- 上下文组装顺序固定：system prompt → 上下文注入块 → 步骤提示词。注入是声明式的：
  调用方用 `context={"连续性锁定书": "...", "资产注册表": "..."}` 声明注入项，
  运行器按 `【上下文：标题】` 统一格式拼装，不猜内容、不写死任何业务文档名。
- skills 调用规范：步骤指定 ∩ Agent 可用 ∩ 注册表已启用，才真正调用；脚本结果的
  summary 回注到产出文本，完整结果在返回值 `skill_results` 里。
- 生成参数（temperature/max_tokens/params）由运行器从定义里取出，经
  `api_client.chat_text(..., params=...)` 透传到请求体。
- **运行轨迹**：每次执行（成功/失败）都生成一条轨迹：run_id、Agent、步骤、实际用的
  profile/模型、生成参数、上下文注入项、输入/输出摘要（长度+前 200 字）、skills 使用、
  耗时、状态与错误。传 `trace_dir`（或走管线，自动传）时落盘到项目目录的 `runs/`：
  每条一个 `run_<run_id>.json`，外加 `runs.jsonl` 一行一条的总索引，事后复盘看这里。
- 无密钥测试：客户端照旧可注入 mock transport（`make_mock_transport(responder=...)`
  的 responder 能按提示词内容区分回复），运行层不需要任何改动。

### 协作形态（机制骨架，不含具体 Agent）

- **顺序交接** `run_sequence(runner, chain, initial_input)`：chain 是
  `[{agent_id, step_id, instruction?}]`，依次执行；下一棒收到的提示词 =
  本棒指令 +「【上游交付】」块（上游 Agent 名、其 output_contract、产出全文），
  按契约交接而不是把文本裸传。返回每棒结果与 `final_text`。
- **主从复核** `run_with_review(runner, executor_id, reviewer_id, task_prompt, criteria)`：
  执行 Agent 先产出，复核 Agent 拿到「原始任务 + 待复核产出 + 复核标准（criteria，
  由调用方给出）」，按约定只输出 JSON 意见
  `{"verdict": "pass"|"needs_fix", "issues": [...], "summary": "..."}`，
  机制负责解析成结构化结果（解析不了则 verdict=unknown 并保留原文）。
  骨架只跑一轮复核；「按意见修正→再复核」的轮数由调用方/管线决定。
- 两种形态的演示在 `tests/selftest.py` 的「Agent 模块完善」自检组里，
  用中性占位 Agent（demo_writer / demo_checker）+ mock 跑通，不涉及任何业务 Agent。

## 运行

```bash
pip install -r requirements.txt        # PyYAML + httpx（api_client 无 httpx 时自动降级 urllib）
python3 cli.py doctor                  # 体检：列出配置档/Agent/Skill/插件/工作流包状态（无密钥会明确提示，不崩溃）
python3 cli.py workflows               # 列出已扫描到的工作流包与逐包校验结果
python3 cli.py run <工作流id> <项目目录> [--mock]   # 按选定工作流包跑通用管线（步骤模板即提示词）
python3 cli.py demo                    # mock 完整跑通演示工作流包 story_card_demo，产物落在 projects/demo_project/
python3 tests/selftest.py              # 框架自检（56 项，全程 mock；构成见 SELFTEST.md）
python3 business/run_engine.py <项目目录> all   # 引擎阶段：Step6→7→8→9（Step8 离线模式需项目内 step8_model_outputs.json）
python3 business/run_review.py <项目目录> all   # 审片关口：对各步定稿产物逐道跑导演审片（离线模式需项目内 audit/review_replies.json）
python3 business/run_real.py <项目目录>         # 真跑：真实 API 端到端跑完整九步（烧钱入口，先看文件头成本纪律）
```

## 管线与续跑

`PipelineRunner.run(project_dir, prompts={step_id: 提示词})`：每步产物写到
`<project>/artifacts/<step_id>.md`，状态写 `<project>/state.json`；
`resume=True`（默认）时跳过已 done 的步骤，实现断点续跑骨架。

## 如何扩展（六类扩展口，都不需要改 core 代码）

扩展机制不是摆设：下面每一类都已在本仓库里有真实在用的实例，照着实例加即可。

### 0. 新增工作流包（换一条流水线）

- 做法：在 `workflows/` 下新建目录，写 `workflow.yaml` 清单（格式见上文
  专节），模板放包内 `templates/`；或把别人给的 zip 用
  `core/workflows.import_package()` 导入（校验不过不落位）。
- 生效方式：引擎扫描即识别；`cli.py workflows` 能列出并逐包校验，
  `cli.py run <id> <项目目录>` 能直接按包跑（通用管线）；有专属驱动的
  工作流（如九步包的 Step6/7/9 本地步）走 business 驱动，驱动按
  项目 state 的 workflow_id / 默认包解析到本包。
- 现有实例：`story_shortfilm_v61`（九步短片流水线）、`story_card_demo`
  （2 步 + 1 关演示包，自检里有 zip 导入 + 端到端跑通的活证据）。

### 1. 新增 Skill（校验闸/处理能力）

- 做法：在 `skills/` 下新建文件夹 `<name>/`，放 `SKILL.md`（frontmatter 写
  `name / display_name / description / steps（适用步骤）/ enabled`）
  与可选的 `scripts/check.py`（入口 `run(payload) -> dict`）。
- 生效方式：`SkillRegistry.load()` 启动扫描即加载；启停改 frontmatter 的 `enabled`
  或运行时 `set_enabled()`；挂到管线只需在工作流包 `workflow.yaml` 对应步骤的
  `skills:` 列表里加上名字，并确保该步 Agent 的 `skills` 列表里也有它。
- 现有实例：`storyboard_check`（分镜校验闸）、`progression_check`（推进性校验闸）、
  `registry_check`（注册表校验闸）、`prompt_check`（提示词校验闸）——四个闸全部是
  这样加进来的，core 里没有任何一处写死它们的名字。

### 2. 新增插件（横切逻辑：日志/统计/通知）

- 做法：在 `plugins/` 下新建文件夹 `<name>/`，放 `plugin.yaml`
  （`name / entry / enabled / hooks`）与入口模块，入口提供 `register() -> {钩子名: 函数}`。
- 钩子：`on_pipeline_start / on_step_start / on_step_end / on_pipeline_end`，
  context 含 `event / project_dir / store / step / state`。
- 生效方式：`PluginManager.load()` 扫描即加载；单个插件抛错只记录到 manager.errors，
  绝不拖垮主流程（框架自检有专门用例）。
- 现有实例：`run_stats`（事件计数）、`step_timing`（步骤耗时统计）。

### 3. 新增 API 配置档（换/加厂商）

- 做法：只改 `config/api_profiles.yaml`，新增一段 profile（name / protocol /
  base_url / default_model / key_source / timeout_seconds）。
- 密钥只写来源：`key_source: {type: env, name: 环境变量名}` 或
  `{type: file, path: config/secrets.json, key: 键名}`，明文永不进配置文件。
- 生效方式：重启/重新加载配置即生效，`python3 cli.py doctor` 能列出新配置档与密钥状态。

### 4. 新增 Agent

- 做法：只改 `config/agents.yaml` 新增一段，再在工作流包的 `workflow.yaml`
  里把某步的 `agent:` 指向它。字段全表与三步操作见上文「Agent 模块」专节。
- 生效方式：`AgentRegistry.from_config()` 加载即注册（带字段级校验），
  `doctor` 能列出并标注完整度；注册表也支持运行时 `add()/update()/remove()`。

### 5. 新增模板类资源（画风 / 分镜模板 / 参考图版式 / 步骤模板）

模板都住在工作流包内（下述路径相对包目录 `workflows/story_shortfilm_v61/`）：

- 画风：`templates/styles/<画风名>.md`（正文第一段是画风锁定描述，后附
  「可追加关键词」「避免」两节）；项目参数 `visual_style` 写画风名（不带 .md）。
  实例：`templates/styles/日系动画电影风.md`。
- 分镜模板：`templates/storyboard/<模板名>.md`；项目参数 `storyboard_template`
  写模板名（不带 .md）。实例：`templates/storyboard/H3 慢节奏 · 强情绪电影感.md`。
- 参考图版式：`templates/layouts/<layout_id>.yaml`（字段 id/type/name/aspect/
  partitions/is_default，文件名必须等于 id）；项目参数 layout_character /
  layout_location / layout_item 写 layout_id。实例：`char-landscape-closeup-triview.yaml` 等 3 个。
- 步骤生成模板：`templates/steps/<step_id 短名>.md`，在包 `workflow.yaml` 对应步骤的
  `template:` 字段引用；改约束 = 改模板文件，管线代码不动。

## 业务阶段接入点（后续开发看这里）

| 要做的事 | 改哪里 |
|---|---|
| 换一条新流水线 | 新增工作流包 `workflows/<新包>/`（workflow.yaml + templates/），引擎零改动 |
| 九步的真实提示词模板与业务校验 | 改九步包内的模板；或新增业务模块调用 `PipelineRunner`，按 step_id 传 prompts |
| 新增/调整 Agent | 只改 `config/agents.yaml`（绑定在工作流包的 workflow.yaml 里改） |
| 调整审片标准 / 关口位置 | 改包内 `templates/review/director_checklist.md`（标准）/ 包内 `workflow.yaml` 的 `gates` 段（位置与拦截），不用动代码 |
| 换/加 API 厂商 | 只改 `config/api_profiles.yaml`（+ 环境变量或 secrets 文件放密钥） |
| 新校验/处理能力 | 新增 `skills/<name>/`，在 agents 与工作流包里声明 |
| 横切逻辑（日志、统计、通知） | 新增 `plugins/<name>/` 挂钩子 |
| 字字动画工程写入 | 已落地：core/zzdh.py（骨架/编号/组装/校验/打包）+ core/image_stage.py（Step7），驱动入口 business/run_engine.py；映射口径见 core/zzdh.py 模块说明 |
| 换生图厂商/模型 | 改 config/api_profiles.yaml 的生图配置档（+ secrets 放密钥）与 app.yaml 的 image_profile；复用/真实生图切换改 app.yaml 的 image_provider |
| 接真实推理 API | 配好 api_profiles 的密钥后，Step8 的 AgentRunner 即走真实客户端；离线回放文件 step8_model_outputs.json 不再需要 |
