# Copyright 2024 Max Planck Institute for Software Systems, and
# National University of Singapore
#
# Permission is hereby granted, free of charge, to any person obtaining
# a copy of this software and associated documentation files (the
# "Software"), to deal in the Software without restriction, including
# without limitation the rights to use, copy, modify, merge, publish,
# distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to
# the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
# IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
# CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
# TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
# SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

import logging

from typer import Option, Typer
from typing_extensions import Annotated

from simbricks.cli.commands import (
    admin,
    audit,
    instantiations,
    namespaces,
    org,
    rg,
    runners,
    runs,
    simulations,
    systems,
    user,
)
from simbricks.cli.settings import cli_settings
from simbricks.cli.utils import async_cli
from simbricks.telemetry.base import setup_telemetry

app = Typer(pretty_exceptions_show_locals=False)
app.add_typer(namespaces.app, name="ns")
app.add_typer(runs.app, name="runs")
app.add_typer(audit.app, name="audit")
app.add_typer(admin.app, name="admin")
app.add_typer(org.app, name="org")
app.add_typer(systems.app, name="systems")
app.add_typer(simulations.app, name="sims")
app.add_typer(instantiations.app, name="insts")
app.add_typer(runners.app, name="runners")
app.add_typer(rg.app, name="rg")
app.add_typer(user.app, name="user")


@app.callback()
@async_cli()
async def amain(
    ns: Annotated[
        str | None, Option(help="Namespace to operate in.")
    ] = cli_settings().client.namespace,
    disable_telemetry: Annotated[
        bool, Option(help="Disable Telemetry.")
    ] = cli_settings().telemetry.disabled,
    log_level: Annotated[str, Option(help="Log level, e.g. INFO.")] = cli_settings().log_level,
):
    logging.basicConfig(
        level=log_level.upper(),
        format="%(asctime)s - cli - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    settings = cli_settings()
    settings.client.namespace = ns
    settings.telemetry.disabled = disable_telemetry
    settings.telemetry.service_name = "simb-python-cli"
    setup_telemetry(settings.telemetry)


def main():
    app()


if __name__ == "__main__":
    main()
