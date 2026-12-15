import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = PACKAGE_ROOT / "plugins" / "model-providers" / "gooftoken"
GENERAL_DIR = PACKAGE_ROOT / "plugins" / "gooftoken"


def load_core():
    spec = importlib.util.spec_from_file_location(
        "gooftoken_core_test", PROVIDER_DIR / "gooftoken_core.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


core = load_core()


class FakeResponse:
    def __init__(self, body, status=200):
        self.status = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if callable(item):
            item = item(request)
        if isinstance(item, BaseException):
            raise item
        return item

    @staticmethod
    def header(request, name):
        return {key.lower(): value for key, value in request.header_items()}.get(name.lower())

    @staticmethod
    def body(request):
        return (request.data or b"").decode("utf-8")


def http_error(url, status, payload):
    return urllib.error.HTTPError(
        url,
        status,
        "error",
        {},
        io.BytesIO(json.dumps(payload).encode("utf-8")),
    )


OK_PROVISION = {
    "code": 0,
    "message": "success",
    "data": {
        "account": {
            "user_id": 7,
            "email": "u@example.com",
            "name": "User",
            "tier_code": "pro",
            "tier_name": "Pro",
        },
        "gateway": {"base_url": "https://code.gooftoken.cloud", "models_path": "/v1/models"},
        "search": {"provider": "deepseek-official", "base_url": "https://code.gooftoken.cloud/v1"},
        "api_key": {"id": 12, "name": "hermes-gooftoken-plugin", "value": "sk-secret-test", "reused": True},
    },
}


def models_payload():
    return {
        "data": [
            {
                "id": "deepseek-v4-g1",
                "base_model": "deepseek-v4",
                "grade": 1,
                "grade_suffix": "Fast",
                "display_name": "DeepSeek V4",
                "owned_by": "deepseek",
                "capabilities": {"context_window": 128000, "max_output_tokens": 8000},
                "modalities": {"input": ["text"]},
            },
            {
                "id": "deepseek-v4-g2",
                "base_model": "deepseek-v4",
                "grade": 2,
                "grade_suffix": "Pro",
                "display_name": "DeepSeek V4",
                "owned_by": "deepseek",
                "capabilities": {"context_window": 200000},
                "modalities": {"input": ["text", "image"]},
            },
            {
                "id": "gpt-5-g2",
                "base_model": "gpt-5",
                "grade": 2,
                "grade_suffix": "",
                "display_name": "GPT-5",
                "owned_by": "openai",
                "capabilities": {},
                "modalities": {},
            },
            {
                "id": "gpt-5-g1",
                "base_model": "gpt-5",
                "grade": 1,
                "grade_suffix": "Lite",
                "display_name": "GPT-5",
                "owned_by": "openai",
            },
        ]
    }


def usage_payload(**overrides):
    payload = {
        "mode": "subscription",
        "isValid": True,
        "planName": "Subscription",
        "unit": "CNY",
        "remaining": 1888,
        "balance": 12.5,
        "reward_balance": 3.5,
        "available_balance": 16,
        "tier": {
            "tier_code": "max_20x",
            "tier_name": "Max 20x",
            "tier_rank": 5,
            "five_hour_enabled": False,
            "weekly_enabled": True,
            "monthly_enabled": True,
            "quota_5h_cny": 0,
            "quota_weekly_cny": 1888,
            "weekly_used_cny": 12,
            "quota_monthly_cny": 3888,
            "monthly_used_cny": 0.02,
            "quota_remaining_cny": 3887.98,
            "quota_window_start": "2026-12-04T08:00:00+08:00",
            "quota_window_end": "2027-01-04T08:00:00+08:00",
            "weekly_window_start": "2026-12-11T08:00:00+08:00",
            "weekly_window_end": "2026-12-18T08:00:00+08:00",
            "expires_at": "2027-01-04T08:00:00+08:00",
        },
        "usage": {"today": {"actual_cost_cny": 1.25}, "total": {"actual_cost_cny": 20}},
    }
    payload.update(overrides)
    return payload


class OidcTests(unittest.TestCase):
    def test_device_authorization_and_poll(self):
        opener = FakeOpener(
            [
                FakeResponse(
                    {
                        "device_code": "dev-1",
                        "user_code": "ABCD-EFGH",
                        "verification_uri": "https://www.gooftoken.cloud/device",
                        "verification_uri_complete": "https://www.gooftoken.cloud/device?code=ABCD-EFGH",
                        "expires_in": 600,
                        "interval": 5,
                    }
                ),
                FakeResponse(
                    {
                        "access_token": "at-1",
                        "refresh_token": "rt-1",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    }
                ),
            ]
        )
        with mock.patch.object(core, "_urlopen", opener):
            device = core.start_device_authorization()
            tokens = core.poll_device_token(device.device_code)
        self.assertEqual(device.user_code, "ABCD-EFGH")
        self.assertEqual(device.verification_uri_complete, "https://www.gooftoken.cloud/device?code=ABCD-EFGH")
        first = opener.requests[0]
        self.assertEqual(first.full_url, "https://www.gooftoken.cloud/oidc/oauth2/device_authorization")
        self.assertEqual(first.get_method(), "POST")
        form1 = core.urllib.parse.parse_qs(opener.body(first))
        self.assertEqual(form1["client_id"], ["hermes-gooftoken-plugin"])
        self.assertEqual(form1["scope"], ["openid profile email offline_access"])
        second = opener.requests[1]
        self.assertEqual(second.full_url, "https://www.gooftoken.cloud/oidc/oauth2/token")
        form2 = core.urllib.parse.parse_qs(opener.body(second))
        self.assertEqual(form2["grant_type"], ["urn:ietf:params:oauth:grant-type:device_code"])
        self.assertEqual(form2["device_code"], ["dev-1"])
        self.assertEqual(form2["client_id"], ["hermes-gooftoken-plugin"])
        self.assertEqual(tokens.access_token, "at-1")
        self.assertEqual(tokens.refresh_token, "rt-1")

    def test_poll_oauth_errors(self):
        for oauth_error in ("authorization_pending", "slow_down", "access_denied", "expired_token"):
            opener = FakeOpener(
                [lambda request, e=oauth_error: http_error(request.full_url, 400, {"error": e})]
            )
            with mock.patch.object(core, "_urlopen", opener):
                with self.assertRaises(core.GoofTokenError) as ctx:
                    core.poll_device_token("dev-1")
            self.assertEqual(ctx.exception.oauth_error, oauth_error)
            self.assertEqual(ctx.exception.status, 400)

    def test_refresh_and_revoke(self):
        opener = FakeOpener(
            [
                FakeResponse({"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 120}),
                FakeResponse({}, status=200),
            ]
        )
        with mock.patch.object(core, "_urlopen", opener):
            tokens = core.refresh_access_token("rt-1")
            revoked = core.revoke_token("rt-2")
        self.assertTrue(revoked)
        self.assertEqual(tokens.access_token, "at-2")
        self.assertEqual(tokens.refresh_token, "rt-2")
        form = core.urllib.parse.parse_qs(opener.body(opener.requests[0]))
        self.assertEqual(form["grant_type"], ["refresh_token"])
        self.assertEqual(form["refresh_token"], ["rt-1"])
        self.assertEqual(form["client_id"], ["hermes-gooftoken-plugin"])
        revoke_form = core.urllib.parse.parse_qs(opener.body(opener.requests[1]))
        self.assertEqual(revoke_form["token"], ["rt-2"])
        self.assertEqual(revoke_form["token_type_hint"], ["refresh_token"])

    def test_revoke_is_best_effort(self):
        def fail(request):
            raise urllib.error.URLError("offline")

        with mock.patch.object(core, "_urlopen", FakeOpener([fail])):
            self.assertFalse(core.revoke_token("rt-1"))

    def test_loopback_issuer_allowed_but_remote_http_rejected(self):
        config = core.resolve_oidc_config(issuer="http://127.0.0.1:8080", client_id="c")
        self.assertEqual(config.issuer, "http://127.0.0.1:8080")
        with self.assertRaises(core.GoofTokenError):
            core.resolve_oidc_config(issuer="http://example.com")


class ProvisionTests(unittest.TestCase):
    def test_parses_success_and_never_prints_key(self):
        opener = FakeOpener([FakeResponse(OK_PROVISION)])
        with mock.patch.object(core, "_urlopen", opener):
            result = core.provision_account("oidc-token")
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://www.gooftoken.cloud/api/v1/dsh/account/provision")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(FakeOpener.header(request, "Authorization"), "Bearer oidc-token")
        self.assertEqual(FakeOpener.body(request), "{}")
        self.assertEqual(result.account.user_id, 7)
        self.assertEqual(result.account.email, "u@example.com")
        self.assertEqual(result.account.tier_name, "Pro")
        self.assertEqual(result.gateway_base_url, "https://code.gooftoken.cloud")
        self.assertEqual(result.search_base_url, "https://code.gooftoken.cloud/v1")
        self.assertEqual(result.api_key.id, 12)
        self.assertEqual(result.api_key.value, "sk-secret-test")
        self.assertTrue(result.api_key.reused)
        self.assertNotIn("sk-secret-test", repr(result))

    def test_error_statuses_and_malformed_bodies(self):
        with mock.patch.object(core, "_urlopen", FakeOpener([lambda r: http_error(r.full_url, 404, {})])):
            with self.assertRaises(core.GoofTokenError) as ctx:
                core.provision_account("t", sleep=lambda _: None)
            self.assertEqual(ctx.exception.code, "PROVISION_UNAVAILABLE")
        with mock.patch.object(core, "_urlopen", FakeOpener([lambda r: http_error(r.full_url, 401, {})])):
            with self.assertRaises(core.GoofTokenError) as ctx:
                core.provision_account("t", sleep=lambda _: None)
            self.assertEqual(ctx.exception.code, "PROVISION_UNAUTHORIZED")
        for payload in (
            {"code": 0, "data": {}},
            {"code": 500, "message": "nope"},
            {"code": 0, "message": "bad", "data": {"account": {}}},
        ):
            with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse(payload)])):
                with self.assertRaises(core.GoofTokenError) as ctx:
                    core.provision_account("t", sleep=lambda _: None)
            self.assertEqual(ctx.exception.code, "PROVISION_FAILED")
            self.assertNotIn("sk-secret-test", str(ctx.exception))

    def test_retries_transient_network_errors_only(self):
        def fail(request):
            raise urllib.error.URLError("connection reset")

        opener = FakeOpener([fail, FakeResponse(OK_PROVISION)])
        sleeps = []
        with mock.patch.object(core, "_urlopen", opener):
            result = core.provision_account("t", sleep=sleeps.append)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(result.api_key.value, "sk-secret-test")
        self.assertEqual(sleeps, [0.3])

        opener = FakeOpener([lambda r: http_error(r.full_url, 401, {})])
        sleeps = []
        with mock.patch.object(core, "_urlopen", opener):
            with self.assertRaises(core.GoofTokenError):
                core.provision_account("t", sleep=sleeps.append)
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(sleeps, [])


