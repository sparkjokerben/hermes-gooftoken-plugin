"""Hermes-facing bridge shared by both GoofToken plugin directories.

Only public Hermes plugin seams are imported (lazily where possible):
``agent.credential_pool``, ``agent.account_usage``, ``hermes_cli.config``,
``hermes_cli.auth_constants`` and ``hermes_constants``.
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import gooftoken_core as core

PROVIDER_NAME = "gooftoken"
API_KEY_ENV = "GOOFTOKEN_API_KEY"
MODELS_CACHE_TTL_SECONDS = 300.0
ACCOUNT_STATUS_LABEL = "GoofToken credential pool"

_models_cache: dict[str, Any] = {"base": "", "models": None, "at": 0.0}


def _warning(message: str) -> None:
    print(message, file=sys.stderr)


def _env_value(name: str) -> str:
    try:
        from hermes_cli.config import get_env_value

        value = get_env_value(name)
        if value is not None:
            return str(value).strip()
    except Exception:
        pass
    return os.environ.get(name, "").strip()


def default_gateway() -> str:
    return (_env_value("GOOFTOKEN_GATEWAY") or _env_value("GOOFTOKEN_BASE_URL") or core.GOOFTOKEN_GATEWAY).strip()


def state_path() -> Path:
    explicit = os.environ.get("GOOFTOKEN_STATE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / "plugin-data" / "gooftoken" / "state.json"
    except Exception:
        return core.default_state_path()


def _store() -> core.StateStore:
    return core.StateStore(state_path())


def _pool() -> Any:
    try:
        from agent.credential_pool import load_pool

        return load_pool(PROVIDER_NAME)
    except Exception:
        return None


def _entries() -> list[Any]:
    pool = _pool()
    if pool is None:
        return []
    try:
        return list(pool.entries())
    except Exception:
        return []


def _entry_key(entry: Any) -> str:
    try:
        key = entry.runtime_api_key or entry.access_token or ""
        return str(key).strip()
    except Exception:
        return ""


def _meta(entry: Any) -> dict[str, Any]:
    try:
        extra = getattr(entry, "extra", None)
        if isinstance(extra, dict):
            value = extra.get("gooftoken")
            if isinstance(value, dict):
                return value
    except Exception:
        pass
    return {}


def _usable_entry() -> Optional[Any]:
    entries = _entries()
    for entry in entries:
        if not _entry_key(entry):
            continue
        if str(getattr(entry, "last_status", "") or "").lower() == "dead":
            continue
        return entry
    return None


def _current_entry() -> Optional[Any]:
    pool = _pool()
    if pool is not None:
        try:
            entry = pool.current()
            if (
                entry is not None
                and _entry_key(entry)
                and str(getattr(entry, "last_status", "") or "").lower() != "dead"
            ):
                return entry
        except Exception:
            pass
    return _usable_entry()


def resolve_runtime(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> tuple[str, str, Optional[Any], dict[str, Any]]:
    key = (api_key or "").strip()
    entry = _current_entry()
    meta = _meta(entry) if entry is not None else {}
    if not key and entry is not None:
        key = _entry_key(entry)
    if not key:
        key = _env_value(API_KEY_ENV)
    base = (base_url or "").strip()
    if not base and entry is not None:
        base = str(getattr(entry, "base_url", "") or "").strip()
    if not base:
        base = str(meta.get("search_base_url") or meta.get("gateway_base_url") or "").strip()
    if not base:
        base = default_gateway()
    return key, base.rstrip("/"), entry, meta


def resolve_search_credentials(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> tuple[str, str]:
    key, base, _entry, meta = resolve_runtime(api_key=api_key, base_url=base_url)
    search_base = (base_url or "").strip() or str(
        meta.get("search_base_url") or meta.get("gateway_base_url") or base
    ).strip()
    return key, search_base.rstrip("/")


def account_email(meta: Optional[dict[str, Any]] = None) -> Optional[str]:
    data = meta if isinstance(meta, dict) else {}
    account = data.get("account")
    if isinstance(account, dict):
        email = account.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip()
    return None


def _build_credential(
    provision: core.ProvisionResult,
    tokens: Optional[dict[str, Any]],
    *,
    issuer: str,
    client_id: str,
) -> dict[str, Any]:
    oidc = {
        "refresh_token": str((tokens or {}).get("refresh_token") or ""),
        "issuer": issuer,
        "client_id": client_id,
    }
    return {
        "api_key": provision.api_key.value,
        "gateway_base_url": provision.gateway_base_url,
        "search_base_url": provision.search_base_url,
        "account": {
            "user_id": provision.account.user_id,
            "email": provision.account.email,
            "name": provision.account.name,
            "tier_code": provision.account.tier_code,
            "tier_name": provision.account.tier_name,
        },
        "api_key_meta": {
            "id": provision.api_key.id,
            "name": provision.api_key.name,
            "reused": provision.api_key.reused,
        },
        "oidc": oidc,
    }


def _meta_from_credential(credential: dict[str, Any]) -> dict[str, Any]:
    gateway = str(credential.get("gateway_base_url") or default_gateway())
    meta = {
        "account": credential.get("account") if isinstance(credential.get("account"), dict) else {},
        "gateway_base_url": gateway.rstrip("/"),
        "search_base_url": str(
            credential.get("search_base_url") or core.api_base_url(gateway)
        ).rstrip("/"),
        "key_id": (credential.get("api_key_meta") or {}).get("id"),
        "key_name": (credential.get("api_key_meta") or {}).get("name"),
        "key_reused": bool((credential.get("api_key_meta") or {}).get("reused")),
        "oidc": credential.get("oidc") if isinstance(credential.get("oidc"), dict) else {},
    }
    return meta


def _add_pool_entry(
    credential: dict[str, Any],
    *,
    label: Optional[str] = None,
    source: str = "manual:gooftoken_device",
    entry_id: Optional[str] = None,
) -> Any:
    from agent.credential_pool import AUTH_TYPE_API_KEY, PooledCredential, load_pool

    key = str(credential.get("api_key") or "").strip()
    if not key:
        raise core.GoofTokenError("CREDENTIAL_INVALID", "No GoofToken API key available to store")
    meta = _meta_from_credential(credential)
    account = meta.get("account") or {}
    entry_label = (label or account.get("email") or account.get("name") or "GoofToken").strip()
    pool = load_pool(PROVIDER_NAME)
    for existing in pool.entries():
        if _entry_key(existing) == key:
            set_extra = getattr(pool, "set_extra", None)
            if callable(set_extra):
                try:
                    set_extra(existing.id, gooftoken=meta)
                except Exception:
                    pass
            return existing
    entry = PooledCredential(
        provider=PROVIDER_NAME,
        id=entry_id or uuid.uuid4().hex[:6],
        label=entry_label,
        auth_type=AUTH_TYPE_API_KEY,
        priority=0,
        source=source,
        access_token=key,
        base_url=core.api_base_url(meta.get("gateway_base_url")),
        extra={"gooftoken": meta},
    )
    return pool.add_entry(entry)


def _clear_pending() -> None:
    try:
        _store().clear_pending()
    except core.GoofTokenError:
        pass


def _save_credential(credential: dict[str, Any], *, label: Optional[str] = None, source: str = "manual:gooftoken_device") -> Any:
    entry = _add_pool_entry(credential, label=label, source=source)
    _clear_pending()
    return entry


def add_manual_key(api_key: str, *, base_url: Optional[str] = None, label: Optional[str] = None) -> Any:
    key = (api_key or "").strip()
    if not key:
        raise core.GoofTokenError("CREDENTIAL_INVALID", "API key must not be empty")
    gateway = core.normalize_base_url(base_url)
    credential = {
        "api_key": key,
        "gateway_base_url": gateway,
        "search_base_url": core.api_base_url(gateway),
        "account": {},
        "api_key_meta": {"id": None, "name": "manual", "reused": False},
        "oidc": {},
    }
    entry = _add_pool_entry(credential, label=label or "GoofToken manual key", source="manual")
    _clear_pending()
    return entry


def _pending_from_file() -> Optional[dict[str, Any]]:
    try:
        state = _store().read()
    except core.GoofTokenError:
        return None
    pending = state.get("pending_login")
    return pending if isinstance(pending, dict) else None


def pending_login_info() -> Optional[dict[str, Any]]:
    pending = _pending_from_file()
    if not pending:
        return None
    expires_at = float(pending.get("expires_at") or 0)
    if expires_at <= time.time():
        return None
    return {
        "user_code": str(pending.get("user_code") or ""),
        "verification_url": str(
            pending.get("verification_uri_complete") or pending.get("verification_uri") or ""
        ),
        "expires_at": expires_at,
        "interval": int(pending.get("interval") or core.DEFAULT_INTERVAL_SECONDS),
    }


def begin_device_login() -> dict[str, Any]:
    config = core.resolve_oidc_config()
    device = core.start_device_authorization(config)
    now = time.time()
    pending = {
        "device_code": device.device_code,
        "user_code": device.user_code,
        "verification_uri": device.verification_uri,
        "verification_uri_complete": device.verification_uri_complete,
        "expires_at": now + device.expires_in,
        "interval": max(1, int(device.interval)),
        "started_at": now,
    }
    state = _store().read()
    state["pending_login"] = pending
    _store().write(state)
    return {
        "user_code": device.user_code,
        "verification_url": device.verification_uri_complete or device.verification_uri,
        "expires_in": device.expires_in,
        "interval": max(1, int(device.interval)),
        "state": pending,
    }


def challenge_lines(pending: dict[str, Any]) -> list[str]:
    url = pending.get("verification_url") or pending.get("verification_uri_complete") or pending.get("verification_uri") or ""
    code = pending.get("user_code") or ""
    return [
        "Sign in to GoofToken:",
        f"  Open: {url}",
        f"  Code: {code}",
        "After approving in the browser, run `/gooftoken poll` or `hermes gooftoken poll`.",
    ]


def _open_browser(url: str) -> None:
    if not url:
        return
    try:
        import webbrowser

        webbrowser.open(url, new=2)
    except Exception:
        pass


def _expire_pending() -> None:
    _clear_pending()


def poll_device_once(state: Optional[dict[str, Any]] = None, *, save: bool = False) -> dict[str, Any]:
    pending = state if isinstance(state, dict) and state.get("device_code") else _pending_from_file()
    if not pending:
        return {"status": "error", "message": "No pending GoofToken login. Start login first."}
    now = time.time()
    expires_at = float(pending.get("expires_at") or 0)
    if expires_at and expires_at <= now:
        _expire_pending()
        return {"status": "expired", "message": "Device code expired. Run login again."}
    interval = max(1, int(pending.get("interval") or core.DEFAULT_INTERVAL_SECONDS))
    config = core.resolve_oidc_config()
    try:
        tokens = core.poll_device_token(str(pending.get("device_code")), config=config)
    except core.GoofTokenError as exc:
        oauth = exc.oauth_error
        if oauth == "authorization_pending":
            return {"status": "pending", "state": pending, "interval": interval}
        if oauth == "slow_down":
            interval += 5
            pending = {**pending, "interval": interval}
            try:
                store = _store()
                current = store.read()
                current["pending_login"] = pending
                store.write(current)
            except core.GoofTokenError:
                pass
            return {"status": "pending", "state": pending, "interval": interval}
        if oauth == "access_denied":
            _expire_pending()
            return {"status": "denied", "message": "GoofToken authorization was denied."}
        if oauth == "expired_token":
            _expire_pending()
            return {"status": "expired", "message": "Device code expired. Run login again."}
        if exc.code in ("OIDC_NETWORK", "OIDC_TIMEOUT"):
            return {"status": "pending", "state": pending, "interval": interval, "message": exc.message}
        _expire_pending()
        return {"status": "error", "message": exc.message}

    try:
        provision = core.provision_account(
            tokens.access_token,
            issuer=config.issuer,
        )
    except core.GoofTokenError as exc:
        _expire_pending()
        return {"status": "error", "message": f"GoofToken provisioning failed: {exc.message}"}

    credential = _build_credential(
        provision,
        {"refresh_token": tokens.refresh_token},
        issuer=config.issuer,
        client_id=config.client_id,
    )
    if save:
        entry = _save_credential(credential)
        account = credential.get("account") or {}
        return {
            "status": "approved",
            "credential": credential,
            "label": getattr(entry, "label", None) or account.get("email") or "GoofToken",
            "account": account,
        }
    return {"status": "approved", "credential": credential, "account": credential.get("account") or {}}


def start_device_login() -> dict[str, Any]:
    return begin_device_login()


def poll_device_login(state: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    pending = state if isinstance(state, dict) and state.get("device_code") else _pending_from_file()
    return poll_device_once(pending, save=False)


def save_device_login(credential: Any) -> None:
    if not isinstance(credential, dict) or not credential.get("api_key"):
        raise core.GoofTokenError("CREDENTIAL_INVALID", "Invalid GoofToken credential")
    _save_credential(credential)


def device_login_blocking(
    *,
    no_browser: bool = False,
    print_fn: Any = print,
    sleep: Any = None,
) -> dict[str, Any]:
    sleep_fn = sleep or time.sleep
    login = begin_device_login()
    pending = login.get("state") or {}
    for line in challenge_lines({**pending, **login}):
        print_fn(line)
    if not no_browser:
        _open_browser(str(login.get("verification_url") or ""))
    last_interval = max(1, int(login.get("interval") or core.DEFAULT_INTERVAL_SECONDS))
    while True:
        result = poll_device_once(pending, save=False)
        status = result.get("status")
        if status == "approved":
            credential = result.get("credential")
            if not isinstance(credential, dict):
                raise core.GoofTokenError("LOGIN_FAILED", "GoofToken login did not return a credential")
            entry = _save_credential(credential)
            account = credential.get("account") or {}
            label = getattr(entry, "label", None) or account.get("email") or "GoofToken"
            print_fn(f"Signed in to GoofToken as {label}.")
            return {"label": label, "account": account}
        if status == "pending":
            pending = result.get("state") or pending
            last_interval = max(1, int(result.get("interval") or last_interval))
            if result.get("message"):
                print_fn(f"Waiting for GoofToken approval ({result['message']})...")
            sleep_fn(last_interval)
            continue
        message = result.get("message") or "GoofToken login failed"
        raise core.GoofTokenError("LOGIN_FAILED", message)


def status_lines() -> list[str]:
    entry = _usable_entry()
    pending = pending_login_info()
    lines: list[str] = []
    if entry is None:
        lines.append("GoofToken: not signed in")
    else:
        meta = _meta(entry)
        account = meta.get("account") if isinstance(meta.get("account"), dict) else {}
        label = account.get("email") or account.get("name") or getattr(entry, "label", None) or "GoofToken"
        lines.append(f"GoofToken: signed in as {label}")
        if account.get("name") and account.get("name") != label:
            lines.append(f"  Name: {account['name']}")
        tier = account.get("tier_name") or account.get("tier_code")
        if tier:
            lines.append(f"  Plan: {tier}")
        gateway = meta.get("gateway_base_url") or getattr(entry, "base_url", "") or default_gateway()
        lines.append(f"  Gateway: {gateway}")
        key_name = meta.get("key_name")
        key_id = meta.get("key_id")
        if key_name or key_id is not None:
            suffix = f" (#{key_id})" if key_id is not None else ""
            lines.append(f"  API key: {key_name or 'stored'}{suffix} (in Hermes credential pool)")
        lines.append(f"  Credentials: {len(_entries())}")
    if pending is not None:
        lines.extend(challenge_lines(pending))
        lines.append(f"  Code expires: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(pending['expires_at']))}")
    if entry is None and pending is None:
        lines.append("Run `hermes auth add gooftoken` or `/gooftoken login` to sign in.")
    return lines


def account_status() -> dict[str, Any]:
    entry = _usable_entry()
    if entry is None:
        return {
            "logged_in": False,
            "configured": False,
            "provider": PROVIDER_NAME,
            "source": "",
            "source_label": ACCOUNT_STATUS_LABEL,
            "hint": "Run `hermes auth add gooftoken` to sign in.",
        }
    meta = _meta(entry)
    account = meta.get("account") if isinstance(meta.get("account"), dict) else {}
    email = account.get("email")
    return {
        "logged_in": True,
        "configured": True,
        "provider": PROVIDER_NAME,
        "source": getattr(entry, "source", "") or "credential_pool",
        "source_label": ACCOUNT_STATUS_LABEL,
        "email": email,
        "account_email": email,
        "plan": account.get("tier_name") or account.get("tier_code") or "",
        "base_url": getattr(entry, "base_url", "") or "",
        "accounts": len(_entries()),
    }


def _auth_error(message: str, code: str) -> Exception:
    try:
        from hermes_cli.auth_constants import AuthError

        return AuthError(message, code=code, relogin_required=True)
    except Exception:
        return core.GoofTokenError("OIDC_FAILED", message, oauth_error=code)


def _refresh_from_tokens(refresh_token: str, config: core.OidcConfig) -> tuple[core.ProvisionResult, dict[str, Any]]:
    tokens = core.refresh_access_token(refresh_token, config=config)
    provision = core.provision_account(tokens.access_token, issuer=config.issuer)
    return provision, {"refresh_token": tokens.refresh_token or refresh_token}


def refresh_credential(entry: Any) -> Optional[dict[str, Any]]:
    meta = _meta(entry)
    oidc = meta.get("oidc") if isinstance(meta.get("oidc"), dict) else {}
    refresh_token = str(oidc.get("refresh_token") or getattr(entry, "refresh_token", "") or "").strip()
    if not refresh_token:
        return None
    config = core.resolve_oidc_config()
    try:
        provision, tokens = _refresh_from_tokens(refresh_token, config)
    except core.GoofTokenError as exc:
        if exc.oauth_error in ("invalid_grant", "invalid_token", "unauthorized_client"):
            raise _auth_error(exc.message, exc.oauth_error or "invalid_grant") from exc
        raise
    credential = _build_credential(
        provision,
        tokens,
        issuer=config.issuer,
        client_id=config.client_id,
    )
    meta = _meta_from_credential(credential)
    return {
        "access_token": provision.api_key.value,
        "base_url": core.api_base_url(provision.gateway_base_url),
        "gooftoken": meta,
    }


def refresh_credentials() -> tuple[int, list[str]]:
    entries = _entries()
    refreshed = 0
    errors: list[str] = []
    for entry in entries:
        meta = _meta(entry)
        oidc = meta.get("oidc") if isinstance(meta.get("oidc"), dict) else {}
        if not str(oidc.get("refresh_token") or "").strip():
            continue
        entry_id = getattr(entry, "id", None)
        try:
            fields = refresh_credential(entry)
            if not fields:
                continue
            from agent.credential_pool import load_pool

            pool = load_pool(PROVIDER_NAME)
            live_entries = pool.entries()
            index = next(
                (idx for idx, item in enumerate(live_entries, start=1) if getattr(item, "id", None) == entry_id),
                None,
            )
            if index is None:
                continue
            key = fields.get("access_token")
            base = fields.get("base_url")
            label = getattr(entry, "label", None) or "GoofToken"
            new_meta = fields.get("gooftoken") if isinstance(fields.get("gooftoken"), dict) else {}
            credential = {
                "api_key": key,
                "gateway_base_url": new_meta.get("gateway_base_url") or default_gateway(),
                "search_base_url": new_meta.get("search_base_url"),
                "account": new_meta.get("account") or {},
                "api_key_meta": {
                    "id": new_meta.get("key_id"),
                    "name": new_meta.get("key_name"),
                    "reused": new_meta.get("key_reused"),
                },
                "oidc": new_meta.get("oidc") or {},
            }
            pool.remove_index(index)
            _add_pool_entry(credential, label=label, source=getattr(entry, "source", "manual:gooftoken_device"), entry_id=entry_id)
            refreshed += 1
        except Exception as exc:
            message = exc.message if isinstance(exc, core.GoofTokenError) else str(exc)
            errors.append(message)
    return refreshed, errors


def _logout_detail(*, revoke: bool) -> dict[str, Any]:
    entries = _entries()
    removed = 0
    revoked = False
    revoke_errors: list[str] = []
    config = core.resolve_oidc_config()
    for index in range(len(entries), 0, -1):
        entry = entries[index - 1]
        meta = _meta(entry)
        oidc = meta.get("oidc") if isinstance(meta.get("oidc"), dict) else {}
        refresh_token = str(oidc.get("refresh_token") or "").strip()
        if revoke and refresh_token:
            if core.revoke_token(refresh_token, token_type_hint="refresh_token", config=config):
                revoked = True
            else:
                revoke_errors.append("remote revocation was not confirmed")
        pool = _pool()
        if pool is not None:
            try:
                if pool.remove_index(index) is not None:
                    removed += 1
            except Exception:
                revoke_errors.append("could not remove a credential from the pool")
    _clear_pending()
    return {"removed": removed, "revoked": revoked, "errors": revoke_errors}


def logout(*, revoke: bool = True) -> int:
    return int(_logout_detail(revoke=revoke)["removed"])


def disconnect_account(mode: str = "disconnect", sub: Optional[str] = None) -> dict[str, Any]:
    del sub
    revoke = str(mode or "disconnect").strip().lower() != "sign_out"
    detail = _logout_detail(revoke=revoke)
    outcome: dict[str, Any] = {
        "removed_pool_entries": detail["removed"],
        "removed_subs": [],
        "revoked": bool(detail["revoked"]),
        "mode": mode or "disconnect",
    }
    if detail["errors"] and revoke:
        outcome["revoke_error"] = "; ".join(detail["errors"])
    return outcome


def auth_handler(action: str, args: Any) -> bool:
    if action == "add":
        manual_key = str(getattr(args, "api_key", None) or "").strip()
        if manual_key:
            entry = add_manual_key(
                manual_key,
                base_url=getattr(args, "inference_url", None),
                label=getattr(args, "label", None),
            )
            print(f'Added GoofToken API key to the credential pool ("{getattr(entry, "label", "GoofToken")}").')
            return True
        result = device_login_blocking(no_browser=bool(getattr(args, "no_browser", False)))
        print("GoofToken login complete; API key stored in the Hermes credential pool.")
        return bool(result)
    if action == "status":
        for line in status_lines():
            print(line)
        return True
    if action == "logout":
        count = logout(revoke=True)
        print(f"Logged out of GoofToken ({count} credential(s) removed).")
        return True
    if action == "disconnect":
        outcome = disconnect_account("disconnect")
        print(
            f"Disconnected GoofToken ({outcome.get('removed_pool_entries', 0)} credential(s) removed"
            f"{', remote access revoked' if outcome.get('revoked') else ''})."
        )
        return True
    if action == "refresh":
        count, errors = refresh_credentials()
        if count == 0 and errors:
            raise core.GoofTokenError("REFRESH_FAILED", errors[0])
        print(f"Refreshed {count} GoofToken credential(s).")
        for message in errors:
            _warning(f"GoofToken refresh warning: {message}")
        return True
    return False


def fetch_usage_snapshot(
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Any:
    key, base, _entry, meta = resolve_runtime(api_key=api_key, base_url=base_url)
    if not key:
        return None
    usage = core.fetch_usage(base, key, timeout=6.0)
    snapshot = core.usage_to_snapshot(usage, provider=PROVIDER_NAME, identity=account_email(meta))
    from datetime import datetime, timezone

    from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow

    windows = tuple(
        AccountUsageWindow(
            label=window["label"],
            used_percent=window.get("used_percent"),
            reset_at=window.get("reset_at"),
            detail=window.get("detail"),
        )
        for window in snapshot["windows"]
    )
    return AccountUsageSnapshot(
        provider=snapshot["provider"],
        source=snapshot["source"],
        fetched_at=datetime.now(timezone.utc),
        title=snapshot["title"],
        plan=snapshot.get("plan"),
        windows=windows,
        details=tuple(snapshot["details"]),
        identity=snapshot.get("identity"),
    )


def picker_catalog(force_refresh: bool = False) -> Optional[list[str]]:
    try:
        models = fetch_model_catalog(force=bool(force_refresh))
    except Exception:
        return None
    if not models:
        return None
    return core.catalog_ids_for_picker(models)


def fetch_model_catalog(
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    force: bool = False,
) -> list[core.GatewayModel]:
    key, base, _entry, _meta = resolve_runtime(api_key=api_key, base_url=base_url)
    if not key:
        raise core.GoofTokenError("MODELS_FAILED", "GoofToken API key is not configured; run `hermes auth add gooftoken`.")
    cached_models = _models_cache.get("models")
    if (
        not force
        and cached_models is not None
        and _models_cache.get("base") == base
        and time.time() - float(_models_cache.get("at") or 0) < MODELS_CACHE_TTL_SECONDS
    ):
        return list(cached_models)
    models = core.fetch_models(base, key, timeout=8.0)
    _models_cache.update({"base": base, "models": models, "at": time.time()})
    return models


def cached_default_model() -> str:
    models = _models_cache.get("models")
    if not models:
        return ""
    return str(core.default_model_selection(models).get("default_model") or "")


def format_models_lines(models: list[core.GatewayModel]) -> list[str]:
    if not models:
        return ["GoofToken model catalog is empty."]
    selected = core.default_model_selection(models)
    selected_ids = set(selected.get("ids") or [])
    default_model = str(selected.get("default_model") or "")
    lines = [f"GoofToken models ({len(models)} callable IDs, default: {default_model or '—'}):"]
    for group in core.group_models(models):
        lines.append(core.model_option_label(group))
        for grade in group.grades:
            model_id = group.ids.get(grade)
            if not model_id:
                continue
            suffix = group.suffixes.get(grade, "")
            marker = "*" if model_id == default_model else ("+" if model_id in selected_ids else " ")
            lines.append(f"  {marker} {core.grade_label(grade, suffix):<18} {model_id}")
    return lines


def format_search_lines(response: core.SearchResponse) -> list[str]:
    if not response.results:
        return [f"No web results for: {response.query}"]
    lines = [f"GoofToken search: {response.query}"]
    for index, result in enumerate(response.results, start=1):
        lines.append(f"{index}. {result.title}")
        lines.append(f"   {result.url}")
        if result.snippet:
            lines.append(f"   {result.snippet}")
        if result.page_age:
            lines.append(f"   {result.page_age}")
    return lines


def usage_text() -> str:
    key, base, _entry, _meta = resolve_runtime()
    if not key:
        return "GoofToken API key is not configured; run `hermes auth add gooftoken` or `/gooftoken login`."
    try:
        usage = core.fetch_usage(base, key, timeout=8.0)
    except core.GoofTokenError as exc:
        return f"GoofToken usage unavailable: {exc.message}"
    return "\n".join(core.format_usage_lines(usage))


def models_text(force: bool = False) -> str:
    try:
        models = fetch_model_catalog(force=force)
    except core.GoofTokenError as exc:
        return f"GoofToken models unavailable: {exc.message}"
    return "\n".join(format_models_lines(models))


def search_text(query: str, limit: int = 5) -> str:
    key, base = resolve_search_credentials()
    if not key:
        return "GoofToken API key is not configured; run `hermes auth add gooftoken` or `/gooftoken login`."
    try:
        response = core.search_web(base, key, query, limit=limit)
    except core.GoofTokenError as exc:
        return f"GoofToken search failed: {exc.message}"
    return "\n".join(format_search_lines(response))


def poll_text() -> str:
    result = poll_device_once(save=True)
    status = result.get("status")
    if status == "approved":
        account = result.get("account") or {}
        label = result.get("label") or account.get("email") or "GoofToken"
        return f"Signed in to GoofToken as {label}."
    if status == "pending":
        state = result.get("state") or {}
        lines = ["Waiting for GoofToken approval..."]
        if state.get("user_code"):
            lines.append(f"  Code: {state.get('user_code')}")
        url = state.get("verification_uri_complete") or state.get("verification_uri")
        if url:
            lines.append(f"  Open: {url}")
        return "\n".join(lines)
    return str(result.get("message") or f"GoofToken login failed ({status})")
