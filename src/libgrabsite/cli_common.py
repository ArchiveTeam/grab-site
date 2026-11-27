import click

import libgrabsite


def print_version(ctx, param, value):
    if not value or ctx.resilient_parsing:
        return
    click.echo(libgrabsite.__version__)
    ctx.exit()
