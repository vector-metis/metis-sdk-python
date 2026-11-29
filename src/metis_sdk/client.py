"""只负责应用身份、依赖发现和能力环境解析的最小客户端。"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .access import AppAccess, normalize_access


class MetisError(Exception):
    """保存平台稳定错误 reason 与 HTTP 状态码。"""

    def __init__(self, reason: str, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class RequestContext:
    """平台入口覆盖写入的可信调用上下文。"""

    tenant_id: str = ""
    user_id: str = ""
    role: str = ""
    source_app_id: str = ""
    actor_type: str = ""


@dataclass(frozen=True)
class ModelAttribution:
    """一次模型调用的最终用户归因；请通过模块辅助函数创建。"""

    kind: str
    tenant_id: int = 0
    user_id: int = 0
    external_user_id: str = ""


@dataclass(frozen=True)
class ModelConfig:
    """平台为一个模型 slot 注入的稳定网关配置。"""

    endpoint: str
    model: str
    api_key: str
    supports_vision: bool = False
    supports_thinking: bool = False
    supports_tools: bool = False
    context_window: int = 0
    max_input_tokens: int = 0
    max_output_tokens: int = 0
    dimensions: int = 0
    normalized: bool = False

    def new_request(
        self,
        method: str,
        request_path: str,
        attribution: ModelAttribution,
        data: bytes | None = None,
    ) -> urllib.request.Request:
        """创建携带 slot API key 和显式最终用户归因的网关请求。"""

        endpoint = self.endpoint.strip().rstrip("/")
        request_path = request_path.strip()
        if not endpoint or not self.api_key or not request_path.startswith("/") or request_path.startswith("//"):
            raise MetisError("INVALID_CONFIG", "model endpoint, API key and absolute request path are required")
        headers = {"Authorization": "Bearer " + self.api_key}
        _apply_attribution(headers, attribution)
        try:
            return urllib.request.Request(endpoint + request_path, data=data, method=method, headers=headers)
        except ValueError as error:
            raise MetisError("INVALID_CONFIG", f"model request is invalid: {error}") from error


@dataclass(frozen=True)
class RuntimeModel:
    """Runtime API 返回的模型展示和能力投影，不包含任何凭据。"""

    slot: str
    slot_type: str
    slot_index: int
    interface: str
    endpoint: str
    model: str
    display_name: str
    icon_url: str
    description: str
    traits: tuple[str, ...]
    supports_vision: bool
    supports_thinking: bool
    supports_tools: bool
    # These fields are protobuf int64 values. protojson represents them as decimal strings;
    # the SDK deliberately keeps the strings unchanged instead of guessing numeric types.
    context_window: str
    max_input_tokens: str
    max_output_tokens: str
    dimensions: str
    activity: str
    busy_level: str
    updated_at: str
    declared: bool = False
    bound: bool = False
    status: str = ""
    # Original protobuf type: int64. Keep IDs as strings in every SDK language.
    icon_file_id: str = ""
    supports_audio: bool = False
    supports_image_input: bool = False
    supports_multimodal: bool = False


@dataclass(frozen=True)
class RuntimeSetting:
    type: str = ""
    required: bool = False
    value: str = ""


@dataclass(frozen=True)
class RuntimeConfig:
    schema_version: int
    # Original protobuf type: int64. protojson and this SDK use a decimal string.
    revision: str
    updated_at: str
    application: Mapping[str, Any]
    settings: Mapping[str, RuntimeSetting]
    models: Mapping[str, RuntimeModel]
    storage: Mapping[str, Any]
    tenant: Mapping[str, Any]
    features: Mapping[str, Any]


@dataclass(frozen=True)
class RuntimeSkillFile:
    """Skill 文件的非敏感清单和摘要；原始 int64 size 保持为十进制字符串。"""

    path: str
    size: str
    sha256: str
    media_type: str


@dataclass(frozen=True)
class RuntimeCapability:
    """当前 service 可见的 MCP/Skill 目录投影。"""

    id: str
    kind: str
    key: str
    name: str
    description: str
    source: str
    version: str
    digest: str
    endpoint: str
    path: str
    transport: str
    protocol_version: str
    scope: str
    restricted: bool
    status: str
    files: tuple[RuntimeSkillFile, ...]


@dataclass(frozen=True)
class IdentityClaims:
    """平台校验通过的身份令牌内容；user_id、tenant_id 是 int64，按 ProtoJSON 保持为十进制字符串。"""

    user_id: str
    tenant_id: str
    role: str
    name: str
    email: str
    nonce: str
    issued_at: str
    expires_at: str
    token_id: str


@dataclass(frozen=True)
class User:
    """可使用本应用的平台用户当前资料及其在指定租户中的角色。"""

    user_id: str
    tenant_id: str
    role: str
    name: str
    email: str
    avatar_url: str
    phone: str
    department: str
    employee_number: str
    # 用户在该租户中的组织（{"id","name","primary"}）、用户组（{"id","name"}）和职务（ADR-0094）。
    organizations: tuple[dict[str, Any], ...] = ()
    groups: tuple[dict[str, Any], ...] = ()
    title: str = ""


# ACCESS_CACHE_TTL 是 access() 的缓存秒数：撤销授予后最长 30 秒在应用侧生效。
ACCESS_CACHE_TTL = 30.0
_DECIMAL = re.compile(r"[0-9]+")


def _require_ids(*values: Any) -> list[str]:
    result = [str(value).strip() for value in values]
    if not all(_DECIMAL.fullmatch(value) for value in result):
        raise MetisError("INVALID_CONFIG", "IDs must be decimal strings")
    return result


@dataclass(frozen=True)
class RuntimeSkillFileContent:
    """按需读取的 Skill 文件正文。"""

    file: RuntimeSkillFile
    body: bytes


def context_from_headers(headers: Mapping[str, str]) -> RequestContext:
    """只从大小写不敏感的 HTTP headers 读取可信上下文。"""

    normalized = {key.lower(): value for key, value in headers.items()}
    return RequestContext(
        tenant_id=normalized.get("x-platform-tenant-id", ""),
        user_id=normalized.get("x-platform-user-id", ""),
        role=normalized.get("x-platform-role", ""),
        source_app_id=normalized.get("x-platform-source-app-id", ""),
        actor_type=normalized.get("x-platform-actor-type", ""),
    )


def context_from_request(request: Any) -> RequestContext:
    """从具有 headers 属性的框架请求读取可信上下文。"""

    return context_from_headers(request.headers)


def with_platform_identity(tenant_id: int, user_id: int) -> ModelAttribution:
    """把模型用量归属于平台租户中的平台用户。"""

    if type(tenant_id) is not int or type(user_id) is not int or tenant_id <= 0 or user_id <= 0:
        raise MetisError("INVALID_CONFIG", "platform tenant and user ids must be positive integers")
    return ModelAttribution("platform", tenant_id=tenant_id, user_id=user_id)


def platform_identity_from_headers(headers: Mapping[str, str]) -> ModelAttribution:
    """从平台保护入口覆盖写入的可信头构造归因。"""

    context = context_from_headers(headers)
    try:
        tenant_id = int(context.tenant_id.strip())
        user_id = int(context.user_id.strip())
    except (AttributeError, ValueError) as error:
        raise MetisError("INVALID_CONFIG", "headers do not contain a valid platform identity") from error
    return with_platform_identity(tenant_id, user_id)


def platform_identity_from_request(request: Any) -> ModelAttribution:
    """从具有 headers 属性的平台请求构造归因。"""

    if request is None or not hasattr(request, "headers"):
        raise MetisError("INVALID_CONFIG", "platform request is required")
    return platform_identity_from_headers(request.headers)


def with_external_user(external_user_id: str) -> ModelAttribution:
    """把模型用量归属于应用已自行认证的外部用户。"""

    external_user_id = external_user_id.strip()
    if (
        not external_user_id
        or len(external_user_id.encode("utf-8")) > 128
        or any(unicodedata.category(character).startswith("C") for character in external_user_id)
    ):
        raise MetisError("INVALID_CONFIG", "external user id must be 1-128 bytes without control characters")
    return ModelAttribution("external", external_user_id=external_user_id)


def without_user_attribution() -> ModelAttribution:
    """明确把无法对应到个人的后台调用归入其他用户。"""

    return ModelAttribution("other")


def _apply_attribution(headers: dict[str, str], attribution: ModelAttribution) -> None:
    for name in ("X-Platform-Tenant-Id", "X-Platform-User-Id", "X-Platform-External-User-Id"):
        headers.pop(name, None)
    if attribution.kind == "platform":
        valid = with_platform_identity(attribution.tenant_id, attribution.user_id)
        headers["X-Platform-Tenant-Id"] = str(valid.tenant_id)
        headers["X-Platform-User-Id"] = str(valid.user_id)
    elif attribution.kind == "external":
        valid = with_external_user(attribution.external_user_id)
        headers["X-Platform-External-User-Id"] = valid.external_user_id
    elif attribution.kind != "other":
        raise MetisError("INVALID_CONFIG", "model attribution is required")


class Client:
    """调用 Runtime API，并对成功发现结果缓存 30 秒。"""

    def __init__(
        self,
        platform_endpoint: str | None = None,
        app_id: str | None = None,
        app_token: str | None = None,
        service_name: str | None = None,
        *,
        environment: Mapping[str, str] | None = None,
        cache_ttl: float = 30.0,
        opener: Any = None,
    ) -> None:
        env = dict(os.environ if environment is None else environment)
        self.platform_endpoint = (platform_endpoint or env.get("METIS_PLATFORM_ENDPOINT", "")).rstrip("/")
        self.app_id = app_id or env.get("METIS_APP_ID", "")
        self.app_token = app_token or env.get("METIS_APP_TOKEN", "")
        self.service_name = service_name or env.get("METIS_SERVICE_NAME", "")
        parsed = urllib.parse.urlparse(self.platform_endpoint)
        if not self.platform_endpoint or not self.app_id or not self.app_token:
            raise MetisError("MISSING_CONFIG", "METIS_PLATFORM_ENDPOINT, METIS_APP_ID and METIS_APP_TOKEN are required")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise MetisError("INVALID_CONFIG", "METIS_PLATFORM_ENDPOINT must be an absolute HTTP URL")
        if cache_ttl < 0:
            raise MetisError("INVALID_CONFIG", "cache_ttl cannot be negative")
        self.environment = env
        self.cache_ttl = cache_ttl
        self.opener = opener or urllib.request.urlopen
        self._cache: dict[str, tuple[float, Any]] = {}
        self._access: dict[str, tuple[float, AppAccess]] = {}
        self._lock = threading.Lock()

    def list_dependencies(self, refresh: bool = False) -> list[dict[str, Any]]:
        """返回 manifest 声明顺序中的全部直接依赖。"""

        values = self._get(self._path("dependencies"), refresh).get("dependencies", [])
        return [_dependency_fields(value) for value in values]

    def dependency(self, selector: str, refresh: bool = False) -> dict[str, Any]:
        """通过 alias 或应用 ID 返回一个直接依赖。"""

        return _dependency_fields(self._get(self._path("dependencies", selector), refresh))

    def web_url(self, selector: str, path: str = "") -> str:
        """返回 Web 依赖的绝对同源入口地址。"""

        if "://" in path or path.startswith("//"):
            raise MetisError("INVALID_CONFIG", "dependency path must be relative")
        parsed = urllib.parse.urlsplit(path)
        decoded_path = urllib.parse.unquote(parsed.path)
        if "\\" in decoded_path or any(part in (".", "..") for part in decoded_path.split("/")):
            raise MetisError("INVALID_CONFIG", "dependency path must stay within the application root")
        dependency = self.dependency(selector)
        if not dependency.get("available") or not dependency.get("web_base_path"):
            raise MetisError("DEPENDENCY_UNAVAILABLE", "web dependency is unavailable", 503)
        base = dependency["web_base_path"].rstrip("/") + "/" + parsed.path.lstrip("/")
        return urllib.parse.urljoin(self.platform_endpoint + "/", base.lstrip("/")) + (("?" + parsed.query) if parsed.query else "")

    def new_web_request(self, selector: str, method: str, path: str = "", data: bytes | None = None) -> urllib.request.Request:
        """创建携带应用 token 的请求，不自动复制代表用户头。"""

        return urllib.request.Request(self.web_url(selector, path), data=data, method=method, headers={"Authorization": "Bearer " + self.app_token})

    def service_endpoint(self, selector: str, endpoint_name: str, refresh: bool = False) -> dict[str, Any]:
        """返回 Service 依赖的具名 Master 代理地址。"""

        return _endpoint_fields(self._get(self._path("dependencies", selector, "endpoints", endpoint_name), refresh))

    def runtime_config(self, refresh: bool = False) -> RuntimeConfig:
        """读取当前 service 的统一运行配置快照。"""

        if not self.service_name.strip():
            raise MetisError("MISSING_CONFIG", "METIS_SERVICE_NAME is required")
        value = self._get("/api/runtime/v1/config", refresh, {"X-Metis-Service": self.service_name})
        config = value.get("config", {})
        settings = {key: RuntimeSetting(type=str(item.get("type", "")), required=bool(item.get("required", False)), value=str(item.get("value", ""))) for key, item in config.get("settings", {}).items()}
        models = {key: _runtime_model(item) for key, item in config.get("models", {}).items()}
        return RuntimeConfig(schema_version=int(value.get("schemaVersion", 0) or 0), revision=_proto_i64_string(value.get("revision", ""), "revision"), updated_at=str(value.get("updatedAt", "")), application=value.get("application", {}), settings=settings, models=models, storage=config.get("storage", {}), tenant=config.get("tenant", {}), features=config.get("features", {}))

    def list_capabilities(self, refresh: bool = False) -> list[RuntimeCapability]:
        """列出当前 service 可见的 MCP 和 Skill。"""

        query = urllib.parse.urlencode({"app_id": self.app_id})
        value = self._get(f"/api/runtime/v1/capabilities?{query}", refresh)
        return [_runtime_capability(item) for item in value.get("capabilities", [])]

    def read_skill_file(self, skill_key: str, path: str, refresh: bool = False) -> RuntimeSkillFileContent:
        """按当前启用版本的摘要清单读取 Skill 文件正文。"""

        if not skill_key.strip() or not path.strip():
            raise MetisError("INVALID_CONFIG", "skill key and path are required")
        query = urllib.parse.urlencode({"app_id": self.app_id, "skill_key": skill_key, "path": path})
        value = self._get(f"/api/runtime/v1/skill-files?{query}", refresh)
        file = _runtime_skill_file(value.get("file", {}))
        raw_body = value.get("body", "")
        if not isinstance(raw_body, str):
            raise MetisError("UPSTREAM_FAILURE", "runtime skill file body is invalid", 502)
        try:
            body = base64.b64decode(raw_body, validate=True)
        except (ValueError, binascii.Error) as error:
            raise MetisError("UPSTREAM_FAILURE", "runtime skill file body is invalid", 502) from error
        return RuntimeSkillFileContent(file=file, body=body)

    def call_platform_mcp_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """调用平台 MCP 的 tools/call，返回工具 result 的 JSON 值。"""

        name = name.strip()
        if not name:
            raise MetisError("INVALID_CONFIG", "platform MCP tool name is required")
        payload = {
            "jsonrpc": "2.0",
            "id": "metis-sdk-1",
            "method": "tools/call",
            "params": {"name": name, "arguments": dict(arguments or {})},
        }
        request = urllib.request.Request(
            self.platform_endpoint + "/mcp/v1/platform",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer " + self.app_token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "tools/call",
                "Mcp-Name": name,
            },
        )
        try:
            with self.opener(request) as response:
                value = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                value = json.load(error)
            except (json.JSONDecodeError, UnicodeDecodeError):
                value = {}
            raise MetisError(value.get("reason", "MCP_UPSTREAM_FAILURE"), value.get("message", "platform MCP request failed"), error.code) from error
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise MetisError("MCP_INVALID_RESPONSE", "platform MCP response is invalid", 502) from error
        if value.get("error"):
            error = value["error"]
            raise MetisError("MCP_ERROR", str(error.get("message", "platform MCP tool failed")), 502)
        if "result" not in value:
            raise MetisError("MCP_INVALID_RESPONSE", "platform MCP result is missing", 502)
        return value["result"]

    def _parse_model_slot(self, slot: str) -> ModelConfig | None:
        parts = slot.split(".")
        if len(parts) != 2 or parts[0] not in ("llm", "embedding", "rerank") or re.fullmatch(r"[0-9]+", parts[1]) is None:
            return None
        prefix = f"METIS_{parts[0].upper()}_{parts[1]}_"
        endpoint = self.environment.get(prefix + "ENDPOINT", "")
        model_name = self.environment.get(prefix + "MODEL", "")
        api_key = self.environment.get(prefix + "API_KEY", "")
        if not endpoint or not model_name or not api_key:
            return None

        def to_int(suffix: str) -> int:
            try:
                return int(self.environment.get(prefix + suffix, "0"))
            except ValueError:
                return 0

        def to_bool(suffix: str) -> bool:
            return self.environment.get(prefix + suffix, "").strip().lower() == "true"

        return ModelConfig(
            endpoint=endpoint,
            model=model_name,
            api_key=api_key,
            supports_vision=to_bool("SUPPORTS_VISION"),
            supports_thinking=to_bool("SUPPORTS_THINKING"),
            supports_tools=to_bool("SUPPORTS_TOOLS"),
            context_window=to_int("CONTEXT_WINDOW"),
            max_input_tokens=to_int("MAX_INPUT_TOKENS"),
            max_output_tokens=to_int("MAX_OUTPUT_TOKENS"),
            dimensions=to_int("DIMENSIONS"),
            normalized=to_bool("NORMALIZED"),
        )

    def model(self, slot: str) -> ModelConfig:
        """解析模型 slot 配置，不创建厂商客户端。未绑定或格式错误时抛出 MetisError。"""

        parts = slot.split(".")
        if len(parts) != 2 or parts[0] not in ("llm", "embedding", "rerank") or re.fullmatch(r"[0-9]+", parts[1]) is None:
            raise MetisError("INVALID_CONFIG", f"invalid model slot {slot}")
        config = self._parse_model_slot(slot)
        if config is None:
            raise MetisError("MISSING_CONFIG", f"model slot {slot} is incomplete")
        return config

    def try_model(self, slot: str) -> ModelConfig | None:
        """安全尝试读取模型 slot 配置；若未绑定或格式非法则返回 None，不抛出异常。"""

        return self._parse_model_slot(slot)

    def models(self, model_type: str) -> list[ModelConfig]:
        """批量枚举指定模型类型当前绑定的所有模型配置，按插槽序号升序排列。"""

        if model_type not in ("llm", "embedding", "rerank"):
            raise MetisError("INVALID_CONFIG", f"invalid model type {model_type}")
        result: list[ModelConfig] = []
        for i in range(10):
            config = self._parse_model_slot(f"{model_type}.{i}")
            if config is not None:
                result.append(config)
        return result

    def object_storage(self) -> dict[str, Any]:
        """解析应用 S3 配置，不连接存储或刷新凭据。"""

        get = lambda name: self.environment.get(name, "")
        result = {"endpoint": get("METIS_S3_ENDPOINT"), "region": get("METIS_S3_REGION"), "access_key": get("METIS_S3_ACCESS_KEY"), "secret_key": get("METIS_S3_SECRET_KEY"), "bucket": get("METIS_S3_BUCKET")}
        if not result["endpoint"] or not result["access_key"] or not result["secret_key"] or not result["bucket"]:
            raise MetisError("MISSING_CONFIG", "object storage config is incomplete")
        try:
            shared = json.loads(get("METIS_S3_SHARED_BUCKETS") or "[]")
        except json.JSONDecodeError as error:
            raise MetisError("INVALID_CONFIG", "METIS_S3_SHARED_BUCKETS must be a JSON string array") from error
        if not isinstance(shared, list) or not all(isinstance(item, str) for item in shared):
            raise MetisError("INVALID_CONFIG", "METIS_S3_SHARED_BUCKETS must be a JSON string array")
        result["shared_buckets"] = shared
        return result

    def application(self) -> dict[str, str]:
        """返回当前安装的非敏感身份事实。"""

        return {
            "id": self.app_id,
            "name": self.environment.get("METIS_APP_NAME", ""),
            "version": self.environment.get("METIS_APP_VERSION", ""),
            "platform_endpoint": self.platform_endpoint,
        }

    def setting(self, key: str) -> str:
        """按 manifest 原始 key 读取已注入设置。"""

        if not key.strip():
            raise MetisError("INVALID_CONFIG", "setting key is required")
        name = "METIS_SETTING_" + re.sub(r"[-. ]", "_", key.strip().upper())
        if name not in self.environment:
            raise MetisError("MISSING_CONFIG", f"setting {key!r} is not injected")
        return self.environment[name]

    def entry_port(self) -> int:
        """返回 Web 应用的 Worker 本地端口。"""

        return self._port("METIS_ENTRY_PORT")

    def endpoint_port(self, name: str) -> int:
        """返回 Service endpoint 的 Worker 本地端口。"""

        if not name.strip():
            raise MetisError("INVALID_CONFIG", "endpoint name is required")
        return self._port("METIS_ENDPOINT_" + name.strip().upper().replace("-", "_") + "_PORT")

    def _port(self, name: str) -> int:
        try:
            port = int(self.environment.get(name, ""))
        except ValueError as error:
            raise MetisError("MISSING_CONFIG", f"{name} is not a valid port") from error
        if not 1 <= port <= 65535:
            raise MetisError("MISSING_CONFIG", f"{name} is not a valid port")
        return port

    def verify_identity_token(self, token: str) -> IdentityClaims:
        """校验浏览器 SDK Metis.auth.login() 取得的身份令牌；无效或过期时抛出 status 为 401 的 MetisError。

        平台不记录令牌是否使用过，应用应比对 nonce 防止重放。
        """
        token = (token or "").strip()
        if not token:
            raise MetisError("INVALID_CONFIG", "identity token is required")
        value = self._post(self._path("identity-token", "verify"), {"token": token})
        return IdentityClaims(**{field: str(value.get(key, "")) for field, key in _IDENTITY_FIELDS.items()})

    def get_user(self, user_id: str, tenant_id: str) -> User:
        """读取在 tenant_id 中可使用本应用的用户资料；用户已停用或无权使用时抛出 status 为 404 的 MetisError。"""
        user_id, tenant_id = str(user_id).strip(), str(tenant_id).strip()
        if not re.fullmatch(r"[0-9]+", user_id) or not re.fullmatch(r"[0-9]+", tenant_id):
            raise MetisError("INVALID_CONFIG", "user and tenant IDs must be decimal strings")
        query = urllib.parse.urlencode({"tenant_id": tenant_id})
        value = self._get(self._path("users", user_id) + "?" + query, True)
        return User(
            **{field: str(value.get(key, "")) for field, key in _USER_FIELDS.items()},
            organizations=tuple(value.get("organizations") or ()),
            groups=tuple(value.get("groups") or ()),
            title=str(value.get("title", "")),
        )

    # ---- 应用权限与组织目录（ADR-0094） ----

    def access(self, user_id: str, tenant_id: str, refresh: bool = False) -> AppAccess:
        """返回用户在 tenant_id 中本应用的权限，缓存 30 秒；refresh=True 强制读取。

        用户不是该租户有效成员时抛出 status 404 的 MetisError；应用未向租户开通时为 403。
        """
        user_id, tenant_id = _require_ids(user_id, tenant_id)
        key = f"{tenant_id}:{user_id}"
        now = time.monotonic()
        with self._lock:
            cached = self._access.get(key)
        if not refresh and cached and cached[0] > now:
            return cached[1]
        query = urllib.parse.urlencode({"tenant_id": tenant_id})
        value = normalize_access(self._get(self._path("users", user_id, "access") + "?" + query, True))
        self._remember_access([value])
        return value

    def access_many(self, user_ids: Sequence[str], tenant_id: str) -> list[AppAccess]:
        """一次读取最多 100 位用户的权限，按请求顺序返回；不是有效成员的用户不出现。结果写入缓存。"""
        if not 1 <= len(user_ids) <= 100:
            raise MetisError("INVALID_CONFIG", "user_ids must contain 1-100 IDs")
        tenant, *users = _require_ids(tenant_id, *user_ids)
        value = self._post(self._path("access") + ":batch", {"tenantId": tenant, "userIds": users})
        items = [normalize_access(item) for item in value.get("items") or []]
        self._remember_access(items)
        return items

    def _remember_access(self, items: list[AppAccess]) -> None:
        expires = time.monotonic() + ACCESS_CACHE_TTL
        with self._lock:
            if len(self._access) > 10000:
                self._access.clear()
            for item in items:
                self._access[f"{item['tenantId']}:{item['userId']}"] = (expires, item)

    def _directory(self, tenant_id: str, path: str, query: Mapping[str, Any] | None = None) -> Any:
        """读取需要目录访问的接口；未开启时抛出 reason 为 DIRECTORY_ACCESS_DISABLED 的 MetisError。结果不缓存。"""
        (tenant,) = _require_ids(tenant_id)
        params = [(key, item) for key, value in (query or {}).items() if value not in (None, "", 0)
                  for item in (value if isinstance(value, (list, tuple)) else [value])]
        params.append(("tenant_id", tenant))
        encoded = urllib.parse.urlencode([(key, str(item).lower() if isinstance(item, bool) else str(item)) for key, item in params])
        return self._get(self._path(*path.split("/")) + "?" + encoded, True)

    def organizations(self, tenant_id: str) -> list[dict[str, Any]]:
        """返回租户全部组织（平铺）：id、parentId、name、leads。"""
        return self._directory(tenant_id, "directory/organizations").get("organizations") or []

    def organization_members(self, tenant_id: str, organization_id: str, recursive: bool = False, page: int = 0, page_size: int = 0) -> dict[str, Any]:
        """分页返回组织成员 {"users", "total"}；recursive 时含下级组织成员。"""
        (organization,) = _require_ids(organization_id)
        return self._directory(tenant_id, f"directory/organizations/{organization}/members", {"recursive": recursive, "page": page, "page_size": page_size})

    def groups(self, tenant_id: str, query: str = "", page: int = 0, page_size: int = 0) -> dict[str, Any]:
        """分页返回用户组 {"groups", "total"}，可按名称筛选。"""
        return self._directory(tenant_id, "directory/groups", {"query": query, "page": page, "page_size": page_size})

    def group_members(self, tenant_id: str, group_id: str, page: int = 0, page_size: int = 0) -> dict[str, Any]:
        """分页返回用户组成员 {"users", "total"}。"""
        (group,) = _require_ids(group_id)
        return self._directory(tenant_id, f"directory/groups/{group}/members", {"page": page, "page_size": page_size})

    def search_directory(self, tenant_id: str, q: str, types: Sequence[str] = (), limit: int = 0) -> list[dict[str, Any]]:
        """按名称混合搜索 user、org、group；limit 为每类上限（最大 50）。"""
        return self._directory(tenant_id, "directory/search", {"q": q, "types": list(types), "limit": limit}).get("items") or []

    def leads(self, tenant_id: str, user_id: str, levels: int = 0) -> list[dict[str, Any]]:
        """返回用户的负责人链，从近到远，最多 levels 级（1–10）。"""
        (user,) = _require_ids(user_id)
        return self._directory(tenant_id, f"users/{user}/leads", {"levels": levels}).get("levels") or []

    def subordinates(self, tenant_id: str, user_id: str, recursive: bool = False) -> dict[str, Any]:
        """返回用户担任负责人的组织的成员 {"users", "total"}。"""
        (user,) = _require_ids(user_id)
        return self._directory(tenant_id, f"users/{user}/subordinates", {"recursive": recursive})

    def describe(self, tenant_id: str, principals: Sequence[str]) -> list[dict[str, Any]]:
        """把主体解析为显示名（最多 200 个），按请求顺序返回；valid 为 False 表示无效或不属于本租户。

        保存托管弹窗返回的授权前，后端必须用它确认所有主体属于本租户。
        """
        (tenant,) = _require_ids(tenant_id)
        if not 1 <= len(principals) <= 200:
            raise MetisError("INVALID_CONFIG", "principals must contain 1-200 items")
        return self._post(self._path("directory", "describe"), {"tenantId": tenant, "principals": list(principals)}).get("items") or []

    def directory_events(self, tenant_id: str, after: str = "", limit: int = 0) -> dict[str, Any]:
        """从游标 after 之后读取目录变更 {"events", "nextCursor"}（保留 30 天）。

        游标过期时抛出 reason 为 CURSOR_EXPIRED 的 MetisError，应用应全量重建相关数据。
        """
        value = dict(self._directory(tenant_id, "directory/events", {"after": after, "limit": limit}))
        value.setdefault("events", [])
        if not value.get("nextCursor"):
            value["nextCursor"] = after
        return value

    def _post(self, path: str, payload: Mapping[str, Any]) -> Any:
        request = urllib.request.Request(
            self.platform_endpoint + path,
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Authorization": "Bearer " + self.app_token, "Content-Type": "application/json"},
        )
        return self._send(request)

    def _send(self, request: urllib.request.Request) -> Any:
        try:
            with self.opener(request) as response:
                try:
                    return json.load(response)
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise MetisError("UPSTREAM_FAILURE", "runtime response is invalid", 502) from error
        except urllib.error.HTTPError as error:
            try:
                payload = json.load(error)
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = {}
            raise MetisError(payload.get("reason", "UPSTREAM_FAILURE"), payload.get("message", "runtime request failed"), error.code) from error

    def _path(self, *parts: str) -> str:
        encoded = "/".join(urllib.parse.quote(part.strip(), safe="") for part in parts)
        return f"/api/runtime/v1/apps/{urllib.parse.quote(self.app_id, safe='')}/{encoded}"

    def _get(self, path: str, refresh: bool, extra_headers: Mapping[str, str] | None = None) -> Any:
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(path)
        if not refresh and cached and cached[0] > now:
            return cached[1]
        headers = {"Authorization": "Bearer " + self.app_token}
        headers.update(extra_headers or {})
        request = urllib.request.Request(self.platform_endpoint + path, headers=headers)
        value = self._send(request)
        if self.cache_ttl > 0:
            with self._lock:
                self._cache[path] = (time.monotonic() + self.cache_ttl, value)
        return value


_IDENTITY_FIELDS = {
    "user_id": "userId", "tenant_id": "tenantId", "role": "role", "name": "name", "email": "email",
    "nonce": "nonce", "issued_at": "issuedAt", "expires_at": "expiresAt", "token_id": "tokenId",
}
_USER_FIELDS = {
    "user_id": "userId", "tenant_id": "tenantId", "role": "role", "name": "name", "email": "email",
    "avatar_url": "avatarUrl", "phone": "phone", "department": "department", "employee_number": "employeeNumber",
}


def from_env() -> Client:
    """从进程环境创建客户端。"""

    return Client()


def _dependency_fields(value: Mapping[str, Any]) -> dict[str, Any]:
    """把 Runtime JSON 的 camelCase 字段转换成 Python SDK 的 snake_case。"""

    names = {
        "appId": "app_id",
        "requestedVersion": "requested_version",
        "resolvedVersion": "resolved_version",
        "packageSha256": "package_sha256",
        "webBasePath": "web_base_path",
        "resolutionError": "resolution_error",
    }
    return {names.get(key, key): item for key, item in value.items()}


def _endpoint_fields(value: Mapping[str, Any]) -> dict[str, Any]:
    """把 Runtime endpoint JSON 转换成 Python SDK 的 snake_case。"""

    names = {"appId": "app_id", "endpointName": "endpoint_name"}
    return {names.get(key, key): item for key, item in value.items()}


def _runtime_model(value: Mapping[str, Any]) -> RuntimeModel:
    """把 Runtime API 的 camelCase 模型字段转换为稳定的 Python 类型。"""

    traits = value.get("traits", [])
    if not isinstance(traits, list):
        traits = []
    return RuntimeModel(
        slot=str(value.get("slot", "")), slot_type=str(value.get("slotType", "")),
        slot_index=int(value.get("slotIndex", 0) or 0), interface=str(value.get("interface", "")),
        endpoint=str(value.get("endpoint", "")), model=str(value.get("model", "")),
        display_name=str(value.get("displayName", "")), icon_url=str(value.get("iconUrl", "")),
        description=str(value.get("description", "")), traits=tuple(str(item) for item in traits),
        supports_vision=bool(value.get("supportsVision", False)), supports_thinking=bool(value.get("supportsThinking", False)),
        supports_tools=bool(value.get("supportsTools", False)), context_window=_proto_i64_string(value.get("contextWindow", ""), "contextWindow"),
        max_input_tokens=_proto_i64_string(value.get("maxInputTokens", ""), "maxInputTokens"), max_output_tokens=_proto_i64_string(value.get("maxOutputTokens", ""), "maxOutputTokens"),
        dimensions=_proto_i64_string(value.get("dimensions", ""), "dimensions"), activity=str(value.get("activity", "unknown")),
        busy_level=str(value.get("busyLevel", "unknown")), updated_at=str(value.get("updatedAt", "")),
        declared=bool(value.get("declared", False)), bound=bool(value.get("bound", False)), status=str(value.get("status", "")),
        icon_file_id=_proto_i64_string(value.get("iconFileId", ""), "iconFileId"), supports_audio=bool(value.get("supportsAudio", False)),
        supports_image_input=bool(value.get("supportsImageInput", False)), supports_multimodal=bool(value.get("supportsMultimodal", False)),
    )


def _runtime_skill_file(value: Mapping[str, Any]) -> RuntimeSkillFile:
    """把 Runtime Skill 文件清单转换成稳定的 Python 类型。"""

    return RuntimeSkillFile(
        path=str(value.get("path", "")),
        size=_proto_i64_string(value.get("size", ""), "size"),
        sha256=str(value.get("sha256", "")),
        media_type=str(value.get("mediaType", "")),
    )


def _runtime_capability(value: Mapping[str, Any]) -> RuntimeCapability:
    """把 Runtime capability 的 camelCase 字段转换为 snake_case。"""

    files = value.get("files", [])
    if not isinstance(files, list):
        files = []
    return RuntimeCapability(
        id=_proto_i64_string(value.get("id", ""), "id"), kind=str(value.get("kind", "")),
        key=str(value.get("key", "")), name=str(value.get("name", "")), description=str(value.get("description", "")),
        source=str(value.get("source", "")), version=str(value.get("version", "")), digest=str(value.get("digest", "")),
        endpoint=str(value.get("endpoint", "")), path=str(value.get("path", "")), transport=str(value.get("transport", "")),
        protocol_version=str(value.get("protocolVersion", "")), scope=str(value.get("scope", "")),
        restricted=bool(value.get("restricted", False)), status=str(value.get("status", "")),
        files=tuple(_runtime_skill_file(item) for item in files if isinstance(item, Mapping)),
    )


def _proto_i64_string(value: Any, field: str) -> str:
    """Validate a protobuf int64/uint64 JSON value without converting it.

    protojson requires 64-bit integers to be decimal strings. Keeping the value as a
    string also avoids precision loss in JavaScript/Node.js consumers; callers that
    need arithmetic must opt into an explicit conversion themselves.
    """

    if value == "":
        return ""
    if not isinstance(value, str):
        raise MetisError("UPSTREAM_FAILURE", f"runtime field {field} must be a protobuf 64-bit integer string", 502)
    return value
