---
name: registry_check
display_name: 注册表校验闸
description: Step 5 后校验闸：注册表结构（id 规范、名字唯一、字段齐全）与出场名单同分镜 selected 名单双向一致。
steps:
  - step5_assets
enabled: true
---

# 注册表校验闸（registry_check）

本 skill 是通过**技能扩展口**接入的：文件夹放进 `skills/` 即被 SkillRegistry 扫描加载，
不改任何 core 代码。管线在 `config/pipeline.yaml` 的 step5_assets 步骤声明它。

调用方式：`SkillRegistry.call("registry_check", {"registry": {...}, "groups": [...]})`。

检查项：

- 注册表结构：id 形如 character_1/location_1/item_1 且前缀与 type 一致、id 与标准名各自唯一、
  description/state_lock 非空（复用 core/store.py 的 validate_registry 口径）；
- 出场名单双向一致：每个资产的 panels 必须恰好等于「分镜组里 selected 了它的组号集合」
  （由 core/store.py 的 derive_panels_from_groups 反查比对）——多登、漏登都报错；
- 分镜里出现的每个候选名都必须在注册表里有且仅有一条对应资产；
- 同物异名归并提示以 warning 形式给出（互为子串的名字对），不拦截，但必须出现在审核记录里。
