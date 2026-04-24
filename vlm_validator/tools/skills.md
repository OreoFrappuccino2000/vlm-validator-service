# PUBG Mobile VLM 输出校验规则

> **面向场景**：PUBG Mobile 电竞解说 · 短视频输出  
> **版本**：v2.0（三层架构）  
> **对齐文档**：`conflict_rules.md`（优先级/冲突解决）、`vlm_pipeline_sop.md`（管线总流程）

本文件是 [validate_vlm.py](./validate_vlm.py) 的**规则说明与对齐文档**。所有数值阈值在代码中以常量形式硬编码，修改本文件需同步修改代码常量。

---

## 架构：三层校验流水线

```
L1  Schema & 基础清洗  →  L2  电竞逻辑校验  →  L3  解说语义增强
```

| 层 | 职责 | 是否丢弃事件 |
|---|---|---|
| L1 | Schema 一致性、真值时间戳、置信度、去重、优先级 | ✅ 会丢 |
| L2 | 单调性、视频时长、击杀链因果、状态机、短视频节奏 | 🟡 仅在超时长时丢 |
| L3 | 意图识别、玩家名匿名化 | ❌ 仅打标/变换 |

---

## L1：Schema & 基础清洗

### 1.1 时间一致性校验
- `k → video_time` 真值由 `frames_json` 构建，**优先于** VLM 自报时间
- `k` 不在 `gt_map` 的帧 → **丢弃**
- 真值和 VLM 时间漂移 > **0.5 秒** → 写入 `drift_log`（不丢弃，只记录）

### 1.2 置信度过滤
| 等级 | 阈值 | 处理 |
|---|---|---|
| 高 | `≥ 0.90` | 标记 `confidence_tier=high`，直通 |
| 中 | `0.55 ~ 0.90` | 标记 `confidence_tier=medium`，保留 |
| 低 | `< 0.55` | **丢弃** |

### 1.3 智能去重（修复旧版 bug）
- **去重 key**：`(type, actor, target)` — **不再仅按 type**
  - 旧版只按 `type`，两次不同玩家 1 秒内的 knock 会被误合并
- 最小间隔：**1.0 秒**（同 key 事件在此窗口内只保留第一个）

### 1.4 优先级赋值（对齐 `conflict_rules.md` 五级体系）

| Tier | 类别 | 事件类型 |
|:---:|---|---|
| 1 | kill-class | `player_elimination`, `kill`, `final_kill`, `execution`, `elimination` |
| 2 | knock-class | `player_knock`, `knock`, `down`, `player_down` |
| 3 | damage / UI | `damage`, `hit`, `grenade_damage`, `explosion`, `killfeed_update`, `ui_update`, `combat` |
| 4 | movement / support | `movement`, `revive`, `player_revival_started`, `player_revival_completed`, `loot`, `zone`, `positioning`, `grenade_throw`, `reload` |
| 5 | filler / color | `filler`, `color`, `ambient` |

未匹配的事件类型默认 **Tier 4**。

---

## L2：电竞逻辑校验

### 2.1 时间戳单调性
- 事件按 `video_time` 升序排列后，后继事件必须不早于前序
- 违规事件会被标记到 `violation_details`（不丢弃，供上游 debug）

### 2.2 视频时长边界
- 事件 `video_time > video_duration + 0.5s` → **丢弃**（防幻觉规则）

### 2.3 击杀链因果
- **elimination on X** 成立条件（当且仅当本批次存在任意 knock 事件）：
  - X 之前必须有 `prior_knock.video_time ≤ elim.video_time`
  - 否则标记 `causality_ok=false` 并计入 `causality_violations`
- **revive** 成立条件：前序必须是 `knocked` 状态，否则标记违规

### 2.4 玩家状态机
```
alive ──knock──► knocked ──elim──► eliminated
                    │
                    └──revive_completed──► alive
```
违规情形：
- `knock_after_elim` — 已淘汰玩家再次被击倒
- `double_elimination` — 同一玩家被淘汰两次
- `revive_without_knock` — 未击倒就救援

### 2.5 短视频节奏优化（对齐短视频产品目标）

| 参数 | 默认值 | 说明 |
|---|---|---|
| `SHORT_VIDEO_MAX_DENSITY` | 2.0 事件/秒 | 超过此密度则按优先级稀释 |
| `RHYTHM_TARGET_DENSITY` | 1.0 事件/秒 | 理想密度，决定 `rhythm_score` 基准 |
| `CLIMAX_PRIORITY_THRESHOLD` | `priority ≤ 2` | 满足则视为高潮点（击杀/击倒） |
| `SHORT_VIDEO_MIN_GAP` | 0.3 秒 | 推荐剪辑点之间的最小间隔 |

**稀释算法**：按 1 秒滑窗分桶，每桶保留优先级最高的 `⌊MAX_DENSITY⌋` 个事件。

