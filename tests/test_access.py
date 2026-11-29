import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from metis_sdk import Client, MetisError, can, grant_matches, highest_level, parse_principal, scope, scope_allows, valid_except_principal

# 公开契约 fixtures/access.json 的副本：所有语言 SDK 必须通过同一组用例。
FIXTURE = json.loads((Path(__file__).parents[1] / "testdata" / "access.json").read_text())


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_access_fixtures():
    access = FIXTURE["access"]
    for item in FIXTURE["can"]:
        assert can(access, item["key"]) == item["expected"], item["name"]
    for item in FIXTURE["scope"]:
        assert scope(access, item["key"]) == item["expected"], item["name"]
    for item in FIXTURE["scopeAllows"]:
        assert scope_allows(item["scope"], item.get("ownerUserId"), item.get("ownerOrgId"), item["userId"]) == item["expected"], item["name"]
    for item in FIXTURE["grantMatches"]:
        assert grant_matches(item["grant"], access["principals"], item["now"]) == item["expected"], item["name"]
    for item in FIXTURE["highestLevel"]:
        assert highest_level(item["grants"], access["principals"], item["levels"], item["now"]) == item["expected"], item["name"]
    for item in FIXTURE["parsePrincipal"]:
        parsed = parse_principal(item["input"])
        assert (parsed is not None) == item["valid"], item["input"]
        if parsed:
            assert (parsed.type, parsed.id, parsed.include_children) == (item["type"], item["id"], item["includeChildren"]), item["input"]
    for item in FIXTURE["validExcept"]:
        assert valid_except_principal(item["input"]) == item["expected"], item["input"]


def test_access_cache_and_directory():
    calls = []
    base = "/api/runtime/v1/apps/caller-a7x2m"

    def fail(request, status, reason):
        raise urllib.error.HTTPError(request.full_url, status, reason, {}, io.BytesIO(json.dumps({"reason": reason, "message": reason}).encode()))

    def open_request(request):
        parsed = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(parsed.query)
        calls.append((request.get_method(), parsed.path))
        if parsed.path == f"{base}/users/84/access":
            assert query == {"tenant_id": ["42"]}
            payload = {"userId": "84", "tenantId": "42", "permissions": ["ticket.view"], "scopes": {"ticket.view": {"orgIds": ["12"]}}, "principals": ["user:84"], "revision": "3"}
        elif parsed.path == f"{base}/access:batch":
            assert json.loads(request.data) == {"tenantId": "42", "userIds": ["85"]}
            payload = {"items": [{"userId": "85", "tenantId": "42", "principals": ["user:85"]}]}
        elif parsed.path == f"{base}/directory/describe":
            payload = {"items": [{"principal": "org:12/*", "valid": True, "name": "研发部", "includeChildren": True}, {"principal": "user:9", "valid": False}]}
        elif parsed.path == f"{base}/directory/events":
            if query.get("after") == ["1-0"]:
                fail(request, 410, "CURSOR_EXPIRED")
            payload = {"events": [{"id": "5-0", "kind": "member.added", "userId": "84"}], "nextCursor": "5-0"}
        elif parsed.path == f"{base}/directory/organizations/12/members":
            assert query == {"recursive": ["true"], "page": ["2"], "tenant_id": ["42"]}
            payload = {"users": [{"userId": "84", "name": "张三"}], "total": "21"}
        elif parsed.path == f"{base}/directory/organizations":
            fail(request, 403, "DIRECTORY_ACCESS_DISABLED")
        else:
            fail(request, 404, "NOT_FOUND")
        return Response(json.dumps(payload).encode())

    client = Client("http://platform.test", "caller-a7x2m", "token", opener=open_request, environment={})
    access = client.access("84", "42")
    assert can(access, "ticket.view") and scope_allows(scope(access, "ticket.view"), None, "12", "84")
    client.access("84", "42")
    client.access("84", "42", refresh=True)
    assert calls.count(("GET", f"{base}/users/84/access")) == 2
    assert [item["userId"] for item in client.access_many(["85"], "42")] == ["85"]
    assert client.access("85", "42")["principals"] == ["user:85"]
    assert ("GET", f"{base}/users/85/access") not in calls
    with pytest.raises(MetisError) as invalid:
        client.access("x", "42")
    assert invalid.value.reason == "INVALID_CONFIG"
    described = client.describe("42", ["org:12/*", "user:9"])
    assert described[0]["name"] == "研发部" and described[1]["valid"] is False
    assert client.organization_members("42", "12", recursive=True, page=2)["total"] == "21"
    assert client.directory_events("42")["nextCursor"] == "5-0"
    with pytest.raises(MetisError) as expired:
        client.directory_events("42", "1-0")
    assert expired.value.reason == "CURSOR_EXPIRED" and expired.value.status == 410
    with pytest.raises(MetisError) as disabled:
        client.organizations("42")
    assert disabled.value.reason == "DIRECTORY_ACCESS_DISABLED"