class ModelTests(unittest.TestCase):
    def test_fetch_group_and_recommended_default(self):
        opener = FakeOpener([FakeResponse(models_payload())])
        with mock.patch.object(core, "_urlopen", opener):
            models = core.fetch_models("https://code.example.com/", "sk-test")
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://code.example.com/v1/models")
        self.assertEqual(FakeOpener.header(request, "Authorization"), "Bearer sk-test")
        self.assertEqual([m.id for m in models], ["deepseek-v4-g1", "deepseek-v4-g2", "gpt-5-g2", "gpt-5-g1"])
        self.assertEqual(models[1].context_window, 200000)
        self.assertEqual(models[0].max_output_tokens, 8000)
        groups = core.group_models(models)
        self.assertEqual([g.base_model for g in groups], ["deepseek-v4", "gpt-5"])
        self.assertEqual(groups[0].grades, [1, 2])
        self.assertEqual(groups[0].ids[2], "deepseek-v4-g2")
        self.assertEqual(core.preferred_grade(groups[0]), 2)
        self.assertEqual(core.preferred_grade(groups[1]), 2)
        selection = core.default_model_selection(models)
        self.assertEqual(selection["ids"], ["deepseek-v4-g2", "gpt-5-g2"])
        self.assertEqual(selection["default_model"], "deepseek-v4-g2")
        picker_ids = core.catalog_ids_for_picker(models)
        self.assertEqual(picker_ids[0], "deepseek-v4-g2")
        self.assertEqual(set(picker_ids), {m.id for m in models})
        self.assertEqual(len(picker_ids), len(set(picker_ids)))

    def test_fetch_models_base_with_v1_and_auth_error(self):
        opener = FakeOpener([FakeResponse({"models": [{"id": "m1"}]})])
        with mock.patch.object(core, "_urlopen", opener):
            models = core.fetch_models("https://code.example.com/v1", "k")
        self.assertEqual(opener.requests[0].full_url, "https://code.example.com/v1/models")
        self.assertEqual([m.id for m in models], ["m1"])
        self.assertEqual(models[0].base_model, "m1")
        with mock.patch.object(core, "_urlopen", FakeOpener([lambda r: http_error(r.full_url, 401, {})])):
            with self.assertRaises(core.GoofTokenError) as ctx:
                core.fetch_models("https://code.example.com", "k")
        self.assertEqual(ctx.exception.status, 401)


