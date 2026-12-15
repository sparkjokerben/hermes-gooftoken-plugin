# Hermes GoofToken 插件

> **实验性支持（Experimental）**：已在 Hermes Agent v1.0.4 上完成本地 mock 实机验证（插件校验/加载、CLI、`/gooftoken`、provider、额度与搜索）；能力可能随 Hermes 版本变化。

为 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)（已按 `v1.0.4`，commit `3158e0779add50282a6fa69e16e4eb2a26a9a623` 校验接口）提供 GoofToken 集成：

- 设备码登录（OIDC device authorization）与 token 刷新/吊销
- 调用 GoofToken provision 接口签发/复用账号 API Key，并写入 Hermes 官方凭据池（`load_pool("gooftoken").add_entry(PooledCredential(..., auth_type="api_key"))`），不直接改 `.env`/`auth.json`
- `hermes auth add gooftoken`、`hermes auth status/logout/refresh/disconnect gooftoken`、`hermes model`、`/model`
- 账户额度（`/usage` 经 `ProviderProfile.fetch_account_usage` 自动展示）
- GoofToken 模型目录/档位分组/推荐默认模型
- GoofToken 网页搜索后端 `gooftoken`（`gt-search` + `web_search_20250305`）
- `/gooftoken` 会话内命令与 `hermes gooftoken ...` CLI；**不包含远控功能**

## 目录结构

```text
packages/hermes-gooftoken-plugin/
├── plugins/
│   ├── model-providers/gooftoken/   # 模型 provider 插件（kind: model-provider）
│   │   ├── plugin.yaml
│   │   ├── __init__.py              # register_provider(ProviderProfile)
│   │   ├── gooftoken_core.py        # 纯标准库客户端（OIDC/provision/模型/额度/搜索/状态）
│   │   └── gooftoken_hermes.py      # Hermes 凭据池/额度快照/登录桥接
│   └── gooftoken/                   # 通用插件（kind: backend，需 enable）
│       ├── plugin.yaml
│       ├── __init__.py              # register(ctx): web search + /gooftoken + CLI
│       ├── gooftoken_core.py        # 与上面字节一致的副本（保证目录可独立安装）
│       └── gooftoken_hermes.py
├── tests/                           # unittest，无网络，mock urllib，仅临时 HERMES_HOME
└── README.md
```

Hermes 官方要求模型 provider 插件由 `providers/` 发现（`kind: model-provider`，不会执行通用插件的 `register(ctx)`），而 `/gooftoken`、`hermes gooftoken` 与 web search 通过通用插件 `register(ctx)` 注册，因此必须安装为两个插件目录。两个目录内的共享模块保持一致（测试会校验相等）。

## 安装

要求：Hermes Agent **>= 1.0.4**；Python 标准库即可，无第三方运行时依赖。**不要**修改真实 `~/.hermes`；以下为正式安装步骤。公开仓为 `https://github.com/sparkjokerben/hermes-gooftoken-plugin`（npm 包名 `hermes-gooftoken-plugin`，仓库内保留 `plugins/` 目录结构）：

先安装模型 provider 插件（二选一）：

```bash
# 目录复制
mkdir -p ~/.hermes/plugins/model-providers
cp -R packages/hermes-gooftoken-plugin/plugins/model-providers/gooftoken ~/.hermes/plugins/model-providers/gooftoken

# 或从 Git 安装（manifest name 为 gooftoken-provider，会落到 ~/.hermes/plugins/gooftoken-provider，provider 发现同样识别）
hermes plugins install sparkjokerben/hermes-gooftoken-plugin#plugins/model-providers/gooftoken --ref <40 位 commit SHA>
```

再安装并启用通用插件（用于搜索、`/gooftoken`、`hermes gooftoken`）：

```bash
# 目录复制
cp -R packages/hermes-gooftoken-plugin/plugins/gooftoken ~/.hermes/plugins/gooftoken
hermes plugins enable gooftoken
# 或：在 config.yaml 的 plugins.enabled 中加入 gooftoken

# 或从 Git 安装
hermes plugins install sparkjokerben/hermes-gooftoken-plugin#plugins/gooftoken --ref <40 位 commit SHA>
hermes plugins enable gooftoken
```

`kind: model-provider` 插件无需加入 `plugins.enabled` 即由 provider 发现加载；可用 `hermes plugins disable gooftoken-provider`（或对应路径名）关闭。provider 名称为 `gooftoken`（别名 `goof`）。

## 登录与配置

```bash
hermes auth add gooftoken                 # 设备码登录：打印授权 URL + 验证码，轮询后自动 provision 并写入凭据池
hermes auth add gooftoken --no-browser    # 不自动打开浏览器
GOOFTOKEN_API_KEY=… hermes auth add gooftoken  # 手动 Key 回退；不要把 Key 放进命令历史
hermes auth status gooftoken
hermes auth refresh gooftoken             # 用凭据池中保存的 OIDC refresh token 刷新并重新 provision
hermes auth logout gooftoken              # 尽力吊销 refresh token 并移除凭据池条目
hermes auth disconnect gooftoken          # 同上，走 disconnect_account 钩子
```

