#!/usr/bin/env python3
"""Remote port — the seam between the publication broker and the remote
authority (issue #10 / Task 2.5, PRD §5.2, §6.4).

The scoped credential lives *only* behind this port. Workers, tests and
descendant processes never see it: they submit intent requests to
:class:`factory_kit.publication.intents.PublicationBroker`, which
re-checks authorization on every effect and is the sole caller of this
port. That is the boundary the spike proved
(``tools/probes/fenced_effects.py``) and this task promotes into durable
serialized intents — prompts, worktrees and branch protection are never
the effect boundary.

Two implementations ship:

- :class:`GhCliRemote` — the production seam: thin argv mapping onto the
  scoped ``gh``/``git`` credential. Deliberately not exercised live in
  unit tests (no GitHub on the test host); the command shape is asserted.
- :class:`ScriptedRemote` — the deterministic fixture port: in-memory
  branches/pulls plus injectable faults (crash-after-create, ambiguous
  reads, identity drift) so the crash/ambiguity criteria test honestly.

Issue #103 adds the kit's first issue writes, both for triage and both
narrow by construction: :meth:`RemotePort.upsert_issue_comment` edits the
kit's own marked comment in place or creates it once (#82's plan
comment reuses it), and :meth:`RemotePort.write_triage_labels` adds or
removes configured triage labels only and refuses the opt-in label —
triage recommends, it can never opt an issue in (#68).

Issue #91 adds one read that is not bound to the managed repository:
:meth:`RemotePort.read_file_at` returns a file's bytes at a pinned
commit of an explicitly named repository — how ``factory-setup`` fetches
a ``flow.extends`` base flow. It writes nothing.

Issue #144 gives :class:`GhCliRemote` a publication-token seam: built
with ``publication_login`` and ``token_ref`` (the manifest's
``publication`` group), every call runs under that credential alone and
fails closed — no ambient fallback — when it cannot be resolved or
authenticates as anyone but the declared login.

Issue #156 extends that seam. :meth:`GhCliRemote.push_ref` is the
identity-checked push the GitHub Pages preview publishes through, and a
``<slug>[bot]`` login — a GitHub App installation token — resolves
through GraphQL ``viewer`` instead of ``gh api user``, which an
installation token cannot call. The path is chosen from the declared
login's shape, never by falling back after an error.
"""

from __future__ import annotations

import base64
import binascii
import json as _json
import os
import re
import subprocess
import tempfile
import urllib.parse

from factory_kit.config.schema import is_app_login
from factory_kit.triage.questions import OPT_IN_LABEL

from .credentials import SecretUnavailable, resolve_secret_ref

__all__ = [
    "RemoteError",
    "RemoteAmbiguity",
    "RemoteIdentityError",
    "LabelRefused",
    "RemotePort",
    "GhCliRemote",
    "ScriptedRemote",
    "check_comment_marker",
    "check_triage_labels",
]


