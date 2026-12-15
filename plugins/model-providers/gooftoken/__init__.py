"""GoofToken model-provider plugin for Hermes Agent.

Registers the ``gooftoken`` ProviderProfile at import time (the model-provider
plugin contract). Credentials live in Hermes' credential pool: device login
exchanges the OIDC token for a provisioned GoofToken API key and stores it as a
pooled ``api_key`` credential.
"""

from __future__ import annotations

import logging
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile

from . import gooftoken_core as core
from . import gooftoken_hermes as bridge

logger = logging.getLogger(__name__)


class GoofTokenProfile(ProviderProfile):
    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        key, base, _entry, _meta = bridge.resolve_runtime(api_key=api_key, base_url=base_url)
        if not key:
            return None
        try:
            models = core.fetch_models(base, key, timeout=timeout)
        except Exception as exc:
            logger.debug("gooftoken fetch_models failed: %s", type(exc).__name__)
            return None
        if not models:
            return []
        _models_cache_set(base, models)
        return core.catalog_ids_for_picker(models)

    def resolve_aux_model(self, *, vision: bool = False) -> str:
        del vision
        try:
            return bridge.cached_default_model()
        except Exception:
            return ""

    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None) -> Any:
        return bridge.fetch_usage_snapshot(api_key=api_key, base_url=base_url)


def _models_cache_set(base: str, models: list[core.GatewayModel]) -> None:
    cache = getattr(bridge, "_models_cache", None)
    if isinstance(cache, dict):
        import time

        cache.update({"base": base.rstrip("/"), "models": models, "at": time.time()})


gooftoken_profile = GoofTokenProfile(
    name="gooftoken",
    aliases=("goof",),
    display_name="GoofToken",
    description="GoofToken — subscription AI gateway with device-code sign-in",
    signup_url=core.GOOFTOKEN_ISSUER,
    env_vars=("GOOFTOKEN_API_KEY",),
    base_url=core.api_base_url(bridge.default_gateway()),
    auth_type="oauth_device_code",
    registry_auth_type="api_key",
    api_mode="chat_completions",
    account_card={
        "name": "GoofToken",
        "cli_command": "hermes auth add gooftoken",
        "docs_url": core.GOOFTOKEN_ISSUER,
    },
    account_status=bridge.account_status,
    picker_catalog=bridge.picker_catalog,
    auth_handler=bridge.auth_handler,
    refresh_credential=bridge.refresh_credential,
    start_device_login=bridge.start_device_login,
    poll_device_login=bridge.poll_device_login,
    save_device_login=bridge.save_device_login,
    disconnect_account=bridge.disconnect_account,
)

register_provider(gooftoken_profile)
