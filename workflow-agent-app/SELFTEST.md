# SELFTEST —— 框架自检留档

运行环境：本机 Python，全程 mock（未发任何真实请求、未使用任何真实密钥）。
运行时间：2026-12-04（首次搭建验收）。

## 1. 编译

`python3 -m py_compile`（全部 .py）：**通过**。

## 2. doctor（退出码 0）

- API 配置档 2 个：`default`（env:WORKFLOW_API_KEY）、`deepseek_example`（file:config/secrets.json#deepseek_example），
  均正确报告「未配置密钥」并给出提示，**未崩溃**。
- Agents 4 个：project_analyst / screenwriter / storyboard_artist / asset_manager，绑定与 skills 列表正确。
- Skills 1 个：storyboard_check（启用）。
- Plugins 1 个：run_stats（启用，4 个钩子齐全）。

## 3. demo（退出码 0）

用 mock transport 跑 3 步迷你管线（立项演示 → 分镜演示 → 资产演示）：
- 三步全部 done，`finished=True`；
- 分镜演示步真实触发示例 skill：`skills_used=['storyboard_check']`；
- 示例插件钩子被分发，`projects/demo_project/plugin_run_stats.json` 成功生成；
- 产物落盘：`projects/demo_project/state.json` + `artifacts/` 三个产物文件。

## 4. selftest（16/16 通过，退出码 0）

| # | 检查项 | 结果 |
|---|---|---|
| 1 | 配置加载：profiles（2 个） | PASS |
| 2 | 配置加载：agents（4 个） | PASS |
| 3 | 配置加载：pipeline 9 步占位 | PASS |
| 4 | 配置加载：无密钥不崩溃 | PASS |
| 5 | Agent 注册表增删 | PASS |
| 6 | Skill 扫描加载 | PASS |
| 7 | Skill 脚本调用（分镜校验返回 ok） | PASS |
| 8 | Skill 启停（禁用后调用被拦截） | PASS |
| 9 | 插件加载（run_stats 钩子齐全） | PASS |
| 10 | 坏插件隔离（故意抛错被记录、主流程继续） | PASS |
| 11 | API 模型列表（mock 假响应） | PASS |
| 12 | API 流式解析（mock SSE 分片拼接） | PASS |
| 13 | API 流式失败自动降级非流式 | PASS |
| 14 | 管线落盘（state + artifacts + 插件统计文件） | PASS |
| 15 | 管线中 skill 被 Agent 触发 | PASS |
| 16 | 管线断点续跑（已 done 步骤不被重跑覆盖） | PASS |

## 5. Agent 模块完善轮（2026-12-04 追加，全程 mock）

本轮只完善框架的 Agent 模块本身（定义/注册表/运行/协作），未新增任何业务 Agent。

### 编译

`python3 -m py_compile`（全部 .py，排除 projects/）：**通过**。

### doctor

- 4 个现有 Agent 全部列出，新增标注：角色、启用状态、steps 声明、temperature；
  完整度方面 4 个均**无 error**，只有预期的「model 未指定，运行时用 profile 的默认模型」提示。
- 反例验证（自检内）：profile 不存在 + 无任何提示词来源的残缺 Agent 被完整度检查
  准确标出 2 条 error。

### demo

退出码 0，3 步全 done；管线运行新增自动落轨迹：`projects/demo_project/runs/`
下生成 3 个 `run_*.json` + `runs.jsonl`，抽查首条字段齐全
（run_id/agent_id/step_id/profile/model=gpt-4o-mini/status=ok/duration_ms）。

### selftest：27/27 通过（原 16 项不回归 + 新增 11 项单列）