class UsageTests(unittest.TestCase):
    def test_fetch_usage_parses_subscription_and_wallet(self):
        opener = FakeOpener([FakeResponse(usage_payload())])
        with mock.patch.object(core, "_urlopen", opener):
            usage = core.fetch_usage("https://code.example.com/", "sk-test")
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://code.example.com/v1/usage")
        self.assertEqual(FakeOpener.header(request, "Authorization"), "Bearer sk-test")
        self.assertEqual(usage.mode, "subscription")
        self.assertTrue(usage.valid)
        self.assertEqual(usage.tier.tier_name, "Max 20x")
        self.assertEqual(usage.tier.quota_monthly_cny, 3888)
        self.assertAlmostEqual(usage.tier.monthly_used_cny, 0.02)
        self.assertEqual(usage.available_balance, 16)
        self.assertEqual(usage.today_cost_cny, 1.25)
        self.assertEqual(usage.total_cost_cny, 20)

        wallet = usage_payload(mode="unrestricted", planName="Wallet", tier=None)
        wallet.pop("available_balance")
        wallet["balance"] = -1
        wallet["reward_balance"] = 5
        with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse(wallet)])):
            parsed = core.fetch_usage("https://code.example.com", "sk-test")
        self.assertEqual(parsed.available_balance, 4)
        self.assertIsNone(parsed.tier)

    def test_usage_mapping_preserves_fields_without_fabricating(self):
        with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse(usage_payload())])):
            usage = core.fetch_usage("https://code.example.com", "sk-test")
        snapshot = core.usage_to_snapshot(usage, identity="u@example.com")
        self.assertEqual(snapshot["provider"], "gooftoken")
        self.assertEqual(snapshot["source"], "gooftoken_gateway_usage")
        self.assertEqual(snapshot["plan"], "Max 20x")
        self.assertEqual(snapshot["identity"], "u@example.com")
        windows = snapshot["windows"]
        self.assertEqual([w["label"] for w in windows], ["Weekly window", "Monthly window"])
        self.assertAlmostEqual(windows[0]["used_percent"], 0.6, places=1)
        self.assertEqual(windows[0]["reset_at"].isoformat(), "2026-12-18T08:00:00+08:00")
        self.assertEqual(windows[0]["detail"], "¥12.00 / ¥1888.00")
        self.assertAlmostEqual(windows[1]["used_percent"], 0.0)
        self.assertEqual(windows[1]["reset_at"].isoformat(), "2027-01-04T08:00:00+08:00")
        details = "\n".join(snapshot["details"])
        self.assertNotIn("5-hour remaining", details)
        self.assertIn("Balance: available ¥16.00, wallet ¥12.50, reward ¥3.50", details)
        self.assertIn("Today's spend: ¥1.25", details)
        self.assertIn("Total spend: ¥20.00", details)

        payload = usage_payload()
        payload["tier"]["five_hour_enabled"] = True
        payload["tier"]["quota_5h_cny"] = 42.5
        payload["tier"]["monthly_enabled"] = False
        payload["usage"] = {"today": {"actual_cost_cny": 0}}
        payload.pop("balance")
        payload.pop("reward_balance")
        payload.pop("available_balance")
        with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse(payload)])):
            usage2 = core.fetch_usage("https://code.example.com", "sk-test")
        snap2 = core.usage_to_snapshot(usage2)
        self.assertEqual([w["label"] for w in snap2["windows"]], ["Weekly window"])
        details2 = "\n".join(snap2["details"])
        self.assertIn("5-hour remaining: ¥42.50", details2)
        self.assertNotIn("Balance:", details2)
        self.assertNotIn("Total spend", details2)
        self.assertIn("Today's spend: ¥0.00", details2)

    def test_usage_rejects_unauthorized_and_malformed(self):
        with mock.patch.object(core, "_urlopen", FakeOpener([lambda r: http_error(r.full_url, 401, {})])):
            with self.assertRaises(core.GoofTokenError):
                core.fetch_usage("https://code.example.com", "bad")
        with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse(b"not json")])):
            with self.assertRaises(core.GoofTokenError):
                core.fetch_usage("https://code.example.com", "k")


