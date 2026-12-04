---
name: progression_check
display_name: 推进性校验闸
description: Step 4 后校验闸：状态衔接、相邻组差异、景别与机位分布统计，拦截「每组重复建立同一画面」的分镜。
steps:
  - step4_storyboard
enabled: true
---

# 推进性校验闸（progression_check）

本 skill 是通过**技能扩展口**接入的：文件夹放进 `skills/` 即被 SkillRegistry 扫描加载，
不改任何 core 代码。管线在 `config/pipeline.yaml` 的 step4_storyboard 步骤声明它。

调用方式：`SkillRegistry.call("progression_check", {"groups": [...], "max_share": 0.6})`。

三条硬规则（全部由程序比对，不靠模型自觉）：

1. **衔接**：第 N+1 组的 start_state 必须与第 N 组的 end_state 逐字一致
   （按资产名逐条比对；两组登记的资产集合也必须相同，缺登漏登同样报错）。
2. **差异**：每组 end_state 与自身 start_state 相比至少一个资产状态发生变化；
   且相邻两组的 end_state 不许完全相同——没有变化就是「重复建组」，打回重写。
3. **分布**：统计全部 shots 的景别（framing）与机位/运动（camera）分布，
   任一单一取值占比 > max_share（默认 60%）即不过闸，避免全片一个景别一个机位。

返回 {ok, issues, stats}，stats 含景别/机位计数与占比，供审核报告引用。
