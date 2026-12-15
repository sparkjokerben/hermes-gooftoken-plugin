"""GoofToken general plugin for Hermes Agent.

Registers the GoofToken web-search backend and the ``/gooftoken`` slash command
plus ``hermes gooftoken`` CLI tree. The model provider lives in the sibling
``model-providers/gooftoken`` plugin.
"""

from __future__ import annotations

import shlex
from typing import Any

from agent.web_search_provider import WebSearchProvider

from . import gooftoken_core as core
from . import gooftoken_hermes as bridge

_COMMAND_HELP = "\n".join(
    [
        "Usage: /gooftoken [status|login [--no-browser] [--wait]|poll|usage|models [--refresh]|logout|search <query>]",
        "  status   Show GoofToken login status and pending device code",
        "  login    Start device authorization (prints URL and code)",
        "  poll     Check one pending device authorization and store the API key",
        "  usage    Show subscription windows, balance and spend",
        "  models   List the GoofToken model catalog (--refresh bypasses the cache)",
        "  logout   Revoke the GoofToken grant and remove pooled credentials",
        "  search   Run one GoofToken web search",
    ]
)


class GoofTokenWebSearchProvider(WebSearchProvider):
    @property
    def name(self) -> str:
        return "gooftoken"

    @property
    def display_name(self) -> str:
        return "GoofToken Search"

    def is_available(self) -> bool:
        key, _base = bridge.resolve_search_credentials()
        return bool(key)

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return False

    def get_setup_schema(self) -> dict[str, Any]:
        return {
            "name": "GoofToken Search",
            "badge": "",
            "tag": "GoofToken",
            "env_vars": [
                {
                    "key": "GOOFTOKEN_API_KEY",
                    "prompt": "GoofToken API key (or run `hermes auth add gooftoken`)",
                    "url": core.GOOFTOKEN_ISSUER,
                }
            ],
        }

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        text = str(query or "").strip()
        if not text:
            return {"success": False, "error": "Search query is empty."}
        key, base = bridge.resolve_search_credentials()
        if not key:
            return {
                "success": False,
                "error": "GoofToken API key is not configured; run `hermes auth add gooftoken` or set GOOFTOKEN_API_KEY.",
            }
        try:
            response = core.search_web(base, key, text, limit=limit)
        except core.GoofTokenError as exc:
            return {"success": False, "error": exc.message}
        except Exception as exc:
            return {"success": False, "error": f"GoofToken search failed: {type(exc).__name__}"}
        web_results = [
            {
                "title": result.title,
                "url": result.url,
                "description": result.snippet,
                "position": index,
            }
            for index, result in enumerate(response.results, start=1)
        ]
        return {"success": True, "data": {"web": web_results}}


def _split_args(raw_args: str) -> list[str]:
    try:
        return shlex.split(raw_args or "")
    except ValueError:
        return (raw_args or "").split()


def _slash_login(args: list[str]) -> str:
    no_browser = "--no-browser" in args
    wait = "--wait" in args
    lines: list[str] = []
    try:
        if wait:
            bridge.device_login_blocking(no_browser=no_browser, print_fn=lines.append)
            return "\n".join(lines)
        login = bridge.begin_device_login()
        pending = {**(login.get("state") or {}), **login}
        lines.extend(bridge.challenge_lines(pending))
        lines.append("Run `/gooftoken poll` after approving.")
        return "\n".join(lines)
    except core.GoofTokenError as exc:
        lines.append(f"GoofToken login failed: {exc.message}")
        return "\n".join(lines)


def _command_handler(raw_args: str) -> str:
    tokens = _split_args(raw_args)
    sub = (tokens[0].lower() if tokens else "status")
    rest = tokens[1:]
    try:
        if sub in ("status",):
            return "\n".join(bridge.status_lines())
        if sub == "login":
            return _slash_login(rest)
        if sub == "poll":
            return bridge.poll_text()
        if sub == "usage":
            return bridge.usage_text()
        if sub == "models":
            return bridge.models_text(force="--refresh" in rest)
        if sub == "logout":
            count = bridge.logout(revoke=True)
            return f"Logged out of GoofToken ({count} credential(s) removed)."
        if sub == "search":
            query = " ".join(item for item in rest if not item.startswith("--")).strip()
            if not query:
                return "Usage: /gooftoken search <query>"
            return bridge.search_text(query)
        if sub in ("help", "--help", "-h"):
            return _COMMAND_HELP
        return _COMMAND_HELP
    except core.GoofTokenError as exc:
        return f"GoofToken error: {exc.message}"
    except Exception as exc:
        return f"GoofToken command failed: {type(exc).__name__}"


def _setup_cli(subparser: Any) -> None:
    subparsers = subparser.add_subparsers(dest="gooftoken_command")
    subparsers.add_parser("status", help="Show GoofToken login status")
    login = subparsers.add_parser("login", help="Sign in to GoofToken with the device-code flow")
    login.add_argument("--no-browser", action="store_true", help="Do not open a browser")
    login.add_argument("--no-wait", action="store_true", help="Only print the device code and URL")
    subparsers.add_parser("poll", help="Poll a pending GoofToken device login")
    subparsers.add_parser("logout", help="Revoke the GoofToken grant and remove pooled credentials")
    subparsers.add_parser("usage", help="Show GoofToken usage and balances")
    models = subparsers.add_parser("models", help="List the GoofToken model catalog")
    models.add_argument("--refresh", action="store_true", help="Bypass the model catalog cache")
    search = subparsers.add_parser("search", help="Run a GoofToken web search")
    search.add_argument("query", nargs="+", help="Search query")
    search.add_argument("--limit", type=int, default=5, help="Number of results (1-20)")


def _cli_handler(args: Any) -> int:
    sub = str(getattr(args, "gooftoken_command", None) or "status")
    try:
        if sub == "status":
            print("\n".join(bridge.status_lines()))
        elif sub == "login":
            if bool(getattr(args, "no_wait", False)):
                login = bridge.begin_device_login()
                pending = {**(login.get("state") or {}), **login}
                print("\n".join(bridge.challenge_lines(pending)))
            else:
                bridge.device_login_blocking(
                    no_browser=bool(getattr(args, "no_browser", False)),
                    print_fn=print,
                )
        elif sub == "poll":
            print(bridge.poll_text())
        elif sub == "logout":
            count = bridge.logout(revoke=True)
            print(f"Logged out of GoofToken ({count} credential(s) removed).")
        elif sub == "usage":
            print(bridge.usage_text())
        elif sub == "models":
            print(bridge.models_text(force=bool(getattr(args, "refresh", False))))
        elif sub == "search":
            query = " ".join(getattr(args, "query", []) or []).strip()
            if not query:
                print("Usage: hermes gooftoken search <query>")
                return 1
            print(bridge.search_text(query, int(getattr(args, "limit", 5) or 5)))
        else:
            print(_COMMAND_HELP)
        return 0
    except core.GoofTokenError as exc:
        print(f"GoofToken error: {exc.message}")
        return 1
    except Exception as exc:
        print(f"GoofToken command failed: {type(exc).__name__}")
        return 1


def register(ctx: Any) -> None:
    ctx.register_web_search_provider(GoofTokenWebSearchProvider())
    ctx.register_command(
        "gooftoken",
        handler=_command_handler,
        description="GoofToken login, usage, models and web search",
        args_hint="[status|login|poll|usage|models [--refresh]|logout|search <query>]",
    )
    ctx.register_cli_command(
        name="gooftoken",
        help="Manage GoofToken login, usage, models and web search",
        setup_fn=_setup_cli,
        handler_fn=_cli_handler,
    )