class SearchTests(unittest.TestCase):
    def test_search_request_and_result_parsing(self):
        payload = {
            "content": [
                {"type": "text", "text": "thinking"},
                {
                    "type": "web_search_tool_result",
                    "content": [
                        {
                            "type": "web_search_result",
                            "url": "https://example.com/a",
                            "title": "Example A",
                            "snippet": "Snippet A",
                            "page_age": "2 days ago",
                        },
                        {"type": "web_search_result", "url": "https://example.com/b", "title": "No snippet"},
                        {"type": "web_search_result", "url": "", "title": "skip"},
                    ],
                },
                {"type": "web_search_tool_result", "content": {"type": "web_search_tool_result_error"}},
            ]
        }
        opener = FakeOpener([FakeResponse(payload)])
        with mock.patch.object(core, "_urlopen", opener):
            response = core.search_web("https://code.example.com", "sk-test", "hermes agent", limit=3)
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://code.example.com/v1/messages")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(FakeOpener.header(request, "Authorization"), "Bearer sk-test")
        self.assertEqual(FakeOpener.header(request, "Anthropic-version"), "2023-06-01")
        body = json.loads(FakeOpener.body(request))
        self.assertEqual(body["model"], "gt-search")
        self.assertEqual(body["tools"], [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}])
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["messages"][0]["content"][0]["text"], "Perform a web search for the query: hermes agent")
        self.assertEqual([r.title for r in response.results], ["Example A", "No snippet"])
        self.assertEqual(response.results[0].snippet, "Snippet A")
        self.assertEqual(response.results[0].page_age, "2 days ago")
        self.assertEqual(response.results[1].snippet, "")

    def test_search_limit_clamp_and_errors(self):
        def capture(request):
            self.assertEqual(json.loads(FakeOpener.body(request))["tools"][0]["max_uses"], 20)
            return FakeResponse({"content": []})

        opener = FakeOpener([capture])
        with mock.patch.object(core, "_urlopen", opener):
            core.search_web("https://code.example.com/v1", "k", "q", limit=99)
        with mock.patch.object(core, "_urlopen", FakeOpener([lambda r: http_error(r.full_url, 429, {"error": {"message": "slow"}})])):
            with self.assertRaises(core.GoofTokenError) as ctx:
                core.search_web("https://code.example.com", "k", "q")
        self.assertIn("slow", ctx.exception.message)
        with self.assertRaises(core.GoofTokenError):
            core.search_web("https://code.example.com", "k", "   ")
        with mock.patch.object(core, "_urlopen", FakeOpener([FakeResponse({"content": "bad"})])):
            with self.assertRaises(core.GoofTokenError):
                core.search_web("https://code.example.com", "k", "q")


