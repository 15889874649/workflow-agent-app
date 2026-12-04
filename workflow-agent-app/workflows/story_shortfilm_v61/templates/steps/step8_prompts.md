# Step8 提示词 · 生成模板（v1，导演审片轮新建）

执行者：分镜师（storyboard_artist）。产物：每组一份六节主体（sections），
最终提示词由 core/prompts.py 装配器拼装（参考提示词、提示词前缀、继承提示词、
六节主体、提示词后缀），模型不写完整提示词。产出后必须过 prompt_check，
并按 templates/review/director_checklist.md 过导演审片（第五维 5.4 与逐 shot 对齐条）。

## 模型只写四节创意内容

- summary / retention_analysis / detailed_description / overall_soundscape /
  non_diegetic_music 中的创意部分；subject_definitions 与参考提示词由程序
  从资产注册表回填，模型一个字都不许写、不许改。

## 硬约束

1. **逐 shot 对齐分镜**：detailed_description 的每个 [Shot n] 必须与 Step 4 分镜
   对应 shot 的景别、机位/运动、时长区间、动作内容逐项一致；分镜经定向修正后，
   提示词必须同步修正，不许留旧版本描写。分镜 content 里的表演细节
   （停顿、目光、护持类修饰动作）要原样带进提示词，不许在转写时丢掉。
2. **逐 shot 外观锚点**（导演审片清单 5.4）：detailed_description 每个 shot 至少
   复述本 shot 出镜主体的一条外观锚点（取自 subject_definitions，如发式、衣着
   标志部位、关键道具的光色），写在该 shot 的描写里。视频模型逐段生成时对
   前文定义的记忆会衰减，只在定义节出现一次的外观，到了后面的 shot 就锁不住。
3. **状态口径一致**：summary 与 retention_analysis 里写的状态推进必须与分镜的
   start_state / end_state 同口径（谁从什么状态变成什么状态），不许另编说法；
   继承提示词由程序从连续性锁定书与分镜状态注入，模型不改。
4. **声音与锁定书一致**：overall_soundscape / non_diegetic_music 必须与连续性
   锁定书的声音锁定一致（有无对白、环境声清单、音乐有无），不许自行增减声源。
