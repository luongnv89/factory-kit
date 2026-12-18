"""``factorykit serve`` (issues #214, #215 and #216).

A loopback-only dashboard, read-only unless explicitly interactive, over
the same local observation as
:mod:`factory_kit.cli.commands.status`, its safe task-board projection
and a shallow redacted snapshot of the selected repository's local git
state. Only interactive thread requests use the operator driver. The server of
:mod:`factory_kit.cli.dashboard` binds ``127.0.0.1`` only; ``--port``
picks the port (0, the default, a free one). There is no host option.

Every new server mints a fresh access code and writes it to a
``tempfile.NamedTemporaryFile`` (mode 0600) whose path is printed next
to the URL. Ctrl+C and SIGTERM both exit 130 through the shared table
and delete the code file. The startup observation is the usual one: a
refusal maps through :func:`factory_kit.cli.commands._refusal.refused`
exactly like ``factorykit status``; once serving, every authorized
status or tasks request observes afresh and every authorized git
request takes a fresh local snapshot.
"""

import argparse
import signal
import tempfile
from contextlib import nullcontext
from functools import partial

from ..exitcodes import ExitCode, UnableError
from ..options import Options
from ._refusal import refused

__all__ = ["cmd_serve", "register"]


def _port(text: str) -> int:
    """An argparse type: a TCP port number, 0 (a free one) to 65535."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r}") from None
    if not 0 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r} (0-65535)")
    return value


def register(
    subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
    parent: argparse.ArgumentParser,
) -> None:
    """Mount ``serve`` on the root parser (a :data:`COMMANDS` hook of
    :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "serve",
        parents=[parent],
        help="serve the read-only flow dashboard on loopback",
        description="Serve the read-only flow dashboard on 127.0.0.1 "
        "with a per-server access code. Ctrl+C stops it.",
    )
    parser.add_argument(
        "--port",
        type=_port,
        default=0,
        help="port to listen on (0: a free one; default)",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="enable private chat and controls as the verified GitHub operator",
    )
    parser.set_defaults(func=cmd_serve)


def cmd_serve(args: argparse.Namespace, opts: Options) -> int:
    """Serve the dashboard until interrupted; 130 on Ctrl+C/SIGTERM."""
    from factory_kit.run import cli as run_cli

    from .. import dashboard, dashboard_session
    from ..tasks import task_view

    ns = argparse.Namespace(
        repo=opts.repo,
        state_dir=opts.state_dir,
        state_dir_source=opts.sources.get("state_dir"),
        profile=opts.profile,
        board=None,
    )

    def observe(*, projection=None) -> dict:
        return run_cli.observe_status(ns, projection=projection)

    try:
        observe()
    except run_cli.Refusal as exc:
        return refused(exc, opts)

    chat = None
    if getattr(args, "interactive", False):
        from ..dashboard_chat import DashboardChat

        chat = DashboardChat(ns)
    singleton = (
        dashboard_session.session(opts.repo, opts.state_dir)
        if args.port == 0 and not chat
        else nullcontext(None)
    )
    with singleton as lease:
        if lease is not None and not lease.owner:
            print(f"http://127.0.0.1:{lease.port}/", flush=True)
            print(f"Access code file: {lease.key_file}", flush=True)
            print(
                "Already running; reusing the dashboard for this repository and state.",
                flush=True,
            )
            print(
                "Stop the owning dashboard with Ctrl+C, then re-run "
                "this command to reopen it.",
                flush=True,
            )
            return ExitCode.OK

        code = dashboard.new_access_code()
        try:
            server = dashboard.make_server(
                args.port,
                code,
                observe,
                repo=opts.repo,
                tasks=lambda: observe(
                    projection=partial(task_view, reference=chat.reference)
                    if chat
                    else task_view
                ),
                chat=chat,
            )
        except OSError as exc:
            raise UnableError(
                f"cannot bind 127.0.0.1:{args.port}: {exc.strerror or exc}",
                hint="pass --port 0 for a free port",
            ) from exc

        def _interrupted(signum: int, frame: object) -> None:
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGTERM, _interrupted)
        try:
            with (
                server,
                tempfile.NamedTemporaryFile(
                    mode="w", prefix="factorykit-", suffix=".txt"
                ) as key,
            ):
                key.write(code)
                key.flush()
                if lease is not None:
                    lease.publish(server.server_port, key.name)
                print(f"http://127.0.0.1:{server.server_port}/", flush=True)
                print(f"Access code file: {key.name}", flush=True)
                print("Stop with Ctrl+C; re-run this command to reopen.", flush=True)
                server.serve_forever()
        finally:
            signal.signal(signal.SIGTERM, previous)
    return ExitCode.OK