class StateTests(unittest.TestCase):
    def test_state_file_permissions_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plugin-data" / "gooftoken" / "state.json"
            store = core.StateStore(path)
            store.write({"version": 1, "pending_login": {"user_code": "CODE", "device_code": "dev"}})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            data = store.read()
            self.assertEqual(data["pending_login"]["user_code"], "CODE")
            self.assertNotIn("sk-", path.read_text())
            store.clear_pending()
            self.assertNotIn("pending_login", store.read())
            path.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(core.GoofTokenError) as ctx:
                store.read()
            self.assertEqual(ctx.exception.code, "STATE_CORRUPT")

    def test_default_state_path_uses_hermes_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HERMES_HOME": tmp, "GOOFTOKEN_STATE": ""}
            with mock.patch.dict(os.environ, env, clear=False):
                os.environ.pop("GOOFTOKEN_STATE", None)
                path = core.default_state_path()
            self.assertEqual(path, Path(tmp) / "plugin-data" / "gooftoken" / "state.json")


def load_manifest(path: Path) -> dict:
    data = {}
    list_key = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and list_key:
            data[list_key].append(stripped[2:].strip().strip('"'))
            continue
        list_key = None
        key, _, value = line.partition(":")
        value = value.strip()
        if value:
            data[key.strip()] = value.strip('"')
        else:
            data[key.strip()] = []
            list_key = key.strip()
    return data


