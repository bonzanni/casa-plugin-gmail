"""The synthetic configuration the library's own tests run against.

No plugin's configuration is ever imported by the library or its tests;
every name here is made up.
"""
from __future__ import annotations

from ..config import McpConfig, PluginConfig, ToolNames


def _identity(credentials) -> str:
    """Whose grant: the address Google's OpenID userinfo verifies for it. The
    module is looked up when the call is made, as a plugin whose identity is
    its own client does."""
    from .. import userinfo
    return userinfo.account_email(credentials)


EXAMPLE_TOOLS = ToolNames(
    setup="setup_example",
    collect="example_auth_collect",
    erase="erase_example",
    erase_data="erase_example_data",
)

EXAMPLE_MCP = McpConfig(
    url="https://mcp.example.com/mcp/v1",
    server_name="Example Items",
    maybe_done_tools=frozenset({"create_item", "delete_item"}),
    check_suffix="Nothing confirms whether the change was made: read the item before trying again.",
    unconfirmed_text=("Google may have made the change, but its answer could not be read; "
                      "read the item before trying again."),
)

EXAMPLE_CONFIG = PluginConfig(
    product="Example",
    slug="example",
    env_prefix="EXAMPLE",
    scopes=(
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/example",
    ),
    identity=_identity,
    tools=EXAMPLE_TOOLS,
    mcp=EXAMPLE_MCP,
)
