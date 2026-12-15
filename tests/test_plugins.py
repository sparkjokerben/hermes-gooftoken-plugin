import argparse
import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROVIDER_DIR = PACKAGE_ROOT / "plugins" / "model-providers" / "gooftoken"
GENERAL_DIR = PACKAGE_ROOT / "plugins" / "gooftoken"


def make_models(core_mod):
    return [
        core_mod.GatewayModel("deepseek-v4-g1", "deepseek-v4", 1, "Fast", "DeepSeek V4", "deepseek", {}, {}, 128000, 8000),
        core_mod.GatewayModel("deepseek-v4-g2", "deepseek-v4", 2, "Pro", "DeepSeek V4", "deepseek", {}, {}, 200000, None),
        core_mod.GatewayModel("gpt-5-g2", "gpt-5", 2, "", "GPT-5", "openai", {}, {}, None, None),
        core_mod.GatewayModel("gpt-5-g1", "gpt-5", 1, "Lite", "GPT-5", "openai", {}, {}, None, None),
    ]


def make_usage(core_mod, *, five_hour=False):
    tier = core_mod.GatewayUsageTier(
        tier_code="max_20x",
        tier_name="Max 20x",
        tier_rank=5,
        five_hour_enabled=five_hour,
        weekly_enabled=True,
        monthly_enabled=True,
        quota_5h_cny=42.5 if five_hour else 0,
        quota_weekly_cny=1888,
        weekly_used_cny=12,
        quota_monthly_cny=3888,
        monthly_used_cny=0.02,
        quota_remaining_cny=3887.98,
        quota_window_start="2026-12-04T08:00:00+08:00",
        quota_window_end="2027-01-04T08:00:00+08:00",
        weekly_window_start="2026-12-11T08:00:00+08:00",
        weekly_window_end="2026-12-18T08:00:00+08:00",
        expires_at="2027-01-04T08:00:00+08:00",
    )
    return core_mod.GatewayUsage(
        mode="subscription",
        valid=True,
        plan_name="Subscription",
        unit="CNY",
        remaining=1888,
        balance=12.5,
        reward_balance=3.5,
        available_balance=16,
        tier=tier,
        key_quota=None,
        today_cost_cny=1.25,
        total_cost_cny=20,
        observed_at=1234.0,
    )


def make_provision(core_mod, key="sk-secret-test"):
    return core_mod.ProvisionResult(
        account=core_mod.ProvisionedAccount(7, "u@example.com", "User", "pro", "Pro"),
        gateway_base_url="https://code.gooftoken.cloud",
        search_base_url="https://code.gooftoken.cloud/v1",
        api_key=core_mod.ProvisionedKey(12, "hermes-gooftoken-plugin", key, True),
    )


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
    def body(request):
        return (request.data or b"").decode("utf-8")


