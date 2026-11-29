# Metis Python SDK

Metis 应用后端 SDK，用于读取统一应用身份、可信请求上下文、声明的 Web/Service 依赖，以及模型和对象存储配置。

## 安装

```bash
python -m pip install metis-platform-sdk
```

```python
from metis_sdk import from_env

client = from_env()
for dependency in client.list_dependencies():
    print(dependency["app_id"])
embedding = client.model("embedding.0")
rerank = client.model("rerank.0")
print(embedding["model"], rerank["model"])
```

`model()` 支持 `llm.N`、`embedding.N` 和 `rerank.N` 三类 slot，并返回对应的网关地址、模型别名、API key 及类型专属参数。SDK 不创建厂商客户端。

`runtime_config()` 返回当前 service 的模型展示名称、图标、能力、上下文限制、状态和 revision，不返回 API key 或供应商凭据：

```python
config = client.runtime_config()
for slot, model in config.models.items():
    print(slot, model.display_name, model.busy_level)
```

Runtime Config 中原始 protobuf 类型为 `int64` 或 `uint64` 的字段（例如 `revision`、`installation_id`、`context_window` 和 `icon_file_id`）在 protojson 中使用十进制字符串，Python SDK 也保持为 `str`。SDK 不把这些值转换为整数或根据内容猜测类型；需要计算时由应用显式调用 `int(value)`。`int32/uint32` 和有限浮点字段仍按数字处理。

模型 slot API key 始终必填，请显式选择最终用户归因：

```python
from metis_sdk import platform_identity_from_request, with_external_user, without_user_attribution

request = model.new_request("POST", "/v1/chat/completions", platform_identity_from_request(incoming_request), body)
request = model.new_request("POST", "/v1/chat/completions", with_external_user("customer-42"), body)
request = model.new_request("POST", "/v1/embeddings", without_user_attribution(), body)
```

优先从平台保护入口的可信请求头构造平台用户归因。外部用户归因只适用于应用已自行认证的用户；无法对应到个人的后台任务才归入其他用户。浏览器端不得持有模型 slot API key。

运行环境必须提供 `METIS_PLATFORM_ENDPOINT`、`METIS_APP_ID` 和 `METIS_APP_TOKEN`。本地测试可以向 `Client` 显式传入配置。SDK 不创建厂商模型/存储客户端，也不隐藏重试。

依赖和 endpoint 返回字段会转换为 Python 风格：依赖使用 `app_id`、`requested_version`、
`resolved_version`、`package_sha256`、`direct`、`available`、`resolution_error`、`app_type` 和
`web_base_path`；应用应在使用可选依赖前检查 `available`。

应用可以通过 Runtime API 读取当前 service 可见的 MCP/Skill，并按需获取 Skill 文件：

```python
capabilities = client.list_capabilities()
for capability in capabilities:
    print(capability.kind, capability.key, capability.version)
file = client.read_skill_file("my-app/guide", "SKILL.md")
print(file.file.path, file.file.size, file.body)
result = client.call_platform_mcp_tool("search", {"query": "guide"})
```

`call_platform_mcp_tool()` 返回平台 MCP 工具的 JSON `result`，平台负责统一认证、可见性和
审计。`RuntimeCapability.id`、`RuntimeSkillFile.size` 等原始 protobuf `int64/uint64` 字段
保持十进制字符串，SDK 不隐式转换为 Python 整数。

## 平台登录

浏览器端用浏览器 SDK 的 `Metis.auth.login()` 取得身份令牌后交给后端。后端校验令牌，再按需读取用户资料，然后建立应用自己的会话：

```python
claims = client.verify_identity_token(token)  # 无效或过期时抛出 status 401 的 MetisError
if claims.nonce != expected_nonce:
    raise PermissionError("nonce mismatch")
user = client.get_user(claims.user_id, claims.tenant_id)  # 已停用或无权使用本应用时为 status 404
print(user.name, user.department, user.role)
```

令牌 5 分钟有效，平台不记录是否使用过；请由后端生成 `nonce` 交给前端传入 `login({ nonce })`，校验后比对。应用会话的有效期和退出由应用自己管理。`user_id`、`tenant_id` 是十进制字符串。

## 权限与组织

应用在 manifest 中声明 `permissions` 后，后端读取用户权限并在本地判断数据授权：

```python
from metis_sdk import can, highest_level, scope, scope_allows

access = client.access(user_id, tenant_id)  # 缓存 30 秒；敏感操作前传 refresh=True
if not can(access, "ticket.export"):
    raise PermissionError
allowed = scope_allows(scope(access, "ticket.view"), ticket.owner_user_id, ticket.owner_org_id, user_id)
level = highest_level(grants, access["principals"], ["read", "edit", "manage"])
```

声明 `permissions.directory` 后可读取组织目录：`organizations`、`organization_members`、`groups`、`group_members`、`search_directory`、`leads`、`subordinates`、`describe` 和 `directory_events`。保存浏览器弹窗返回的授权前，用 `describe` 确认主体属于本租户。

## 开发

```bash
python -m pytest
python -m build
```

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
