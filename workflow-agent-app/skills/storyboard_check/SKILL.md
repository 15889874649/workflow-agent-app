---
name: storyboard_check
display_name: 分镜校验闸
description: Step 4 后校验闸：组数（时长算术算定）、字段齐全、组内时长求和、候选资产名全片写法唯一。
steps:
  - step4_storyboard
  - step8_prompts
  - demo_storyboard
enabled: true
---

# 分镜校验闸（storyboard_check）

本 skill 是通过**技能扩展口**接入的：文件夹放进 `skills/` 即被 SkillRegistry 扫描加载，
不改任何 core 代码。管线在 `config/pipeline.yaml` 的 step4_storyboard 步骤声明它。

调用方式：`SkillRegistry.call("storyboard_check", payload)`，执行 scripts/check.py 的 run()。

新口径 payload：`{"groups": [...], "expected_groups": 2, "shot_seconds": 15}`，检查：

- 组数必须等于时长算术算定的 expected_groups；
- 每组必填字段齐全（gid/时长/场景/角色/物品/起始状态/关键动作/结束状态/shots）；
- 每组时长 == 单镜秒数，组内 shots 秒数之和 == 组时长；
- 候选名一致性：场景名全片只许一种写法；角色/物品名互为子串（如「女孩」⊂「小女孩」）
  判为同一资产的两种写法，直接不过闸——Step 5 定稿注册表之前先把名字漂移拦在这里；
- gid 唯一且形如 S15-001。

兼容旧口径：payload 只有 `{"text": ...}` 时走示例级检查（@引用 + [Shot n] 标记），
供框架 demo/selftest 使用。