def make_fake_hermes():
    saved = {}

    def put(name, module):
        if name in sys.modules:
            saved[name] = sys.modules[name]
        else:
            saved[name] = None
        sys.modules[name] = module

    providers = types.ModuleType("providers")
    providers.__path__ = []
    registered = []
    providers.registered_profiles = registered
    providers.register_provider = lambda profile: registered.append(profile)
    base = types.ModuleType("providers.base")

    class ProviderProfile:
        def __init__(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

        def fetch_models(self, *, api_key=None, base_url=None, timeout=8.0):
            return None

        def resolve_aux_model(self, *, vision=False):
            return ""

        def fetch_account_usage(self, *, base_url=None, api_key=None):
            return None

    base.ProviderProfile = ProviderProfile
    providers.base = base
    put("providers", providers)
    put("providers.base", base)

    agent = types.ModuleType("agent")
    agent.__path__ = []
    put("agent", agent)

    credential_pool = types.ModuleType("agent.credential_pool")
    credential_pool.AUTH_TYPE_API_KEY = "api_key"

    @dataclass
    class PooledCredential:
        provider: str
        id: str
        label: str
        auth_type: str
        priority: int
        source: str
        access_token: str
        refresh_token: str = None
        last_status: str = None
        base_url: str = None
        extra: dict = field(default_factory=dict)

        @property
        def runtime_api_key(self):
            return self.access_token

        @property
        def runtime_base_url(self):
            return self.base_url

    class FakePool:
        def __init__(self):
            self._entries = []
            self._current_id = None

        def entries(self):
            return list(self._entries)

        def current(self):
            for entry in self._entries:
                if entry.id == self._current_id:
                    return entry
            return self._entries[0] if self._entries else None

        def add_entry(self, entry):
            entry.priority = len(self._entries)
            self._entries.append(entry)
            return entry

        def remove_index(self, index):
            if index < 1 or index > len(self._entries):
                return None
            removed = self._entries.pop(index - 1)
            for priority, entry in enumerate(self._entries):
                entry.priority = priority
            return removed

    pool = FakePool()

    def load_pool(provider):
        if provider != "gooftoken":
            raise AssertionError(f"unexpected provider {provider}")
        return pool

    credential_pool.PooledCredential = PooledCredential
    credential_pool.load_pool = load_pool
    credential_pool._pool = pool
    agent.credential_pool = credential_pool
    put("agent.credential_pool", credential_pool)

    account_usage = types.ModuleType("agent.account_usage")

    @dataclass(frozen=True)
    class AccountUsageWindow:
        label: str
        used_percent: float = None
        reset_at: datetime = None
        detail: str = None
        scope: str = "account"

    @dataclass(frozen=True)
    class AccountUsageSnapshot:
        provider: str
        source: str
        fetched_at: datetime
        title: str = "Account limits"
        plan: str = None
        windows: tuple = ()
        details: tuple = ()
        unavailable_reason: str = None
        identity: str = None

    account_usage.AccountUsageWindow = AccountUsageWindow
    account_usage.AccountUsageSnapshot = AccountUsageSnapshot
    agent.account_usage = account_usage
    put("agent.account_usage", account_usage)

    web_search_provider = types.ModuleType("agent.web_search_provider")

    class WebSearchProvider:
        @property
        def name(self):
            raise NotImplementedError

        @property
        def display_name(self):
            return self.name

        def is_available(self):
            return True

        def supports_search(self):
            return True

        def supports_extract(self):
            return False

        def get_setup_schema(self):
            return {"name": self.display_name, "badge": "", "tag": "", "env_vars": []}

        def search(self, query, limit=5):
            raise NotImplementedError

    web_search_provider.WebSearchProvider = WebSearchProvider
    agent.web_search_provider = web_search_provider
    put("agent.web_search_provider", web_search_provider)

    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__path__ = []
    put("hermes_cli", hermes_cli)
    config = types.ModuleType("hermes_cli.config")

    def get_env_value(name):
        value = os.environ.get(name)
        return value if value else None

    config.get_env_value = get_env_value
    hermes_cli.config = config
    put("hermes_cli.config", config)
    auth_constants = types.ModuleType("hermes_cli.auth_constants")

    class AuthError(Exception):
        def __init__(self, message, *, code=None, relogin_required=False):
            super().__init__(message)
            self.code = code
            self.relogin_required = relogin_required

    auth_constants.AuthError = AuthError
    hermes_cli.auth_constants = auth_constants
    put("hermes_cli.auth_constants", auth_constants)

    hermes_constants = types.ModuleType("hermes_constants")

    def get_hermes_home():
        home = os.environ.get("HERMES_HOME", "").strip()
        return Path(home) if home else Path.home() / ".hermes"

    hermes_constants.get_hermes_home = get_hermes_home
    put("hermes_constants", hermes_constants)

    return {
        "saved": saved,
        "providers": providers,
        "pool": pool,
        "credential_pool": credential_pool,
        "account_usage": account_usage,
        "web_search_provider": web_search_provider,
    }


def load_package(name, directory):
    spec = importlib.util.spec_from_file_location(
        name,
        directory / "__init__.py",
        submodule_search_locations=[str(directory)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class GoofTokenPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = make_fake_hermes()
        cls.provider_module = load_package("gt_provider_plugin", PROVIDER_DIR)
        cls.general_module = load_package("gt_general_plugin", GENERAL_DIR)
        cls.provider = cls.provider_module.gooftoken_profile
        cls.provider_core = cls.provider_module.gooftoken_core
        cls.provider_bridge = cls.provider_module.gooftoken_hermes
        cls.general_core = cls.general_module.gooftoken_core
        cls.general_bridge = cls.general_module.gooftoken_hermes

    @classmethod
    def tearDownClass(cls):
        for name, module in cls.fake["saved"].items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for name in list(sys.modules):
            if name.startswith("gt_provider_plugin") or name.startswith("gt_general_plugin"):
                sys.modules.pop(name, None)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._reset_env)
        os.environ["HERMES_HOME"] = self.tmp.name
        for key in ("GOOFTOKEN_API_KEY", "GOOFTOKEN_STATE", "GOOFTOKEN_BASE_URL", "GOOFTOKEN_ISSUER", "GOOFTOKEN_GATEWAY"):
            os.environ.pop(key, None)
        self.fake["pool"]._entries.clear()
        self.fake["pool"]._current_id = None
        self.provider_bridge._models_cache.update({"base": "", "models": None, "at": 0.0})
        self.general_bridge._models_cache.update({"base": "", "models": None, "at": 0.0})

    def _reset_env(self):
        for key in ("HERMES_HOME", "GOOFTOKEN_API_KEY", "GOOFTOKEN_STATE", "GOOFTOKEN_BASE_URL", "GOOFTOKEN_ISSUER", "GOOFTOKEN_GATEWAY"):
            os.environ.pop(key, None)

    def run_output(self, fn, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()

    def test_provider_profile_contract(self):
        profile = self.provider
        self.assertEqual(profile.name, "gooftoken")
        self.assertEqual(profile.env_vars, ("GOOFTOKEN_API_KEY",))
        self.assertEqual(profile.auth_type, "oauth_device_code")
        self.assertEqual(profile.registry_auth_type, "api_key")
        self.assertEqual(profile.base_url, "https://code.gooftoken.cloud/v1")
        self.assertEqual(profile.api_mode, "chat_completions")
        for hook in (
            "auth_handler",
            "refresh_credential",
            "start_device_login",
            "poll_device_login",
            "save_device_login",
            "account_status",
            "account_card",
            "disconnect_account",
            "picker_catalog",
        ):
            self.assertTrue(callable(getattr(profile, hook)) or isinstance(getattr(profile, hook), dict), hook)
        self.assertEqual(profile.account_card["cli_command"], "hermes auth add gooftoken")
        self.assertTrue(any(p.name == "gooftoken" for p in self.fake["providers"].registered_profiles))

    def test_gateway_env_override_applies_without_provisioned_metadata(self):
        os.environ["GOOFTOKEN_API_KEY"] = "sk-env"
        os.environ["GOOFTOKEN_GATEWAY"] = "http://127.0.0.1:19093"
        bridge = self.provider_bridge
        key, base, entry, _meta = bridge.resolve_runtime()
        self.assertEqual(key, "sk-env")
        self.assertIsNone(entry)
        self.assertEqual(base, "http://127.0.0.1:19093")
        self.assertEqual(bridge.default_gateway(), "http://127.0.0.1:19093")
        meta = bridge._meta_from_credential({"api_key": "sk-env"})
        self.assertEqual(meta["gateway_base_url"], "http://127.0.0.1:19093")
        self.assertEqual(meta["search_base_url"], "http://127.0.0.1:19093/v1")

    def test_auth_add_device_flow_stores_pool_credential(self):
        core = self.provider_core
        bridge = self.provider_bridge
        device = core.DeviceAuthorization(
            "dev-1", "ABCD-EFGH", "https://www.gooftoken.cloud/device",
            "https://www.gooftoken.cloud/device?code=ABCD-EFGH", 600, 5,
        )
        errors = [
            core.GoofTokenError("OIDC_FAILED", "pending", oauth_error="authorization_pending"),
            core.GoofTokenError("OIDC_FAILED", "slow", oauth_error="slow_down"),
        ]
        sleeps = []
        args = SimpleNamespace(provider="gooftoken", api_key=None, no_browser=True, inference_url=None, label=None)
        with mock.patch.object(core, "start_device_authorization", return_value=device), \
             mock.patch.object(core, "poll_device_token", side_effect=errors + [core.TokenSet("oidc-at", "oidc-rt", 3600)]), \
             mock.patch.object(core, "provision_account", return_value=make_provision(core)), \
             mock.patch.object(bridge.time, "sleep", side_effect=sleeps.append):
            result, output = self.run_output(self.provider.auth_handler, "add", args)
        self.assertTrue(result)
        self.assertEqual(sleeps, [5, 10])
        self.assertIn("Signed in to GoofToken as u@example.com", output)
        self.assertNotIn("sk-secret-test", output)
        entries = self.fake["pool"].entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.provider, "gooftoken")
        self.assertEqual(entry.auth_type, "api_key")
        self.assertEqual(entry.access_token, "sk-secret-test")
        self.assertEqual(entry.base_url, "https://code.gooftoken.cloud/v1")
        self.assertEqual(entry.source, "manual:gooftoken_device")
        meta = entry.extra["gooftoken"]
        self.assertEqual(meta["account"]["email"], "u@example.com")
        self.assertEqual(meta["oidc"]["refresh_token"], "oidc-rt")
        self.assertEqual(meta["search_base_url"], "https://code.gooftoken.cloud/v1")
        state = bridge._store().read()
        self.assertNotIn("pending_login", state)
        state_path = Path(self.tmp.name) / "plugin-data" / "gooftoken" / "state.json"
        self.assertTrue(state_path.exists())
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

    def test_auth_manual_key(self):
        args = SimpleNamespace(
            provider="gooftoken", api_key="sk-manual-secret", no_browser=True,
            inference_url="https://code.example.com", label="Manual",
        )
        result, output = self.run_output(self.provider.auth_handler, "add", args)
        self.assertTrue(result)
        self.assertIn("Manual", output)
        self.assertNotIn("sk-manual-secret", output)
        entries = self.fake["pool"].entries()
        self.assertEqual(entries[0].access_token, "sk-manual-secret")
        self.assertEqual(entries[0].source, "manual")
        self.assertEqual(entries[0].base_url, "https://code.example.com/v1")

    def test_device_login_hooks_and_poll_states(self):
        core = self.provider_core
        bridge = self.provider_bridge
        device = core.DeviceAuthorization("dev-1", "CODE-1", "https://www.gooftoken.cloud/device", "", 600, 5)
        with mock.patch.object(core, "start_device_authorization", return_value=device):
            start = self.provider.start_device_login()
        self.assertEqual(start["user_code"], "CODE-1")
        self.assertEqual(start["verification_url"], "https://www.gooftoken.cloud/device")
        self.assertEqual(start["expires_in"], 600)
        self.assertEqual(start["interval"], 5)
        self.assertEqual(start["state"]["device_code"], "dev-1")
        self.assertIn("pending_login", bridge._store().read())

        with mock.patch.object(
            core, "poll_device_token",
            side_effect=[core.GoofTokenError("OIDC_FAILED", "pending", oauth_error="authorization_pending")],
        ):
            pending = self.provider.poll_device_login(start["state"])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["interval"], 5)

        with mock.patch.object(
            core, "poll_device_token",
            side_effect=[core.GoofTokenError("OIDC_FAILED", "slow", oauth_error="slow_down")],
        ):
            slowed = self.provider.poll_device_login(start["state"])
        self.assertEqual(slowed["status"], "pending")
        self.assertEqual(slowed["interval"], 10)
        self.assertEqual(bridge._store().read()["pending_login"]["interval"], 10)

        with mock.patch.object(core, "poll_device_token", return_value=core.TokenSet("at", "rt")), \
             mock.patch.object(core, "provision_account", return_value=make_provision(core)):
            approved = self.provider.poll_device_login(slowed["state"])
        self.assertEqual(approved["status"], "approved")
        self.assertIn("credential", approved)
        self.assertEqual(approved["credential"]["api_key"], "sk-secret-test")
        self.assertEqual(len(self.fake["pool"].entries()), 0)
        self.assertIn("pending_login", bridge._store().read())

        self.assertIsNone(self.provider.save_device_login(approved["credential"]))
        self.assertEqual(len(self.fake["pool"].entries()), 1)
        self.assertNotIn("pending_login", bridge._store().read())

        with mock.patch.object(core, "start_device_authorization", return_value=device):
            start2 = self.provider.start_device_login()
        with mock.patch.object(
            core, "poll_device_token",
            side_effect=[core.GoofTokenError("OIDC_FAILED", "denied", oauth_error="access_denied")],
        ):
            denied = self.provider.poll_device_login(start2["state"])
        self.assertEqual(denied["status"], "denied")
        self.assertNotIn("pending_login", bridge._store().read())

        with mock.patch.object(core, "start_device_authorization", return_value=device):
            start3 = self.provider.start_device_login()
        with mock.patch.object(
            core, "poll_device_token",
            side_effect=[core.GoofTokenError("OIDC_FAILED", "expired", oauth_error="expired_token")],
        ):
            expired = self.provider.poll_device_login(start3["state"])
        self.assertEqual(expired["status"], "expired")
        self.assertNotIn("pending_login", bridge._store().read())

        with mock.patch.object(core, "start_device_authorization", return_value=device):
            start4 = self.provider.start_device_login()
        state = bridge._store().read()
        state["pending_login"]["expires_at"] = 1
        bridge._store().write(state)
        with mock.patch.object(core, "poll_device_token", side_effect=AssertionError("should not poll")):
            expired_local = self.provider.poll_device_login(None)
        self.assertEqual(expired_local["status"], "expired")

        with mock.patch.object(core, "start_device_authorization", return_value=device):
            start5 = self.provider.start_device_login()
        with mock.patch.object(core, "poll_device_token", return_value=core.TokenSet("at", "rt")), \
             mock.patch.object(
                 core, "provision_account",
                 side_effect=core.GoofTokenError("PROVISION_UNAVAILABLE", "not enabled"),
             ):
            failed = self.provider.poll_device_login(start5["state"])
        self.assertEqual(failed["status"], "error")
        self.assertIn("not enabled", failed["message"])
        self.assertNotIn("pending_login", bridge._store().read())

    def test_status_refresh_logout_and_disconnect(self):
        core = self.provider_core
        bridge = self.provider_bridge
        credential = {
            "api_key": "sk-secret-test",
            "gateway_base_url": "https://code.gooftoken.cloud",
            "search_base_url": "https://code.gooftoken.cloud/v1",
            "account": {"user_id": 7, "email": "u@example.com", "name": "User", "tier_code": "pro", "tier_name": "Pro"},
            "api_key_meta": {"id": 12, "name": "hermes-gooftoken-plugin", "reused": True},
            "oidc": {"refresh_token": "rt-old", "issuer": "https://www.gooftoken.cloud", "client_id": "hermes-gooftoken-plugin"},
        }
        bridge._save_credential(credential)
        args = SimpleNamespace(provider="gooftoken", sub=None, target=None, no_browser=True)
        result, output = self.run_output(self.provider.auth_handler, "status", args)
        self.assertTrue(result)
        self.assertIn("signed in as u@example.com", output)
        self.assertIn("Pro", output)
        self.assertNotIn("sk-secret-test", output)

        with mock.patch.object(core, "refresh_access_token", return_value=core.TokenSet("oidc-new", "rt-new", 3600)), \
             mock.patch.object(core, "provision_account", return_value=make_provision(core, key="sk-new-secret")):
            result, output = self.run_output(self.provider.auth_handler, "refresh", args)
        self.assertTrue(result)
        self.assertIn("Refreshed 1 GoofToken credential", output)
        self.assertNotIn("sk-new-secret", output)
        entries = self.fake["pool"].entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].access_token, "sk-new-secret")
        self.assertEqual(entries[0].extra["gooftoken"]["oidc"]["refresh_token"], "rt-new")

        with mock.patch.object(core, "revoke_token", return_value=True) as revoke:
            result, output = self.run_output(self.provider.auth_handler, "logout", args)
        self.assertTrue(result)
        self.assertEqual(len(self.fake["pool"].entries()), 0)
        self.assertIn("1 credential", output)
        revoke.assert_called_once()
        self.assertEqual(revoke.call_args.args[0], "rt-new")

        bridge._save_credential(credential)
        with mock.patch.object(core, "revoke_token", return_value=True):
            outcome = self.provider.disconnect_account(mode="disconnect")
        self.assertEqual(outcome["removed_pool_entries"], 1)
        self.assertTrue(outcome["revoked"])
        bridge._save_credential(credential)
        with mock.patch.object(core, "revoke_token", return_value=True):
            outcome = self.provider.disconnect_account(mode="sign_out")
        self.assertFalse(outcome["revoked"])
        self.assertEqual(len(self.fake["pool"].entries()), 0)
        result, output = self.run_output(self.provider.auth_handler, "status", args)
        self.assertIn("not signed in", output)

    def test_provider_fetch_models_usage_and_identity(self):
        core = self.provider_core
        bridge = self.provider_bridge
        models = make_models(core)
        with mock.patch.object(core, "fetch_models", return_value=models) as fetch:
            ids = self.provider.fetch_models(api_key="sk-key", base_url="https://code.example.com")
        self.assertEqual(ids[0], "deepseek-v4-g2")
        self.assertEqual(ids[:2], ["deepseek-v4-g2", "gpt-5-g2"])
        self.assertEqual(set(ids), {"deepseek-v4-g1", "deepseek-v4-g2", "gpt-5-g2", "gpt-5-g1"})
        fetch.assert_called_once_with("https://code.example.com", "sk-key", timeout=8.0)
        self.assertEqual(self.provider.resolve_aux_model(), "deepseek-v4-g2")

        with mock.patch.object(core, "fetch_models", side_effect=core.GoofTokenError("MODELS_FAILED", "down")):
            self.assertIsNone(self.provider.fetch_models(api_key="sk-key", base_url="https://code.example.com"))
        self.assertIsNone(self.provider.fetch_models())
        with mock.patch.object(self.provider_bridge, "fetch_model_catalog", return_value=make_models(core)):
            picker_ids = self.provider.picker_catalog(True)
        self.assertEqual(picker_ids[0], "deepseek-v4-g2")
        self.assertEqual(set(picker_ids), {"deepseek-v4-g1", "deepseek-v4-g2", "gpt-5-g2", "gpt-5-g1"})

        usage = make_usage(core, five_hour=True)
        credential = {
            "api_key": "sk-key",
            "gateway_base_url": "https://code.gooftoken.cloud",
            "search_base_url": "https://code.gooftoken.cloud/v1",
            "account": {"email": "u@example.com"},
            "api_key_meta": {},
            "oidc": {"refresh_token": "rt"},
        }
        bridge._save_credential(credential)
        with mock.patch.object(core, "fetch_usage", return_value=usage) as fetch_usage:
            snapshot = self.provider.fetch_account_usage()
        self.assertEqual(snapshot.provider, "gooftoken")
        self.assertEqual(snapshot.source, "gooftoken_gateway_usage")
        self.assertEqual(snapshot.plan, "Max 20x")
        self.assertEqual(snapshot.identity, "u@example.com")
        self.assertEqual(len(snapshot.windows), 2)
        self.assertEqual(snapshot.windows[0].label, "Weekly window")
        self.assertAlmostEqual(snapshot.windows[0].used_percent, 0.6, places=1)
        self.assertEqual(snapshot.windows[0].reset_at.isoformat(), "2026-12-18T08:00:00+08:00")
        self.assertEqual(snapshot.windows[1].label, "Monthly window")
        details = "\n".join(snapshot.details)
        self.assertIn("5-hour remaining: ¥42.50", details)
        self.assertIn("Balance:", details)
        self.assertIn("Today's spend", details)
        self.assertNotIn("sk-key", details)
        fetch_usage.assert_called_once()
        self.assertEqual(fetch_usage.call_args.kwargs["timeout"], 6.0)

    def test_web_search_provider_registration_and_search(self):
        fake_ctx = SimpleNamespace()
        fake_ctx.web_providers = []
        fake_ctx.commands = {}
        fake_ctx.cli_commands = {}
        fake_ctx.register_web_search_provider = lambda provider: fake_ctx.web_providers.append(provider)
        fake_ctx.register_command = lambda name, handler, **kw: fake_ctx.commands.__setitem__(name, (handler, kw))
        fake_ctx.register_cli_command = lambda name, help, setup_fn, handler_fn=None, **kw: fake_ctx.cli_commands.__setitem__(
            name, (setup_fn, handler_fn)
        )
        self.general_module.register(fake_ctx)
        self.assertEqual(len(fake_ctx.web_providers), 1)
        provider = fake_ctx.web_providers[0]
        self.assertEqual(provider.name, "gooftoken")
        self.assertEqual(provider.display_name, "GoofToken Search")
        self.assertTrue(provider.supports_search())
        self.assertFalse(provider.supports_extract())
        self.assertFalse(provider.is_available())
        self.assertEqual(provider.get_setup_schema()["env_vars"][0]["key"], "GOOFTOKEN_API_KEY")
        self.assertIn("gooftoken", fake_ctx.commands)
        self.assertIn("gooftoken", fake_ctx.cli_commands)

        os.environ["GOOFTOKEN_API_KEY"] = "sk-env-test"
        self.assertTrue(provider.is_available())
        payload = {
            "content": [
                {
                    "type": "web_search_tool_result",
                    "content": [
                        {"type": "web_search_result", "url": "https://a.example", "title": "A", "snippet": "Snippet A", "page_age": "1d"},
                        {"type": "web_search_result", "url": "https://b.example", "title": "B"},
                    ],
                }
            ]
        }
        opener = FakeOpener([FakeResponse(payload)])
        with mock.patch.object(self.general_core, "_urlopen", opener):
            result = provider.search("hermes agent", limit=2)
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["web"], [
            {"title": "A", "url": "https://a.example", "description": "Snippet A", "position": 1},
            {"title": "B", "url": "https://b.example", "description": "", "position": 2},
        ])
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://code.gooftoken.cloud/v1/messages")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-env-test")
        self.assertEqual(json.loads(FakeOpener.body(request))["model"], "gt-search")

        bad = FakeOpener([lambda request: self._http_error(request, 401, {"error": {"message": "bad key"}})])
        with mock.patch.object(self.general_core, "_urlopen", bad):
            failure = provider.search("q")
        self.assertFalse(failure["success"])
        self.assertIn("bad key", failure["error"])
        self.assertNotIn("sk-env-test", failure["error"])

        os.environ.pop("GOOFTOKEN_API_KEY", None)
        no_key = provider.search("q")
        self.assertFalse(no_key["success"])
        self.assertIn("GOOFTOKEN_API_KEY", no_key["error"])

    @staticmethod
    def _http_error(request, status, payload):
        import io
        import urllib.error

        return urllib.error.HTTPError(
            request.full_url, status, "error", {}, io.BytesIO(json.dumps(payload).encode("utf-8"))
        )

    def test_slash_command_login_poll_usage_models_search_logout(self):
        core = self.general_core
        bridge = self.general_bridge
        handler = self.general_module._command_handler
        self.assertIn("not signed in", handler("status"))
        self.assertIn("Usage: /gooftoken", handler("help"))
        self.assertIn("Usage: /gooftoken", handler("bogus"))

        device = core.DeviceAuthorization(
            "dev-1", "CODE-1", "https://www.gooftoken.cloud/device",
            "https://www.gooftoken.cloud/device?code=CODE-1", 600, 5,
        )
        with mock.patch.object(core, "start_device_authorization", return_value=device):
            started = handler("login")
        self.assertIn("CODE-1", started)
        self.assertIn("https://www.gooftoken.cloud/device?code=CODE-1", started)
        self.assertIn("pending_login", bridge._store().read())

        with mock.patch.object(core, "poll_device_token", return_value=core.TokenSet("at", "rt")), \
             mock.patch.object(core, "provision_account", return_value=make_provision(core)):
            polled = handler("poll")
        self.assertIn("Signed in to GoofToken as u@example.com", polled)
        self.assertNotIn("sk-secret-test", polled)
        self.assertEqual(len(self.fake["pool"].entries()), 1)
        self.assertNotIn("pending_login", bridge._store().read())

        os.environ["GOOFTOKEN_API_KEY"] = "sk-env-test"
        with mock.patch.object(core, "fetch_usage", return_value=make_usage(core, five_hour=True)):
            usage_text = handler("usage")
        self.assertIn("GoofToken usage", usage_text)
        self.assertIn("Max 20x", usage_text)
        self.assertIn("Weekly window", usage_text)
        self.assertIn("5-hour remaining: ¥42.50", usage_text)
        self.assertIn("Today's spend", usage_text)

        with mock.patch.object(core, "fetch_models", return_value=make_models(core)) as fetch:
            models_text = handler("models")
        self.assertIn("DeepSeek V4", models_text)
        self.assertIn("deepseek-v4-g2", models_text)
        self.assertEqual(fetch.call_count, 1)
        with mock.patch.object(core, "fetch_models", return_value=make_models(core)) as fetch:
            handler("models --refresh")
        self.assertEqual(fetch.call_count, 1)
        with mock.patch.object(core, "fetch_models", return_value=make_models(core)):
            handler("models")
        # Cached catalog is served without a new network call.
        self.assertEqual(len(self.general_bridge._models_cache["models"]), 4)

        response = core.SearchResponse(
            query="hermes agent",
            results=[core.SearchResult("Title", "https://example.com", "Snippet", "2d")],
            observed_at=1.0,
        )
        with mock.patch.object(core, "search_web", return_value=response) as search:
            search_text = handler("search hermes agent")
        self.assertIn("Title", search_text)
        self.assertIn("https://example.com", search_text)
        self.assertIn("2d", search_text)
        search.assert_called_once()

        with mock.patch.object(core, "revoke_token", return_value=True):
            logout_text = handler("logout")
        self.assertIn("1 credential", logout_text)
        self.assertEqual(len(self.fake["pool"].entries()), 0)

    def test_slash_login_wait_and_poll_pending(self):
        core = self.general_core
        handler = self.general_module._command_handler
        device = core.DeviceAuthorization("dev-1", "CODE-1", "https://www.gooftoken.cloud/device", "", 600, 1)
        with mock.patch.object(core, "start_device_authorization", return_value=device):
            handler("login")
        with mock.patch.object(
            core, "poll_device_token",
            side_effect=[core.GoofTokenError("OIDC_FAILED", "pending", oauth_error="authorization_pending")],
        ):
            pending = handler("poll")
        self.assertIn("Waiting for GoofToken approval", pending)
        self.assertIn("CODE-1", pending)

        # --wait loops until approval; patch sleep so the pending poll does not wait.
        with mock.patch.object(core, "start_device_authorization", return_value=device), \
             mock.patch.object(
                 core, "poll_device_token",
                 side_effect=[core.GoofTokenError("OIDC_FAILED", "pending", oauth_error="authorization_pending"), core.TokenSet("at", "rt")],
             ), \
             mock.patch.object(core, "provision_account", return_value=make_provision(core)), \
             mock.patch.object(self.general_bridge.time, "sleep", lambda _: None):
            output = handler("login --no-browser --wait")
        self.assertIn("Signed in to GoofToken", output)
        self.assertNotIn("sk-secret-test", output)

    def test_cli_commands(self):
        core = self.general_core
        parser = argparse.ArgumentParser(prog="hermes")
        self.general_module._setup_cli(parser)
        handler = self.general_module._cli_handler

        args = parser.parse_args(["status"])
        code, output = self.run_output(handler, args)
        self.assertEqual(code, 0)
        self.assertIn("not signed in", output)

        device = core.DeviceAuthorization("dev-1", "CODE-1", "https://www.gooftoken.cloud/device", "", 600, 5)
        with mock.patch.object(core, "start_device_authorization", return_value=device):
            args = parser.parse_args(["login", "--no-wait"])
            code, output = self.run_output(handler, args)
        self.assertEqual(code, 0)
        self.assertIn("CODE-1", output)

        os.environ["GOOFTOKEN_API_KEY"] = "sk-env-test"
        with mock.patch.object(core, "fetch_models", return_value=make_models(core)):
            args = parser.parse_args(["models", "--refresh"])
            code, output = self.run_output(handler, args)
        self.assertEqual(code, 0)
        self.assertIn("deepseek-v4-g2", output)

        response = core.SearchResponse("q", [core.SearchResult("T", "https://e.example", "S", None)], 1.0)
        with mock.patch.object(core, "search_web", return_value=response):
            args = parser.parse_args(["search", "hermes", "agent", "--limit", "2"])
            code, output = self.run_output(handler, args)
        self.assertEqual(code, 0)
        self.assertIn("https://e.example", output)

        with mock.patch.object(core, "fetch_usage", return_value=make_usage(core, five_hour=True)):
            args = parser.parse_args(["usage"])
            code, output = self.run_output(handler, args)
        self.assertEqual(code, 0)
        self.assertIn("Weekly window", output)

        with self.assertRaises(SystemExit):
            parser.parse_args(["search"])

    def test_no_secret_in_status_after_login(self):
        bridge = self.provider_bridge
        credential = {
            "api_key": "sk-very-secret",
            "gateway_base_url": "https://code.gooftoken.cloud",
            "search_base_url": "https://code.gooftoken.cloud/v1",
            "account": {"email": "secret@example.com", "tier_name": "Pro"},
            "api_key_meta": {"id": 9, "name": "my-key"},
            "oidc": {"refresh_token": "rt-secret"},
        }
        bridge._save_credential(credential)
        lines = bridge.status_lines()
        text = "\n".join(lines)
        self.assertIn("secret@example.com", text)
        self.assertNotIn("sk-very-secret", text)
        self.assertNotIn("rt-secret", text)


if __name__ == "__main__":
    unittest.main()