| # | 新增检查项 | 结果 |
|---|---|---|
| 17 | 定义校验：缺 id 报字段级错误（agents[0].id: 必填且不能为空） | PASS |
| 18 | 定义校验：temperature 类型错/越界 + 未知字段（temperatrue 拼写）一次全报 | PASS |
| 19 | 定义校验：profile 不存在、skill 未注册等引用错误报出具体字段 | PASS |
| 20 | 定义校验：from_config 汇总拦截（含重复 id），不拖到运行时 | PASS |
| 21 | 注册表：重复 id 拦截、update 语义、for_step 按步骤筛选、完整度无误报 | PASS |
| 22 | 注册表：完整度能标出残缺 Agent 的 2 条 error | PASS |
| 23 | 定义：system_prompt_file 从文件加载长提示词 | PASS |
| 24 | 定义：system_prompt_file 文件不存在时加载报错 | PASS |
| 25 | 运行：context 上下文注入进 user 消息、temperature/max_tokens 透传到请求体、轨迹落盘（run_*.json + runs.jsonl，status=ok、含 duration_ms） | PASS |
| 26 | 协作：顺序交接——下游收到的提示词含上游产出全文与其 output_contract | PASS |
| 27 | 协作：主从复核——复核 JSON 被解析为结构化意见（verdict=pass、issues=[]、summary） | PASS |

### 取舍说明

- 主从复核机制骨架只跑一轮复核；「按意见修正→再复核」的循环由调用方/管线决定轮数。
- 轨迹只记输入/输出摘要（长度 + 前 200 字），不落全文（全文在 artifacts 里），避免重复存储。
- temperature 合法区间按 OpenAI 口径取 0~2；厂商若有不同区间，用 params 透传覆盖。

## 6. 引擎补全轮（2026-12-04 追加，全程离线/复用既有图）

本轮把流水线补全到端到端九步：Step6 骨架、Step7 生图接口、Step8 全量、Step9 导出。

### 新增模块与移植来源（全部注明，未凭记忆重猜）

- `core/zzdh.py`：骨架复制/资产编号/panel 组装/出厂校验/打包。build_panel_data
  移植自旧应用 `app/panel_data.py`，fill_asset_jsons 移植自 `app/finalize.py`，
  make_thumbnail 复刻自 `zizi-convert/convert.py`，validate_project 的校验口径
  移植自 `zizi-convert/validate.py`（参数化期望值）；骨架资源收编自旧应用
  `resources/工程骨架`（已放进本框架 `resources/工程骨架/`）。
- `core/project_view.py`：工程只读读取器，移植自旧应用 `app/project_view.py`。
- `core/image_stage.py`：Step7 接口——plan_jobs（角色→场景→道具、版式、
  道具筛选后的任务单）、ReuseImageProvider（既有图复用落位）、
  ApiImageProvider（真实生图 API 占位，调用明确抛 NotImplementedError）。
- `business/run_engine.py`：Step6/7/8/9 驱动；Step8 经 AgentRunner 通道执行
  （mock transport 回放项目内 step8_model_outputs.json），装配后逐组过 prompt_check。

### 端到端实跑（《把星星放回去》，Step1–5 用既有产物不重跑）

- Step6：骨架落盘 `projects/把星星放回去/zzdh/把星星放回去/`，资产编号 3 条，
  video_model_setting 按参数写入（minimax-h3 / 16:9 / `__scene_duration__`）。
- Step7：3 个任务（小女孩→盐湖→纸灯）全部落位 + 缩略图生成；图片为既有图复用
  （源自此前交付并校验通过的工程包内 3 张 PNG），状态与清单中均如实标注
  「既有图片复用，非本轮新生成」（见 artifacts/step7_images.json、state.json）。
- Step8：2 组全部生成并逐组过 prompt_check（完整装配文本口径，两组各
  mentions 14 处，闸结果见 audit/gate_results/step8_full.json）；
  S15-001 装配文本与上一轮已过闸+已过导演审片的试装配样例**逐字一致**；
  AgentRunner 轨迹 2 条落盘 runs/；导演审片自审记录见项目
  audit/step8_director_review.md（清单相关条目逐条成立，无 ✗ 项）。
- Step9：panel 入库 2 组，出厂校验 **18/18 通过**（资产数/组数/selected 逐组/
  六节齐全/mentions 22 处偏移与解析/subject_definitions 一致/五表/scene_duration/
  $v 关键键/video_model_setting 四项/资产 JSON 与图与缩略图），明细在项目
  audit/step9_validation.md；工程包
  `projects/把星星放回去/exports/把星星放回去-字字动画工程.zip`（18 个文件）。
