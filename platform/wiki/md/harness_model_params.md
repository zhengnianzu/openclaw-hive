---
title: Harness 模型参数调整手册
category: 平台使用
tags:
- 配置
summary: ' 面向平台使用者：如何在不同 harness 的模型配置文件里调整**上下文长度、推理强度、单轮输出 token 上限、上下文压缩阈值**'
linked_entity_type: harness_config
linked_entity_key: 默认
is_pinned: true
sort_order: 100
author: admin
updated_by: admin
created_at: '2026-12-24T19:28:36.108451'
updated_at: '2026-12-24T19:28:41.897502'
---

# Harness 模型参数调整手册

> 面向平台使用者：如何在不同 harness 的模型配置文件里调整**上下文长度、推理强度、单轮输出 token 上限、上下文压缩阈值**。
> 覆盖目录：`platform/settings/harness/<type>/harness-<id>/<版本>/`（方案版本快照）与 `platform/settings/` 下的全局模板。

***

## 一、 修改流程（平台 UI）

```
高级配置 → Harness 配置 → 选方案 → 工作台（draft）编辑 JSON/TOML/YAML
→ 创建版本（冻结快照）→ 发布 → 创建实例时选用该方案+版本
```

> **发布前格式校验**：发布时会逐个校验快照里的 JSON / TOML / YAML。

***

## 二、逐 harness 说明

### 1. openclaw / openclaw-tui

文件：`openclaw.json`（2026.6.6 模板）、`openclaw_tui10-6.json`（2026.10.6 模板）

```jsonc
{
  "models": {
    "providers": {
      "local": {
        "models": [{
          "id": "claude-opus-4-7-thinking",
          "reasoning": true,                 // 开启思维链
          "contextWindow": 200000,           // ① 上下文窗口
          "maxTokens": 327680,               // ② 单轮最大输出
          "compat": { "maxTokensField": "max_tokens" }
        }]
      }
    }
  },
  "agents": {
    "defaults": {
      "thinkingDefault": "max",              // ③ 推理强度：低/中/高/max（以版本支持为准）
      "compaction": {                        // ④ 自动压缩
        "mode": "safeguard",                 //    触发式保护压缩
        "timeoutSeconds": 1200               //    压缩超时（大上下文时建议 ≥1200）
      }
    }
  }
}
```

> `contextWindow` 必须 ≤ 模型真实窗口；`maxTokens` 是单轮输出上限，不是窗口。两者之和不要超过网关允许的请求上限。

***

### 2. taichu

文件：`.taichu.json`

```jsonc
{
  "default_thinking": "medium",              // ③ 推理强度
  "providers": [{
    "models": [{ "id": "kimi-k3", "wire_protocol": "chat-completions",
                 "max_tokens": 16384 }]      // ② 单轮输出上限
  }],
  "context": {
    "window_tokens": 128000,                 // ① 上下文窗口
    "active_limit_tokens": 110000,           //    活跃上下文可用上限
    "static_limit_tokens": 20000,            //    静态区（系统提示等）预算
    "capability_context_weight_percent": 20,
    "reserve_tokens": 8192,                  //    预留，防溢出
    "compaction": {                          // ④ 压缩
      "session_enabled": true,
      "trigger_tokens": 100000,              //    达到即压缩
      "keep_recent_tokens": 16000            //    压缩后保留的近期 token
    },
    "lcm": {
      "active_context_target_tokens": 48000, //    LCM 活跃上下文目标
      "leaf_chunk_tokens": 16000
    }
  }
}
```

**调参约束**

* `trigger_tokens` < `window_tokens - reserve_tokens`
* `keep_recent_tokens` 建议不超过 `active_limit_tokens` 的 1/4
* 平台强制 `wire_protocol=chat-completions`；`max_tokens` 写在模型级别

***

### 3. grok

文件：`grok_config.toml`

```toml
[model.default-model]
max_completion_tokens = 327680     # ② 单轮输出上限
context_window = 200000            # ① 上下文窗口
temperature = 0.7                  # ③ 推理强度只能间接调（无 effort 字段）
top_p = 0.95
api_backend = "messages"

[session]
auto_compact_threshold_percent = 85   # ④ 上下文占用 85% 触发压缩
```

***

### 4. codex

文件：`config.toml`

```toml
model           = "gpt-5.5"
model_provider  = "custom"
model_reasoning_effort = "high"              # ③ 推理强度：minimal / low / medium / high（以版本为准）
disable_response_storage = true              # 不把响应存到服务端，每次请求独立（隐私/避免服务端留存）
sandbox_mode = "workspace-write"             # 沙箱权限：允许写当前 workspace，限制越界写

model_context_window = 200000                # ① 上下文窗口（可选，当前模板未设）
model_max_output_tokens = 327680             # ② 单轮输出上限（可选，当前模板未设）
model_auto_compact_token_limit = 160000      # ④ 压缩触发 token 数（可选，当前模板未设）

[model_providers]
[model_providers.custom]
name     = "custom"
base_url = "http://115.120.120.64:8082/v1"
experimental_bearer_token = "sk-xxxxx"
wire_api = "responses"

# request_max_retries = 3                    # 请求失败（非流式/连接类）最多重试 3 次
# stream_max_retries = 3                     # 流式响应中断时最多重试 3 次
# stream_idle_timeout_ms = 3600000           # 流式空闲超时（默认 60 分钟）
```

***

### 5. claude-code

文件：`cc_settings.json`