凭据只写入 Hermes 凭据池（`auth.json` 由 Hermes 管理）；支持环境变量 `GOOFTOKEN_API_KEY`（provider `env_vars=("GOOFTOKEN_API_KEY",)`，`registry_auth_type="api_key"` 使 Hermes 正常运行 env 注入）。待确认设备登录状态保存在 `$HERMES_HOME/plugin-data/gooftoken/state.json`（目录 0700、文件 0600），不保存 API Key。

选择默认模型：

```yaml
# ~/.hermes/config.yaml
model:
  provider: gooftoken
  default: <model-id>       # 调用 ID 即 /v1/models 返回的 id；推荐档位（优先 grade=2，优先 deepseek）会排在目录首位
```

也可用 `hermes model`（通用 OAuth 插件流程：自动走 `auth_handler("add")` + `fetch_models()`）或会话内 `/model`（provider 通过 `picker_catalog` 钩子实时拉取并排序目录；`/model --refresh` 重新拉取）。

网页搜索：

```yaml
# ~/.hermes/config.yaml
web:
  search_backend: gooftoken
```

通用插件启用后，`web_search` 工具走 GoofToken `POST {gateway}/v1/messages`（model `gt-search`、`web_search_20250305`、`thinking.disabled`、非流式）；不支持 `web_extract`（搜索专用后端）。Key 优先取凭据池中 `gooftoken` 条目，其次 `GOOFTOKEN_API_KEY`。

## 命令

会话内：

```text
/gooftoken [status|login [--no-browser] [--wait]|poll|usage|models [--refresh]|logout|search <query>]
```

- `login` 发起设备授权并显示 URL/验证码；随后用 `/gooftoken poll` 完成（或 `login --wait` 阻塞等待）
- `usage` 显示 GoofToken 档位、周/月窗口与重置时间、5 小时剩余、余额、今日/累计消费
- `models [--refresh]` 按 base model + 档位展示目录与推荐默认模型（5 分钟进程内缓存）

CLI：

```bash
hermes gooftoken status
hermes gooftoken login [--no-browser] [--no-wait]
hermes gooftoken poll
hermes gooftoken usage
hermes gooftoken models [--refresh]
hermes gooftoken search "<query>" [--limit 5]
hermes gooftoken logout
```

## 额度映射

`ProviderProfile.fetch_account_usage`（Hermes v1.0.4 的实际钩子；不是 `resolveUsageAuth`/`fetchUsageSnapshot`）将 `GET {gateway}/v1/usage` 映射到 `AccountUsageSnapshot`：

- `plan`：`tier.tier_name` / `tier_code` / `planName`
- `windows`：`Weekly window` 与 `Monthly window`（仅当对应 `*_enabled` 且额度 > 0），含 `used_percent`、`reset_at`（周用 `weekly_window_end`，月用 `quota_window_end`）、`detail`（已用/总额）
- `details`：仅在字段存在时保留 5 小时剩余、计划到期、余额（available/wallet/reward）、Key 额度、今日/累计消费；不伪造缺失字段
- `identity`：凭据池中保存的账号邮箱（若存在）

## 限制与版本要求

- 实验性支持（Experimental）：已在 Hermes Agent `v1.0.4` 上完成本地 mock 实机验证（`plugins validate`/`doctor`、CLI、`/gooftoken`、provider 注册、凭据池、额度、模型目录与搜索）；真实生产网关端到端未执行，可能随 Hermes 版本变化。
- 仅针对 `v1.0.4`（2026-12-14）校验；更早版本可能缺少 `ProviderProfile` 的 `registry_auth_type`/`account_status`/`model_setup_flow`/`picker_catalog`/`disconnect_account` 等钩子。清单声明 `requires_hermes: ">=1.0.4"`。
- 本插件不实现远控、不提供 `web_extract`、不自动安装依赖。
- provision 接口返回 404 时需改用 Hermes 凭据池/`GOOFTOKEN_API_KEY`；不要使用会进入命令历史的 `--api-key`。
- 登录/刷新/额度/搜索均访问 `https://www.gooftoken.cloud` 与网关 `https://code.gooftoken.cloud`；默认 OIDC `client_id` 为 `hermes-gooftoken-plugin`（provision 使用同名 AI API Key），可用 `GOOFTOKEN_ISSUER` / `GOOFTOKEN_GATEWAY` / `GOOFTOKEN_CLIENT_ID` 覆盖（http 仅允许 loopback）。
- Hermes `v1.0.4` 中 `hermes plugins disable gooftoken-provider` 会因裸名别名把通用插件 `gooftoken` 一并禁用；禁用 provider 后需重新执行 `hermes plugins enable gooftoken`。

## 测试

```bash
cd packages/hermes-gooftoken-plugin
python3 -m unittest discover -s tests -v
```

测试不访问网络、不触碰真实 `~/.hermes`（每个用例使用临时 `HERMES_HOME`），覆盖：设备轮询（pending/slow_down/denied/expired）、刷新/吊销、provision 解析与重试、模型分组/推荐档位、额度解析与 `AccountUsageSnapshot` 映射、搜索请求与结果解析、凭据池写入（不打印 Key）、token 状态文件 0600、`/gooftoken` 与 CLI、provider/通用插件注册及清单校验。
