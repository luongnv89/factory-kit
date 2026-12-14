"""Exercise the scripts printed by factorykit completion (#186)."""

import argparse
import contextlib
import io
import shlex
import shutil
import subprocess
import unittest

from factory_kit.cli.commands import completion
from factory_kit.cli.main import build_parser, main


def script(shell):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = main(["completion", shell])
    if code:
        raise AssertionError(f"completion {shell} exited {code}")
    return output.getvalue()


def children(parser):
    return {name: child for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
            for name, child in action.choices.items()}


def bash_complete(source, *words):
    driver = f"""
COMP_WORDS=(factorykit {shlex.join(words)})
COMP_CWORD={len(words)}
_factorykit
for reply in "${{COMPREPLY[@]}}"; do printf '%s\\n' "$reply"; done
"""
    return subprocess.run(["bash", "--norc"], input=source + "\n" + driver,
                          capture_output=True, text=True, check=True).stdout.splitlines()


class Completion(unittest.TestCase):
    def test_all_scripts_include_every_subcommand(self):
        root = build_parser()
        commands = children(root)
        self.assertTrue({"run", "setup", "completion"} <= commands.keys())
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                output = script(shell)
                pending = [root]
                while pending:
                    for name, sub in children(pending.pop()).items():
                        self.assertRegex(output, rf"\b{name}\b")
                        pending.append(sub)
                for name in completion.SHELLS:
                    self.assertIn(name, output)

    def test_bash_syntax_and_context_at_every_level(self):
        source = script("bash")
        subprocess.run(["bash", "-n"], input=source, text=True, check=True)
        pending = [((), build_parser())]
        while pending:
            path, parser = pending.pop()
            with self.subTest(path=path):
                commands = children(parser)
                expected = completion.SHELLS if path == ("completion",) else commands
                self.assertCountEqual(bash_complete(source, *path, ""), expected)
                pending.extend(((*path, name), sub) for name, sub in commands.items())

    def test_bash_prefix_and_global_options(self):
        source = script("bash")
        self.assertEqual(bash_complete(source, "--profile", "setup", "run",
                                       "--json", "tr"), ["triage-confirm"])
        self.assertEqual(bash_complete(source, "setup", "--repo", "run", "pl"),
                         ["plan"])
        self.assertEqual(bash_complete(source, "--profile", ""), [])
        self.assertEqual(bash_complete(source, "completion", "z"), ["zsh"])

    def test_recursive_registration_and_literal_candidates(self):
        parser = build_parser()
        leaf = children(children(parser)["run"])["watch"]
        name = "it's-$(echo wrong)"
        leaf.add_subparsers().add_parser(name)
        source = completion.generate(parser, "bash")
        self.assertEqual(bash_complete(source, "run", "watch", ""), [name])

    def test_other_shells_when_available(self):
        if shutil.which("zsh"):
            driver = """
words=(factorykit --profile run setup '')
CURRENT=5
_factorykit
"""
            proc = subprocess.run(
                ["zsh", "-f"], text=True, capture_output=True, check=True,
                input="compdef() { :; }; compadd() { shift; print -l -- \"$@\"; }\n"
                + script("zsh") + driver)
            self.assertCountEqual(proc.stdout.splitlines(),
                                  children(children(build_parser())["setup"]))
        if shutil.which("fish"):
            proc = subprocess.run(
                ["fish", "--no-config"], text=True, capture_output=True, check=True,
                input=script("fish") + "\ncomplete -C 'factorykit run '\n")
            self.assertCountEqual(proc.stdout.splitlines(),
                                  children(children(build_parser())["run"]))
