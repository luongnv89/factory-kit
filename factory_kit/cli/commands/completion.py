"""Generate standalone completion scripts from the mounted CLI (#186)."""

import argparse
import shlex
from collections.abc import Iterator

from ..options import Options

SHELLS = ("bash", "zsh", "fish")


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    parser = subparsers.add_parser(
        "completion", parents=[parent], help="print a shell completion script",
        epilog="Source the output in your shell (after compinit for zsh).")
    parser.add_argument("shell", choices=SHELLS)
    parser.set_defaults(func=cmd_completion)


def cmd_completion(args: argparse.Namespace, opts: Options) -> int:
    from ..main import build_parser

    print(generate(build_parser(), args.shell))
    return 0


def _levels(parser: argparse.ArgumentParser, path: str = ""
            ) -> Iterator[tuple[str, list[str]]]:
    """Each command path and its immediate children, including aliases."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            yield path, list(action.choices)
            for name, child in action.choices.items():
                yield from _levels(child, f"{path} {name}".strip())
        elif action.dest == "shell" and action.choices:
            yield path, list(action.choices)


def _fish_quote(word: str) -> str:
    return "'" + word.replace("\\", "\\\\").replace("'", "\\'") + "'"


def generate(parser: argparse.ArgumentParser, shell: str) -> str:
    # Global options may precede or separate command words. A value such
    # as "--profile run" must not select the run subtree.
    flags = [flag for action in parser._actions if action.nargs is None
             for flag in action.option_strings]
    levels = _levels(parser)
    if shell == "fish":
        rows = []
        for path, names in levels:
            words = " ".join(map(_fish_quote, names))
            rows.append(f"    if test \"$ctx\" = {_fish_quote(path)}\n"
                        f"        printf '%s\\n' {words}\n    end")
        return _FISH.replace("@flags@", " ".join(map(_fish_quote, flags))).replace(
            "@rows@", "\n".join(rows))

    rows = [f"        {shlex.quote(path)}) candidates=({shlex.join(names)}) ;;"
            for path, names in levels]
    patterns = "|".join(map(shlex.quote, flags))
    value_case = f"{patterns}) pending=1 ;;" if flags else ""
    body = _CONTEXT.replace("@value_case@", value_case).replace("@rows@", "\n".join(rows))
    return (_BASH if shell == "bash" else _ZSH).replace("@body@", body)


_CONTEXT = """    local word ctx='' pending=0
    local -a candidates
    for word in "${prior[@]}"; do
        if (( pending )); then
            [[ $word == '=' ]] || pending=0
            continue
        fi
        case "$word" in
            @value_case@
            -*) ;;
            *) ctx="${ctx:+$ctx }$word" ;;
        esac
    done
    (( pending )) && return 0
    case "$ctx" in
@rows@
        *) return 0 ;;
    esac"""

_BASH = """_factorykit() {
    COMPREPLY=()
    local -a prior=("${COMP_WORDS[@]:1:COMP_CWORD-1}")
@body@
    for word in "${candidates[@]}"; do
        if [[ $word == "${COMP_WORDS[COMP_CWORD]}"* ]]; then
            COMPREPLY+=("$word")
        fi
    done
}
complete -F _factorykit factorykit"""

_ZSH = """_factorykit() {
    local -a prior=("${(@)words[2,CURRENT-1]}")
@body@
    compadd -- "${candidates[@]}"
}
compdef _factorykit factorykit"""

_FISH = r"""function __factorykit
    set -l prior (commandline -opc)
    set -l ctx ''
    set -l pending 0
    for word in $prior[2..-1]
        if test $pending = 1
            set pending 0
        else if contains -- "$word" @flags@
            set pending 1
        else if not string match -q -- '-*' "$word"
            set ctx (string join ' ' -- $ctx "$word" | string trim)
        end
    end
    test $pending = 0; or return
@rows@
end
complete -c factorykit -f -a '(__factorykit)'"""
