# Step5 资产梳理 · 生成模板（v2）

执行者：资产师（asset_manager）。产物：资产注册表，落 asset_registry.json
（经 core/store.py 的 save_registry 写入，结构不合格直接被拒）。

## 必填结构（每条资产）

```json
{"id": "character_1", "type": "character", "name": "标准名",
 "description": "外观描述（只写看得见的外形，不写剧情）",
 "state_lock": "全片不变的状态锁定",
 "panels": ["S15-001"]}
```

## 基本要求

- 资产来源 = Step 4 分镜里出现过的全部场景/角色/物品，逐个归并成条目。
- id 按类型顺序分配：character_1…、location_1…、item_1…（用 store.next_asset_id）。
- 标准名沿用 Step 3/4 的候选标准名；发现同物异名时归并为一条，名字取信息更全的写法。
- description 写外观（形状、颜色、材质、尺寸感），state_lock 写全片不许变的东西。
- panels 登记该资产出场的组号。

## v2 新增硬约束（首跑 v1 被闸拦截后补）

1. **出场名单禁止手填**：panels 只能由程序按分镜组的 selected 名单反查生成
   （core/store.py 的 derive_panels_from_groups），生成者只提供资产条目本身
   （id/type/name/description/state_lock）。手填名单漏登错登是 v1 被
   registry_check 拦截的原因（纸灯漏登 S15-002），从流程上断绝。
2. **定稿前过 registry_check**：注册表写入后必须跑注册表校验闸，
   结构错误、出场名单与分镜不一致、同物异名提示都要出现在审核记录里才算本步完成。