```jsonc
{
  "env": {
    "ANTHROPIC_BASE_URL": "...",
    "ANTHROPIC_AUTH_TOKEN": "...",
    "ANTHROPIC_MODEL": "claude-opus-4-7-thinking",
    // "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "65536"       // ① 当前未设置
    // "CLAUDE_CODE_DISABLE_1M_CONTEXT": "1",         // ④ 压缩：是否按 1M 管理上下文
    // "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",   // 压缩基准计算
    // "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "80"        // 压缩基准 * 0.8 触发压缩
  },
  "alwaysThinkingEnabled": true,               // ③ 强制思考
  "effortLevel": "xhigh"                       // ③ 推理强度：low/medium/high/xhigh
}
```

* **上下文长度**：由模型本身决定，`cc_settings.json` 不提供窗口字段；需要更长窗口时换用对应模型 id。

***

### 6. dsh

文件：`dsh_settings.yaml`

```yaml
llm-pi-ai:
  providers:
    custom:
      displayName: custom
      apiKeyEnv: CUSTOM_API_KEY
      api: anthropic-messages
      baseURL: http://115.120.120.64:8082/
      models:
        - id: claude-opus-4-7
          contextWindow: 200000     # ① 上下文窗口
          maxTokens: 120000         # ② 单轮输出上限
          input:
            - text
            - image
          reasoningEfforts:         # ③ 推理强度档位（可选，需版本支持）
            low: low
            medium: medium
            high: high

dsh-compaction-basic:
  enabled: true                 # ④ 启用自动压缩
  thresholdRatio: 0.6           # 触发阈值（0~1）
  retainRatio: 0.2              # 保留最近 20% 对话
  autoCompact: true             # 自动压缩
  preservePrefix: true          # 保留系统提示词前缀

```

***

### 7. hermes

文件：`hermes_config.yaml`

```yaml
model:
  default: deepseek-v4-flash
  provider: custom
  base_url: https://你的中转站地址/v1
  key_env: RELAY_API_KEY
  context_length: 200000            # ① 输入 + 输出总额度（可选，当前未配置）
  max_tokens: 120000                # ② 单轮输出上限（可选，当前未配置）

agent:
  reasoning_effort: medium          # ③ 推理强度：low / medium / high

compression:                        # ④ 上下文压缩
  enabled: true
  threshold: 0.5                    #    占用超过 50% 触发
  target_ratio: 0.2                 #    压缩到 20%
  protect_last_n: 20                #    保留最近 20 条
  protect_first_n: 3                #    保留最前 3 条
```

***

### 8. opencode

文件：`opencode.json`

```jsonc
{
  "provider": {
    "local-provider": {
      "models": {
        "claude-opus-4-7": {
          "name": "claude-opus-4-7",
          "reasoning": true,                 // ③ 开启推理
          "limit": {
            "context": 200000,               // ① 上下文窗口
            "output": 65536                  // ② 单轮输出上限
          },
          "options": {}                      // ③ provider 特定参数透传
        }
      }
    }
  },
  "compaction": {                            // ④ 压缩
    "auto": true,                            //    上下文满时自动压缩
    "prune": false,                          //    剪掉旧工具输出
    "tail_turns": 2,                         //    保留最近 N 轮原文
    "preserve_recent_tokens": 8000,          //    压缩后保留的近期 token
    "reserved": 16000                        //    压缩期间的溢出缓冲
  }
}
```

**注意**：平台创建实例时会把模型条目**合并**写入（保留模板里同一 model id 的 `limit` 等字段）。模板里的模型 key 与创建页填的模型 id **保持一致**，`limit` 才会生效。

***

### 9. pi

pi 需要两份文件，位于同一目录（沙箱内 `/home/ma-user/.pi/agent/`）：

#### 9.1 `models.json` —— 模型与窗口

```jsonc
{
  "providers": {
    "custom": {
      "models": [{
        "id": "claude-opus-4-7",
        "reasoning": false,          // ③ 推理开关
        "contextWindow": 200000,     // ① 上下文窗口
        "maxTokens": 327680          // ② 单轮输出上限
      }]
    }
  }
}
```

#### 9.2 `pi_settings.json` —— 压缩策略（默认未初始化）

平台方案里的文件名是 `pi_settings.json`；实例创建时会规范化为 Pi 运行时读取的 `settings.json`。

```jsonc
{
  "lastChangelogVersion": "0.84.3",
  "theme": "dark",
  "compaction": {                 // ④ 上下文压缩策略
    "enabled": true,              //    是否启用自动压缩
    "reserveTokens": 16384,       //    预留 token 数
    "keepRecentTokens": 20000     //    保留最近 token 数
  }
}
```

**平台行为**

* `pi_settings.json` 属于**可选配置文件**，在工作台的 **Runtime（配置）组**显示，默认「未初始化」。
* 需要时手动初始化（模板：`settings/pi_settings.json`），保存后随「创建版本」一起进入快照。
* 创建实例时复制为 `settings.json`，上传到沙箱 `~/.pi/agent/settings.json`。

***

### 10. jiuwenswarm 系列

文件：`jw_config.yaml`（`jw_dev_config.yaml` / `jw_xiaoyi_config.yaml`）

```yaml
models:
  defaults:
    - model_client_config: { ... }
      model_config_obj:
        context_window: 262144       # ① 上下文窗口
        temperature: 0.95
        max_tokens: 32768            # ② 单轮输出上限

context_engine_config:
  dialogue_compressor_config:        # ④ 对话级压缩
    trigger_context_ratio: 0.8       #    占用 80% 触发
    min_target_context_ratio: 0.1    #    压缩到 10%
  current_round_compressor_config:   # ④ 当前轮压缩（保留最近消息）
    trigger_context_ratio: 0.8
    keep_recent_messages: 4
  round_level_compressor_config:
    trigger_context_ratio: 0.8
  session_memory_compressor_config:
    enabled: false
    trigger_context_ratio: 0.8
```