class RemoteError(Exception):
    """The remote refused or failed the operation (a clean answer).

    ``retry_after`` carries upstream retry guidance in seconds when the
    remote supplied it (``Retry-After`` / rate-limit reset hints); the
    reconciler's bounded backoff honors it — including values beyond the
    nominal 5-minute cap, which upstream guidance overrides (Task 2.8
    A5, §5.1). ``None`` means no guidance was given.
    """

    def __init__(self, message="", retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class RemoteAmbiguity(RemoteError):
    """The remote call's outcome is *uncertain* — the effect may have
    landed (crash-after-create, timed-out response). An ambiguous
    outcome must be reconciled by identity, never retried blindly (A5).
    """


class RemoteIdentityError(RemoteError):
    """The publication credential is unavailable, does not authenticate
    as the declared login, or could not be verified to (#156). Nothing
    was written: the caller waits for the operator to fix the
    credential, and never retries under another identity."""


class LabelRefused(ValueError):
    """A label write the port will not send: the opt-in label, or a
    label outside the configured triage set. A caller defect, never a
    remote answer — so not a :class:`RemoteError`."""


#: A comment marker: one hidden HTML comment of plain characters.
_MARKER_RE = re.compile(r"^<!-- [A-Za-z0-9:._ -]{1,80} -->$")


def check_comment_marker(marker, body):
    """Refuse a marker that is not a plain hidden HTML comment, or a body
    whose first line is not that marker."""
    if not isinstance(marker, str) or not _MARKER_RE.match(marker):
        raise ValueError("comment marker must be a plain hidden "
                         "HTML comment")
    if not isinstance(body, str) or body.split("\n", 1)[0] != marker:
        raise ValueError("comment body must start with its marker line")


def check_triage_labels(add, remove, allowed, *, opt_in=OPT_IN_LABEL):
    """Validate a triage label write; returns ``(add, remove)`` as
    lists. Every label must be a configured triage label (``allowed``,
    compared case-insensitively as GitHub does), and none may be the
    opt-in label — whatever ``allowed`` says. Raises
    :class:`LabelRefused`."""
    allowed_keys = {str(a).strip().casefold() for a in allowed or ()
                    if isinstance(a, str) and a.strip()}
    blocked = str(opt_in or "").strip().casefold()
    out = []
    for group in (add, remove):
        labels = [group] if isinstance(group, str) else list(group or ())
        for label in labels:
            if not isinstance(label, str) or not label.strip():
                raise LabelRefused("label must be a non-empty name")
            key = label.strip().casefold()
            if key == blocked:
                raise LabelRefused(
                    "the opt-in label is never a triage label write")
            if key not in allowed_keys:
                raise LabelRefused(
                    "only configured triage labels may be written")
        out.append(labels)
    return out[0], out[1]


def _check_claim_label(label):
    """Refuse a claim label write that is no label name, or that names
    the opt-in label (:class:`LabelRefused`)."""
    if not isinstance(label, str) or not label.strip():
        raise LabelRefused("label must be a non-empty name")
    if label.strip().casefold() == OPT_IN_LABEL.casefold():
        raise LabelRefused("the opt-in label is never a claim label write")


def _label_list(labels):
    """Label names from an issue's ``labels`` field (``{"name": …}``
    rows or plain names); a :class:`RemoteError` when it is not one."""
    if not isinstance(labels, list):
        raise RemoteError("issue labels unreadable")
    names = []
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else label
        if not isinstance(name, str):
            raise RemoteError("issue labels unreadable")
        names.append(name)
    return names


def _first_line(body):
    """A comment's first line, tolerant of the CRLF a web-UI edit leaves
    behind, so an edited kit comment is still found by its marker."""
    return str(body or "").split("\n", 1)[0].rstrip("\r").strip()


def _own_marked(rows, marker, login, comment_id=None):
    """The kit's own comment carrying ``marker`` as its first line:
    authored by ``login`` (anyone can paste a marker), preferring the
    stored ``comment_id``, else the oldest. ``None`` when there is
    none."""
    own = [r for r in rows
           if login and r.get("author") == login
           and _first_line(r.get("body")) == marker]
    if not own:
        return None
    if comment_id is not None:
        for row in own:
            if str(row.get("id")) == str(comment_id):
                return row
    return min(own, key=lambda r: int(r["id"]) if str(r["id"]).isdigit()
               else 0)


class RemotePort:
    """The remote authority contract the broker consumes.

    ``identity`` carries the bound work identity — ``intent_id``,
    ``work_key``, ``authority_key``, ``generation``, ``actor_ref`` — and
    is recorded with every remote effect so read-back binds the remote
    result to the same identity (A1).
    """

    def repository_identity(self) -> dict:
        """The remote's own view of the repository it serves —
        ``{"repo_id", "full_name"}``. Read-back compares it to the
        intent's authority; an uncertain identity parks (A5)."""
        raise NotImplementedError

    def publish_branch(self, branch, sha, identity) -> dict:
        """Publish ``sha`` to ``branch``; return the applied ref info."""
        raise NotImplementedError

    def open_pr(self, head, base, title, identity) -> dict:
        """Open a pull request; return ``{"number", "url", ...}``."""
        raise NotImplementedError

    def read_branch(self, branch):
        """Authoritative read-back: the branch's current SHA or None."""
        raise NotImplementedError

    def find_pull_requests(self, *, head=None, identity=None) -> list:
        """Authoritative read-back: PRs matching the intent's head
        branch (and work identity where the remote records it)."""
        raise NotImplementedError

    def read_pr(self, number):
        """Authoritative current-revision read (Task 2.6 / F04):
        ``{"number", "url", "title", "body", "state", "draft", "head",
        "head_branch", "base"}`` for PR ``number``, or ``None`` when it
        does not exist. ``head`` is the head *SHA* — the revision
        verification binds evidence to. ``title``/``body`` (#246) are
        the PR's title and body as the remote records them — the body
        is the durable review record the repository's squash-merge
        settings (``squash_merge_commit_title=PR_TITLE``,
        ``squash_merge_commit_message=PR_BODY``) carry into the merge
        commit for hand and kit-driven merges alike. Merge-guard
        fields (Task 3.3 / F12): ``mergeable``, ``merge_state``,
        ``auto_merge`` (an armed auto-merge request = a competing
        merge owner), ``merged``, ``merge_sha`` (the actual merge
        commit — the authoritative outcome) and ``merged_by`` (the
        remote-recorded actor)."""
        raise NotImplementedError

    def read_pr_reviews(self, number) -> list:
        """The submitted reviews on PR ``number`` (#147), read-only:
        ``[{"id", "login", "state", "commit_id", "submitted_at"}]`` —
        ``id`` the numeric review id as a string, ``state`` GitHub's
        upper-case state (``APPROVED``, ``CHANGES_REQUESTED``,
        ``COMMENTED``, ``DISMISSED``), ``commit_id`` the head the
        review was submitted against. A pending (unsubmitted) review is
        left out. An unreadable answer is a :class:`RemoteError`."""
        raise NotImplementedError

    def check_runs(self, sha):
        """Authoritative check-run observation for revision ``sha``:
        ``[{"id", "name", "status", "conclusion", "app",
        "details_url"}]`` — provider identity included so the evidence
        names *which* system reported each conclusion (F04 A2)."""
        raise NotImplementedError

    def read_branch_protection(self, branch):
        """Authoritative protection read for ``branch`` (Task 3.3 /
        F12): ``{"protected", "strict", "enforce_admins",
        "required_checks"}`` — ``strict`` is the up-to-date-base
        enforcement and ``enforce_admins`` the no-bypass rule the
        guarded merge requires; ``{"protected": False}`` when the
        branch carries no protection."""
        raise NotImplementedError

    def repository_capabilities(self):
        """Authoritative repository merge capability read (Task 3.3):
        ``{"allow_auto_merge", "allow_squash_merge",
        "allow_merge_commit", "allow_rebase_merge",
        "squash_merge_commit_title", "squash_merge_commit_message"}`` —
        the merge owner requires ``allow_auto_merge`` off (a queued
        auto-merge can outlive approval expiry) and the selected method
        enabled. The squash commit title/message settings (#246) are
        the repository defaults a merge that omits
        ``commit_title``/``commit_message`` falls back to: with
        ``PR_TITLE``/``PR_BODY`` a hand or kit-driven squash merge
        preserves the PR body in git history; unset they read as
        ``None``."""
        raise NotImplementedError

    def actor_identity(self):
        """The remote-recorded login of the scoped credential —
        ``{"login": str}``. A merged PR's ``merged_by`` equal to this
        login is a factory merge; anything else is external activity
        attributed to its actual actor, never to a factory approval
        (F12 A7)."""
        raise NotImplementedError

    def pr_merged_by_rest(self, number):
        """PR ``number``'s merging login in REST spelling (#156) —
        ``<slug>[bot]`` for a GitHub App, which :meth:`read_pr`'s
        ``merged_by`` may not carry. ``None`` when it cannot be told;
        a port without the read answers ``None`` and the merge actor is
        then recorded as unknown, never as external."""
        return None

    def upsert_issue_comment(self, issue, marker, body, *,
                             comment_id=None) -> dict:
        """Keep one kit comment on ``issue`` (#103): find the kit's own
        comment whose first line is ``marker`` — authored by
        :meth:`actor_identity`'s login, so a pasted marker never counts —
        and edit it in place when its body differs, or create it once.
        ``comment_id`` is the stored id, preferred when it is still
        there; the marker lookup is the authority, so a create whose
        response was lost is found, not repeated. Returns ``{"id",
        "outcome"}`` with outcome ``created``/``updated``/``unchanged``."""
        raise NotImplementedError

    def write_triage_labels(self, issue, *, add=(), remove=(),
                            allowed=()) -> dict:
        """Add and remove triage labels on ``issue`` (#103). Every label
        must be in ``allowed`` — the configured triage labels — and the
        opt-in label is refused whatever ``allowed`` holds
        (:func:`check_triage_labels`, :class:`LabelRefused`). Removing a
        label the issue does not carry is not an error."""
        raise NotImplementedError

    def read_issue_labels(self, issue) -> list:
        """The label names ``issue`` carries now (#83). An answer that
        cannot be read is a :class:`RemoteError`, never an empty list —
        the lane must not mistake an unreadable issue for an unclaimed
        one."""
        raise NotImplementedError

    def write_claim_label(self, issue, label, *, add) -> dict:
        """Add (``add=True``) or remove the claim label on ``issue``
        (#83). Only the publication broker calls this, under a recorded
        claim intent. Adding a label the issue carries and removing one
        it does not carry are not errors. The opt-in label is refused
        (:class:`LabelRefused`): removing it would revoke the issue."""
        raise NotImplementedError

    def read_file_at(self, full_name, path, revision) -> bytes:
        """The bytes of ``path`` at commit ``revision`` of repository
        ``full_name`` (``owner/name``) — named explicitly, since a base
        flow (#91) lives outside the managed repository. Read-only; a
        missing file or an unreadable answer is a :class:`RemoteError`.
        The caller checks the bytes against its pinned digest."""
        raise NotImplementedError

    def merge_pr(self, number, *, method, expected_head, identity) -> dict:
        """The one supported merge effect (Task 3.3 / F12): a
        conditional merge that applies only when the remote head still
        equals ``expected_head`` — the expected-head precondition —
        under the repository-enforced protections the guard verified
        (required checks on an up-to-date base, admins not bypassed).
        Returns the remote's answer; the authoritative outcome is
        *always* the read-back, never this response (A6)."""
        raise NotImplementedError


#: Upstream retry guidance the GitHub CLI surfaces on stderr — a
#: ``Retry-After: N`` header echo or a "retry after N seconds" message.
#: Parsed so the reconciler can honor server-directed backoff instead of
#: guessing (§5.1/A5). Never raises; absent guidance returns ``None``.
_RETRY_AFTER_RE = re.compile(
    r"retry[- ]after[:\s]+(\d+)", re.IGNORECASE)


#: Environment kept for a tokened call (#144) — just enough for gh and git
#: to run. Nothing else is inherited, inherited GH_*/GITHUB_* tokens
#: included.
_TOKENED_ENV_KEEP = ("PATH", "HOME", "TMPDIR")


def _tokened_git_config(gh_bin):
    """``git -c`` options for a tokened push: the publication token
    through gh's credential helper only (the operator's helpers reset),
    no hooks, no fsmonitor, and HTTPS as the only transport, so no URL
    rewrite can fall back to the operator's SSH keys."""
    return ["-c", "credential.helper=",
            "-c", f"credential.helper=!{gh_bin} auth git-credential",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always"]


#: A branch :meth:`GhCliRemote.push_ref` may update: a plain name under
#: ``refs/heads/``, never a full ref, a flag or a path escape.
_PUSH_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_PUSH_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

#: ``git push`` refusals meaning another writer moved the branch first.
_PUSH_NON_FF_MARKERS = ("[rejected]", "non-fast-forward", "fetch first")

#: ``git push`` refusals meaning the credential itself is invalid (an
#: expired or revoked token), as opposed to a valid credential lacking
#: permission, which stays a plain :class:`RemoteError`.
_PUSH_CREDENTIAL_MARKERS = ("authentication failed", "bad credentials",
                            "http 401", "invalid username or token")

#: The pull-request and issue endpoints readiness probes for an App
#: installation's write permission (#156).
_WRITE_PROBES = ("pulls", "issues")


def _isolated_git_dir(path, objects):
    """Lay out a bare repository at ``path`` that borrows the checkout's
    object store (``objects/info/alternates``) and has no config, hooks
    or refs of its own. A tokened push runs from it, so nothing in the
    checkout's ``.git/config`` — which worker worktrees share and can
    write — applies to a push carrying the publication token."""
    os.makedirs(os.path.join(path, "objects", "info"))
    os.makedirs(os.path.join(path, "objects", "pack"))
    os.makedirs(os.path.join(path, "refs", "heads"))
    os.makedirs(os.path.join(path, "refs", "tags"))
    with open(os.path.join(path, "HEAD"), "w", encoding="utf-8") as fh:
        fh.write("ref: refs/heads/main\n")
    with open(os.path.join(path, "config"), "w", encoding="utf-8") as fh:
        fh.write("[core]\n\trepositoryformatversion = 0\n\tbare = true\n")
    with open(os.path.join(path, "objects", "info", "alternates"), "w",
              encoding="utf-8") as fh:
        fh.write(objects + "\n")


def _object_store(root):
    """The object store of the checkout at ``root`` (a main checkout, a
    linked worktree, or a bare repository). Raises :class:`RemoteError`
    when there is none — a tokened push never guesses."""
    dotgit = os.path.join(root, ".git")
    gitdir = None
    if os.path.isdir(dotgit):
        gitdir = dotgit
    elif os.path.isfile(dotgit):
        with open(dotgit, encoding="utf-8") as fh:
            line = fh.read().strip()
        if line.startswith("gitdir:"):
            gitdir = os.path.join(root, line[len("gitdir:"):].strip())
            common = os.path.join(gitdir, "commondir")
            if os.path.isfile(common):
                with open(common, encoding="utf-8") as fh:
                    gitdir = os.path.join(gitdir, fh.read().strip())
    elif os.path.isdir(os.path.join(root, "objects")):
        gitdir = root
    objects = os.path.join(gitdir, "objects") if gitdir else None
    if objects is None or not os.path.isdir(objects):
        raise RemoteError(f"no git object store under {root!r}")
    return os.path.realpath(objects)


def _retry_after_hint(text):
    match = _RETRY_AFTER_RE.search(text or "")
    if match is None:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


class GhCliRemote(RemotePort):
    """Thin adapter over the scoped ``gh``/``git`` credential — the only
    paved remote path (the spike's "scoped gh profile" transport).

    Every method is one subprocess call with arguments built from the
    already-validated intent fields; the adapter invents no policy of
    its own and never widens scope — the broker's authorization recheck
    is what gates every call here.
    """

    def __init__(self, repo_id, full_name, *, gh_bin="gh",
                 git_bin="git", cwd=None, runner=None, timeout_s=60,
                 publication_login=None, token_ref=None, environ=None):
        if (publication_login is None) != (token_ref is None):
            raise ValueError("publication_login and token_ref are given "
                             "together or not at all")
        self._identity = {"repo_id": repo_id, "full_name": full_name}
        self.gh_bin = gh_bin
        self.git_bin = git_bin
        #: Repo-local cwd — ``git push <sha>:refs/heads/…`` must run in
        #: the repository whose object store actually holds ``sha`` (a
        #: worktree's object store is shared with the main checkout, so
        #: the repo root works for both).
        self.cwd = cwd
        self.timeout_s = timeout_s
        #: Injectable subprocess seam — tests assert exact argv without
        #: a network; it receives ``(argv, cwd, timeout)`` — plus
        #: ``env`` on a tokened remote only — and returns a
        #: ``CompletedProcess``-compatible object.
        self._runner = runner
        #: The publication identity (#144): the login the token must
        #: authenticate as, and the secret reference naming the token.
        #: Both ``None`` on the operator's ambient remote.
        self.publication_login = publication_login
        self._token_ref = token_ref
        #: Where an ``env:`` reference is read (default
        #: ``os.environ``) — the run CLI hands over the variables it
        #: moved out of the process environment.
        self._environ = environ

    def _tokened_env(self):
        """The environment of a tokened call, or ``None`` on an ambient
        remote (the call then inherits the process environment, as
        before). Resolved on every call; an unresolvable token raises
        :class:`RemoteError` before anything runs."""
        if self._token_ref is None:
            return None
        try:
            token = resolve_secret_ref(self._token_ref, self._environ)
        except SecretUnavailable as exc:
            raise RemoteIdentityError(
                f"publication credential unavailable: {exc}") from None
        env = {key: os.environ[key] for key in _TOKENED_ENV_KEEP
               if os.environ.get(key)}
        env.update({"GH_TOKEN": token,
                    "GH_PROMPT_DISABLED": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_SSH_COMMAND": "false"})
        return env

    def _run(self, argv, *, cwd=None) -> dict:
        stdout = self._exec(argv, cwd=cwd)
        try:
            return _json.loads(stdout or "{}")
        except ValueError:
            return {"raw": stdout.strip()}

    def _exec(self, argv, *, cwd=None) -> str:
        """One subprocess call; its stdout. Errors map as in :meth:`_run`."""
        return self._stdout(argv, self._spawn(argv, cwd=cwd))

    def _spawn(self, argv, *, cwd=None, timeout=None):
        """Run ``argv`` and return the completed process whatever its
        exit; a timeout is :class:`RemoteAmbiguity`, a missing binary a
        :class:`RemoteError`."""
        env = self._tokened_env()
        cwd = self.cwd if cwd is None else cwd
        timeout = self.timeout_s if timeout is None else timeout
        try:
            if self._runner is not None:
                kw = {} if env is None else {"env": env}
                return self._runner(argv, cwd=cwd, timeout=timeout, **kw)
            return subprocess.run(argv, capture_output=True, text=True,
                                  timeout=timeout, cwd=cwd, env=env)
        except subprocess.TimeoutExpired as exc:
            raise RemoteAmbiguity(f"{argv[0]} timed out: {exc}") from exc
        except OSError as exc:
            raise RemoteError(f"{argv[0]}: {exc}") from exc

    @staticmethod
    def _stdout(argv, proc) -> str:
        if proc.returncode != 0:
            raise RemoteError(
                f"{' '.join(argv[:2])} exited {proc.returncode}: "
                f"{proc.stderr.strip()[:200]}",
                retry_after=_retry_after_hint(proc.stderr))
        return proc.stdout or ""

    def repository_identity(self) -> dict:
        out = self._run([self.gh_bin, "repo", "view",
                         self._identity["full_name"],
                         "--json", "id,nameWithOwner"])
        return {"repo_id": out.get("id"),
                "full_name": out.get("nameWithOwner",
                                     self._identity["full_name"])}

    def publish_branch(self, branch, sha, identity) -> dict:
        """Push the exact expected revision to the target branch —
        bound to the registered repository like every other method
        here, never to whatever ``origin`` happens to resolve to in
        the process cwd (the read-back can only *detect* a stray push,
        it cannot un-send it).

        A tokened push (#144) runs from a throwaway bare repository that
        borrows the checkout's objects, so no repo-local config, hook or
        URL rewrite applies to the publication credential."""
        refspec = f"{sha}:refs/heads/{branch}"
        if self._token_ref is None:
            self._run([self.git_bin, "push", self._push_url(), refspec])
            return {"branch": branch, "sha": sha}
        objects = _object_store(self.cwd or os.getcwd())
        self._stdout(*self._tokened_push(refspec, objects))
        return {"branch": branch, "sha": sha}

    def _push_url(self):
        return f"https://github.com/{self._identity['full_name']}.git"

    def _tokened_push(self, refspec, objects, *, timeout=None):
        """Push ``refspec`` under the publication token from a throwaway
        bare repository borrowing ``objects``; returns ``(argv, proc)``
        and leaves reading the exit to the caller."""
        with tempfile.TemporaryDirectory(prefix="factory-kit-push-") as gd:
            _isolated_git_dir(gd, objects)
            argv = [self.git_bin, f"--git-dir={gd}",
                    *_tokened_git_config(self.gh_bin),
                    "push", "--no-verify", self._push_url(), refspec]
            return argv, self._spawn(argv, cwd=gd, timeout=timeout)

    def push_ref(self, ref, sha, *, objects_root, timeout_s=None) -> dict:
        """Fast-forward branch ``ref`` to ``sha`` under the publication
        token (#156) — the GitHub Pages preview's only write. Never a
        force push, and never under the ambient credential.

        The declared login is re-read before every push. Any failure of
        that check, a timeout included, is :class:`RemoteIdentityError`:
        nothing was sent. A push the remote refuses as another writer's
        is a :class:`RemoteError` whose message starts with
        ``non-fast-forward``; one refused for an invalid credential is
        :class:`RemoteIdentityError`; a permission refusal stays a plain
        :class:`RemoteError`. Only a push that times out is ambiguous.
        ``objects_root`` is the checkout (or linked worktree) holding
        ``sha``; ``timeout_s`` bounds the push alone."""
        if not isinstance(ref, str) or not _PUSH_REF_RE.fullmatch(ref) \
                or ref.startswith("refs/") or ".." in ref or "//" in ref \
                or ref.endswith(("/", ".", ".lock")):
            raise ValueError(f"push_ref needs a plain branch name, got "
                             f"{ref!r}")
        if not isinstance(sha, str) or not _PUSH_SHA_RE.fullmatch(sha):
            raise ValueError(f"push_ref needs a full commit sha, got "
                             f"{sha!r}")
        if self.publication_login is None:
            raise RemoteIdentityError(
                "push_ref runs only under a declared publication identity "
                "— it never pushes with the ambient credential")
        try:
            self.check_publication_identity()
        except RemoteIdentityError:
            raise
        except RemoteError as exc:
            raise RemoteIdentityError(
                f"publication identity unverified: {exc}") from exc
        objects = _object_store(objects_root)
        argv, proc = self._tokened_push(f"{sha}:refs/heads/{ref}", objects,
                                        timeout=timeout_s)
        if proc.returncode == 0:
            return {"ref": ref, "sha": sha}
        # Classified on the whole stderr: the 200-character cut the other
        # calls apply can drop the marker that tells these cases apart.
        stderr = proc.stderr or ""
        tail = stderr.strip()[:200]
        if any(m in stderr for m in _PUSH_NON_FF_MARKERS):
            raise RemoteError(f"non-fast-forward: refs/heads/{ref} moved "
                              f"on the remote — {tail}")
        folded = stderr.casefold()
        if any(m in folded for m in _PUSH_CREDENTIAL_MARKERS):
            raise RemoteIdentityError(
                f"publication credential refused by the push: {tail}")
        raise RemoteError(f"git push exited {proc.returncode}: {tail}",
                          retry_after=_retry_after_hint(stderr))

    def open_pr(self, head, base, title, identity) -> dict:
        body = (f"factory-kit publication intent {identity['intent_id']}"
                f" (work {identity['work_key']},"
                f" generation {identity['generation']})")
        issue = identity.get("issue")
        if issue is not None:
            # GitHub's ``Closes`` keyword auto-closes the issue on
            # merge — the intake's opt-in issue stays the audit anchor.
            body += f"\n\nCloses #{issue}"
        out = self._run([self.gh_bin, "pr", "create",
                         "--repo", self._identity["full_name"],
                         "--head", head, "--base", base,
                         "--title", title, "--body", body])
        url = str(out.get("url") or out.get("raw") or "").strip()
        number = url.rsplit("/", 1)[-1] if "/" in url else ""
        return {"number": number, "url": url, "head": head,
                "base": base}

    def read_branch(self, branch):
        try:
            out = self._run([self.gh_bin, "api",
                             f"repos/{self._identity['full_name']}"
                             f"/git/ref/heads/{branch}"])
        except RemoteError:
            return None
        obj = out.get("object") or {}
        return obj.get("sha")

    def find_pull_requests(self, *, head=None, identity=None) -> list:
        argv = [self.gh_bin, "pr", "list",
                "--repo", self._identity["full_name"],
                "--state", "all", "--json",
                "number,url,headRefName,baseRefName,state"]
        if head:
            argv += ["--head", head]
        out = self._run(argv)
        rows: list = out if isinstance(out, list) else []
        return [{"number": str(r.get("number")), "url": r.get("url"),
                 "head": r.get("headRefName"),
                 "base": r.get("baseRefName"),
                 "state": r.get("state")} for r in rows]

    def read_pr(self, number):
        # A non-zero ``gh`` exit is deliberately NOT mapped to None:
        # the caller cannot tell "PR does not exist" from "GitHub
        # unreachable", and verification must answer ``unknown`` for
        # the latter — never mistake an outage for a closed PR (A3).
        # The merge fields (Task 3.3) ride the same authoritative read:
        # mergeable/mergeStateStatus for the guard, autoMergeRequest for
        # the competing-owner check, and mergeCommit/mergedBy for the
        # authoritative outcome read-back. title/body (#246) ride it too
        # — the durable review record the squash-merge repo settings
        # carry into the merge commit.
        out = self._run([self.gh_bin, "pr", "view", str(number),
                         "--repo", self._identity["full_name"],
                         "--json",
                         "number,url,state,isDraft,headRefOid,"
                         "headRefName,baseRefName,mergeable,"
                         "mergeStateStatus,autoMergeRequest,"
                         "mergeCommit,mergedBy,title,body"])
        if not out or out.get("number") is None:
            return None
        merge_commit = out.get("mergeCommit") or {}
        merged_by = out.get("mergedBy") or {}
        return {"number": str(out.get("number")),
                "url": out.get("url"),
                "title": out.get("title"),
                "body": out.get("body"),
                "state": out.get("state"),
                "draft": bool(out.get("isDraft")),
                "head": out.get("headRefOid"),
                "head_branch": out.get("headRefName"),
                "base": out.get("baseRefName"),
                "mergeable": out.get("mergeable"),
                "merge_state": out.get("mergeStateStatus"),
                "auto_merge": out.get("autoMergeRequest") is not None,
                "merged": str(out.get("state") or "").upper() == "MERGED",
                "merge_sha": merge_commit.get("oid"),
                "merged_by": merged_by.get("login")}

    def read_pr_reviews(self, number) -> list:
        stdout = self._exec([
            self.gh_bin, "api",
            f"repos/{self._identity['full_name']}/pulls/{int(number)}"
            "/reviews", "--paginate",
            "--jq", ".[] | {id: .id, login: .user.login, state: .state,"
                    " commit_id: .commit_id, submitted_at: .submitted_at}"
                    " | @json"])
        rows = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = _json.loads(line)
            except ValueError as exc:
                raise RemoteError("pull request reviews unparsable") \
                    from exc
            if not isinstance(row, dict) or \
                    not isinstance(row.get("id"), int) or \
                    isinstance(row.get("id"), bool):
                raise RemoteError("pull request review without an id")
            if not row.get("submitted_at"):
                continue
            rows.append({"id": str(row["id"]), "login": row.get("login"),
                         "state": str(row.get("state") or "").upper(),
                         "commit_id": row.get("commit_id"),
                         "submitted_at": row.get("submitted_at")})
        return rows

    def check_runs(self, sha):
        out = self._run([self.gh_bin, "api",
                         f"repos/{self._identity['full_name']}"
                         f"/commits/{sha}/check-runs"])
        runs = out.get("check_runs") if isinstance(out, dict) else None
        return [{"id": str(c.get("id")),
                 "name": c.get("name"),
                 "status": c.get("status"),
                 "conclusion": c.get("conclusion"),
                 "app": (c.get("app") or {}).get("slug"),
                 "details_url": c.get("details_url") or
                 c.get("html_url")}
                for c in (runs or [])]

    def read_branch_protection(self, branch):
        # The protected-branch API answers 404 when the branch carries
        # no protection — that is a real answer (unprotected), not an
        # outage. Any other failure propagates so the guard can defer
        # rather than decide on an unreadable contract.
        try:
            out = self._run([self.gh_bin, "api",
                             f"repos/{self._identity['full_name']}"
                             f"/branches/{branch}/protection"])
        except RemoteError as exc:
            if "404" in str(exc) or "not protected" in str(exc).lower():
                return {"protected": False}
            raise
        rsc = out.get("required_status_checks") or {}
        contexts = [c if isinstance(c, str) else c.get("context")
                    for c in (rsc.get("contexts") or [])]
        contexts += [c.get("context") for c in (rsc.get("checks") or [])
                     if isinstance(c, dict)]
        return {"protected": True,
                "strict": bool(rsc.get("strict")),
                "enforce_admins": bool(
                    (out.get("enforce_admins") or {}).get("enabled")),
                "required_checks": sorted(c for c in contexts if c)}

    def repository_capabilities(self):
        out = self._run([self.gh_bin, "api",
                         f"repos/{self._identity['full_name']}"])
        return {"allow_auto_merge": bool(out.get("allow_auto_merge")),
                "allow_squash_merge":
                    bool(out.get("allow_squash_merge")),
                "allow_merge_commit":
                    bool(out.get("allow_merge_commit")),
                "allow_rebase_merge":
                    bool(out.get("allow_rebase_merge")),
                # #246: the squash-merge commit title/message settings
                # — the repo defaults a merge that omits
                # commit_title/commit_message falls back to (None when
                # the repository does not report them).
                "squash_merge_commit_title":
                    out.get("squash_merge_commit_title"),
                "squash_merge_commit_message":
                    out.get("squash_merge_commit_message")}

    def repository_permissions(self):
        out = self._run([self.gh_bin, "api",
                         f"repos/{self._identity['full_name']}"])
        perms = out.get("permissions") if isinstance(out, dict) else None
        if not isinstance(perms, dict):
            raise RemoteError(
                f"repos/{self._identity['full_name']} returned no "
                "permissions for this credential")
        return {key: bool(perms.get(key))
                for key in ("admin", "maintain", "push", "triage", "pull")}

    def token_scopes(self):
        """The OAuth scopes GitHub reports for the credential (the
        ``X-OAuth-Scopes`` header of ``gh api user``), sorted, or
        ``None`` when the header is absent: a fine-grained token has no
        scopes, only per-repository grants. Only the header block is
        read, so a response body can never pose as a header.

        An App installation token (#156) carries no OAuth scopes and
        cannot call ``user``, so a ``[bot]`` login reads nothing."""
        if is_app_login(self.publication_login):
            return None
        stdout = self._exec([self.gh_bin, "api", "--include", "user"])
        head = re.split(r"\r?\n\r?\n", stdout, maxsplit=1)[0]
        for line in head.splitlines()[1:]:
            name, sep, value = line.partition(":")
            if sep and name.strip().lower() == "x-oauth-scopes":
                return sorted(s.strip() for s in value.split(",")
                              if s.strip())
        return None

    def actor_identity(self):
        """The credential's login as GitHub reports it. On a tokened
        remote (#144) it fails closed — :class:`RemoteError`, never the
        operator's login — when the token cannot be resolved, the login
        is unreadable, or it is not the declared publication login
        (compared casefolded). The returned spelling is always GitHub's,
        never the manifest's: comment ownership and merge attribution
        compare it exactly against logins GitHub reports.

        A declared ``<slug>[bot]`` login (#156) is read from GraphQL
        ``viewer`` instead, because ``gh api user`` refuses an App
        installation token. The comparison stays strict: a bare
        ``<slug>`` never stands in for ``<slug>[bot]``, since a user
        account of that name could otherwise pass as the App."""
        if is_app_login(self.publication_login):
            login = self._viewer_login()
        else:
            login = self._run([self.gh_bin, "api", "user"]).get("login")
        if self.publication_login is None:
            return {"login": login}
        if not isinstance(login, str) or not login:
            raise RemoteIdentityError("publication identity unresolved — "
                                      "the credential's login is "
                                      "unreadable")
        if login.casefold() != self.publication_login.casefold():
            raise RemoteIdentityError(
                f"publication identity mismatch — the credential "
                f"authenticates as {login!r}, the manifest declares "
                f"{self.publication_login!r}")
        return {"login": login}

    def _viewer_login(self):
        """The login GraphQL ``viewer`` reports for the credential, or
        ``None`` when the answer carries none."""
        out = self._run([self.gh_bin, "api", "graphql",
                         "-f", "query={viewer{login}}"])
        data = out.get("data") if isinstance(out, dict) else None
        viewer = data.get("viewer") if isinstance(data, dict) else None
        return viewer.get("login") if isinstance(viewer, dict) else None

    def check_publication_identity(self):
        """On a tokened remote, re-read the credential's login before a
        write and raise :class:`RemoteError` unless it is the declared
        one — never cached, so a rotated token is checked again. An
        ambient remote runs nothing here."""
        if self.publication_login is not None:
            self.actor_identity()

    def installation_repository_permissions(self):
        """The permissions an App installation token holds on this
        repository (#156), read from ``installation/repositories`` — the
        documented installation surface — as booleans keyed like
        :meth:`repository_permissions`. ``None`` when the repository is
        not among the installation's, i.e. the App is not installed on
        it. An unparsable answer is a :class:`RemoteError`, never
        "absent"."""
        stdout = self._exec([
            self.gh_bin, "api", "installation/repositories?per_page=100",
            "--paginate",
            "--jq", ".repositories[] | {full_name, permissions} | @json"])
        wanted = self._identity["full_name"].casefold()
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = _json.loads(line)
            except ValueError as exc:
                raise RemoteError("installation repositories unparsable") \
                    from exc
            if not isinstance(row, dict) or \
                    not isinstance(row.get("full_name"), str):
                raise RemoteError("installation repository without a "
                                  "full_name")
            if row["full_name"].casefold() != wanted:
                continue
            perms = row.get("permissions")
            if not isinstance(perms, dict):
                raise RemoteError(f"installation repository "
                                  f"{row['full_name']} carries no "
                                  "permissions")
            return {key: bool(perms.get(key))
                    for key in ("admin", "maintain", "push", "triage",
                                "pull")}
        return None

    def branch_protection_readable(self, base):
        """Whether the credential may read ``base``'s branch protection
        (#156) — what the merge guard reads, which an App needs
        Administration: read for. A protected branch, or GitHub's
        ``Branch not protected`` answer, is readable; HTTP 403 is not.
        Anything else is a :class:`RemoteError`."""
        try:
            self._run([self.gh_bin, "api",
                       f"repos/{self._identity['full_name']}"
                       f"/branches/{base}/protection"])
        except RemoteAmbiguity:
            raise
        except RemoteError as exc:
            if "Branch not protected" in str(exc):
                return True
            if "HTTP 403" in str(exc):
                return False
            raise
        return True

    def write_permission_probe(self, kind):
        """Whether the credential may create pull requests
        (``kind="pulls"``) or write issues (``kind="issues"``) — #156's
        installation-token check, which a repository role cannot answer.
        It POSTs a body without the endpoint's required fields, so
        nothing is ever created: GitHub answers HTTP 422 once the
        permission is granted (``"granted"``) and HTTP 403 when it is
        not (``"denied"``). Any other answer is a :class:`RemoteError`."""
        if kind not in _WRITE_PROBES:
            raise ValueError(f"no write probe for {kind!r}")
        try:
            self._run([self.gh_bin, "api", "-X", "POST",
                       f"repos/{self._identity['full_name']}/{kind}",
                       "-f", "factory_kit_probe=readiness"])
        except RemoteAmbiguity:
            raise
        except RemoteError as exc:
            if "HTTP 422" in str(exc):
                return "granted"
            if "HTTP 403" in str(exc):
                return "denied"
            raise
        raise RemoteError(f"the {kind} write probe was accepted — "
                          "expected a validation refusal")

    def pr_merged_by_rest(self, number):
        """PR ``number``'s merging login as the REST API spells it
        (#156): ``<slug>[bot]`` for an App, where ``gh pr view`` reports
        GraphQL's bare slug. ``None`` when the PR records no merger."""
        out = self._exec([self.gh_bin, "api",
                          f"repos/{self._identity['full_name']}"
                          f"/pulls/{int(number)}",
                          "--jq", ".merged_by.login"]).strip()
        return None if out in ("", "null") else out

    def _issue_comments(self, issue):
        """Every comment on ``issue`` as ``{"id", "author", "body"}`` —
        paginated, one compact JSON object per output line."""
        stdout = self._exec([
            self.gh_bin, "api",
            f"repos/{self._identity['full_name']}/issues/{int(issue)}"
            "/comments", "--paginate",
            "--jq", ".[] | {id: .id, author: .user.login, body: .body}"
                    " | @json"])
        rows = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = _json.loads(line)
            except ValueError as exc:
                raise RemoteError("issue comments unparsable") from exc
            if isinstance(row, dict) and row.get("id") is not None:
                rows.append(row)
        return rows

    def upsert_issue_comment(self, issue, marker, body, *,
                             comment_id=None) -> dict:
        check_comment_marker(marker, body)
        login = self.actor_identity().get("login")
        if not login:
            raise RemoteError("actor login unreadable — cannot tell the "
                              "kit's own comment apart")
        found = _own_marked(self._issue_comments(issue), marker, login,
                            comment_id)
        full = self._identity["full_name"]
        if found is not None:
            if found.get("body") == body:
                return {"id": str(found["id"]), "outcome": "unchanged"}
            self._run([self.gh_bin, "api", "-X", "PATCH",
                       f"repos/{full}/issues/comments/{found['id']}",
                       "-f", f"body={body}"])
            return {"id": str(found["id"]), "outcome": "updated"}
        out = self._run([self.gh_bin, "api", "-X", "POST",
                         f"repos/{full}/issues/{int(issue)}/comments",
                         "-f", f"body={body}"])
        if out.get("id") is None:
            # The create may have landed: the next pass finds it by
            # its marker instead of posting again.
            raise RemoteAmbiguity("comment create returned no id")
        return {"id": str(out["id"]), "outcome": "created"}

    def write_triage_labels(self, issue, *, add=(), remove=(),
                            allowed=()) -> dict:
        add, remove = check_triage_labels(add, remove, allowed)
        self.check_publication_identity()
        full = self._identity["full_name"]
        for label in add:
            self._run([self.gh_bin, "api", "-X", "POST",
                       f"repos/{full}/issues/{int(issue)}/labels",
                       "-f", f"labels[]={label}"])
        for label in remove:
            name = urllib.parse.quote(label, safe="")
            try:
                self._run([self.gh_bin, "api", "-X", "DELETE",
                           f"repos/{full}/issues/{int(issue)}/labels/"
                           f"{name}"])
            except RemoteError as exc:
                if "404" not in str(exc):
                    raise
        return {"added": list(add), "removed": list(remove)}

    def read_issue_labels(self, issue) -> list:
        out = self._run([self.gh_bin, "issue", "view", str(int(issue)),
                         "--repo", self._identity["full_name"],
                         "--json", "labels"])
        return _label_list(out.get("labels"))

    def write_claim_label(self, issue, label, *, add) -> dict:
        _check_claim_label(label)
        self.check_publication_identity()
        full = self._identity["full_name"]
        if add:
            self._run([self.gh_bin, "api", "-X", "POST",
                       f"repos/{full}/issues/{int(issue)}/labels",
                       "-f", f"labels[]={label}"])
            return {"added": label}
        name = urllib.parse.quote(label, safe="")
        try:
            self._run([self.gh_bin, "api", "-X", "DELETE",
                       f"repos/{full}/issues/{int(issue)}/labels/{name}"])
        except RemoteError as exc:
            if "404" not in str(exc):
                raise
        return {"removed": label}

    def read_file_at(self, full_name, path, revision) -> bytes:
        out = self._run([self.gh_bin, "api",
                         f"repos/{full_name}/contents/"
                         f"{urllib.parse.quote(path, safe='/')}"
                         f"?ref={revision}"])
        if out.get("type") != "file" or out.get("encoding") != "base64" \
                or not isinstance(out.get("content"), str):
            raise RemoteError(
                f"{full_name}:{path} is not a readable file at "
                f"{revision[:12]} (type {out.get('type')!r}, encoding "
                f"{out.get('encoding')!r})")
        try:
            return base64.b64decode(out["content"])
        except binascii.Error as exc:
            raise RemoteError(
                f"{full_name}:{path}: undecodable content: {exc}") from exc

    def merge_pr(self, number, *, method, expected_head, identity) -> dict:
        # The supported expected-head merge operation: the REST merge
        # endpoint's ``sha`` precondition makes the merge conditional on
        # the remote head still equalling the approved revision — and
        # the repository's own protection (required checks + strict
        # up-to-date base + enforce-admins) is what refuses the call
        # atomically when base/checks moved between the guard's read
        # and this write (A4). Auto-merge is never enabled.
        out = self._run([self.gh_bin, "api",
                         f"repos/{self._identity['full_name']}"
                         f"/pulls/{number}/merge",
                         "-X", "PUT",
                         "-f", f"merge_method={method}",
                         "-f", f"sha={expected_head}"])
        return {"merged": bool(out.get("merged")),
                "sha": out.get("sha"),
                "message": out.get("message")}


class ScriptedRemote(RemotePort):
    """Deterministic fixture remote — the DisposableRemote analogue for
    the packaged broker.

    - ``pulls`` records the PR identity it was created under, so
      read-back can bind remote results to the durable work identity.
    - ``faults`` injects the crash/ambiguity cases the criteria name:
      ``"crash-after-create"`` applies the effect then raises
      :class:`RemoteAmbiguity` (the response was lost — the classic
      crash window); ``"crash-before-create"`` loses the request;
      ``"raise"`` refuses cleanly — also on the read-only verbs
      ``"pr-read"``/``"check-runs"``, where it is the verification
      stage's GitHub-unavailable fixture.
    - ``identity_override`` simulates the uncertain-repository-identity
      case: read-back reports a *different* repo authority than the
      registration's, which must park rather than link.
    - ``checks`` maps ``{sha: [check-run dicts]}`` — the check-runs
      fixture for current-revision verification; ``pr_drafts`` holds
      PR numbers that read back as drafts.
    - ``reviews`` maps a PR number (string) to its review dicts in
      :meth:`RemotePort.read_pr_reviews` shape (#147); a row without
      ``submitted_at`` is pending and reads back absent.
    - ``rest_merged_by`` maps a PR number (string) to the merging login
      :meth:`RemotePort.pr_merged_by_rest` reports (#156); unset, it is
      the merger :meth:`read_pr` reports.
    - ``capabilities`` may also carry ``squash_merge_commit_title`` /
      ``squash_merge_commit_message`` (#246) — the repository defaults a
      merge that omits ``commit_title``/``commit_message`` falls back
      to; absent from the fixture they read back as ``None``. A pull
      record's ``title``/``body`` read back through :meth:`read_pr`
      when present, else ``None``.
    """

    def __init__(self, repo_id, full_name, *, faults=None):
        self._identity = {"repo_id": repo_id, "full_name": full_name}
        self.identity_override = None      # {"repo_id": …} or None
        self.branches = {
            "main": "e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5e5"}
        self.pulls = {}                    # str(number) -> record
        self.checks = {}                   # sha -> [check-run dicts]
        self.pr_drafts = set()             # PR numbers reported draft
        self.pr_states = {}                # PR number -> state override
        self.reviews = {}                  # str(number) -> [review dicts]
        self.rest_merged_by = {}           # str(number) -> REST login
        # Task 3.3 seams — the guarded merge's remote contract:
        # ``mergeable``/``merge_state`` ride ``read_pr`` for the guard's
        # mergeability check; ``auto_merge`` arms a competing-owner
        # read; ``mergers`` records the remote's merge outcome
        # {number: {"sha", "by"}} — set directly to simulate a
        # human-originated merge; ``protection``/``capabilities``/
        # ``actor_login`` are the protection/capability/identity reads.
        self.mergeable = "MERGEABLE"
        self.merge_state = "CLEAN"
        self.auto_merge = None             # armed auto-merge request
        self.mergers = {}                  # str(number) -> {sha, by}
        self.protection = {"protected": True, "strict": True,
                           "enforce_admins": True,
                           "required_checks": ["Code Quality & Build",
                                               "Security Scan",
                                               "Test guard"]}
        self.capabilities = {"allow_auto_merge": False,
                             "allow_squash_merge": True,
                             "allow_merge_commit": False,
                             "allow_rebase_merge": False}
        self.actor_login = "factory-bot"
        # #103 issue writes: ``issue_comments`` maps an issue number to
        # its comments (``{"id", "author", "body"}``) — append one with
        # another author to script a pasted marker; ``issue_labels``
        # maps an issue number to its label names.
        self.issue_comments = {}           # int issue -> [comment dicts]
        self.issue_labels = {}             # int issue -> [label names]
        # #91 base flows: (full_name, path, revision) -> file bytes.
        self.files = {}
        self.faults = dict(faults or {})
        self.calls = []                    # ordered (op, kwargs) log
        self._next_pr = 100
        self._next_comment = 5000

    def _call(self, op, apply, **kw):
        self.calls.append({"op": op, **{k: v for k, v in kw.items()
                                        if k != "identity"}})
        fault = self.faults.get(op)
        # Fault values may also be dicts — ``{"kind": "rate-limit",
        # "retry_after": N}`` injects the upstream-guidance path the
        # bounded backoff must honor (Task 2.8 A5).
        if isinstance(fault, dict):
            kind = fault.get("kind")
            if kind == "rate-limit":
                raise RemoteError(
                    f"{op} rate-limited by remote",
                    retry_after=fault.get("retry_after"))
            if kind == "down":
                raise RemoteError(f"{op}: remote unreachable")
            fault = fault.get("kind")
        if fault == "raise":
            raise RemoteError(f"{op} refused by remote")
        if fault == "crash-before-create":
            # The request was lost before the effect — ambiguous to the
            # caller; reconciliation must find nothing and park (A5).
            raise RemoteAmbiguity(f"{op} request lost")
        result = apply(**kw)
        if fault == "crash-after-create":
            # The effect landed but the response was lost — precisely
            # the crash window A3/A5 require recovery to reconcile.
            raise RemoteAmbiguity(f"{op} response lost")
        return result

    def repository_identity(self) -> dict:
        return dict(self.identity_override or self._identity)

    def publish_branch(self, branch, sha, identity) -> dict:
        def apply(**kw):
            self.branches[branch] = sha
            return {"branch": branch, "sha": sha}
        return self._call("branch-publish", apply, branch=branch,
                          sha=sha, identity=identity)

    def open_pr(self, head, base, title, identity) -> dict:
        def apply(**kw):
            number = str(self._next_pr)
            self._next_pr += 1
            self.pulls[number] = {
                "number": number, "head": head, "base": base,
                # The PR's base snapshot — strict up-to-date protection
                # refuses a merge once the live base branch moved past
                # it; that is the base/check race enforcement the
                # guarded merge relies on (Task 3.3 A4).
                "base_sha": self.branches.get(base),
                "title": title, "state": "open",
                "url": f"https://example.test/{self._identity['full_name']}"
                       f"/pull/{number}",
                "identity": dict(identity)}
            return dict(self.pulls[number])
        return self._call("pr-publish", apply, head=head, base=base,
                          title=title, identity=identity)

    def read_branch(self, branch):
        def apply(**kw):
            return self.branches.get(kw["branch"])
        return self._call("branch-read", apply, branch=branch)

    def find_pull_requests(self, *, head=None, identity=None) -> list:
        rows = [p for p in self.pulls.values()
                if head is None or p["head"] == head]
        if identity is not None:
            authority = identity.get("authority_key")
            keyed = [p for p in rows
                     if (p.get("identity") or {}).get("authority_key")
                     in (None, authority)]
            rows = keyed
        return [dict(p) for p in rows]

    def read_pr(self, number):
        def apply(**kw):
            num = str(kw["number"])
            pull = self.pulls.get(num)
            if pull is None:
                return None
            state = self.pr_states.get(num, pull["state"])
            merger = self.mergers.get(num)
            merged = merger is not None or state.upper() == "MERGED"
            return {"number": str(pull["number"]), "url": pull["url"],
                    # #246: title/body read from the PR fixture when
                    # present, else None — mirroring GhCliRemote.
                    "title": pull.get("title"),
                    "body": pull.get("body"),
                    "state": state,
                    "draft": num in self.pr_drafts,
                    "head": self.branches.get(pull["head"]),
                    "head_branch": pull["head"],
                    "base": pull["base"],
                    "mergeable": self.mergeable,
                    "merge_state": self.merge_state,
                    "auto_merge": self.auto_merge is not None,
                    "merged": merged,
                    "merge_sha": (merger or {}).get("sha"),
                    "merged_by": (merger or {}).get("by")}
        return self._call("pr-read", apply, number=number)

    def read_pr_reviews(self, number) -> list:
        def apply(**kw):
            return [dict(r) for r in self.reviews.get(str(kw["number"]), [])
                    if r.get("submitted_at")]
        return self._call("pr-reviews", apply, number=number)

    def check_runs(self, sha):
        def apply(**kw):
            return [dict(c) for c in self.checks.get(sha, [])]
        return self._call("check-runs", apply, sha=sha)

    def read_branch_protection(self, branch):
        def apply(**kw):
            return dict(self.protection)
        return self._call("protection-read", apply, branch=branch)

    def repository_capabilities(self):
        def apply(**kw):
            out = dict(self.capabilities)
            # #246: the squash-merge commit title/message settings ride
            # the same read — from the fixture when present, else None.
            out.setdefault("squash_merge_commit_title", None)
            out.setdefault("squash_merge_commit_message", None)
            return out
        return self._call("capabilities-read", apply)

    def actor_identity(self):
        def apply(**kw):
            return {"login": self.actor_login}
        return self._call("actor-read", apply)

    def pr_merged_by_rest(self, number):
        def apply(**kw):
            num = str(kw["number"])
            if num in self.rest_merged_by:
                return self.rest_merged_by[num]
            return (self.mergers.get(num) or {}).get("by")
        return self._call("merged-by-read", apply, number=number)

    def upsert_issue_comment(self, issue, marker, body, *,
                             comment_id=None) -> dict:
        check_comment_marker(marker, body)
        issue = int(issue)

        def list_apply(**kw):
            return [dict(c) for c in self.issue_comments.get(issue, [])]
        rows = self._call("comment-list", list_apply, issue=issue)
        found = _own_marked(rows, marker, self.actor_login, comment_id)
        if found is not None:
            if found.get("body") == body:
                return {"id": str(found["id"]), "outcome": "unchanged"}

            def edit_apply(**kw):
                for row in self.issue_comments.get(issue, []):
                    if str(row["id"]) == str(found["id"]):
                        row["body"] = body
                return {"id": str(found["id"]), "outcome": "updated"}
            return self._call("comment-edit", edit_apply, issue=issue,
                              comment_id=str(found["id"]))

        def create_apply(**kw):
            self._next_comment += 1
            row = {"id": str(self._next_comment),
                   "author": self.actor_login, "body": body}
            self.issue_comments.setdefault(issue, []).append(row)
            return {"id": row["id"], "outcome": "created"}
        return self._call("comment-create", create_apply, issue=issue)

    def write_triage_labels(self, issue, *, add=(), remove=(),
                            allowed=()) -> dict:
        add, remove = check_triage_labels(add, remove, allowed)
        issue = int(issue)

        def apply(**kw):
            current = self.issue_labels.setdefault(issue, [])
            for label in add:
                if label.casefold() not in {c.casefold()
                                            for c in current}:
                    current.append(label)
            keys = {label.casefold() for label in remove}
            current[:] = [c for c in current if c.casefold() not in keys]
            return {"added": list(add), "removed": list(remove)}
        return self._call("label-write", apply, issue=issue,
                          add=tuple(add), remove=tuple(remove))

    def read_issue_labels(self, issue) -> list:
        def apply(**kw):
            return list(self.issue_labels.get(int(issue), []))
        return self._call("label-read", apply, issue=int(issue))

    def write_claim_label(self, issue, label, *, add) -> dict:
        _check_claim_label(label)
        issue = int(issue)

        def apply(**kw):
            current = self.issue_labels.setdefault(issue, [])
            key = label.casefold()
            present = any(c.casefold() == key for c in current)
            if add and not present:
                current.append(label)
            if not add:
                current[:] = [c for c in current if c.casefold() != key]
            return {"added" if add else "removed": label}
        return self._call("claim-label-add" if add else
                          "claim-label-remove", apply, issue=issue,
                          label=label)

    def read_file_at(self, full_name, path, revision) -> bytes:
        def apply(**kw):
            data = self.files.get((full_name, path, revision))
            if data is None:
                raise RemoteError(
                    f"file-read: {full_name}:{path} not found at "
                    f"{revision[:12]} (HTTP 404)")
            return data
        return self._call("file-read", apply, full_name=full_name,
                          path=path, revision=revision)

    def merge_pr(self, number, *, method, expected_head, identity) -> dict:
        def apply(**kw):
            num = str(kw["number"])
            pull = self.pulls.get(num)
            if pull is None:
                raise RemoteError(f"merge: PR {num} not found")
            state = self.pr_states.get(num, pull["state"])
            if str(state).lower() != "open":
                raise RemoteError("merge refused: PR not open")
            head = self.branches.get(pull["head"])
            # The conditional merge's expected-head precondition — the
            # effect applies only while the remote head still equals the
            # approved revision (A4).
            if head != expected_head:
                raise RemoteError(
                    "merge refused: sha precondition failed")
            # Repository-enforced strict up-to-date protection: when
            # the base branch moved since the PR's snapshot the merge
            # is refused — the base/check race the remote itself closes
            # (A4). Tests move ``branches[base]`` to exercise it.
            if self.protection.get("protected") and \
                    self.protection.get("strict") and \
                    pull.get("base_sha") is not None and \
                    self.branches.get(pull["base"]) != \
                    pull.get("base_sha"):
                raise RemoteError(
                    "merge refused: base branch is not up to date "
                    "(strict protection)")
            merge_sha = f"merge-{num}-{str(head)[:8]}"
            self.pr_states[num] = "MERGED"
            self.mergers[num] = {"sha": merge_sha,
                                 "by": self.actor_login}
            return {"merged": True, "sha": merge_sha}
        return self._call("pr-merge", apply, number=number,
                          method=method, expected_head=expected_head,
                          identity=identity)
