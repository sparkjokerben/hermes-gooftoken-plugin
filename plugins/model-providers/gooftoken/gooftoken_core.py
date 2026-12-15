"""Pure-stdlib GoofToken client used by the Hermes plugin components.

The canonical copy lives in ``plugins/model-providers/gooftoken/gooftoken_core.py``;
``plugins/gooftoken/gooftoken_core.py`` must stay byte-identical (tests enforce it).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

GOOFTOKEN_ISSUER = "https://www.gooftoken.cloud"
GOOFTOKEN_GATEWAY = "https://code.gooftoken.cloud"
GOOFTOKEN_CLIENT_ID = "hermes-gooftoken-plugin"
GOOFTOKEN_SEARCH_MODEL = "gt-search"
GOOFTOKEN_SCOPES = ("openid", "profile", "email", "offline_access")

DEVICE_AUTHORIZATION_PATH = "/oidc/oauth2/device_authorization"
TOKEN_PATH = "/oidc/oauth2/token"
REVOKE_PATH = "/oidc/oauth2/revoke"
PROVISION_PATH = "/api/v1/dsh/account/provision"

DEFAULT_INTERVAL_SECONDS = 5
DEFAULT_EXPIRES_IN_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 15.0
SEARCH_TIMEOUT_SECONDS = 30.0
USER_AGENT = "hermes-gooftoken-plugin/0.1.1"

_urlopen = urllib.request.urlopen


class GoofTokenError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: Optional[int] = None,
        oauth_error: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.oauth_error = oauth_error

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class OidcConfig:
    issuer: str = GOOFTOKEN_ISSUER
    client_id: str = GOOFTOKEN_CLIENT_ID
    scopes: tuple[str, ...] = GOOFTOKEN_SCOPES
    timeout: float = DEFAULT_TIMEOUT_SECONDS


@dataclass
class DeviceAuthorization:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str = ""
    expires_in: int = 3600
    token_type: str = "Bearer"


@dataclass
class ProvisionedAccount:
    user_id: int
    email: str
    name: str
    tier_code: str
    tier_name: str


@dataclass
class ProvisionedKey:
    id: int
    name: str
    value: str = field(repr=False)
    reused: bool


@dataclass
class ProvisionResult:
    account: ProvisionedAccount
    gateway_base_url: str
    search_base_url: str
    api_key: ProvisionedKey


@dataclass
class GatewayModel:
    id: str
    base_model: str
    grade: float
    grade_suffix: str
    display_name: str
    owned_by: str
    capabilities: dict[str, Any]
    modalities: dict[str, Any]
    context_window: Optional[int]
    max_output_tokens: Optional[int]


@dataclass
class ModelGroup:
    base_model: str
    display_name: str
    owned_by: str
    grades: list[float]
    ids: dict[float, str]
    suffixes: dict[float, str]


@dataclass
class GatewayUsageTier:
    tier_code: str
    tier_name: str
    tier_rank: float
    five_hour_enabled: bool
    weekly_enabled: bool
    monthly_enabled: bool
    quota_5h_cny: float
    quota_weekly_cny: float
    weekly_used_cny: float
    quota_monthly_cny: float
    monthly_used_cny: float
    quota_remaining_cny: float
    quota_window_start: str
    quota_window_end: str
    weekly_window_start: str
    weekly_window_end: str
    expires_at: str


@dataclass
class GatewayUsage:
    mode: str
    valid: bool
    plan_name: str
    unit: str
    remaining: Optional[float]
    balance: Optional[float]
    reward_balance: Optional[float]
    available_balance: Optional[float]
    tier: Optional[GatewayUsageTier]
    key_quota: Optional[dict[str, Any]]
    today_cost_cny: Optional[float]
    total_cost_cny: Optional[float]
    observed_at: float


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    page_age: Optional[str]


@dataclass
class SearchResponse:
    query: str
    results: list[SearchResult]
    observed_at: float


def _is_dict(value: Any) -> bool:
    return isinstance(value, dict)


def _string(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value == value and abs(value) != float("inf"):
        return float(value)
    return None


def _integer(value: Any) -> int:
    number = _number(value)
    return int(number) if number is not None else 0


def _positive_int(value: Any, fallback: int) -> int:
    number = _number(value)
    return int(number) if number is not None and number > 0 else fallback


def _bool(value: Any) -> bool:
    return value is True


def _cny(value: Any) -> float:
    return _number(value) or 0.0


def _is_loopback(host: str) -> bool:
    value = host.lower().strip("[]")
    if value in ("localhost", "::1", "0:0:0:0:0:0:0:1"):
        return True
    parts = value.split(".")
    return len(parts) == 4 and parts[0] == "127" and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def _normalize_url(raw: Optional[str], default: str, field_name: str) -> str:
    text = (raw or "").strip() or default
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise GoofTokenError("CONFIG_INVALID", f"{field_name} must be an absolute http(s) URL")
    if parsed.scheme == "http" and not _is_loopback(parsed.hostname):
        raise GoofTokenError("CONFIG_INVALID", f"{field_name} may use http only for loopback hosts")
    return text.rstrip("/")


def resolve_oidc_config(
    issuer: Optional[str] = None,
    client_id: Optional[str] = None,
    timeout: Optional[float] = None,
) -> OidcConfig:
    resolved_issuer = _normalize_url(
        issuer if issuer is not None else os.environ.get("GOOFTOKEN_ISSUER"),
        GOOFTOKEN_ISSUER,
        "issuer",
    )
    resolved_client = (
        (client_id if client_id is not None else os.environ.get("GOOFTOKEN_CLIENT_ID"))
        or GOOFTOKEN_CLIENT_ID
    ).strip() or GOOFTOKEN_CLIENT_ID
    resolved_timeout = timeout if timeout is not None else DEFAULT_TIMEOUT_SECONDS
    if resolved_timeout <= 0:
        raise GoofTokenError("CONFIG_INVALID", "timeout must be positive")
    return OidcConfig(
        issuer=resolved_issuer,
        client_id=resolved_client,
        scopes=GOOFTOKEN_SCOPES,
        timeout=float(resolved_timeout),
    )


def normalize_base_url(base_url: Optional[str]) -> str:
    text = (base_url or "").strip() or os.environ.get("GOOFTOKEN_GATEWAY") or GOOFTOKEN_GATEWAY
    return _normalize_url(text, GOOFTOKEN_GATEWAY, "gateway")


def api_base_url(base_url: Optional[str]) -> str:
    base = normalize_base_url(base_url)
    return base if base.endswith("/v1") else f"{base}/v1"


def _request(
    method: str,
    url: str,
    *,
    headers: Optional[Mapping[str, str]] = None,
    data: Optional[bytes] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[int, Any, str]:
    request_headers = {"accept": "application/json", "user-agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with _urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            text = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        try:
            payload = json.loads(text) if text else None
        except Exception:
            payload = None
        return status, payload, text
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        code = "TIMEOUT" if isinstance(exc, TimeoutError) or "timed out" in str(reason).lower() else "NETWORK"
        raise GoofTokenError(code, f"GoofToken request failed: {reason}") from exc
    try:
        payload = json.loads(text) if text else None
    except Exception:
        payload = None
    return status, payload, text


def _oauth_parts(payload: Any) -> tuple[Optional[str], Optional[str]]:
    if not _is_dict(payload):
        return None, None
    return _string(payload.get("error")), _string(payload.get("error_description"))


def _form_post(
    url: str,
    form: Mapping[str, str],
    *,
    timeout: float,
    error_code: str,
    default_message: str,
) -> tuple[int, Any]:
    data = urllib.parse.urlencode(form).encode("utf-8")
    try:
        status, payload, _ = _request(
            "POST",
            url,
            headers={"content-type": "application/x-www-form-urlencoded"},
            data=data,
            timeout=timeout,
        )
    except GoofTokenError as exc:
        if exc.code in ("NETWORK", "TIMEOUT"):
            raise GoofTokenError(
                "OIDC_NETWORK" if exc.code == "NETWORK" else "OIDC_TIMEOUT",
                f"OIDC request failed: {exc.message}",
            ) from exc
        raise
    return status, payload


def _raise_oidc_http_error(status: int, payload: Any, default_message: str) -> None:
    error, description = _oauth_parts(payload)
    detail = ": ".join(part for part in (error, description) if part)
    message = f"{default_message} (HTTP {status}{f', {detail}' if detail else ''})"
    raise GoofTokenError("OIDC_FAILED", message, status=status, oauth_error=error)


def _token_from_payload(payload: Any) -> TokenSet:
    if not _is_dict(payload):
        raise GoofTokenError("OIDC_FAILED", "OIDC token endpoint returned a non-object response")
    access_token = _string(payload.get("access_token"))
    if not access_token:
        raise GoofTokenError("OIDC_FAILED", "OIDC token response is missing access_token")
    token_type = _string(payload.get("token_type")) or "Bearer"
    if token_type.lower() != "bearer":
        raise GoofTokenError("OIDC_FAILED", f"Unsupported OIDC token_type: {token_type}")
    return TokenSet(
        access_token=access_token,
        refresh_token=_string(payload.get("refresh_token")) or "",
        expires_in=_positive_int(payload.get("expires_in"), 3600),
        token_type=token_type,
    )


def _request_token(form: Mapping[str, str], config: OidcConfig) -> TokenSet:
    endpoint = f"{config.issuer}{TOKEN_PATH}"
    status, payload = _form_post(
        endpoint,
        form,
        timeout=config.timeout,
        error_code="OIDC_FAILED",
        default_message="OIDC token endpoint rejected the request",
    )
    if status < 200 or status >= 300:
        _raise_oidc_http_error(status, payload, "OIDC token endpoint rejected the request")
    return _token_from_payload(payload)


def start_device_authorization(config: Optional[OidcConfig] = None) -> DeviceAuthorization:
    cfg = config or resolve_oidc_config()
    endpoint = f"{cfg.issuer}{DEVICE_AUTHORIZATION_PATH}"
    status, payload = _form_post(
        endpoint,
        {"client_id": cfg.client_id, "scope": " ".join(cfg.scopes)},
        timeout=cfg.timeout,
        error_code="OIDC_FAILED",
        default_message="OIDC device authorization failed",
    )
    if status < 200 or status >= 300:
        _raise_oidc_http_error(status, payload, "OIDC device authorization failed")
    if not _is_dict(payload):
        raise GoofTokenError("OIDC_FAILED", "OIDC device authorization returned a non-object response")
    device_code = _string(payload.get("device_code"))
    user_code = _string(payload.get("user_code"))
    verification_uri = _string(payload.get("verification_uri"))
    if not device_code or not user_code or not verification_uri:
        raise GoofTokenError(
            "OIDC_FAILED",
            "OIDC device authorization response is missing device_code, user_code or verification_uri",
        )
    return DeviceAuthorization(
        device_code=device_code,
        user_code=user_code,
        verification_uri=verification_uri,
        verification_uri_complete=_string(payload.get("verification_uri_complete")) or verification_uri,
        expires_in=_positive_int(payload.get("expires_in"), DEFAULT_EXPIRES_IN_SECONDS),
        interval=_positive_int(payload.get("interval"), DEFAULT_INTERVAL_SECONDS),
    )


def poll_device_token(device_code: str, config: Optional[OidcConfig] = None) -> TokenSet:
    cfg = config or resolve_oidc_config()
    return _request_token(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
            "client_id": cfg.client_id,
        },
        cfg,
    )


def refresh_access_token(refresh_token: str, config: Optional[OidcConfig] = None) -> TokenSet:
    token = (refresh_token or "").strip()
    if not token:
        raise GoofTokenError("OIDC_FAILED", "No refresh token available")
    cfg = config or resolve_oidc_config()
    return _request_token(
        {"grant_type": "refresh_token", "refresh_token": token, "client_id": cfg.client_id},
        cfg,
    )


def revoke_token(
    token: str,
    *,
    token_type_hint: str = "refresh_token",
    config: Optional[OidcConfig] = None,
) -> bool:
    value = (token or "").strip()
    if not value:
        return False
    cfg = config or resolve_oidc_config()
    endpoint = f"{cfg.issuer}{REVOKE_PATH}"
    try:
        status, _, _ = _request(
            "POST",
            endpoint,
            headers={"content-type": "application/x-www-form-urlencoded"},
            data=urllib.parse.urlencode({"token": value, "token_type_hint": token_type_hint}).encode("utf-8"),
            timeout=cfg.timeout,
        )
        return 200 <= status < 300
    except GoofTokenError:
        return False


def provision_account(
    access_token: str,
    *,
    issuer: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 3,
) -> ProvisionResult:
    token = (access_token or "").strip()
    if not token:
        raise GoofTokenError("PROVISION_UNAUTHORIZED", "No OIDC access token available")
    base = _normalize_url(issuer, GOOFTOKEN_ISSUER, "issuer")
    endpoint = f"{base}{PROVISION_PATH}"
    headers = {
        "authorization": f"Bearer {token}",
        "content-type": "application/json",
    }
    response_status: Optional[int] = None
    payload: Any = None
    last_error: Optional[GoofTokenError] = None
    for attempt in range(max(1, attempts)):
        try:
            status, body, _ = _request("POST", endpoint, headers=headers, data=b"{}", timeout=timeout)
            response_status = status
            payload = body
            last_error = None
            break
        except GoofTokenError as exc:
            last_error = exc
            if attempt >= attempts - 1:
                break
            sleep(0.3 if attempt == 0 else 1.0)
    if response_status is None:
        raise GoofTokenError(
            "PROVISION_FAILED",
            f"Unable to reach the GoofToken account service: {last_error.message if last_error else 'unknown error'}",
        )

    status = response_status
    if status == 404:
        raise GoofTokenError(
            "PROVISION_UNAVAILABLE",
            "The GoofToken server does not expose the provisioning endpoint; use a manual API key instead.",
            status=404,
        )
    if status == 401:
        raise GoofTokenError("PROVISION_UNAUTHORIZED", "GoofToken login expired; sign in again.", status=401)
    if status == 429:
        raise GoofTokenError("PROVISION_FAILED", "Too many provisioning requests; try again later.", status=429)
    if status < 200 or status >= 300:
        message = None
        if _is_dict(payload):
            message = _string(payload.get("message")) or _string(payload.get("error"))
        raise GoofTokenError(
            "PROVISION_FAILED",
            message or f"GoofToken account service returned HTTP {status}",
            status=status,
        )
    if not _is_dict(payload) or _number(payload.get("code")) != 0 or not _is_dict(payload.get("data")):
        message = None
        if _is_dict(payload):
            message = _string(payload.get("message")) or _string(payload.get("error"))
        raise GoofTokenError(
            "PROVISION_FAILED",
            message or "GoofToken account service returned an unrecognized response",
        )

    data = payload["data"]
    account_raw = data.get("account") if _is_dict(data.get("account")) else {}
    gateway_raw = data.get("gateway") if _is_dict(data.get("gateway")) else {}
    search_raw = data.get("search") if _is_dict(data.get("search")) else {}
    key_raw = data.get("api_key") if _is_dict(data.get("api_key")) else {}
    key_value = _string(key_raw.get("value"))
    gateway_base_url = _string(gateway_raw.get("base_url"))
    if not key_value or not gateway_base_url:
        raise GoofTokenError(
            "PROVISION_FAILED",
            "GoofToken account service did not return an AI API key or gateway URL",
        )
    gateway_base_url = gateway_base_url.rstrip("/")
    search_base_url = (_string(search_raw.get("base_url")) or f"{gateway_base_url}/v1").rstrip("/")
    return ProvisionResult(
        account=ProvisionedAccount(
            user_id=_integer(account_raw.get("user_id")),
            email=_string(account_raw.get("email")) or "",
            name=_string(account_raw.get("name")) or "",
            tier_code=_string(account_raw.get("tier_code")) or "",
            tier_name=_string(account_raw.get("tier_name")) or "",
        ),
        gateway_base_url=gateway_base_url,
        search_base_url=search_base_url,
        api_key=ProvisionedKey(
            id=_integer(key_raw.get("id")),
            name=_string(key_raw.get("name")) or "hermes-gooftoken-plugin",
            value=key_value,
            reused=_bool(key_raw.get("reused")),
        ),
    )


def _parse_model(row: Any) -> Optional[GatewayModel]:
    if not _is_dict(row):
        return None
    model_id = _string(row.get("id")) or _string(row.get("slug"))
    if not model_id:
        return None
    capabilities = row.get("capabilities") if _is_dict(row.get("capabilities")) else {}
    modalities = row.get("modalities") if _is_dict(row.get("modalities")) else {}
    context_window = _positive_int(row.get("context_window"), 0) or _positive_int(row.get("context_length"), 0) or _positive_int(
        row.get("max_input_tokens"), 0
    )
    if not context_window and capabilities:
        context_window = _positive_int(capabilities.get("context_window"), 0) or _positive_int(
            capabilities.get("max_input_tokens"), 0
        )
    max_output = _positive_int(row.get("max_output_tokens"), 0)
    if not max_output and capabilities:
        max_output = _positive_int(capabilities.get("max_output_tokens"), 0)
    return GatewayModel(
        id=model_id,
        base_model=_string(row.get("base_model")) or _string(row.get("baseModel")) or model_id,
        grade=_number(row.get("grade")) or 0.0,
        grade_suffix=_string(row.get("grade_suffix")) or _string(row.get("gradeSuffix")) or "",
        display_name=_string(row.get("display_name")) or _string(row.get("displayName")) or model_id,
        owned_by=_string(row.get("owned_by")) or _string(row.get("vendor")) or "",
        capabilities=dict(capabilities or {}),
        modalities=dict(modalities or {}),
        context_window=context_window or None,
        max_output_tokens=max_output or None,
    )


def fetch_models(
    gateway_base_url: Optional[str],
    api_key: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[GatewayModel]:
    key = (api_key or "").strip()
    if not key:
        raise GoofTokenError("MODELS_FAILED", "No GoofToken API key available")
    url = f"{api_base_url(gateway_base_url)}/models"
    try:
        status, payload, _ = _request(
            "GET",
            url,
            headers={"authorization": f"Bearer {key}"},
            timeout=timeout,
        )
    except GoofTokenError as exc:
        raise GoofTokenError("MODELS_FAILED", f"Failed to read GoofToken model catalog: {exc.message}") from exc
    if status in (401, 403):
        raise GoofTokenError(
            "MODELS_FAILED",
            "The GoofToken API key cannot read the model catalog; sign in again or issue a new key.",
            status=status,
        )
    if status < 200 or status >= 300:
        raise GoofTokenError("MODELS_FAILED", f"Failed to read GoofToken model catalog (HTTP {status})", status=status)
    if not _is_dict(payload):
        raise GoofTokenError("MODELS_FAILED", "GoofToken model catalog returned an unrecognized response")
    rows = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    if not isinstance(rows, list):
        rows = []
    models: list[GatewayModel] = []
    seen: set[str] = set()
    for row in rows:
        model = _parse_model(row)
        if model is None or model.id in seen:
            continue
        seen.add(model.id)
        models.append(model)
    return models


def group_models(models: list[GatewayModel]) -> list[ModelGroup]:
    groups: dict[str, ModelGroup] = {}
    order: list[str] = []
    for model in models:
        group = groups.get(model.base_model)
        if group is None:
            group = ModelGroup(
                base_model=model.base_model,
                display_name=model.display_name,
                owned_by=model.owned_by,
                grades=[],
                ids={},
                suffixes={},
            )
            groups[model.base_model] = group
            order.append(model.base_model)
        if model.grade not in group.grades:
            group.grades.append(model.grade)
        group.ids[model.grade] = model.id
        group.suffixes[model.grade] = model.grade_suffix
    for group in groups.values():
        group.grades.sort()
    return [groups[key] for key in order]


def preferred_grade(group: ModelGroup) -> float:
    if 2 in group.grades:
        return 2
    positive = [grade for grade in group.grades if grade > 0]
    return positive[0] if positive else (group.grades[0] if group.grades else 0)


def _model_score(model: GatewayModel) -> int:
    model_id = model.id.lower()
    score = 0
    if "deepseek" in model_id:
        score += 40
    if model.grade == 2:
        score += 30
    elif model.grade == 3:
        score += 20
    if "flash" in model_id:
        score += 10
    return score


def pick_default_model(
    models: list[GatewayModel],
    selected_ids: list[str],
    preferred: str = "",
) -> Optional[str]:
    selected = set(selected_ids)
    if preferred and preferred in selected:
        return preferred
    candidates = [model for model in models if model.id in selected]
    if not candidates:
        return None
    candidates.sort(key=lambda model: (-_model_score(model), model.id))
    return candidates[0].id


def default_model_selection(models: list[GatewayModel], preferred: str = "") -> dict[str, Any]:
    groups = group_models(models)
    selected_ids: list[str] = []
    for group in groups:
        grade = preferred_grade(group)
        model_id = group.ids.get(grade)
        if model_id is None and group.ids:
            model_id = next(iter(group.ids.values()))
        if model_id:
            selected_ids.append(model_id)
    default_model = pick_default_model(models, selected_ids, preferred) or (selected_ids[0] if selected_ids else "")
    return {"ids": selected_ids, "default_model": default_model}


def catalog_ids_for_picker(models: list[GatewayModel], preferred: str = "") -> list[str]:
    selection = default_model_selection(models, preferred)
    chosen = selection["ids"]
    default_model = selection["default_model"]
    ordered: list[str] = []
    if default_model:
        ordered.append(default_model)
    for model_id in chosen:
        if model_id not in ordered:
            ordered.append(model_id)
    for model in models:
        if model.id not in ordered:
            ordered.append(model.id)
    return ordered


def model_option_label(group: ModelGroup) -> str:
    name = group.display_name.strip()
    return f"{name} · {group.base_model}" if name and name != group.base_model else group.base_model


def grade_label(grade: float, suffix: str) -> str:
    grade_text = str(int(grade)) if float(grade).is_integer() else str(grade)
    return f"档位 {grade_text}（{suffix}）" if suffix else f"档位 {grade_text}"


def _parse_usage_tier(value: Any) -> Optional[GatewayUsageTier]:
    if not _is_dict(value):
        return None
    return GatewayUsageTier(
        tier_code=_string(value.get("tier_code")) or "",
        tier_name=_string(value.get("tier_name")) or "",
        tier_rank=_number(value.get("tier_rank")) or 0.0,
        five_hour_enabled=_bool(value.get("five_hour_enabled")),
        weekly_enabled=_bool(value.get("weekly_enabled")),
        monthly_enabled=_bool(value.get("monthly_enabled")),
        quota_5h_cny=_cny(value.get("quota_5h_cny")),
        quota_weekly_cny=_cny(value.get("quota_weekly_cny")),
        weekly_used_cny=_cny(value.get("weekly_used_cny")),
        quota_monthly_cny=_cny(value.get("quota_monthly_cny")),
        monthly_used_cny=_cny(value.get("monthly_used_cny")),
        quota_remaining_cny=_cny(value.get("quota_remaining_cny")),
        quota_window_start=_string(value.get("quota_window_start")) or "",
        quota_window_end=_string(value.get("quota_window_end")) or "",
        weekly_window_start=_string(value.get("weekly_window_start")) or "",
        weekly_window_end=_string(value.get("weekly_window_end")) or "",
        expires_at=_string(value.get("expires_at")) or "",
    )


def _parse_key_quota(value: Any) -> Optional[dict[str, Any]]:
    if not _is_dict(value):
        return None
    return {
        "limit": _cny(value.get("limit")),
        "used": _cny(value.get("used")),
        "remaining": _cny(value.get("remaining")),
        "unit": _string(value.get("unit")) or "CNY",
    }


def _cost_of(value: Any) -> Optional[float]:
    if not _is_dict(value):
        return None
    cost = _number(value.get("actual_cost_cny"))
    return cost if cost is not None else _number(value.get("cost"))


def fetch_usage(
    gateway_base_url: Optional[str],
    api_key: str,
    *,
    timeout: float = 10.0,
) -> GatewayUsage:
    key = (api_key or "").strip()
    if not key:
        raise GoofTokenError("USAGE_FAILED", "No GoofToken API key available")
    url = f"{api_base_url(gateway_base_url)}/usage"
    try:
        status, payload, _ = _request(
            "GET",
            url,
            headers={"authorization": f"Bearer {key}"},
            timeout=timeout,
        )
    except GoofTokenError as exc:
        raise GoofTokenError("USAGE_FAILED", f"Failed to read GoofToken usage: {exc.message}") from exc
    if status in (401, 403):
        raise GoofTokenError(
            "USAGE_FAILED",
            "The GoofToken API key cannot read usage; sign in again or issue a new key.",
            status=status,
        )
    if status < 200 or status >= 300:
        raise GoofTokenError("USAGE_FAILED", f"Failed to read GoofToken usage (HTTP {status})", status=status)
    if not _is_dict(payload):
        raise GoofTokenError("USAGE_FAILED", "GoofToken usage endpoint returned an unrecognized response")
    usage_raw = payload.get("usage") if _is_dict(payload.get("usage")) else None
    balance = _number(payload.get("balance"))
    reward_balance = _number(payload.get("reward_balance"))
    available_balance = _number(payload.get("available_balance"))
    if available_balance is None and (balance is not None or reward_balance is not None):
        available_balance = (balance or 0.0) + (reward_balance or 0.0)
    return GatewayUsage(
        mode=_string(payload.get("mode")) or "unknown",
        valid=payload.get("isValid") is not False,
        plan_name=_string(payload.get("planName")) or "",
        unit=_string(payload.get("unit")) or "CNY",
        remaining=_number(payload.get("remaining")),
        balance=balance,
        reward_balance=reward_balance,
        available_balance=available_balance,
        tier=_parse_usage_tier(payload.get("tier")),
        key_quota=_parse_key_quota(payload.get("quota")),
        today_cost_cny=_cost_of(usage_raw.get("today")) if usage_raw else None,
        total_cost_cny=_cost_of(usage_raw.get("total")) if usage_raw else None,
        observed_at=time.time(),
    )


def _parse_datetime(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _used_percent(used: float, limit: float) -> Optional[float]:
    if limit <= 0:
        return None
    return round(min(100.0, max(0.0, used / limit * 100.0)), 1)


def usage_to_snapshot(
    usage: GatewayUsage,
    *,
    provider: str = "gooftoken",
    identity: Optional[str] = None,
) -> dict[str, Any]:
    tier = usage.tier
    plan = (tier.tier_name or tier.tier_code if tier else "") or usage.plan_name or usage.mode or None
    windows: list[dict[str, Any]] = []
    details: list[str] = []

    if not usage.valid:
        details.append("Key status: invalid")

    if tier is not None:
        if tier.weekly_enabled and tier.quota_weekly_cny > 0:
            windows.append(
                {
                    "label": "Weekly window",
                    "used_percent": _used_percent(tier.weekly_used_cny, tier.quota_weekly_cny),
                    "reset_at": _parse_datetime(tier.weekly_window_end),
                    "detail": f"¥{tier.weekly_used_cny:.2f} / ¥{tier.quota_weekly_cny:.2f}",
                }
            )
        if tier.monthly_enabled and tier.quota_monthly_cny > 0:
            windows.append(
                {
                    "label": "Monthly window",
                    "used_percent": _used_percent(tier.monthly_used_cny, tier.quota_monthly_cny),
                    "reset_at": _parse_datetime(tier.quota_window_end),
                    "detail": f"¥{tier.monthly_used_cny:.2f} / ¥{tier.quota_monthly_cny:.2f}",
                }
            )
        if tier.five_hour_enabled:
            details.append(f"5-hour remaining: ¥{tier.quota_5h_cny:.2f}")
        if tier.expires_at:
            details.append(f"Plan expires: {tier.expires_at}")

    if usage.available_balance is not None or usage.balance is not None or usage.reward_balance is not None:
        parts: list[str] = []
        if usage.available_balance is not None:
            parts.append(f"available ¥{usage.available_balance:.2f}")
        if usage.balance is not None:
            parts.append(f"wallet ¥{usage.balance:.2f}")
        if usage.reward_balance is not None:
            parts.append(f"reward ¥{usage.reward_balance:.2f}")
        details.append("Balance: " + ", ".join(parts))

    if usage.key_quota is not None:
        details.append(
            f"Key quota: ¥{usage.key_quota['used']:.2f} / ¥{usage.key_quota['limit']:.2f} "
            f"{usage.key_quota.get('unit') or usage.unit}"
        )
    if usage.today_cost_cny is not None:
        details.append(f"Today's spend: ¥{usage.today_cost_cny:.2f}")
    if usage.total_cost_cny is not None:
        details.append(f"Total spend: ¥{usage.total_cost_cny:.2f}")

    return {
        "provider": provider,
        "source": "gooftoken_gateway_usage",
        "title": "GoofToken usage",
        "plan": plan,
        "windows": windows,
        "details": details,
        "identity": identity,
    }


def format_usage_lines(usage: GatewayUsage) -> list[str]:
    tier = usage.tier
    title = (tier.tier_name or tier.tier_code if tier else "") or usage.plan_name or usage.mode
    lines = [f"GoofToken usage{f' · {title}' if title else ''}"]
    if not usage.valid:
        lines.append("Status: API key is currently invalid")
    if tier is not None:
        if tier.weekly_enabled:
            percent = _used_percent(tier.weekly_used_cny, tier.quota_weekly_cny)
            percent_text = f"{percent:.0f}%" if percent is not None else "—"
            lines.append(
                f"Weekly window: {percent_text} used (¥{tier.weekly_used_cny:.2f} / ¥{tier.quota_weekly_cny:.2f})"
                + (f" · resets {tier.weekly_window_end}" if tier.weekly_window_end else "")
            )
        if tier.monthly_enabled:
            percent = _used_percent(tier.monthly_used_cny, tier.quota_monthly_cny)
            percent_text = f"{percent:.0f}%" if percent is not None else "—"
            lines.append(
                f"Monthly window: {percent_text} used (¥{tier.monthly_used_cny:.2f} / ¥{tier.quota_monthly_cny:.2f})"
                + (f" · resets {tier.quota_window_end}" if tier.quota_window_end else "")
            )
        if tier.five_hour_enabled:
            lines.append(f"5-hour remaining: ¥{tier.quota_5h_cny:.2f}")
        if tier.expires_at:
            lines.append(f"Plan expires: {tier.expires_at}")
    if usage.available_balance is not None or usage.balance is not None or usage.reward_balance is not None:
        available = usage.available_balance
        parts = [f"available ¥{available:.2f}"] if available is not None else []
        if usage.balance is not None:
            parts.append(f"wallet ¥{usage.balance:.2f}")
        if usage.reward_balance is not None:
            parts.append(f"reward ¥{usage.reward_balance:.2f}")
        lines.append("Balance: " + ", ".join(parts))
    if usage.key_quota is not None:
        lines.append(f"Key quota: ¥{usage.key_quota['used']:.2f} / ¥{usage.key_quota['limit']:.2f}")
    if usage.today_cost_cny is not None or usage.total_cost_cny is not None:
        today = f"¥{usage.today_cost_cny:.2f}" if usage.today_cost_cny is not None else "—"
        total = f"¥{usage.total_cost_cny:.2f}" if usage.total_cost_cny is not None else "—"
        lines.append(f"Today's spend: {today} · Total spend: {total}")
    return lines


def parse_search_results(payload: Any) -> list[SearchResult]:
    if not _is_dict(payload) or not isinstance(payload.get("content"), list):
        raise GoofTokenError("SEARCH_FAILED", "GoofToken web search returned an unrecognized response")
    results: list[SearchResult] = []
    for block in payload["content"]:
        if not _is_dict(block) or block.get("type") != "web_search_tool_result":
            continue
        items = block.get("content")
        if not isinstance(items, list):
            continue
        for item in items:
            if not _is_dict(item) or item.get("type") != "web_search_result":
                continue
            url = _string(item.get("url"))
            title = _string(item.get("title"))
            if not url or not title:
                continue
            results.append(
                SearchResult(
                    title=title,
                    url=url,
                    snippet=_string(item.get("snippet")) or "",
                    page_age=_string(item.get("page_age")),
                )
            )
    return results


def search_web(
    gateway_base_url: Optional[str],
    api_key: str,
    query: str,
    *,
    limit: int = 5,
    timeout: float = SEARCH_TIMEOUT_SECONDS,
) -> SearchResponse:
    text = (query or "").strip()
    if not text:
        raise GoofTokenError("SEARCH_FAILED", "Search query must not be empty")
    key = (api_key or "").strip()
    if not key:
        raise GoofTokenError("SEARCH_FAILED", "No GoofToken API key available")
    clamped = min(max(int(limit), 1), 20)
    url = f"{api_base_url(gateway_base_url)}/messages"
    body = {
        "model": GOOFTOKEN_SEARCH_MODEL,
        "max_tokens": 4096,
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": f"Perform a web search for the query: {text}"}],
            }
        ],
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": clamped}],
        "thinking": {"type": "disabled"},
    }
    try:
        status, payload, _ = _request(
            "POST",
            url,
            headers={
                "authorization": f"Bearer {key}",
                "content-type": "application/json",
                "anthropic-version": "2023-06-01",
            },
            data=json.dumps(body).encode("utf-8"),
            timeout=timeout,
        )
    except GoofTokenError as exc:
        raise GoofTokenError("SEARCH_FAILED", f"GoofToken web search failed: {exc.message}") from exc
    if status < 200 or status >= 300:
        message = None
        if _is_dict(payload) and _is_dict(payload.get("error")):
            message = _string(payload["error"].get("message"))
        raise GoofTokenError(
            "SEARCH_FAILED",
            message or f"GoofToken web search failed (HTTP {status})",
            status=status,
        )
    results = parse_search_results(payload)
    return SearchResponse(query=text, results=results, observed_at=time.time())


def default_state_path() -> Path:
    explicit = os.environ.get("GOOFTOKEN_STATE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("HERMES_HOME", "").strip()
    base = Path(home).expanduser() if home else Path.home() / ".hermes"
    return base / "plugin-data" / "gooftoken" / "state.json"


class StateStore:
    """Atomic JSON state file with 0600 permissions; holds pending login only."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else default_state_path()

    def read(self) -> dict[str, Any]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": 1}
        except OSError as exc:
            raise GoofTokenError("STATE_IO", f"Failed to read state file: {self.path}") from exc
        if not text.strip():
            return {"version": 1}
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise GoofTokenError("STATE_CORRUPT", f"State file is not valid JSON: {self.path}") from exc
        if not isinstance(payload, dict):
            raise GoofTokenError("STATE_CORRUPT", "State file must be a JSON object")
        payload.setdefault("version", 1)
        return payload

    def write(self, state: Mapping[str, Any]) -> None:
        directory = self.path.parent
        temp_path = None
        try:
            created = not directory.exists()
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if created:
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
            fd, temp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=str(directory))
            temp_path = Path(temp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(dict(state), handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except OSError as exc:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            raise GoofTokenError("STATE_IO", f"Failed to write state file: {self.path}") from exc

    def clear_pending(self) -> None:
        try:
            state = self.read()
        except GoofTokenError:
            state = {"version": 1}
        state.pop("pending_login", None)
        self.write(state)
