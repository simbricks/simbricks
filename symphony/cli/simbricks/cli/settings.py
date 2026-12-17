from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from simbricks.client import (
    NSClient,
    ResourceGroupClient,
    RunnerClient,
    SimBricksClient,
)
from simbricks.client import (
    ns_client as client_ns_client,
)
from simbricks.client import (
    rg_client as client_rg_client,
)
from simbricks.client import (
    runner_client as client_runner_client,
)
from simbricks.client import (
    simb_client as client_simb_client,
)
from simbricks.client.settings import ClientSettings, client_settings
from simbricks.telemetry.config import TelemetryConfig


class CliSettings(BaseSettings):
    # Alias to the simbricks.client package's own settings singleton, not a separate instance
    client: ClientSettings = Field(default_factory=client_settings)
    telemetry: TelemetryConfig = TelemetryConfig()

    log_level: str = "WARNING"

    model_config = SettingsConfigDict(
        env_prefix="",
        env_nested_delimiter="_",
        env_file="simbricks-cli.env",
        env_file_encoding="utf-8",
    )


@lru_cache
def cli_settings() -> CliSettings:
    return CliSettings()


async def ns_client() -> NSClient:
    base_url = cli_settings().client.base_url
    ns_path = cli_settings().client.namespace
    client = await client_ns_client(base_url, ns_path)
    return client


async def runner_client(runner_id: str) -> RunnerClient:
    namespace_client = await ns_client()
    client = await client_runner_client(runner_id, namespace_client)
    return client


async def rg_client() -> ResourceGroupClient:
    namespace_client = await ns_client()
    client = await client_rg_client(namespace_client)
    return client


async def simb_client() -> SimBricksClient:
    namespace_client = await ns_client()
    client = await client_simb_client(namespace_client)
    return client