**rhythm_score 计算**：
```
score = max(0, 1 - |density - target| / (2 × target))
```
- `density = target`（1.0 事件/秒） → score = 1.0（最理想）
- `density = 0 或 2×target` → score = 0.5
- 偏离越大，分越低

---

## L3：解说语义增强

### 3.1 意图识别

| 意图 | 触发条件 | 时间窗 |
|---|---|---|
| `multi_kill` | 同一 actor 在窗口内 ≥ 2 次 elimination | 5.0 s |
| `rescue_attempt` | 某 target 被 knock 后，窗口内出现任一 `revive*` 事件 | 3.0 s |
| `team_fight` | 两队之间的 knock/elim 交替出现 ≥ 2 次 | 10.0 s |
| `team_wipe` | 对同一 `target_team` 的 elimination ≥ 3 次 | 10.0 s |

> **修复记录**：旧版 `multi_kill` 会把当前 elim 自己算进 cluster，导致"≥2"实际只要"≥1次额外击杀"。新版用 `assigned_ids` 去重并正确计数。

### 3.2 玩家名匿名化（老白风格）

**玩家字段**（`actor` / `target` / `player` / `rescued` / `rescuer`）循环映射到：
```
这边这个人 → 对面 → 这波人 → 这一队 → 刚刚那个 → 有人 → 一个人 → 另一边
```

**团队字段**（`team` / `target_team`）：
- 纯数字 ID → `N队`（如 "3" → "3队"）
- 非数字 ID → `这一队`

---

## 输出结构

### 主输出
```json
{
  "error": null,
  "game_type": "pubg_mobile",
  "video_duration": 60.0,
  "events":   [ { ..., "priority": 1, "confidence_tier": "high", "state_ok": true, "causality_ok": true } ],
  "views":    [ ... ],
  "metrics":  [ ... ],
  "squads":   [ ... ],
  "drift_log": [ { "k": 12, "vlm_video_time": 3.2, "gt_video_time": 2.5, "drift_s": 0.7 } ],
  "intent_analysis": {
    "multi_kill":     [ ... ],
    "rescue_attempt": [ ... ],
    "team_fight":     [ ... ],
    "team_wipe":      [ ... ]
  },
  "short_video_optimization": {
    "event_density": 1.2,
    "climax_points": [ ... ],
    "rhythm_score": 0.9,
    "recommended_cut_points": [5.2, 12.8, 24.1],
    "thinned_count": 3
  },
  "sanity_checks": {
    "schema_complete": true,
    "timeline_monotonic": true,
    "duration_ok": true,
    "state_machine_valid": true,
    "causality_valid": true,
    "hallucination_risk": "low",
    "drop_rate": 0.12,
    "confidence_distribution": { "high": 0.78, "medium": 0.22 },
    "short_video_ready": true,
    "rhythm_score": 0.9
  },
  "validation_log": { "timestamp": "...", "game_type": "...", ... },
  "stats": { "input_events": 50, "l1_events": 44, "l2_events": 44, "output_events": 38, ... }
}
```

### `hallucination_risk` 判定
| 等级 | 条件 |
|---|---|
| high | `drop_rate > 0.5` 或 `causality_violations > 3` |
| medium | `drop_rate > 0.25` 或 `causality_violations > 0` |
| low | 其他 |

---

## 游戏 IP 扩展（SOP 复用）

插件保留 `game_type` 参数（默认 `pubg_mobile`），为未来复用其他游戏 IP 的 SOP 预留扩展点。新增游戏 IP 的标准流程：

1. **分析事件本体**：列出该游戏的核心事件类型（kill/assist/objective/…）
2. **映射到优先级体系**：套用 `conflict_rules.md` 的 1–5 级模板
3. **定义状态机**：玩家/团队状态流转图（参照 L2 §2.4）
4. **确定意图模式**：连杀/团灭等概念在该游戏中的对应表达
5. **匿名化术语包**：按解说风格准备一组模糊指代词
6. **在插件内扩展**：以 `game_type == "<new_ip>"` 分支加载对应规则包

> 当前插件架构已支持该扩展，只需在常量层新增 `_RULE_PACKS[game_type]` 字典即可，`_invoke` 入口已接收 `game_type` 并回显。

---

## 特殊场景提醒

### 毒圈压力（Zone Pressure）
- 识别线索：`metrics.zone_timer_s` 下降 + 玩家移动事件密集
- 当前版本**不自动识别**，由下游分段节点根据 `metrics` 独立判断

### 决赛圈关键救援（Clutch Rescue）
- 当 `metrics.alive_count ≤ 4` 且检测到 `rescue_attempt` 时可提升意图优先级
- 当前版本**不自动升级**，由下游生成节点基于 `intent_analysis + metrics` 综合决策

---

**维护者**：oliviadong  
**最后更新**：2026-04-20