- 状态：state.json 九步全部 done；旧四闸回归复跑 ALL_OK=True
  （audit/gate_results/engine_final.json）。

### selftest：32/32 通过（原 27 项不回归 + 新增 5 项单列）

| # | 新增检查项 | 结果 |
|---|---|---|
| 28 | 引擎：资产编号（首次出现顺序、每类独立编号）与道具筛选（单次道具跳过生图、高频道具生图） | PASS |
| 29 | 引擎：Step6 骨架落盘（project.db 存在、model 规范小写、duration 占位符） | PASS |
| 30 | 引擎：Step7 任务排序（角色→场景→道具）与复用落位（图+缩略图） | PASS |
| 31 | 引擎：Step7 真实 API 未接时明确抛错（不静默产假图） | PASS |
| 32 | 引擎：Step9 组装+校验+打包（迷你工程入库 2 组、校验 18/18、zip 生成） | PASS |

### 编译 / doctor / demo

- `py_compile`（全部 .py，排除 projects/）：**通过**。
- doctor 退出码 0；demo 退出码 0（finished=True，插件统计文件生成）。

## 7. 审片关口轮（2026-12-04 追加，全程离线回放）

本轮按用户两条指示落地：①正式定义「导演审片员」Agent（Agent 模块已完善，
只改配置）；②审片关口前置——生图（Step7）之前每一步（Step1~5）之后各设
一道审片关，Step5 后那道是生图前总关，审片不过生图不许开跑。

### 落点

- `config/agents.yaml` 新增 `director_reviewer` 一条记录（system prompt 写明
  导演视角、清单依据、结构化输出契约与两条工作原则），core 代码零改动；
  doctor 列出且完整度**无 error**（仅「model 未指定」提示）。
- `config/pipeline.yaml` 新增 `gates` 段（与 steps 并列，steps 仍为 9）：
  gate_step1_analysis / gate_step2_style / gate_step3_script /
  gate_step4_storyboard / gate_step5_assets（blocks: step7_images）/
  gate_step8_prompts（次关口，不设硬拦截）。
