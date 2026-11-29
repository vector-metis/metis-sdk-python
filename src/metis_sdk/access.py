"""应用权限判断函数（平台 ADR-0094）。

平台保存功能权限的授予并计算数据范围；应用保存自己的数据授权，用 grant_matches、
highest_level 在本地判断。所有函数与其它语言 SDK 的行为由公开契约 fixtures/access.json 固定。
权限、范围和授权都使用与平台 JSON 相同的字典结构，64 位 ID 是十进制字符串。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence, TypedDict


class DataScope(TypedDict):
    """数据范围：all 且 allExceptOrgIds 为空表示全部；all 且非空表示排除这些组织；否则是 self 与 orgIds 的并集。"""

    all: bool
    self: bool
    orgIds: list[str]
    allExceptOrgIds: list[str]


class AppAccess(TypedDict):
    """用户在某租户、本应用内的权限；principals 是主体展开。"""

    userId: str
    tenantId: str
    permissions: list[str]
    scopes: dict[str, DataScope]
    principals: list[str]
    revision: str


def normalize_scope(value: Mapping[str, Any] | None) -> DataScope:
    value = value or {}
    return {
        "all": bool(value.get("all", False)),
        "self": bool(value.get("self", False)),
        "orgIds": [str(item) for item in value.get("orgIds") or []],
        "allExceptOrgIds": [str(item) for item in value.get("allExceptOrgIds") or []],
    }


def normalize_access(value: Mapping[str, Any]) -> AppAccess:
    return {
        "userId": str(value.get("userId", "")),
        "tenantId": str(value.get("tenantId", "")),
        "permissions": [str(item) for item in value.get("permissions") or []],
        "scopes": {str(key): normalize_scope(item) for key, item in (value.get("scopes") or {}).items()},
        "principals": [str(item) for item in value.get("principals") or []],
        "revision": str(value.get("revision", "")),
    }


def can(access: Mapping[str, Any], key: str) -> bool:
    """判断用户是否拥有功能权限点。"""
    return key in (access.get("permissions") or [])


def scope(access: Mapping[str, Any], key: str) -> DataScope:
    """返回数据范围；没有该权限点时返回空范围（不允许任何数据）。"""
    if not can(access, key):
        return normalize_scope(None)
    return normalize_scope((access.get("scopes") or {}).get(key))


def _owner(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    return "" if text == "0" else text


def scope_allows(value: Mapping[str, Any], owner_user_id: Any, owner_org_id: Any, user_id: Any) -> bool:
    """判断单条数据是否在范围内，与推荐 SQL 条件等价；归属为空、None 或 "0" 表示没有归属。"""
    org = _owner(owner_org_id)
    if value.get("all") and (org == "" or org not in [str(item) for item in value.get("allExceptOrgIds") or []]):
        return True
    owner = _owner(owner_user_id)
    if value.get("self") and owner != "" and owner == _owner(user_id):
        return True
    return org != "" and org in [str(item) for item in value.get("orgIds") or []]


def _instant(value: Any) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def grant_matches(grant: Mapping[str, Any], principals: Iterable[str], now: Any = None) -> bool:
    """判断一条数据授权是否命中：principal 在主体展开中、except 都不在其中、expiresAt 严格晚于 now。

    grant 使用与平台 JSON 相同的键 principal、level、except、expiresAt；now 默认当前时间。
    """
    expires = grant.get("expiresAt")
    if expires and not _instant(expires) > _instant(now):
        return False
    owned = set(principals)
    if grant.get("principal") not in owned:
        return False
    return not any(item in owned for item in grant.get("except") or [])


def highest_level(grants: Iterable[Mapping[str, Any]], principals: Iterable[str], levels: Sequence[str], now: Any = None) -> str:
    """返回命中授权中的最高级别；levels 从低到高，不在 levels 中的级别忽略；没有命中返回空字符串。"""
    owned = list(principals)
    best = -1
    for grant in grants:
        level = grant.get("level")
        position = levels.index(level) if level in levels else -1
        if position > best and grant_matches(grant, owned, now):
            best = position
    return levels[best] if best >= 0 else ""


@dataclass(frozen=True)
class Principal:
    """解析后的主体；id 对 user、org、group、role 是十进制 ID，对 app 是应用 ID，对 tenant 为空。"""

    type: str
    id: str = ""
    include_children: bool = False


_APP_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])?-[a-z0-9]{5}")
_MAX_INT64 = 2**63 - 1


def _valid_id(value: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value)) and int(value) <= _MAX_INT64


def parse_principal(value: str) -> Principal | None:
    """解析主体写法 user:N、org:N、org:N/*、group:N、role:N、tenant、app:<appId>；无效时返回 None。"""
    if value == "tenant":
        return Principal("tenant")
    kind, separator, rest = value.partition(":")
    if not separator:
        return None
    if kind == "app":
        return Principal("app", rest) if _APP_ID.fullmatch(rest) else None
    if kind == "org":
        children = rest.endswith("/*")
        identifier = rest[:-2] if children else rest
        return Principal("org", identifier, children) if _valid_id(identifier) else None
    if kind in ("user", "group", "role"):
        return Principal(kind, rest) if _valid_id(rest) else None
    return None


def valid_except_principal(value: str) -> bool:
    """判断主体能否出现在数据授权的 except 中：只允许 org、org/*、group、user。"""
    principal = parse_principal(value)
    return principal is not None and principal.type in ("org", "group", "user")
