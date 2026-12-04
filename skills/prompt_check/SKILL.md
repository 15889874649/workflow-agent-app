---
name: prompt_check
display_name: 提示词校验闸
description: Step 8 校验闸：六节齐全、正文 @名单与 selected 名单完全一致、@ 偏移逐处对齐、定义头格式、不含指代词。
steps:
  - step8_prompts
enabled: true
---

# 提示词校验闸（prompt_check）

本 skill 是通过**技能扩展口**接入的：文件夹放进 `skills/` 即被 SkillRegistry 扫描加载，
不改任何 core 代码。管线在 `config/pipeline.yaml` 的 step8_prompts 步骤声明它。

调用方式：`SkillRegistry.call("prompt_check", {"text": 完整提示词, "sections": {...}, "selected": [标准名...]})`。

检查项（口径与字字动画样例工程一致，逐项由代码判定）：

- 六节齐全且非空：subject_definitions / summary / retention_analysis /
  detailed_description / overall_soundscape / non_diegetic_music；
- 主体定义节里每个 selected 资产都有定义头「@标准名：」，且定义节里不许出现
  没带冒号的 @ 写法（拦截 S15-007 式缺冒号错误）；
- 全文 @ 名单（集合）与 selected 名单完全一致——多一个少一个都报错；
- @ 偏移逐处校验：extract_mentions 给出的每处 start/end 必须满足 text[start:end] == "@"+名字；
- 禁用指代词：如参考图 / 图中人物 / 如图所示 / 参考图中的 / 见参考图 / 图中所示——
  视频模型看不到参考图，这类词写进提示词等于没写还占位。