- `core/review_gate.py`（新）：关口加载、build_criteria（focus + 清单全文）、
  run_gate（走 run_with_review 通道；记录落 audit/reviews/*.json/.md；
  状态写 state.gates）、状态流转（passed / awaiting_fix / pending_user，
  MAX_REVIEWS = 初审 1 + 复审 2）、check_step_allowed 硬拦截
  （GateBlockedError，Step7 文案含「审片未过，禁止生图」，拦截留痕
  state.gates_blocked_log + audit/audit_log.md）、set_override（留痕放行）。
- `core/pipeline.py` 集成：步前 check_step_allowed（被拦标 blocked 并抛错）、
  步后逐道 run_gate，verdict≠pass 停管线（state.stopped_at_gate）。
- `business/run_engine.py` 的 run_step7 入口加同一拦截（Step9 未动）；
  `business/run_review.py`（新）为审片驱动，离线回放口径与 Step8 一致
  （<项目>/audit/review_replies.json）。
- `templates/review/director_checklist.md` 补「分步审查要点」小节
  （Step1~5、Step8 各步必查子集，改清单不改代码）。

### 实跑验证（《把星星放回去》真实项目，六道关全跑）

- 五道分步关 + Step8 次关口 verdict **全 pass**：立项关（节拍完整、组数
  代码算定、意象钩子成立）、画风关（匹配具体、风险落成约束）、剧本关
  （情绪落点与表演细节在源头、锁定书四要素齐全）、分镜关（v3 已过审版，
  上一轮 7 条问题闭环）、生图前总关（锚点颗粒度够出图、三方口径一致，
  **Step7 放行检查通过**）、提示词关（逐 shot 锚点齐全）。审片记录在项目
  `audit/reviews/gate_*_r1.json/.md`，state.gates 六关均为 passed；
  AgentRunner 轨迹 12 条落 runs/（每关执行+审片各 1 条）。
- v2 对照（演示项目 `projects/关口拦截演示/`，分镜换成修正前 v2 存档）：
  分镜关 verdict=**needs_fix**，9 条结构化意见（item/reason/constraint_fix/
  patch 齐全）命中上一轮人工审出的全部问题——开场静帧（4.3/6.1）、
  表演细节丢失（2.2）、复合运动（3.2/5.2）、全片未贴近主体（3.1）、
  高潮无权重含等分（1.4/4.1）、下一拍抢落点（1.3/2.3）、高潮无见证者
  （6.2）、事件线并行（3.3/5.1），另 5.3 精确落点为提醒项；其中人工报告的
  「高潮无权重」一条拆成等分与提前量两条结构化意见。
- 拦截实证（同一演示项目）：总关 needs_fix 后调 run_engine step7 →
  被拒，输出「审片未过，禁止生图：关口『生图前总关（资产审片）』当前状态
  awaiting_fix、verdict=needs_fix……」，退出码 1；拦截事件已写入
  state.gates_blocked_log（1 条）与 audit/audit_log.md。随后对总关执行
  用户 override（留痕）→ Step7 入口检查放行，原 status/verdict 不变。
- PipelineRunner 集成实测（临时管线）：Step4 done 后自动触发分镜关，
  needs_fix → 管线停在关口（stopped_at_gate），Step7 未被执行；
  单独跑 Step7 时步前拦截抛 GateBlockedError。

### selftest：39/39 通过（原 32 项 + 新增 7 项单列）

| # | 新增检查项 | 结果 |
|---|---|---|
| 33 | 审片关口：定义加载（6 关齐全、总关 blocks=step7_images、steps 仍 9 步） | PASS |
| 34 | 审片关口：审片员定义与完整度（无 error、for_step 按关口筛选） | PASS |
| 35 | 审片关口：needs_fix 停在关口（awaiting_fix + 审片记录落盘） | PASS |
| 36 | 审片关口：Step7 硬拦截（文案含「审片未过，禁止生图」+ blocked_log 留痕） | PASS |
| 37 | 审片关口：复审 2 轮不过升级待用户裁决（第 3 次审片 → pending_user） | PASS |
| 38 | 审片关口：用户 override 放行（留痕） | PASS |
| 39 | 审片关口：pass 后 Step7 放行（status=passed） | PASS |

注：因 agents.yaml 新增 director_reviewer，原断言「配置加载:agents == 4」与
「注册表增删后 len == 4」已同步改为 5，属预期变更、非回归。

### 编译 / doctor / demo

- `py_compile`（全部 .py，排除 projects/）：**通过**（本轮新建的
  core/review_gate.py、business/run_review.py 曾被写文件工具吞缩进，
  已改用标准输入直写重建，最终文件无误）。
- doctor 退出码 0，Agents 列出 5 个（含导演审片员，完整度无 error）；
  demo 退出码 0。

### 本轮边界

- 审片推理仍为离线回放（audit/review_replies.json）；接真实 API 后，
  同一 run_gate 通道直接可用，回放文件不再需要。
- 真实项目《把星星放回去》的 Step7 是在审片制度建立之前已用复用图落位
  完成的；本轮只验其总关 pass 后的放行状态，未重跑生图。

## 8. Step7 真实生图轮（2026-12-04 追加，mock 自检 + 1 张真实图）

### 落点

- `core/image_stage.ApiImageProvider` 实现：OpenAI 兼容
  POST `{base_url}/images/generations`，密钥走配置档 key_source 既定解析；
  响应兼容 b64_json（解码）与 url（下载），落盘统一转 PNG，缩略图复用
  `zzdh.make_thumbnail`（经 place_images）。transport/downloader 可注入。
- 尺寸映射 `size_for_aspect`：16:9→1536x864、9:16→864x1536、1:1→1024x1024
  （长边 1536、16 的倍数），表外比例等比换算，映射可覆盖。
- 失败分类 `ImageGenerationError`（config/auth/balance/model/size/api）：
  单次调用不重试，服务端原文随消息带回；place_images 清单新增
  model/size/duration_ms/response_form 审计字段与 error_kind。
- 配置选型：app.yaml 新增 `image_provider`（默认 reuse）/ `image_profile`
  （xinnanz_image）；`build_provider` 选型，run_engine 的 step7 据此分支；
  doctor 新增「Step7 生图」一节（provider/配置档/模型/密钥状态）。

### selftest：46/46 通过（原 39 项 + 新增 7 项，1 项口径适配）

- 适配项：原「引擎:Step7 真实 API 未接时明确抛错」改为「生图未配置时
  分类抛错」（ApiImageProvider 无配置档 → ImageGenerationError kind=config），
  因占位行为正是本轮被实现掉的内容，属预期变更、非回归。
- 新增 7 项：b64 响应落盘+请求体口径、url 响应下载落盘、尺寸映射、
  错误分类+服务端原文上报（auth/balance/model/size）、失败不重试
  （每类错误 transport 恰调用 1 次）、place_images 审计字段+缩略图、
  app.yaml 选型 build_provider。

### 编译 / doctor / demo

- `py_compile`（全部 .py，排除 projects/）：通过。
- doctor 退出码 0，新增「Step7 生图」一节：provider=reuse、
  生图配置档=xinnanz_image、默认模型=gpt-image-2.6、密钥=已配置。

### 真实调用（仅 1 张，¥0.02）

- 配置档 xinnanz_image / 模型 gpt-image-2.6 / size 1536x864，提示词
  「日系动画电影风，盐湖上的小女孩与纸灯，16:9」：**一次成功**，
  响应形态 b64_json，provider 耗时 28142 ms（总 29160 ms），
  成图 1536×864 PNG（1,884,731 字节），画面为星空盐湖上放纸灯的小女孩，
  与提示词吻合。落盘 `projects/把星星放回去/test_images/
  api_test_gpt-image-2.6.png`（+ thumbnails_500 缩略图），记录在
  同目录 `api_test_record.json`。未生成第二张，未重跑正式 Step7。

## 9. 下游落实项核验回写（2026-12-04，用户裁决轮新增）

### selftest：48/48 通过（原 46 项不回归 + 新增 2 项单列）

- 新增「落实项回写」自检组（tests/selftest.py 第 9b 组）：
  - **正式核验关确认后关闭**：种子落实项 DI-T（verify_at 最后一关为
    gate_step4_storyboard），审片记录点名「DI-T 已落实，核验通过」后，
    run_gate 自动回写 status=verified 且 verified_by 指向本轮记录文件。
  - **判未落实保持 open**：审片判「DI-T 未落实」时，落实项保持 open
    并留下 result=not_verified 的检查记录。
- 机制落点：`core/review_gate.py` 的 `apply_downstream_writeback`
  接入 `run_gate`（先行确认只记 checks、正式核验关才关闭、后续轮次
  判未落实可重开已关闭项）。
- 真实项目回溯验证（非自检、属实跑证据）：对《把星星放回去-真跑
  测试》既有审片记录补跑回写，轨迹 step3 r1 confirmed → step4 r1
  verified → step4 r2 not_verified（重开）→ step4 r3 verified 关闭，
  与真跑报告第十八节结论一致。

## 未验证 / 已知边界

- 未调用任何真实 API（无密钥）；真实厂商的流式帧格式差异需在接第一个真实 profile 时实测。
  （注：推理侧仍未实测；生图侧已实测 1 张，见第 8 节。）
- Step7 真实生图已接（第 8 节）：app.yaml 默认仍为 reuse，正式项目切到
  api 前先确认审片总关状态与张数预算（¥0.02/张）。url 响应形态只过了
  mock，真实中转本次返回的是 b64_json。
- Step8 离线模式依赖项目内 step8_model_outputs.json（执行者扮演 Agent 本体的
  原始回复）；接真实 API 后该文件不再需要，组装/过闸逻辑不变。
- 本框架不含 GUI（界面层为后续阶段）。

## 补充（2026-12-04 · 裁决②分级放行）

- selftest 50/50：原 48 项零回归，新增 2 项——分级放行
  `review_gate.set_graded_release`（状态置 passed、verdict 原样保留、
  release.type=graded 且 override 仍为 None，与 override 在 state/audit
  中可区分）与「分级放行后下游落实项仍可在核验关回写关闭」。
- 分级放行的适用口径写在导演审片清单 Step4 分步要点（流转口径），
  依据为用户 2026-12-04 裁决②；核心类问题不适用此条。

## 10. 引擎/工作流分离重构（2026-12-04 追加，用户拍板目标架构）

目标：Agent 引擎是基础框架，工作流以包的形式导入框架运行。

### 落点

- **新增 `core/workflows.py`**（引擎层）：工作流包格式（目录 +
  `workflow.yaml` 清单）、`validate_manifest` 字段级校验（步骤/关口 id、
  Agent 与 skills 引用、模板与清单文件、after/blocks 引用逐项查存在）、
  `WorkflowRegistry.scan` 扫描、`import_package` zip 导入（路径穿越
  拦截、同 id 拒绝覆盖）、`resolve_package` 解析（显式 > 项目 state >
  app.yaml 默认包）、`WorkflowPackage.pipeline_def()`（包内相对路径
  解析为绝对路径后喂给既有消费者）。
- **耦合拆除**：`AgentDef.steps` 字段与 `AgentRegistry.for_step()` 删除，
  `config/agents.yaml` 五条记录的 steps 段全部移除——「哪一步派哪个
  Agent」的绑定只存在于工作流包侧；`config/pipeline.yaml` 删除；
  `core/review_gate.py` 里写死的 `step7_images` 拦截文案改为包内
  `block_message` 定制（占位填充），引擎不再写死步骤语义；审片员
  默认 id 的引擎兜底一并去除。grep 终检：`core/` 无步骤/关口 id
  硬编码（仅 zzdh / image_stage 两处注释提及产物文件名约定）。
- **九步包迁移**：`config/pipeline.yaml` + `templates/` 整体迁为
  `workflows/story_shortfilm_v61/`（id `story_shortfilm_v61`，
  version "61"）。迁移保真度用脚本逐项比对过：9 步 id/agent/skills、
  6 关全部字段与 focus 原文、blocks 关系全等；templates 12 个文件
  与迁移前 `diff -r` 字节一致。清单另补了每步 `outputs` 产出物定义
  与包级 `requires.skills`（格式新增字段，不改既有内容）。
- **演示包**：`workflows/story_card_demo/`（2 步 + 1 关，不依赖
  skills），放进 workflows/ 后引擎扫描即识别、校验通过；自检含
  「zip 打包 → import_package 导入临时目录 → PipelineRunner 端到端
  跑通（2 步 done、关口 passed、产物落盘）」全链路证据；CLI
  `demo` 与 `run story_card_demo <dir> --mock` 亦可直接跑通。
- **驱动适配**：`business/run_real.py`（步骤顺序与关口改由包清单
  驱动 run_all、模板/画风/分镜模板从包解析、缺实现步骤明确停轮）、
  `run_engine.py`（关口与版式/模板路径从包解析）、`run_review.py`
  （关口清单与画风模板从包解析）；`cli.py` 新增 `workflows` /
  `run <id> <项目目录> [--mock]`，doctor 增加工作流包一节，
  demo 改为跑演示工作流包。
- **顺带修复的引擎缺陷**：`PipelineRunner` 在审片关 pass 后未重读
  state，后续步骤的 save 会把 run_gate 刚落盘的 gates 段覆盖掉
  （needs_fix 停关路径原本有重读、pass 路径漏了）；现统一在每道关
  执行后重读 state。真跑走的是业务驱动、未受此缺陷影响。

### 回归证据

- selftest **56/56**：原 50 项中 2 项按新架构适配口径（「pipeline
  9 步占位」→「默认工作流包 9 步」；注册表「按步筛选」断言移除，
  绑定正确性改由工作流包组断言），新增第 11 组 6 项（扫描校验 /
  迁移等价 / 解耦断言 / 坏包报错 / zip 导入跑通 / 默认解析）。
- 驱动回归（项目副本，未碰真跑项目）：`business/check.py` 四闸
  ALL_OK=True；`run_engine.py step9` 导出校验通过并重新打包；
  `run_review.py gate_step1_analysis` 离线回放 verdict=pass；
  `run_real.RealRun` 构造与包解析正常（未发真实请求）。
- 受保护项目 `projects/把星星放回去-真跑测试/`：重构前后 154 个
  文件 md5 全量比对，**零变化**。
