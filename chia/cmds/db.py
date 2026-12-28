from __future__ import annotations

from pathlib import Path

import click

from chia.cmds.cmd_classes import ChiaCliContext
from chia.cmds.db_backup_func import db_backup_func
from chia.cmds.db_rollback_func import db_rollback_func
from chia.cmds.db_upgrade_func import db_upgrade_func
from chia.cmds.db_validate_func import db_validate_func


@click.group("db", help="Manage the blockchain database")
def db_cmd() -> None:
    pass


@db_cmd.command("upgrade", help="upgrade a v1 database to v2")
@click.option("--input", "in_db_path", default=None, type=click.Path(), help="specify input database file")
@click.option("--output", "out_db_path", default=None, type=click.Path(), help="specify output database file")
@click.option(
    "--no-update-config",
    default=False,
    is_flag=True,
    help="don't update config file to point to new database. When specifying a "
    "custom output file, the config will not be updated regardless",
)
@click.option(
    "--force",
    default=False,
    is_flag=True,
    help="force conversion despite warnings",
)
@click.pass_context
def db_upgrade_cmd(
    ctx: click.Context,
    in_db_path: str | None,
    out_db_path: str | None,
    no_update_config: bool,
    force: bool,
) -> None:
    try:
        db_upgrade_func(
            ChiaCliContext.set_default(ctx).root_path,
            None if in_db_path is None else Path(in_db_path),
            None if out_db_path is None else Path(out_db_path),
            no_update_config=no_update_config,
            force=force,
        )
    except RuntimeError as e:
        print(f"FAILED: {e}")


@db_cmd.command("validate", help="validate the (v2) blockchain database. Does not verify proofs")
@click.option("--db", "in_db_path", default=None, type=click.Path(), help="Specifies which database file to validate")
@click.option(
    "--validate-blocks",
    default=False,
    is_flag=True,
    help="validate consistency of properties of the encoded blocks and block records",
)
@click.pass_context
def db_validate_cmd(ctx: click.Context, in_db_path: str | None, validate_blocks: bool) -> None:
    try:
        db_validate_func(
            ChiaCliContext.set_default(ctx).root_path,
            None if in_db_path is None else Path(in_db_path),
            validate_blocks=validate_blocks,
        )
    except RuntimeError as e:
        print(f"FAILED: {e}")


@db_cmd.command("backup", help="backup the blockchain database using VACUUM INTO command")
@click.option("--backup_file", "db_backup_file", default=None, type=click.Path(), help="Specifies the backup file")
@click.option("--no_indexes", default=False, is_flag=True, help="Create backup without indexes")
@click.pass_context
def db_backup_cmd(ctx: click.Context, db_backup_file: str | None, no_indexes: bool) -> None:
    try:
        db_backup_func(
            ChiaCliContext.set_default(ctx).root_path,
            None if db_backup_file is None else Path(db_backup_file),
            no_indexes=no_indexes,
        )
    except RuntimeError as e:
        print(f"FAILED: {e}")


@db_cmd.command(
    "rollback",
    help="remove the most recent BLOCKS_BACK blocks (default: 300) from the (v2) blockchain database",
)
@click.argument("blocks_back", type=click.IntRange(min=1), default=300)
@click.option(
    "--db",
    "in_db_path",
    default=None,
    type=click.Path(),
    help="Specifies which database file to roll back. No full node may be using it",
)
@click.option("-y", "--yes", default=False, is_flag=True, help="don't ask for confirmation")
@click.pass_context
def db_rollback_cmd(ctx: click.Context, blocks_back: int, in_db_path: str | None, yes: bool) -> None:
    if not yes:
        click.confirm(f"Remove the most recent {blocks_back} blocks? They will have to be synced again", abort=True)
    try:
        db_rollback_func(
            ChiaCliContext.set_default(ctx).root_path,
            None if in_db_path is None else Path(in_db_path),
            blocks_back=blocks_back,
        )
    except RuntimeError as e:
        raise click.ClickException(f"rollback failed: {e}")