class PackageLayoutTests(unittest.TestCase):
    def test_shared_modules_are_identical_copies(self):
        for name in ("gooftoken_core.py", "gooftoken_hermes.py"):
            self.assertEqual(
                (PROVIDER_DIR / name).read_bytes(),
                (GENERAL_DIR / name).read_bytes(),
                f"{name} differs between plugin directories",
            )

    def test_manifests_and_syntax(self):
        package = json.loads((PACKAGE_ROOT / "package.json").read_text(encoding="utf-8"))
        provider_manifest = load_manifest(PROVIDER_DIR / "plugin.yaml")
        general_manifest = load_manifest(GENERAL_DIR / "plugin.yaml")
        self.assertEqual(provider_manifest["kind"], "model-provider")
        self.assertTrue(provider_manifest["name"])
        self.assertEqual(str(provider_manifest["version"]), package["version"])
        self.assertTrue(provider_manifest["description"])
        self.assertEqual(general_manifest["name"], "gooftoken")
        self.assertEqual(general_manifest["kind"], "backend")
        self.assertEqual(str(general_manifest["version"]), package["version"])
        self.assertEqual(general_manifest["provides_web_providers"], ["gooftoken"])
        self.assertIn(">=1.0.4", provider_manifest["requires_hermes"])
        self.assertIn(">=1.0.4", general_manifest["requires_hermes"])
        for directory in (PROVIDER_DIR, GENERAL_DIR):
            self.assertTrue((directory / "__init__.py").is_file())
            compile((directory / "__init__.py").read_text(encoding="utf-8"), str(directory / "__init__.py"), "exec")


if __name__ == "__main__":
    unittest.main()
