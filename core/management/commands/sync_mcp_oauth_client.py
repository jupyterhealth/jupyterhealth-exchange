import os
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from core.services import mcp_oauth_client

_VARIABLES = list(mcp_oauth_client.Variable)


class Command(BaseCommand):
    help = (
        "Create or update the MCP server's OAuth client, the application named "
        f"{mcp_oauth_client.CLIENT_NAME!r}, from {', '.join(_VARIABLES[:-1])} and {_VARIABLES[-1]}. "
        "Safe to run again: a new secret replaces the old one, and the old one stops working."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            config = mcp_oauth_client.config_from_environ(os.environ)
            if isinstance(config, mcp_oauth_client.Missing):
                raise CommandError(str(config))
            outcome = mcp_oauth_client.sync(config)
        except mcp_oauth_client.ClientError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"{mcp_oauth_client.CLIENT_NAME}: {outcome}")
